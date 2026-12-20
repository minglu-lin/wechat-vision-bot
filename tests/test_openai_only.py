"""No production keys, network or desktop. Exercise the real request path up to HTTP."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
from unittest.mock import patch
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))
from core import inference, vision
from core.metrics import monitor
from core.storage import Store
from plugins import openai_pool as pool
from plugins.runtime import reply_task

TERRA, SOL = "gpt-6.1-terra", "gpt-6.2-sol"


def answer(data):
    return io.BytesIO(json.dumps(dict(choices=[dict(message=dict(content=json.dumps(data)))],
                                       usage=dict(prompt_tokens=42, completion_tokens=8))).encode())


def refusal(code, msg=""):
    return urllib.error.HTTPError("unused", code, "denied", {}, io.BytesIO(msg.encode()))


class Routing(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "config.json"
        self.settings = dict(api_key="AIzaobsolete", ocr_model="gemini-4-carbon", ocr_provider="gemini",
                             base_url="https://generativelanguage.googleapis.com/v1", kimi_api_key="unused",
                             openai_api_keys=["offline-test-1001", "offline-test-1002"], serper_api_key="keep")
        self.path.write_text(json.dumps(self.settings))
        self.store = Store(str(self.path.with_suffix(".db")))
        for p in (patch.dict(os.environ, CONFIG_PATH=str(self.path), OPENAI_API_KEY="", GEMINI_API_KEY="unused"),
                  patch.object(monitor, "store", self.store), patch.dict(pool._temp_cooldowns, {}, clear=True),
                  patch("core.metrics.open_model")):
            self.api = p.start()
            self.addCleanup(p.stop)
        self.api.side_effect = AssertionError("unexpected network call")

    def call(self, *a, **kw):
        return inference.request_model(lambda: self.settings, lambda *_: None, *a, **kw)

    def scan(self):
        with reply_task("group:test", {}, 60), monitor.phase("ocr"):
            return vision.recognize(lambda: self.settings, lambda *_: None, self.call,
                                    lambda s: "@bot" in s, Image.new("RGB", (128, 128)), ["bot"])

    def test_policy_before_credential_or_network(self):
        for p, m in (("unknown", SOL), ("kimi", SOL), ("gemini", "gemini-4-carbon"), ("openai", "gemini")):
            with self.assertRaises(ValueError):
                self.call(p, m, [])
        for url in ("http://api.openai.com/v1/chat/completions", "https://api.openai.com.example.org/",
                    "https://example.org/v1/responses"):
            self.settings["openai_base_url"] = url
            with self.assertRaises(ValueError):
                self.call("openai", SOL, [], tools=[{"type": "function"}])
        self.api.assert_not_called()
        data = self.store.routing(1, {})
        self.assertEqual((data["blocked"], data["gemini"]), (7, 0))

    def test_old_config_bad_frame_and_key_refusal_share_three_attempts(self):
        self.api.side_effect = [refusal(403), answer([dict(sender="A", content="test", is_incoming="false")]),
                                answer({"messages": []})]
        self.assertEqual(self.scan(), [])
        self.assertEqual([json.loads(c.args[0].data)["model"] for c in self.api.call_args_list], [TERRA,TERRA,SOL])
        self.assertTrue(all(c.args[0].full_url == "https://api.openai.com/v1/chat/completions"
                            for c in self.api.call_args_list))
        stats = self.store.routing(1, {TERRA: [1, 5], SOL: [2, 10]})
        self.assertEqual((stats["frames"], stats["success"], stats["reviews"], stats["requests"]), (1, 1, 1, 3))
        self.assertEqual(len(pool.get_active_openai_keys(model=TERRA)), 1)
        self.assertEqual(len(pool.get_active_openai_keys(model=SOL)), 2)
        rows = self.store.stats(1, {})["recent"]
        self.assertEqual(len({x["task_id"] for x in rows}), 1)
        self.assertTrue(all(x["key_id"] and x["provider"] == "openai" for x in rows))
        self.assertNotIn("offline-test", json.dumps(stats))

    def test_empty_is_valid_but_invalid_fields_need_review(self):
        self.api.side_effect = [answer({"messages":[]})]
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.api.call_count, 1)
        for data in [dict(sender="", content="x"), dict(sender="bot", is_incoming=True,content="x"),
                     dict(sender="B",content="x", is_mentioned=1), dict(sender="B", content="x", is_incoming=False),
                     dict(sender="B",content="x", referenced_image=dict(has_image=True,box_2d=[4,4,3,3]))]:
            self.api.side_effect = [answer([data]),answer([])]
            self.assertEqual(self.scan(), [])
            self.assertEqual(json.loads(self.api.call_args.args[0].data)["model"], SOL)

    def test_only_sol_timeout_and_shared_rate(self):
        self.settings.update(ocr_model=SOL)
        self.api.side_effect = [TimeoutError()]
        with self.assertRaises(TimeoutError):
            self.scan()
        self.assertEqual(self.api.call_count, 1)
        self.api.side_effect = [refusal(429, "rate limit reached for organization")]
        with self.assertRaises(RuntimeError):
            self.scan()
        self.assertEqual(self.api.call_count, 2)
        self.assertFalse(pool.get_active_openai_keys(model=SOL))
        self.assertTrue(pool.get_active_openai_keys(model=TERRA))

    def test_environment_inventory_and_migration(self):
        from core.policy import migrate
        cfg = migrate(self.settings)
        self.assertEqual(cfg, migrate(cfg))
        self.assertEqual((cfg["ocr_model"],cfg["kimi_api_key"],cfg["serper_api_key"]), (TERRA,"unused","keep"))
        self.assertFalse({"api_key","base_url","gemini_api_key"} & set(cfg))
        os.environ["OPENAI_API_KEY"] = "offline-env-1001"
        self.assertEqual(len(pool.get_active_openai_keys()),3)
        self.assertEqual(pool.get_openai_pool_status()["active_count"], 3)
        self.assertNotIn("offline-env", self.path.read_text())
        os.environ["OPENAI_API_KEY"] = "AIza-not-an-openai-key"
        self.assertEqual(len(pool.get_active_openai_keys()),2)
        with self.assertRaises(ValueError):
            pool.manage_openai_key("add", dict(key=os.environ["OPENAI_API_KEY"]))

    def test_clock_tick_includes_just_written_values(self):
        from core.library import Library
        with patch("time.time", return_value=1234567890.):
            self.store.usage(TERRA,"ocr",700,True,dict(input_tokens=42,output_tokens=5))
            self.assertEqual(self.store.stats(1,{})["trend"],[dict(bucket=23,calls=1,success=1)])
            lib = Library(self.store)
            lib.record("picture","ok",hit=True)
            self.assertEqual(lib.snapshot(1234567890.,1)["picture"]["summary"][0]["hits"],1)

    def test_empty_chat_retries_sol_with_tools_and_image(self):
        import bot_daemon as bot
        tools = [dict(type="function",function=dict(name="demo"))]
        visual = [dict(type="image_url",image_url={"url":"data:image/png;base64,AA=="})]
        self.api.side_effect = [io.BytesIO(b'{"output":[]}'),
                                io.BytesIO(b'{"output":[{"type":"message","content":[{"type":"output_text","text":"hello"}]}]}')]
        with reply_task("group:test",{}), patch.object(bot,"log_msg"), patch.object(bot,"load_config",return_value=self.settings):
            result = bot._complete_turn("A","hello",None,"","hello","openai","gpt-6.3-astra",tools,"","low",visual)
        bodies = [json.loads(c.args[0].data) for c in self.api.call_args_list]
        self.assertEqual(result,"hello")
        self.assertEqual([b["model"] for b in bodies],["gpt-6.3-astra",SOL])
        self.assertEqual(bodies[0]["tools"],bodies[1]["tools"])
        self.assertEqual(bodies[1]["input"][-1]["content"][-1]["type"],"input_image")
        self.assertEqual(self.store.stats(1,{})["recent"][0]["retry"],"format")

    def test_quota_and_environment_key_remain_isolated(self):
        os.environ["OPENAI_API_KEY"] = "offline-environment-001"
        self.api.side_effect = [refusal(429, "insufficient_quota"),answer([])]
        self.assertEqual(self.scan(),[])
        self.assertEqual(self.api.call_count,2)
        status = pool.get_openai_pool_status()
        self.assertEqual((status["active_count"],status["total"]),(2,3))
        self.assertNotIn("offline-environment",self.path.read_text())
        self.assertEqual([r["status"] for r in status["keys"]].count("exhausted"),1)

    def test_no_key_is_a_failed_frame_without_http_or_false_model_hits(self):
        self.path.write_text("{}")
        with self.assertRaisesRegex(RuntimeError, "no_key"):
            self.scan()
        self.api.assert_not_called()
        data = self.store.routing(24,{})
        self.assertEqual((data["frames"], data["success"], data["requests"], data["reviews"]), (1,0,0,0))
        self.assertFalse(data["recent"][0]["model"])
        self.assertEqual(data["recent"][0]["error"], "no_key")

    def test_frame_budget_stale_queue_and_no_key_guard(self):
        import bot_daemon as bot
        self.settings["openai_api_keys"] += ["offline-test-1003","offline-test-1004"]
        self.path.write_text(json.dumps(self.settings))
        self.api.side_effect = [refusal(401) for _ in range(4)]
        with self.assertRaises(RuntimeError):
            self.scan()
        self.assertEqual(self.api.call_count, 3)
        row = self.store.routing(1, {})["recent"][0]
        self.assertEqual(row["attempts"], 3)
        self.assertTrue(row["error"])
        self.path.write_text("{}")
        with patch.object(bot, "deliver") as send:
            self.assertEqual(bot.send_verified(b"not sent","UTF8_STRING"), (False,"no_key"))
            send.assert_not_called()
        retry = vision.ScanRetry()
        retry.failed("a", b"x", 3)
        retry.failed("a", b"x", 145)
        self.assertTrue(retry.stale("a", b"x", 169))
        self.assertFalse(retry.stale("b", b"x", 169))
        self.assertFalse(retry.stale("a", b"y", 169))

    def test_panel_mode_and_history_migration(self):
        import sqlite3
        from core.operations import Operations
        from core.metrics import Monitor
        from unittest.mock import Mock
        old = str(self.path.with_suffix(".old"))
        with sqlite3.connect(old) as db:
            db.execute("CREATE TABLE api_usage (ts REAL, model TEXT, stage TEXT, elapsed INTEGER, ok INTEGER, input INTEGER, output INTEGER, category TEXT)")
            db.execute("INSERT INTO api_usage VALUES(1,'gemini-4-carbon','model',1200,1,100,10,'')")
        db.close()
        db = Store(old)
        m = Monitor()
        m.store = db
        a = Mock()
        a.list.return_value = []
        ops = Operations(m,lambda: json.loads(self.path.read_text()),a,lambda _: 0)
        body = dict(action="policy", adaptive_routing=True, route_slow_ms=30000, reserve_openai_keys=1,
                    knowledge_enabled=True,memory_enabled=True,history_retention_days=90)
        with self.assertRaises(ValueError):
            ops.command(dict(body,ocr_model="gemini-4-carbon"))
        ops.command(dict(body,ocr_model=SOL))
        ops.command(dict(action="price",model=TERRA,input=7,output=9))
        db.audit("frame",model=SOL,attempts=1)
        db.usage(SOL,"ocr",1700,True,dict(input_tokens=1,output_tokens=10),provider="openai")
        s = ops.snapshot(24)
        self.assertEqual(s["policy"]["ocr_model"],SOL)
        self.assertIsNone(s["policy"]["ocr_backup"])
        self.assertEqual(s["prices"][TERRA],[7,9])
        self.assertEqual(s["routing"]["observation"]["p95"],1700)
        self.assertFalse(s["routing"]["observation"]["ready"])
        self.assertEqual(s["routing"]["gemini"],0)
        self.assertIsNone(db.stats(1,{},now=100)["recent"][0]["key_id"])
        self.assertNotIn("offline-test",json.dumps(s))
        self.assertEqual(Store(old).routing(24,{})["observation"]["start"],s["routing"]["observation"]["start"])

    def test_redirect_and_stray_image_config_cannot_send_credentials(self):
        from core.metrics import NoRedirect
        from plugins.image_tools import GenerateImagePlugin
        self.assertIsNone(NoRedirect().redirect_request(None,None,302,"",{},"https://example.org"))
        with self.assertRaises(ValueError):
            GenerateImagePlugin._generate({"model":"gpt-6.3-astra"},
                {"openai_base_url":"https://example.org/v1/chat/completions"},"cat","1:1","")
        self.api.assert_not_called()

    def test_retired_explicit_only(self):
        import bot_daemon as bot
        with patch.object(bot, "load_config", return_value=self.settings):
            self.assertEqual(bot.TaskModelRouter.route("Gemini 是什么")["provider"], "openai")
            for c in ("请用 Gemini 回答", "用 Carbon 画图", "切到 Hydrogen", "用 Kimi"):
                self.assertIn("停用",bot.generate_reply_with_search("A",c,self.settings))
        self.api.assert_not_called()
