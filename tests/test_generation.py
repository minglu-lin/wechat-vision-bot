"""Exercise the real task/dispatcher/storage pipeline without a provider or live WeChat."""
import base64
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))
import bot_daemon as bot
from core.storage import Store
from plugins import image_tools as images, plugin_manager
from plugins.runtime import reply_task


def png(color):
    buf = io.BytesIO()
    Image.new("RGB", (128, 96), color).save(buf, "PNG")
    return buf.getvalue()


class ImageJobs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = dict(auto_reply=True, focus_chat="Team", openai_api_key="fake", memory_enabled=False)
        self.target = dict(sender="Alice", session_key="group:Team", is_explicit=True)
        self.store = Store(str(self.root / "sample.db"))
        def mock(p):
            value = p.start()
            self.addCleanup(p.stop)
            return value
        mock(patch.dict(os.environ, BOT_BASE_DIR=str(self.root)))
        mock(patch.object(bot.monitor, "store", self.store))
        mock(patch.object(bot, "load_config", return_value=self.cfg))
        mock(patch.object(images, "_get_config", return_value=self.cfg))
        mock(patch("plugins.openai_pool.get_active_openai_keys", return_value=["fake"]))
        mock(patch.object(bot, "log_msg"))
        mock(patch.object(bot, "call_llm_chat", side_effect=AssertionError("unexpected chat")))
        mock(patch.object(bot, "save_msg"))
        self.api = mock(patch.object(images, "_generate_via_openai_responses", return_value=png("blue")))
        self.send = mock(patch.object(images, "_IMAGE_SENDER", return_value=(True, "UI confirmed")))
        self.text = mock(patch.object(bot, "x11_send_text", return_value=(True, "UI confirmed")))

    def run_task(self, content, **extra):
        target = dict(self.target, content="@bot " + content, **extra)
        return bot.safe_generate_and_reply(target, self.cfg, [])[0]

    def execute(self, prompt, **kwargs):
        return plugin_manager.execute_tool("generate_ai_image", dict(prompt=prompt, **kwargs))

    def test_chat_followups_and_resend(self):
        self.assertTrue(self.run_task("画一只猫变成老虎"))
        self.assertFalse(self.api.call_args.kwargs.get("ref_b64"))
        self.api.return_value = png("red")
        self.assertTrue(self.run_task("把背景换成海边"))
        self.assertEqual(base64.b64decode(self.api.call_args.kwargs["ref_b64"]), png("blue"))
        self.assertTrue(self.run_task("颜色再浅一点"))
        self.assertEqual(base64.b64decode(self.api.call_args.kwargs["ref_b64"]), png("red"))
        path = self.send.call_args.args[0]
        self.assertTrue(self.run_task("重发刚才那张图"))
        self.assertEqual(self.send.call_args.args[0], path)
        self.assertEqual(self.api.call_count, 3)
        self.text.assert_not_called()
        summary = self.store.generations(24)
        self.assertEqual((summary["generated"], summary["confirmed"]), (3, 4))
        self.assertNotIn("Alice", json.dumps(summary))
        self.assertNotIn("wechat_ai_gen_", json.dumps(summary))
        self.assertEqual([r["mode"] for r in summary["recent"]], ["resend", "edit", "edit", "new"])

    def test_regenerate_is_not_edit(self):
        self.assertTrue(self.run_task("画一只猫"))
        self.assertTrue(self.run_task("重新生成一张"))
        self.assertFalse(self.api.call_args.kwargs.get("ref_b64"))
        self.assertIn("猫", self.api.call_args.args[3])
        self.assertEqual(self.store.generations(24)["recent"][0]["mode"], "regenerate")

    def test_reference_scope_and_expiry(self):
        self.run_task("画一只猫")
        for chat, sender in [("group:Team", "Bob"), ("private:Alice", "Alice"), ("group:Team", "群友")]:
            with reply_task(chat, dict(sender=sender, content="改图")):
                self.assertIn("error", self.execute("改图", use_ref_image=True, ref_image_path=self.send.call_args.args[0]))
        with self.store.db() as db:
            db.execute("UPDATE image_jobs SET ts=?", (time.time()-3900,))
        with reply_task("group:Team", dict(self.target, content="改图")):
            self.assertIn("error", self.execute("改图", use_ref_image=True))
        self.assertEqual(self.api.call_count, 1)

    def test_safe_correction_and_uncertain_send_cached(self):
        self.send.return_value = (False, "unconfirmed")
        with reply_task("group:Team", self.target):
            self.assertIn("error", self.execute("测试", use_ref_image=True))
            second = self.execute("测试", use_ref_image=False)
            self.assertIs(second["image_sent_to_wechat"], False)
            self.assertEqual(self.execute("第三次"), second)
        self.assertEqual((self.api.call_count, self.send.call_count), (1, 1))
        self.assertEqual(self.store.generations(24)["total"], 1)

    def test_timeout_cannot_duplicate_paid_operation(self):
        self.api.side_effect = TimeoutError()
        with reply_task("group:Team", self.target):
            self.assertIn("error", self.execute("猫"))
            self.execute("狗")
        self.assertEqual(self.api.call_count, 1)
        self.send.assert_not_called()

    def test_retry_clipboard_only_and_log_failure(self):
        self.send.side_effect = [(False, "clipboard"), (False, "unconfirmed")]
        self.assertFalse(self.run_task("画一只猫"))
        self.assertEqual(self.send.call_args_list[0], self.send.call_args_list[1])
        self.assertEqual(self.api.call_count, 1)
        self.text.assert_not_called()
        row = self.store.generations(24)["recent"][0]
        self.assertEqual((row["generation"], row["delivery"], row["reply"], row["send_attempts"]),
                         ("ok", "uncertain", "skipped", 2))

    def test_missing_reference_reports_text_without_generation(self):
        self.assertTrue(self.run_task("重制这张照片"))
        self.api.assert_not_called()
        self.send.assert_not_called()
        self.text.assert_called_once()
        row = self.store.generations(24)["recent"][0]
        self.assertEqual((row["reason"], row["generation"], row["delivery"], row["reply"]),
                         ("missing_reference", "failed", "skipped", "confirmed"))

    def test_historical_api_success_is_not_delivery(self):
        self.store.usage("gpt-6.3-astra", "image", 10, True, {})
        self.store.usage("gpt-6.3-astra", "model", 10, True, {})
        report = self.store.generations(24)
        self.assertEqual(len(report["requests"]), 1)
        self.assertEqual((report["generated"], report["sent"], report["confirmed"]), (0, 0, 0))

    def test_carbon_and_costs(self):
        from core.operations import DEFAULT_PRICES
        self.assertEqual(bot.TaskModelRouter.route("用 Carbon 计算")["provider"], "disabled")
        self.store.usage("gemini-4-argon", "visual", 10, True, dict(input_tokens=5955, output_tokens=1168))
        self.store.usage("gemini-4-argon", "visual", 10, False, {})
        row = self.store.stats(24, DEFAULT_PRICES)["models"][0]
        self.assertEqual((row["known"], row["calls"]), (1, 2))
        self.assertAlmostEqual(row["cost"], .04718)
        self.assertAlmostEqual(row["cost_in"], .02382)
        self.assertAlmostEqual(row["average"], .04718)

    def test_new_attachment_beats_old_output_and_quote_does_not_jump(self):
        self.run_task("画一只猫")
        path = self.root / "incoming.png"
        path.write_bytes(png("green"))
        image = dict(local_path=str(path), ts=time.time(), sender="Alice")
        self.assertTrue(self.run_task("参考这张图画一张水彩画", image=image))
        self.assertEqual(base64.b64decode(self.api.call_args.kwargs["ref_b64"]), png("green"))
        self.assertEqual(self.store.generations(24)["recent"][0]["mode"], "remix")
        self.run_task("改图", quote={"has_quote": True, "quoted_sender": "Bob"})
        self.assertEqual(self.api.call_count, 2)
        self.store.forget("group:Team", "Alice")
        self.assertIsNone(self.store.last_generated("group:Team", "Alice"))

    def test_conversation_does_not_trigger_paid_generation(self):
        from plugins import generation
        self.run_task("画一个苹果")
        with reply_task("group:Team", self.target):
            for text in ("把美元换成人民币", "把这句话改成英语", "参考这张图分析数据", "换成 Carbon", "重新生成代码"):
                self.assertFalse(generation.direct(text), text)
            self.assertTrue(generation.direct("改一下"))
            self.assertTrue(generation.direct("把背景换成蓝色"))

    def test_image_lookup_on_short_edit_but_not_plain_chat(self):
        from plugins.runtime import chat
        path = self.root / "user.png"
        path.write_bytes(png("green"))
        with chat("group:Upload") as state:
            state.recent_image_records.append(dict(sender="Alice", image_path=str(path), ts=time.time()))
            self.assertEqual(bot.image_matches("把背景换成蓝色", None, "Alice")[0]["image_path"], str(path))
            self.assertEqual(bot.image_matches("把背景换成蓝色", None, "Bob"), [])
            self.assertEqual(bot.image_matches("今天吃什么", None, "Alice"), [])

    def test_duplicate_on_unknown_sender_result(self):
        self.send.side_effect = RuntimeError("private details")
        with reply_task("group:Team", self.target):
            self.assertFalse(self.execute("猫")["image_sent_to_wechat"])
            self.assertFalse(self.execute("老虎")["image_sent_to_wechat"])
        self.send.assert_called_once()
        self.assertNotIn("private details", json.dumps(self.store.generations(24)))

    def test_explicit_refusal_rotates_key_once(self):
        import urllib.error
        denied = urllib.error.HTTPError("unused", 429, "quota", {}, io.BytesIO(b"{}"))
        self.api.side_effect = [denied, png("yellow")]
        with patch("plugins.openai_pool.get_active_openai_keys", return_value=["k1", "k2"]), \
                patch("plugins.openai_pool.handle_openai_http_error") as handle:
            self.assertTrue(self.run_task("画一个苹果"))
        handle.assert_called_once()
        self.assertEqual([c.args[0] for c in self.api.call_args_list], ["k1", "k2"])
        self.send.assert_called_once()
        self.assertEqual(self.store.generations(24)["recent"][0]["attempts"], 2)

    def test_db_error_never_repeats_image(self):
        with patch.object(self.store, "save_job", side_effect=OSError()):
            self.assertTrue(self.run_task("画一个苹果"))
        self.api.assert_called_once()
        self.send.assert_called_once()

    def test_full_tool_response_without_summary_call(self):
        msg = dict(tool_calls=[dict(function=dict(name="generate_ai_image", arguments='{"prompt":"cat"}'))])
        tool = plugin_manager.plugins["generate_ai_image"]
        with reply_task("group:Team", self.target), patch.object(bot, "call_routed_llm", return_value={
                "choices": [{"message": msg}]}) as llm:
            bot._complete_turn("Alice", "画猫", None, "", "画猫", "openai", "gpt-6.3-astra",
                               [tool.to_openai_tool()], "", None)
        self.assertEqual(llm.call_count, 1)
        self.send.assert_called_once()


