"""Offline failure cases. No production configuration, network or X11 is required."""
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "bot"))
import bot_daemon as bot
from plugins import image_tools as images, openai_pool as keys
from plugins.market_chart import BuffettChartRenderer, parse_period_spec

_write_log = bot.log_msg


class BotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        env = patch.dict(os.environ, BOT_BASE_DIR=str(root), CONFIG_PATH=str(root / "config.json"),
                         OPENAI_API_KEY="", SERPER_API_KEY="", SERPER_API_KEYS="")
        env.start()
        self.addCleanup(env.stop)
        files = patch.multiple(bot, CONFIG_PATH=str(root / "config.json"), DB_PATH=str(root / "chat.db"),
                               IMAGES_DIR=str(root / "images"), OUT_DIR=str(root / "outgoing"))
        files.start()
        self.addCleanup(files.stop)
        meters = patch.object(bot.monitor, "store", None)
        meters.start()
        self.addCleanup(meters.stop)
        self.cfg = dict(focus_chat="Team", auto_reply=True, auto_switch_private=True,
                        admin_users=["Alice"], openai_api_key="fake-key-for-test",
                        system_prompt="", box_sync_sensitive=False)
        Path(bot.CONFIG_PATH).write_text(json.dumps(self.cfg), encoding="utf8")
        for connection in ("urllib.request.urlopen", "subprocess.Popen", "bot_daemon.log_msg"):
            handle = patch(connection)
            mock = handle.start()
            self.addCleanup(handle.stop)
            if connection != "bot_daemon.log_msg":
                mock.side_effect = AssertionError("unexpected I/O")

    def test_watchdog_start_and_log_redaction(self):
        with patch.object(bot, "log_msg", _write_log), patch.object(bot, "recent_logs", []), \
             patch("builtins.print"), patch("threading.Thread") as thread, \
             patch("time.sleep", side_effect=StopIteration):
            bot.start_system_watchdog()
            with self.assertRaises(StopIteration):
                thread.call_args.kwargs["target"]()
            self.assertEqual(len(bot.recent_logs), 1)
            self.assertIn("看门狗已启动", bot.recent_logs[0])
            self.assertNotIn("异常", bot.recent_logs[0])
            bot.log_msg("消息失败 sender=Alice 模型调用 [模型=private-data]")
            self.assertNotIn("Alice", bot.recent_logs[-1])
            self.assertNotIn("private-data", bot.recent_logs[-1])

    def test_permissions(self):
        from plugins.runtime import allowed_peer
        self.assertTrue(allowed_peer(self.cfg, "Alice"))
        for name in ("Ali", "Alice2", "", "unknown"):
            self.assertFalse(allowed_peer(self.cfg, name))
        for admins in ([], ["Alice", "Alice"], None):
            self.assertFalse(allowed_peer(dict(self.cfg, admin_users=admins), "Alice"))

    def test_isolation(self):
        from plugins.runtime import chat, session
        bot.init_db()
        with chat("private:Alice"):
            bot.save_msg("Alice", "private sample")
            bot._record_tool_audit("Alice", "test", {"arg": "private sample"}, {})
            bot.mark_seen("Alice", "private sample")
            session().recent_image_records.append(dict(ts=time.time(), image_path=__file__, sender="Alice"))
            images.set_last_webpage_info("https://example.org")
            self.assertTrue(bot.get_recent())
        with chat("group:Team"):
            self.assertFalse(bot.get_recent())
            self.assertFalse(bot._format_recent_tool_audit())
            self.assertFalse(bot.is_recent_duplicate("Alice", "private sample"))
            self.assertIsNone(bot.find_image_for_query("看看这张图", session_key="group:Team"))
            self.assertFalse(images.get_last_webpage_info().get("url"))
        with chat("private:Alice"):
            self.assertEqual(bot.get_recent()[-1]["content"], "private sample")

    def test_legacy_history_is_preserved_but_not_in_prompt(self):
        from plugins.runtime import chat
        with tempfile.TemporaryDirectory() as td, patch.object(bot, "DB_PATH", str(Path(td) / "old.db")):
            con = sqlite3.connect(bot.DB_PATH)
            con.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY,ts REAL,time_str TEXT,sender TEXT,content TEXT,is_bot INTEGER,is_mentioned INTEGER)")
            con.execute("INSERT INTO messages(content) VALUES('legacy')")
            con.commit()
            bot.init_db()
            bot.init_db()
            with chat("group:Team"):
                self.assertEqual(bot.get_recent(), [])
            self.assertEqual(con.execute("SELECT content FROM messages").fetchone()[0], "legacy")
            con.close()

    def test_box_off_by_default_and_never_private(self):
        from plugins.runtime import chat
        for name in ("group:Team", "private:Alice"):
            with chat(name), patch("urllib.request.urlopen") as http:
                cfg = dict(self.cfg, box_sync_sensitive=True)
                self.assertIsNone(bot.post_sensitive_reply_to_box("Alice", "question", "reply", cfg))
                http.assert_not_called()

    def test_retry_text_only(self):
        bot.init_db()
        for reason in ("clipboard", "target changed"):
            with patch.object(bot, "generate_reply_with_search", return_value="answer") as generate, \
                 patch.object(bot, "x11_send_text", side_effect=[(False, reason), (True, "OK")]), \
                 patch.object(bot, "recover_wechat_ui_state"), patch("time.sleep"):
                ok, _, _ = bot.safe_generate_and_reply(
                    dict(sender="Alice", content="test", session_key="group:Team", is_explicit=True), self.cfg, [])
                self.assertTrue(ok)
                self.assertEqual(generate.call_count, 1)

    def test_no_false_image_success(self):
        with patch.object(images, "_get_config", return_value=self.cfg), \
             patch.object(images, "_generate_via_openai_responses", return_value=b"test"), \
             patch.object(images.Image, "open"), patch.object(images, "_IMAGE_SENDER", return_value=(False, "failed")):
            plugin = images.GenerateImagePlugin()
            result = plugin.execute(prompt="test")
            self.assertFalse(result["image_sent_to_wechat"])
            self.assertNotEqual(result["status"], "success")
            self.assertNotIn("图发在上面", plugin.format_fast_reply(result))

    def test_saving_settings_preserves_exhaustion(self):
        snap = bot.load_config()
        keys.mark_openai_key_exhausted(self.cfg["openai_api_key"])
        snap["temperature"] = 0.35
        bot.save_config(snap)
        self.assertFalse(keys.get_active_openai_keys())
        self.assertEqual(bot.load_config()["temperature"], 0.35)

    def test_errors(self):
        for code in (401, 403):
            self.assertNotEqual(keys.classify_openai_http_error(code), "quota_exhausted")
        self.assertEqual(keys.classify_openai_http_error(429, "rate_limit_error"), "rate_limited")
        self.assertEqual(keys.classify_openai_http_error(429, "insufficient_quota"), "quota_exhausted")

    def test_real_desktop_guards_with_synthetic_frames(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from PIL import Image
        from plugins import desktop
        from plugins.runtime import reply_task

        win = dict(id="0x5", x=0, y=0, width=890, height=667)
        blank = Image.new("RGB", (890, 667), "white")
        pasted = blank.copy()
        pasted.paste("black", (345, 562, 385, 580))
        sent = blank.copy()
        sent.paste((157, 242, 159), (734, 444, 815, 484))
        sent.paste("black", (750, 453, 794, 467))
        caret = sent.copy()
        caret.paste("black", (335, 562, 337, 588))
        incoming = blank.copy()
        incoming.paste("black", (575, 450, 690, 475))
        cursor_only = blank.copy()
        cursor_only.paste("black", (335, 562, 337, 588))
        # The live Linux editor's first line is above height-114. The old
        # sampling band caught only three green pixels from its blinking caret.
        first_line = blank.copy()
        first_line.paste("black", (335, 535, 469, 550))
        active = blank.copy()
        active.paste((0, 195, 117), (334, 532, 337, 554))
        live_sent = sent.copy()
        live_sent.paste((0, 195, 117), (334, 532, 337, 554))
        display, xtest, click = MagicMock(), MagicMock(), MagicMock()
        display.Display.return_value.get_input_focus.return_value.focus.id = 5
        display.Display.return_value.keysym_to_keycode.side_effect = lambda key: key
        X = SimpleNamespace(KeyPress=2, KeyRelease=3)
        XK = SimpleNamespace(XK_v=11, XK_Control_L=12, XK_Return=13)
        key = "group:Team"
        for clip, labels, frames, enter, success in (
            (False, [key], [blank], 0, False),
            (True, [key, "private:Alice"], [blank] * 2, 0, False),
            (True, [key] * 3, [pasted] * 3, 0, False),
            (True, [key] * 3 + [""], [blank] * 3 + [pasted], 0, False),
            (True, [key] * 30, [blank] * 3 + [pasted] * 27, 1, False),
            (True, [key] * 30, [blank] * 3 + [cursor_only] * 27, 0, False),
            (True, [key] * 30, [blank] * 3 + [pasted] + [incoming] * 26, 1, False),
            (True, [key] * 18, [blank] * 3 + [pasted] * 14 + [caret], 1, True),
            (True, [key] * 10, [blank] * 8 + [pasted, sent], 1, True),
            (True, [key] * 5, [blank] * 3 + [pasted, caret], 1, True),
            (True, [key] * 4 + ["private:Alice"], [blank] * 3 + [pasted, sent], 1, False),
            (True, [key] * 5, [blank] * 3 + [pasted, sent], 1, True),
            (True, [key] * 5, [blank, blank, active, first_line, live_sent], 1, True),
            (True, [key] * 5, [first_line] * 3 + [pasted, sent], 0, False),
            (True, [key] * 14, [blank] * 3 + [active] * 11, 0, False),
            (True, [key] * 7, [blank] * 5 + [pasted, sent], 1, True),
        ):
            xtest.reset_mock()
            capture = MagicMock(side_effect=[(img, [win]) for img in frames])
            with reply_task(key, {}), patch.object(desktop, "identify", side_effect=labels), \
                    patch.object(desktop, "title_mask", return_value=blank), \
                    patch.object(desktop, "_clipboard", return_value=clip), patch("time.sleep"):
                ok, status = desktop.deliver(b"reply", "UTF8_STRING", capture, bot.load_config,
                                             click, display, xtest, X, XK)
                self.assertEqual(ok, success, status)
                actual = [c for c in xtest.fake_input.call_args_list if c.args[1:] == (2, 13)]
                self.assertEqual(len(actual), enter, status)
                if not clip:
                    xtest.fake_input.assert_not_called()
                if frames[-1] is incoming:
                    self.assertEqual(status, "outgoing missing")
                if frames[-1] is cursor_only:
                    self.assertEqual(status, "paste unconfirmed")
                if enter and frames[-1] is pasted:
                    self.assertEqual(status, "editor not cleared")
                if enter and labels[-1] != key:
                    self.assertEqual(status, "chat changed after enter")

    def test_first_reply_near_header_and_scroll_are_distinct(self):
        from PIL import Image
        from plugins.desktop import _outgoing_text

        # 867 x 667 Linux window. The first bubble starts at (603,135).
        empty = Image.new("RGB", (422, 411), (250, 250, 250))
        bubble = Image.new("RGB", (193, 39), (157, 242, 159))
        bubble.paste("black", (15, 11, 156, 27))
        first = empty.copy()
        first.paste(bubble, (170, 39))
        self.assertTrue(_outgoing_text(empty, first))
        scrolled = empty.copy()
        scrolled.paste(bubble, (170, 10))
        self.assertFalse(_outgoing_text(first, scrolled))
        notice = first.copy()
        notice.paste("black", (100, 324, 303, 364))
        self.assertFalse(_outgoing_text(first, notice))
        self.assertFalse(_outgoing_text(first, first))

    def test_uncertain_delivery_is_never_repeated_or_saved(self):
        with patch.object(bot, "generate_reply_with_search", return_value="answer"), \
             patch.object(bot, "x11_send_text", return_value=(False, "unconfirmed")) as send, \
             patch.object(bot, "save_msg") as save:
            result = bot.safe_generate_and_reply(
                dict(sender="Alice", content="hello", session_key="group:Team"), self.cfg, [])
            self.assertFalse(result[0])
            send.assert_called_once()
            save.assert_not_called()

    def test_text_failure_stage_survives_worker_without_logging_payload(self):
        for reason in ("outgoing missing", "chat changed after enter", "editor not cleared", "paste interrupted", "draft"):
            target = dict(sender="Alice", content="question", session_key="group:Team", is_explicit=True)
            with patch.object(bot, "generate_reply_with_search", return_value="private payload"), \
                 patch.object(bot, "x11_send_text", return_value=(False, reason)) as send, \
                 patch.object(bot, "save_msg") as save:
                self.assertFalse(bot.safe_generate_and_reply(target, self.cfg, [])[0])
                send.assert_called_once()
                save.assert_not_called()
                self.assertEqual(target["_text_status"]["reason"], reason)
                self.assertEqual(target["_text_status"]["attempts"], 1)
                self.assertNotIn("private", str(target["_text_status"]))

    def test_recheck_permissions_and_deadline(self):
        target = dict(sender="Alice", content="hello", session_key="private:Alice", is_private=True)
        with patch.object(bot, "generate_reply_with_search", return_value="text") as generate, \
             patch.object(bot, "x11_send_text") as send, patch.object(bot, "parse_recent_messages_with_vision") as ocr:
            self.assertFalse(bot.safe_generate_and_reply(dict(target, sender="Ali"), self.cfg, [])[0])
            self.assertFalse(bot.safe_generate_and_reply(
                dict(target, queued_at=time.monotonic() - 180), self.cfg, [])[0])
            self.assertEqual(bot._recognize_frame("private:Ali", None, []), [])
            ocr.assert_not_called()
            generate.assert_not_called()
            with patch.object(bot, "load_config", side_effect=[self.cfg, self.cfg, dict(self.cfg, auto_reply=False)]):
                self.assertFalse(bot.safe_generate_and_reply(target, self.cfg, [])[0])
            send.assert_not_called()

    def test_independent_ocr_during_slow_reply(self):
        import threading
        from plugins.runtime import current_chat, current_task, remaining_timeout, reply_task
        start, release = threading.Event(), threading.Event()

        def slow_job():
            with reply_task("private:Alice", {}):
                start.set()
                release.wait(5)
                current_task()["deadline"] -= 100
                return remaining_timeout(90), current_chat()

        job = bot._reply_worker.submit(slow_job)
        try:
            self.assertTrue(start.wait(2))
            with patch.object(bot, "parse_recent_messages_with_vision", side_effect=lambda: current_chat()):
                scan = bot._ocr_worker.submit(bot._recognize_frame, "group:Team")
                self.assertEqual(scan.result(timeout=2), "group:Team")
                self.assertFalse(job.done())
        finally:
            release.set()
        timeout, chat_name = job.result(timeout=2)
        self.assertEqual(chat_name, "private:Alice")
        self.assertLessEqual(timeout, 65)
        with reply_task("group:Team", {}, budget=0), self.assertRaises(TimeoutError):
            remaining_timeout(1)

    def test_partial_chart_delivery_is_not_replayed(self):
        from plugins import market_chart as chart
        from plugins.runtime import reply_task
        bars = [dict(date="2026-01-01", close=1), dict(date="2026-01-02", close=2)]
        def fetch(symbol, period):
            return dict(symbol=symbol, name=symbol, bars=bars, source="Yahoo Finance")
        with reply_task("group:Team", {}), patch("time.sleep"), \
             patch.object(chart.MarketChartDataEngine, "resolve_and_fetch", side_effect=fetch), \
             patch.object(images, "_IMAGE_SENDER", side_effect=[(True, "ok"), (False, "unconfirmed")]) as send:
            args = dict(symbols=["AAA", "BBB"], mode="separate")
            result = bot.plugin_manager.execute_tool("generate_financial_chart", args)
            self.assertFalse(result["image_sent_to_wechat"])
            self.assertEqual(result["status"], "unconfirmed")
            self.assertEqual([c["image_sent_to_wechat"] for c in result["charts"]], [True, False])
            self.assertEqual(result, bot.plugin_manager.execute_tool("generate_financial_chart", args))
            self.assertEqual(send.call_count, 2)

    def test_box_is_opt_in_and_ephemeral(self):
        import io
        from urllib.parse import parse_qs
        from plugins.runtime import chat
        cfg = dict(self.cfg, box_sync_sensitive=True, box_allowed_groups=["Team"],
                   box_base_url="https://example.invalid", box_guest_password="test")
        with patch.object(bot, "_box_cached_token", ""), patch("urllib.request.urlopen") as http:
            with chat("private:Alice"):
                self.assertIsNone(bot.post_sensitive_reply_to_box("Alice", "question", "answer", cfg))
                http.assert_not_called()
            with chat("group:Team"):
                http.side_effect = [io.BytesIO(b'{"gate_enabled":true}'), io.BytesIO(b'{"token":"dummy"}'),
                                    io.BytesIO(b'{"detail":{"code":"123456"}}')]
                url = bot.post_sensitive_reply_to_box("Alice", "question", "Alice question 13800000000 answer", cfg)
                self.assertEqual(url, "https://example.invalid/?code=123456")
                req = http.call_args.args[0]
                self.assertTrue(req.full_url.endswith("/share/text/"))
                payload = parse_qs(req.data.decode())
                self.assertEqual(payload["expire_style"], ["minute"])
                self.assertEqual(payload["expire_value"], ["10"])
                for private in ("Alice", "question", "13800000000"):
                    self.assertNotIn(private, payload["text"][0])

    def test_config_writers_and_transient_serper_failure(self):
        from concurrent.futures import ThreadPoolExecutor
        from plugins import serper_pool as search
        key = "example-search-key-12345678"
        with ThreadPoolExecutor(max_workers=3) as executor:
            jobs = [executor.submit(bot.save_config, {"temperature": .25}),
                    executor.submit(keys.mark_openai_key_exhausted, self.cfg["openai_api_key"]),
                    executor.submit(search.add_serper_keys, [key])]
            for job in jobs:
                job.result()
        self.assertEqual(bot.load_config()["temperature"], .25)
        self.assertFalse(keys.get_active_openai_keys())
        self.assertIn(key, search.get_serper_keys())
        search.handle_serper_error(key, 429, "busy")
        self.assertNotIn(key, search.get_serper_keys())
        self.assertIn(key, bot.load_config()["serper_api_keys"])
        with patch("time.monotonic", return_value=time.monotonic() + 61):
            self.assertIn(key, search.get_serper_keys())

    def test_restart_isolation_and_retention_preview(self):
        from contextlib import closing
        from plugins.runtime import chat, session, _sessions
        with tempfile.TemporaryDirectory() as td, patch.object(bot, "DB_PATH", str(Path(td) / "new.db")), \
                patch.dict(_sessions, {}, clear=True):
            bot.init_db()
            for key in ("private:Alice", "group:Team", "private:Charlie"):
                with chat(key):
                    bot.save_msg("sample", key)
            with chat("private:Alice"):
                bot.save_msg("sample", "old", msg_ts=time.time() - 100 * 86400)
            with closing(sqlite3.connect(bot.DB_PATH)) as db:
                db.execute("INSERT INTO messages(ts,content) VALUES(1,'legacy')")
                db.commit()
                self.assertEqual(bot.cleanup_history(90), 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 5)
                self.assertEqual(bot.cleanup_history(90, preview=False), 1)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 4)
            _sessions.clear()
            bot.init_db()
            for key in ("private:Alice", "group:Team", "private:Charlie"):
                with chat(key):
                    self.assertEqual([m["content"] for m in bot.get_recent()], [key])
                    self.assertTrue(session().seen_msg_timestamps)

    def test_monitor_receives_another_question_while_reply_is_pending(self):
        from concurrent.futures import Future
        from contextlib import ExitStack
        from PIL import Image
        from plugins.runtime import chat, _sessions
        from unittest.mock import Mock

        class EndMonitor(BaseException):
            pass

        clock = [2000000000.0]
        calls, submissions = [], []
        first = Future()
        frames = [Image.new("RGB", (890, 667), c) for c in ("white", "gray", "black")]
        window = dict(id="0x5", x=0, y=0, width=890, height=667)

        def capture():
            calls.append(bot._last_loop_heartbeat)
            if len(calls) > 40 or len(submissions) > 1:
                raise EndMonitor()
            return frames[0 if len(calls) == 1 else (2 if submissions else 1)], [window]

        def scan(fn, key, *args, **kwargs):
            result = Future()
            text = "@bot 请介绍月球" if not submissions else "@bot 火星有几颗卫星"
            result.set_result([dict(sender="Alice", is_incoming=True, is_mentioned=True, content=text)])
            return result

        def submit(fn, target, *args, **kwargs):
            submissions.append(target)
            return first if len(submissions) == 1 else Future()

        def advance(seconds):
            clock[0] += max(1, seconds) * 10
            if submissions and not first.done() and clock[0] - submissions[0]["started"] >= 100:
                first.set_result((True, "answer", False))

        def begin(*args, **kwargs):
            job = submit(*args, **kwargs)
            submissions[-1]["started"] = clock[0]
            return job

        with tempfile.TemporaryDirectory() as td, ExitStack() as stack:
            stack.enter_context(patch.object(bot, "DB_PATH", str(Path(td) / "monitor.db")))
            stack.enter_context(patch.dict(_sessions, {}, clear=True))
            stack.enter_context(chat(""))
            bot.init_db()
            controls = dict(ensure_processes=Mock(), capture_screen_pil=capture, identify=lambda *a: "group:Team",
                            check_and_dismiss_logout_modal=Mock(return_value=False),
                            check_and_click_floating_pill=Mock(return_value=False),
                            find_sidebar_red_badges=Mock(return_value={}), find_maga_sidebar_y=Mock(return_value=110),
                            cleanup_old_images=Mock(), _ocr_worker=Mock(submit=scan), _reply_worker=Mock(submit=begin),
                            _last_loop_heartbeat=0, last_send_ts=0, _latest_screen_pil=None, _latest_win_box=None)
            stack.enter_context(patch.multiple(bot, **controls))
            stack.enter_context(patch("time.time", side_effect=lambda: clock[0]))
            stack.enter_context(patch("time.sleep", side_effect=advance))
            with self.assertRaises(EndMonitor):
                bot.monitor_loop()
            self.assertEqual(len(submissions), 2, bot.log_msg.call_args_list[-4:])
            self.assertTrue(first.done())
            self.assertGreaterEqual(submissions[1]["started"] - submissions[0]["started"], 100)
            self.assertLess(max(b - a for a, b in zip(calls, calls[1:])), 90)
            self.assertEqual([m["content"] for m in bot.get_recent()], [a["content"] for a in submissions])

    def test_period(self):
        self.assertEqual(parse_period_spec("18个月")[0], "2y")
        self.assertGreater(parse_period_spec("18mo")[2], 500)
        self.assertIn(parse_period_spec("26周")[0], ["6mo", "1y"])

    def test_common_dates(self):
        def item(label, prices, month=1):
            return dict(name=label, symbol=label, currency="USD", bars=[
                dict(date=f"2026-{month:02}-{i:02}", close=p) for i, p in enumerate(prices, 1)])
        a = item("AAA", [100, 100, 100, 150])
        b = item("BBB", [100, 105, 110])
        with patch("PIL.Image.Image.save"):
            result = BuffettChartRenderer.render_comparison([a, b], "test", "mock")
            self.assertEqual(result["leader"]["symbol"], "BBB")
            self.assertEqual({s["end_date"] for s in result["series_stats"]}, {"2026-01-03"})
            with self.assertRaises(ValueError):
                BuffettChartRenderer.render_comparison([a, item("C", [1, 2], 2)], "test", "mock")


if __name__ == "__main__":
    unittest.main()
