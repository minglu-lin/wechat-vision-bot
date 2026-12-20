"""Offline operator workflows. All state is restricted to a disposable directory."""
from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bot"))


class Workflows(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = self.root / "config.json"
        self.db = str(self.root / "state.db")
        self.settings = dict(auto_reply=True, focus_chat="Team", admin_users=["Alice"],
                             auto_switch_private=True, openai_api_key="offline-key-001")
        self.cfg.write_text(json.dumps(self.settings), encoding="utf8")
        env = patch.dict(os.environ, CONFIG_PATH=str(self.cfg), BOT_BASE_DIR=str(self.root),
                         WECHAT_FILES_DIR=str(self.root / "files"), OPENAI_API_KEY="")
        env.start()
        self.addCleanup(env.stop)
        from core import storage
        self.store = storage.Store(self.db)

    def test_ocr_arrays_empty_frames_and_invalid_shapes(self):
        from core.vision import recognize
        from PIL import Image
        def read(value):
            return recognize(lambda: self.settings, lambda *_: None,
                             lambda *a, **kw: {"choices": [{"message": {"content": json.dumps(value)}}]},
                             lambda _: False, Image.new("RGB", (64, 64)), ["bot"])
        rows = [{"sender": "A", "content": "one"}, {"sender": "B", "content": "two"}]
        self.assertEqual(read(rows), rows)
        self.assertEqual(read(rows[0]), rows[:1])
        self.assertEqual(read({"messages": [dict(rows[0], is_top_clipped=True), rows[1]]}), rows[1:])
        self.assertEqual(read({"messages": []}), [])
        for invalid in ({}, [None], {"messages": [dict(content=56)]}, {"messages": "no"}):
            with self.assertRaises(ValueError):
                read(invalid)

    def test_bad_provider_payloads_are_failed_attempts_with_usage(self):
        import io
        import bot_daemon as bot
        from core.metrics import Monitor
        m = Monitor()
        m.store = self.store
        with patch("core.inference.monitor", m), patch.object(bot, "load_config", return_value=self.settings), \
                patch("core.metrics.open_model") as api:
            for payload, tools, role in [
                ({"choices": [{"message": {"content": " "}}]}, None, "model"),
                ({"output": []}, [{"type": "function", "function": {"name": "demo"}}], "model"),
                ({"choices": [{"message": {"content": "{}"}}]}, None, "ocr"),
                ({"error": {"message": "unavailable"}}, None, "model"),
            ]:
                payload["usage"] = {"input_tokens": 12, "output_tokens": 1}
                api.return_value = io.BytesIO(json.dumps(payload).encode())
                with self.assertRaises((ValueError, RuntimeError)), m.phase(role, "example"):
                    bot.call_routed_llm("openai", "gpt-6.3-astra", [{"role": "user", "content": "test"}],
                                        tools=tools)
        info = self.store.stats(1, {})
        self.assertEqual({r["category"]: r["n"] for r in info["errors"]}, {"format": 3, "provider": 1})
        self.assertEqual(info["models"][0]["input"], 48)
        self.assertEqual(info["models"][0]["success"], 0)

    def test_reminder_history_only_on_confirmed_delivery(self):
        from core.alerts import Alerts
        import bot_daemon as bot
        from plugins.runtime import current_chat
        saved = []
        alarms = Alerts(self.store, lambda: self.settings, bot.send_reminder)
        now = time.time()
        def save(sender, content, **kw):
            saved.append((current_chat(), sender, content, kw["is_bot"]))
        with patch.object(bot, "x11_send_text", side_effect=[(False, "draft"), (True, "UI confirmed"),
                                                            (False, "unconfirmed")]), \
                patch.object(bot, "save_msg", side_effect=save), patch.object(bot, "mark_seen") as seen:
            for n in (1, 2):
                alarms.add(dict(chat="group:Team", kind="time", due=now+30, text=str(n)))
            alarms.check(now+31)
            for result in ("pending", "confirmed", "uncertain", None):
                self.assertEqual(alarms.deliver("group:Team", now+32), result)
            self.assertEqual(saved, [("group:Team", "bot", "提醒 · 1", True)])
            seen.assert_called_once_with("bot", "提醒 · 1")

    def test_usage_cutoff_is_consistent_across_dashboard_tables(self):
        with self.store.db() as db:
            for t in (6399, 6400, 9999, 10001):
                db.execute("INSERT INTO api_usage(ts,model,stage,elapsed,ok,input,output,category) VALUES(?,?,?,?,?,?,?,?)", (t, "sample", "model", 1, 0, 5, 1, "format"))
        with patch("time.time", return_value=10000):
            data = self.store.stats(1, {})
        self.assertEqual(data["models"][0]["calls"], 2)
        self.assertEqual([r["bucket"] for r in data["trend"]], [0, 23])
        self.assertEqual(len(data["recent"]), 2)
        self.assertEqual(data["errors"], [dict(category="format", n=2)])

    def test_image_without_result_is_not_counted_as_success(self):
        import io
        from core.metrics import Monitor
        from plugins import image_tools
        m = Monitor()
        m.store = self.store
        with patch.object(image_tools, "monitor", m), patch("core.metrics.open_model") as api:
            api.return_value = io.BytesIO(b'{"output":[{"type":"message"}]}')
            with self.assertRaises(ValueError):
                image_tools._generate_via_openai_responses("example", "https://api.openai.com/v1/responses",
                                                            "gpt-6.3-astra", "test")
        self.assertEqual(self.store.stats(1, {})["errors"], [dict(category="format", n=1)])

    def test_ocr_cooldown_applies_only_to_unchanged_failed_crop(self):
        from core.vision import ScanRetry
        retry = ScanRetry()
        self.assertFalse(retry.waiting("chat", b"frame", 10))
        retry.failed("chat", b"frame", 10)
        self.assertTrue(retry.waiting("chat", b"frame", 12))
        self.assertFalse(retry.waiting("chat", b"new", 12))
        self.assertFalse(retry.waiting("other", b"frame", 12))
        self.assertFalse(retry.waiting("chat", b"frame", 15))
        retry.failed("chat", b"frame", 15)
        self.assertTrue(retry.waiting("chat", b"frame", 23))
        retry.clear()
        self.assertFalse(retry.waiting("chat", b"frame", 23))

    def test_import_has_no_provider_side_effect(self):
        p = ROOT / "bot/test_plugins_live.py"
        spec = importlib.util.spec_from_file_location("live_probe", p)
        with patch("urllib.request.urlopen", side_effect=AssertionError) as request:
            spec.loader.exec_module(importlib.util.module_from_spec(spec))
            request.assert_not_called()

    def test_scoped_preferences_and_file_followups(self):
        from core.storage import Store
        scope = ("group:Team", "Alice")
        self.store.preference(*scope, "用中文回答")
        self.store.document(*scope, "budget.xlsx", "budget data\nQ4 567")
        again = Store(self.db)
        self.assertIn("中文", again.recall(*scope))
        self.assertIn("567", again.lookup(*scope, "上面表格的Q4呢")["file_content"])
        for other in (("private:Alice", "Alice"), ("group:Team", "Bob")):
            self.assertFalse(again.recall(*other))
            self.assertIsNone(again.lookup(*other, "上面表格"))
        again.forget(*scope)
        self.assertFalse(again.recall(*scope))
        self.assertIsNone(again.lookup(*scope, "表格"))

    def test_usage_missing_is_not_zero_and_prices_are_explicit(self):
        self.store.usage("gpt-test", "model", 80, True, {"input_tokens": 100, "output_tokens": 50})
        self.store.usage("gpt-test", "model", 200, False, {}, "rate")
        data = self.store.stats(24, {})
        self.assertIsNone(data["models"][0]["cost"])
        item = self.store.stats(24, {"gpt-test": [2, 8]})["models"][0]
        self.assertEqual((item["calls"], item["success"], item["known"]), (2, 1, 1))
        self.assertAlmostEqual(item["cost"], .0006)

    def test_reminders_serialize_claims_and_respect_target(self):
        from core.alerts import Alerts
        sent = []
        a = Alerts(self.store, lambda: self.settings, lambda t: sent.append(t) or (True, "ok"))
        rule = dict(chat="group:Team", kind="time", text="meeting", due=int(time.time())+60)
        with self.assertRaises(ValueError):
            a.add(dict(rule, chat="private:Bob"))
        a.add(rule)
        now = rule["due"] + 1
        a.check(now)
        a.deliver("private:Alice", now)
        self.assertFalse(sent)
        a.deliver("group:Team", now)
        a.deliver("group:Team", now)
        self.assertEqual(len(sent), 1)
        self.assertEqual(a.list()[0]["state"], "confirmed")

    def test_bounded_attachment(self):
        from core.attachments import parse_file_content
        p = self.root / "files" / "big.csv"
        p.parent.mkdir()
        p.write_text("a,b\n" + "hello,123\n"*10000 + "too-late,0\n", encoding="utf8")
        result = parse_file_content(str(p), 2000)
        self.assertIn("hello", result)
        self.assertNotIn("too-late", result)
        self.assertLessEqual(len(result), 2000)
        self.assertNotIn("offline-key", parse_file_content(str(self.cfg)))

    def test_concurrent_writes_are_isolated(self):
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda i: self.store.usage("sample", "model", i, True, {}), range(25)))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("select count(*) from api_usage").fetchone()[0], 25)

    def test_stalled_stage_independent_of_other_successes(self):
        from core.metrics import Monitor
        m = Monitor()
        m.event("capture", True, 10)
        with m.phase("ocr", "vision"):
            m.stages["ocr"]["started"] -= 70
            status = m.snapshot()
            self.assertEqual(status["stages"]["ocr"]["state"], "stalled")
            self.assertEqual(status["stages"]["capture"]["state"], "ok")
        last = m.snapshot()["stages"]["ocr"]["last_success"]
        m.event("ocr", False, 500, "timeout")
        self.assertEqual(m.snapshot()["stages"]["ocr"]["last_success"], last)

    def test_model_response_and_prompt_scope(self):
        import bot_daemon as bot
        import io
        from plugins.runtime import chat
        self.store.preference("private:Alice", "Alice", "private context only")
        self.store.preference("group:Team", "Alice", "group context only")
        with chat("group:Team"), patch.object(bot.monitor, "store", self.store), \
             patch.object(bot, "load_config", return_value=self.settings), \
             patch("core.metrics.open_model") as api, \
             patch.object(bot.plugin_manager, "match_fast_path", return_value=(False, None)), \
             patch.object(bot, "log_msg"):
            api.return_value = io.BytesIO(json.dumps(dict(
                output=[dict(type="message",content=[dict(type="output_text",text="hello")])],
                choices=[dict(message=dict(content="hello"))],
                usage=dict(prompt_tokens=31, completion_tokens=2))).encode())
            reply = bot.generate_reply_with_search("Alice", "hi", self.settings, recent_history=[])
            self.assertEqual(reply, "hello")
            self.assertEqual(api.call_count, 1)
            data = json.dumps(json.loads(api.call_args.args[0].data), ensure_ascii=False)
            self.assertIn("group context only", data)
            self.assertNotIn("private context only", data)
            info = self.store.stats(24, {})["models"][0]
            self.assertEqual((info["model"], info["input"], info["output"]), ("gpt-6.3-astra", 31, 2))

    def test_rate_reserve_and_latency_do_not_override_deep_or_explicit_routes(self):
        import bot_daemon as bot
        cfg = dict(self.settings, gemini_api_key="test", adaptive_routing=True)
        with patch.object(bot, "load_config", return_value=cfg), patch.object(bot.monitor, "store", self.store), \
             patch.object(bot, "get_active_openai_keys", return_value=["one"]), patch.object(bot, "log_msg"):
            self.assertEqual(bot.TaskModelRouter.route("hi")["provider"], "openai")
            cfg["reserve_openai_keys"] = 1
            self.assertEqual(bot.TaskModelRouter.route("hi")["model"], "gpt-6.2-sol")
            cfg["reserve_openai_keys"] = 0
            for i in range(3):
                self.store.usage("gpt-6.3-astra", "model", 36000, True, {})
            self.assertEqual(bot.TaskModelRouter.route("hi")["model"], "gpt-6.2-sol")
            self.assertEqual(bot.TaskModelRouter.route("编写代码")["reasoning_effort"], "medium")
            self.assertEqual(bot.TaskModelRouter.route("用 GPT 回答")["provider"], "openai")
            self.assertEqual(bot.TaskModelRouter.route("用 Hydrogen")["provider"], "disabled")
            cfg["adaptive_routing"] = False
            self.assertEqual(bot.TaskModelRouter.route("hi")["provider"], "openai")

    def test_credential_mutations_reject_cooling_and_never_echo(self):
        from plugins.openai_pool import get_openai_pool_status, manage_openai_key, mark_openai_key_temp_cooldown
        key = "example-temporary-secret-123"
        manage_openai_key("add", dict(key=key, reset_day=8))
        status = get_openai_pool_status()
        self.assertNotIn(key, json.dumps(status))
        second = status["keys"][1]["id"]
        manage_openai_key("select", dict(id=second))
        self.assertEqual(json.loads(self.cfg.read_text(encoding="utf8"))["openai_api_key"], key)
        mark_openai_key_temp_cooldown(key)
        with self.assertRaises(ValueError):
            manage_openai_key("select", dict(id=second))
        self.assertIsNotNone(get_openai_pool_status()["keys"][0]["resume"])

    def test_no_duplicate_price_alert_or_untrusted_delivery(self):
        from core.alerts import Alerts
        from datetime import datetime, timezone, timedelta
        from unittest.mock import Mock
        send = Mock(return_value=(False, "unconfirmed"))
        today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        quote = Mock(side_effect=[(201, "2000-01-01", "test"), (202, today, "test")])
        a = Alerts(self.store, lambda: self.settings, send, quote=quote)
        rule = dict(chat="private:Alice", kind="price", symbol="AAA", direction="above", threshold="200")
        a.add(rule)
        now = time.time()
        a.check(now)
        self.assertEqual(a.list()[0]["state"], "armed")
        a.check(now+901)
        self.settings["admin_users"] = []
        a.deliver("private:Alice", now+902)
        send.assert_not_called()
        self.settings["admin_users"] = ["Alice"]
        a.deliver("private:Alice", now+903)
        a.deliver("private:Alice", now+905)
        send.assert_called_once()
        self.assertEqual(a.list()[0]["state"], "uncertain")

    def test_risk_on_full_common_interval(self):
        from core.markets import observations, monitor
        bars = [dict(date=f"2026-01-0{i}",close=p) for i,p in enumerate([100, 80, 110, 800], 1)]
        with patch.object(monitor, "store", self.store):
            data = observations("ABC",bars,"sample",end="2026-01-03")
        self.assertEqual((data["change"], data["drawdown"]), (10, -20))
        self.assertEqual(self.store.markets()[0]["source"], "sample")

    def test_operations_only_reports_metadata(self):
        from core.alerts import Alerts
        from core.metrics import Monitor
        from core.operations import Operations
        m = Monitor()
        m.store = self.store
        a = Alerts(self.store, lambda: self.settings, lambda _: None)
        ops = Operations(m, lambda: self.settings, a, lambda days: 2)
        self.store.document("group:Team","Alice","test.docx","never include file body")
        txt = json.dumps(ops.snapshot(24))
        self.assertNotIn(self.settings["openai_api_key"],txt)
        self.assertNotIn("never include file body",txt)
        self.assertEqual(ops.command(dict(action="preview", days=30))["count"],2)
        for cmd in (dict(action="reply",enabled="false"), dict(action="price",model="gpt",input=-1,output=0)):
            with self.assertRaises(ValueError):
                ops.command(cmd)