class ImageDelivery(unittest.TestCase):
    def test_right_outgoing_bubble_only(self):
        from plugins.desktop import _outgoing_thumbnail
        before = Image.new("RGB", (418, 411), (248, 248, 248))
        source = Image.open(io.BytesIO(png("#ee8732")))
        source.paste("blue", (10, 28, 74, 82))
        after = before.copy()
        after.paste(source.resize((187, 140)), (177, 255))
        self.assertTrue(_outgoing_thumbnail(before, after, source))
        first = before.copy()
        first.paste(source.resize((187, 140)), (177, 39))
        self.assertTrue(_outgoing_thumbnail(before, first, source))
        self.assertFalse(_outgoing_thumbnail(after, first, source))
        self.assertFalse(_outgoing_thumbnail(after, after, source))
        unrelated = after.copy()
        unrelated.paste("black", (44, 56, 155, 118))
        self.assertFalse(_outgoing_thumbnail(after, unrelated, source))
        incoming = before.copy()
        incoming.paste(source, (12, 290))
        self.assertFalse(_outgoing_thumbnail(before, incoming, source))

    def test_nearby_variant_is_not_a_confirmation(self):
        from plugins.desktop import _outgoing_thumbnail
        before = Image.new("RGB", (422, 411), "#f5f5f5")
        old = Image.new("RGB", (128, 128), (76, 116, 176))
        new = Image.new("RGB", (128, 128), (60, 100, 160))
        for source in (old, new):
            source.paste(tuple(c-45 for c in source.getpixel((0, 0))), (12, 24, 79, 105))
        after = before.copy()
        after.paste(old.resize((172, 172)), (195, 223))
        self.assertTrue(_outgoing_thumbnail(before, after, old))
        self.assertFalse(_outgoing_thumbnail(before, after, new))

    def test_delayed_png_clipboard_focus_and_enter(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        from plugins import desktop
        before = Image.new("RGB", (867, 667), "white")
        pasted, after = before.copy(), before.copy()
        pasted.paste("blue", (330, 560, 389, 604))
        after.paste("blue", (626, 345, 810, 483))
        win = dict(id="0x5", x=0, y=0, width=867, height=667)
        display, xtest = MagicMock(), MagicMock()
        display.Display.return_value.get_input_focus.return_value.focus.id = 5
        display.Display.return_value.keysym_to_keycode.side_effect = lambda key: key
        X = SimpleNamespace(KeyPress=2, KeyRelease=3)
        XK = SimpleNamespace(XK_v=11, XK_Control_L=12, XK_Return=13)
        key = "group:Team"
        for frames, labels, enter, ok in (
            ([before]*4 + [pasted, pasted, after], [key]*7, 1, True),
            ([before]*3 + [pasted], [key]*3 + [""], 0, False),
            ([before]*3 + [pasted] + [before]*18, [key]*22, 1, False),
        ):
            xtest.reset_mock()
            capture = MagicMock(side_effect=[(img, [win]) for img in frames])
            with reply_task(key, {}), patch.object(desktop, "identify", side_effect=labels), \
                    patch.object(desktop, "title_mask", return_value=before), \
                    patch.object(desktop, "_clipboard", return_value=True), patch("time.sleep"):
                status, reason = desktop.deliver(png("blue"), "image/png", capture,
                    lambda: {"auto_reply": True}, MagicMock(), display, xtest, X, XK)
            self.assertEqual(status, ok, reason)
            self.assertEqual(len([c for c in xtest.fake_input.call_args_list if c.args[1:] == (2, 13)]), enter)
