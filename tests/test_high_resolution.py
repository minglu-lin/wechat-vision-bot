"""No WeChat login, external provider or real chat files are needed."""
import os
import random
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw, ImageFilter

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))
from core import ocr, pictures as pics
from core.library import Library
from core.reader import Reader
from core.storage import Store


def figure():
    image = Image.new("RGB", (960, 600), "white")
    pen = ImageDraw.Draw(image)
    for x in range(50, 880, 26):
        pen.rectangle((x, 30, x+10, 550), fill="navy")
    pen.rectangle((250, 200, 720, 430), fill="orange")
    return image


def answer(text):
    return {"choices": [{"message": {"content": '{"quality":"high","evidence":"'+text+'"}'}}]}


class HighResolution(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.received = self.folder / "received"
        self.received.mkdir()
        env = patch.dict(os.environ, WECHAT_FILES_DIR=str(self.received))
        env.start()
        self.addCleanup(env.stop)
        self.store = Store(str(self.folder / "offline.db"))
        self.lib = Library(self.store)
        self.owner = ("group:Test", "Alice")
        self.original = figure()
        mini = self.original.resize((240, 150), pics.FILTER)
        self.crop = Image.new("RGB", (250, 158), "white")
        self.crop.paste(mini, (4, 4))
        self.info = dict(_img_bytes=pics.png(self.crop), _stamp="verified", ts=time.time())
        self.model = Mock(return_value=answer("Total 54810.90"))
        self.inspect = Mock(return_value=None)

    def run_image(self, question="图片内容", **cfg):
        cfg.setdefault("reading_ocr", False)
        r = Reader(self.store, self.owner, cfg, self.model, self.inspect, None, None)
        r.photos([self.info], question, self.folder)
        return r

    def snapshot(self):
        return self.lib.snapshot(time.time()+.01, 1)["picture"]

    def test_late_download_scoped_storage_clear_and_forget(self):
        file = self.received / "late.dat"

        def download(info, crop, link):
            self.assertFalse(link)
            file.write_bytes(pics.png(self.original))
            return self.original.resize((480, 300), pics.FILTER)
        self.inspect.side_effect = download
        self.run_image()
        group = self.snapshot()
        self.assertEqual(group["items"][0]["acquisition"], "downloaded")
        self.assertEqual(group["saved"]["n"], 1)
        self.assertNotIn("54810", str(group))
        self.assertNotIn("fingerprint", str(group))
        file.unlink()
        self.inspect.side_effect = AssertionError("should use saved image")
        self.run_image("逐字提取")
        saved = self.snapshot()["items"][0]
        self.assertEqual(saved["acquisition"], "reused")
        self.assertEqual(saved["width"], 960)
        with self.store.db() as db:
            token = db.execute("SELECT fingerprint FROM picture_files").fetchone()[0]
        self.assertFalse(self.lib.original(("group:Other", "Alice"), token))
        self.assertFalse(self.lib.original(("group:Test", "Bob"), token))
        self.lib.manage("reading_clear", saved["id"], saved["ts"])
        self.assertEqual(self.snapshot()["saved"]["n"], 0)
        self.inspect.side_effect = download
        self.run_image()
        row = self.snapshot()["items"][0]
        self.lib.manage("reading_delete", row["id"], row["ts"])
        self.assertEqual(self.snapshot()["saved"]["n"], 0)
        self.run_image()
        self.store.forget(*self.owner)
        self.assertEqual(self.snapshot()["saved"]["n"], 0)

    def test_verified_clipboard_and_opt_out(self):
        def copy(info, *_):
            info["_acquisition"] = "copied"
            return self.original
        self.inspect.side_effect = copy
        self.run_image(reading_cache=False)
        snapshot = self.snapshot()
        self.assertEqual(snapshot["summary"][0]["source"], "copied")
        self.assertEqual(snapshot["saved"]["n"], 0)
        self.assertFalse(snapshot["items"])
        self.inspect.reset_mock()
        self.run_image(reading_desktop=False)
        self.inspect.assert_not_called()
        self.assertEqual(self.snapshot()["items"][0]["acquisition"], "desktop_off")

    def test_frame_mismatch_and_stale_file_do_not_upgrade(self):
        path = self.received / "stale.png"
        self.original.save(path)
        os.utime(path, (time.time()-900,)*2)
        self.inspect.return_value = Image.new("RGB", self.original.size, "black")
        self.run_image()
        row = self.snapshot()["items"][0]
        self.assertEqual((row["source"], row["acquisition"]), ("crop", "mismatch"))
        self.assertFalse(self.snapshot()["saved"]["n"])
        self.assertIsNone(pics.received_image(self.folder / "outside.png"))
        (self.received / "unknown.dat").write_bytes(b"opaque")
        self.assertIsNone(pics.original(self.crop, time.time()))

    def test_ocr_recheck_disagreement_and_redaction(self):
        words = [("12345.90", 98, (52, 25, 100, 50)), ("8600", 95, (20, 80, 88, 94))]
        self.model.side_effect = [answer("12345.90 8900"), answer("12345.90 8600")]
        with patch.object(ocr, "scan", return_value=(words, "ok")):
            r = self.run_image("逐字提取", reading_ocr=True)
        self.assertEqual([c.args[:2] for c in self.model.call_args_list],
                         [("openai", "gpt-6.3-astra"), ("openai", "gpt-6.2-sol")])
        self.assertIn("局部放大", str(self.model.call_args_list[-1].args[2]))
        self.assertNotIn("数字待核对", r.prefix())
        item = self.snapshot()["items"][0]
        self.assertEqual((item["conflicts"], item["status"]), (1, "ok"))
        self.assertEqual(item["model"], "gpt-6.2-sol")
        self.assertEqual((item["numeric_count"], item["gpt_matched"], item["final_matched"]), (2, 1, 2))
        self.assertGreater(item["zooms"], 0)
        self.assertNotIn("12345.90", str(self.snapshot()))

    def test_sol_review_payload_and_metering(self):
        import io
        import json
        from functools import partial
        from core import inference
        from core.operations import DEFAULT_PRICES
        first = answer("看不清")
        second = dict(answer("Total 54810.90"), usage={"prompt_tokens": 1000, "completion_tokens": 100})
        self.model = partial(inference.request_model, lambda: {}, lambda *_: None)
        with patch.object(inference, "get_active_openai_keys", return_value=["fake"]), \
                patch.object(inference.monitor, "store", self.store), \
                patch("core.metrics.open_model", side_effect=[io.BytesIO(json.dumps(x).encode()) for x in (first, second)]) as api:
            self.run_image()
        self.assertEqual(api.call_count, 2)
        req = api.call_args.args[0]
        body = json.loads(req.data)
        self.assertEqual(req.full_url, "https://api.openai.com/v1/chat/completions")
        self.assertEqual((body["model"], body["reasoning_effort"]), ("gpt-6.2-sol", "low"))
        self.assertTrue(any(p["type"] == "image_url" for p in body["messages"][0]["content"]))
        usage = self.store.stats(1, DEFAULT_PRICES)
        self.assertAlmostEqual(next(r for r in usage["models"] if r["model"] == "gpt-6.2-sol")["cost"], .003)
        self.assertEqual({r["stage"] for r in usage["recent"]}, {"visual"})

    def test_unresolved_ocr_conflict_not_cached_as_reliable(self):
        words = [("44230", 95, (20, 40, 100, 64))]
        with patch.object(ocr, "scan", return_value=(words, "ok")):
            r = self.run_image("提取数值", reading_ocr=True, reading_zoom=False, reading_fallback=False)
        self.assertIn("数字待核对", r.prefix())
        self.assertEqual(self.model.call_count, 1)
        row = self.snapshot()["items"][0]
        self.assertEqual((row["status"], row["zooms"]), ("unclear", 0))
        self.assertFalse(self.lib.recent(self.owner, "picture")[0]["evidence"])

    def test_tsv_and_local_engine_failure(self):
        tsv = b"5\t1\t1\t1\t1\t1\t20\t40\t140\t40\t92.2\t-1,250.75%\ninvalid\n"
        words = ocr.parse_tsv(tsv, 320, 180, 2)
        self.assertEqual(words[0][2], (10, 20, 80, 40))
        self.assertTrue(ocr.issues(words, "1250.75%"))
        self.assertFalse(ocr.issues(words, "-1250.75%"))
        with patch.object(ocr, "languages", return_value=""):
            self.run_image(reading_ocr=True)
        self.assertEqual(self.snapshot()["items"][0]["ocr"], "unavailable")
        self.assertEqual(self.model.call_count, 1)

    def test_scoring_and_layout(self):
        self.assertGreater(pics.clarity(self.original), pics.clarity(self.original.filter(ImageFilter.GaussianBlur(6))))
        self.assertTrue(pics.usable(42, 200))
        self.assertFalse(pics.usable(48, 48))
        page = Image.new("RGB", (400, 3400), "white")
        ImageDraw.Draw(page).rectangle((20, 1040, 155, 1160), fill="black")
        parts = pics.tiles(page, 8)
        self.assertEqual(len(parts), 3)
        self.assertNotEqual(parts[0].height, pics.tiles(page, 8, smart=False)[0].height)
        self.assertEqual(len(pics.tiles(Image.new("RGB", (2100, 1700)), 8)), 4)
        self.assertLessEqual(len(pics.tiles(page, 2)), 2)

    def test_late_file_cannot_override_other_users_image(self):
        late = self.original.copy()
        ImageDraw.Draw(late).rectangle((120, 90, 300, 270), fill="red")
        late.save(self.received / "different.png")
        self.assertIsNone(pics.original(self.crop, time.time()))

    def test_image_location_refresh_for_scrolled_bubble(self):
        import bot_daemon as bot
        from plugins.runtime import chat, session
        key = "group:"+self.folder.name
        def scan(y):
            item = dict(content="[图片]", sender="Alice", is_incoming=True,
                        referenced_image=dict(has_image=True, _crop_box=(0, 0, 250, 158),
                                              _stamp="s", _screen_pos=(440, y), _captured=time.time()))
            return bot._process_batch([item], self.crop, key, False, {}, session(), ["bot"],
                                      False, "", "mention_only", lambda *_: False)
        with chat(key), patch.object(bot.monitor, "store", self.store), patch.object(bot, "save_msg"), \
                patch.object(bot, "IMAGES_DIR", str(self.folder)), patch.object(bot, "log_msg"):
            self.assertEqual(scan(280)[0], 1)
            old = session().recent_image_records[-1]["ts"]
            self.assertEqual(scan(195)[0], 0)
            self.assertEqual(len(session().recent_image_records), 1)
            self.assertEqual(session().recent_image_records[-1]["_screen_pos"], (440, 195))
            self.assertEqual(session().recent_image_records[-1]["ts"], old)

    def test_long_ocr_offsets_and_overlap(self):
        boxes = [(0, 0, 250, 2000), (0, 1800, 250, 3800)]
        first = [("1234", 89, (10, 1920, 90, 1940))]
        second = [("1234", 89, (10, 120, 90, 140)), ("4567", 90, (10, 550, 90, 580))]
        with patch.object(ocr, "scan", side_effect=[(first, "ok"), (second, "ok")]):
            words, status = ocr.scan_regions(Image.new("RGB", (250, 3800)), boxes, 4)
        self.assertEqual(status, "ok")
        self.assertEqual([w[0] for w in words], ["1234", "4567"])
        self.assertEqual(words[1][2], (10, 2350, 90, 2380))

    def test_reused_clipboard_owner_requires_new_timestamp(self):
        from plugins import reading_desktop as desk
        from types import SimpleNamespace
        for stamp, accepted in ((b"before", False), (b"after", True)):
            stamps = iter([b"before", stamp])
            def output(cmd, stdout, **kw):
                target = cmd[-1]
                stdout.write(next(stamps) if target == "TIMESTAMP" else
                             b"image/png" if target == "TARGETS" else pics.png(self.original))
            with patch.object(desk, "clipboard", return_value="xclip"), patch.object(desk, "_selection", return_value=10), \
                    patch.object(desk.subprocess, "run", side_effect=output), patch.object(desk.time, "sleep"):
                fake = SimpleNamespace(KeyPress=1, KeyRelease=2, XK_Control_L=3, XK_c=4)
                result = desk._copy_image(Mock(), lambda: True, self.crop, Mock(), fake, fake)
                self.assertEqual(bool(result), accepted)

    def test_missing_pixels_and_outside_path_not_cached(self):
        path = self.folder / "external.png"
        self.original.save(path)
        self.assertIsNone(pics.received_image(path))
        self.info = dict(has_image=True, local_path=str(self.folder / "absent.png"))
        response = self.run_image()
        self.assertTrue(response.direct)
        self.model.assert_not_called()
        self.assertEqual(self.snapshot()["saved"]["n"], 0)

    def test_render_noise_is_not_a_new_upload(self):
        other = self.crop.copy()
        for y in range(20, 130):
            other.putpixel((5, y), (250, 250, 250))
        self.assertTrue(pics.same_render(self.crop, other))
        other.putpixel((10, 10), (255, 40, 40))
        self.assertFalse(pics.same_render(self.crop, other))
        self.assertFalse(pics.same_render(self.crop, self.original))

    def test_popup_label_must_be_unique_and_exact(self):
        from plugins.reading_desktop import image_copy_position
        frame = Image.new("RGB", (169, 385), "white")
        copy = [("复", 94, (39, 15, 52, 30)), ("制", 96, (53, 15, 67, 30))]
        with patch.object(ocr, "scan") as scan:
            scan.return_value = (copy+[("删除", 95, (40, 70, 68, 85))], "ok")
            self.assertEqual(image_copy_position(frame), (53, 22))
            for extra in ([("链接", 95, (68, 15, 97, 30))], [("Copy", 92, (40, 50, 66, 65))]):
                scan.return_value = (copy+extra, "ok")
                self.assertIsNone(image_copy_position(frame))
            scan.return_value = ([("复制", 60, (39, 15, 67, 30))], "ok")
            self.assertIsNone(image_copy_position(frame))

    def test_jitter_allowed_only_from_fresh_copy_or_scoped_cache(self):
        thumb = self.original.resize((240, 150), pics.FILTER)
        self.crop.paste("white", (0, 0, 250, 158))
        self.crop.paste(thumb, (6, 5))
        self.info["_img_bytes"] = pics.png(self.crop)
        self.assertFalse(pics.visual_match(self.crop, self.original))
        self.assertTrue(pics.copied_match(self.crop, self.original))
        wrong = self.original.copy()
        ImageDraw.Draw(wrong).rectangle((410, 310, 485, 387), fill="black")
        self.assertFalse(pics.copied_match(self.crop, wrong))
        self.assertFalse(pics.copied_match(self.crop, self.crop))

        def menu(info, crop, link):
            info["_acquisition"] = "bubble_copy"
            return self.original
        self.inspect.side_effect = menu
        self.run_image()
        row = self.snapshot()["items"][0]
        self.assertEqual((row["acquisition"], row["source"], row["width"]), ("bubble_copy", "copied", 960))
        self.inspect.side_effect = AssertionError("must reuse scoped copy")
        self.run_image("再看")
        self.assertEqual(self.snapshot()["items"][0]["acquisition"], "reused")

    def test_empty_text_does_not_imply_numeric_confirmation(self):
        with patch.object(ocr, "scan", return_value=([], "empty")):
            self.run_image(reading_ocr=True)
        row = self.snapshot()["items"][0]
        self.assertEqual((row["ocr"], row["numeric_count"]), ("empty", 0))

    def test_textured_photo_ocr_sparsely_scans_native_pixels(self):
        # A busy photo should not turn every edge into a line of 2x text.
        size = (540, 732)
        noise = random.Random(441).randbytes(size[0]*size[1])
        photo = Image.frombytes("L", size, noise).convert("RGB")
        document = Image.new("RGB", size, "white")
        ImageDraw.Draw(document).text((15, 48), "GWI 12.8%", fill="black")
        with patch.object(ocr, "languages", return_value="chi_sim+eng"), patch.object(ocr.subprocess, "run") as run:
            run.return_value.stdout = b"5\t1\t1\t1\t1\t1\t20\t40\t140\t40\t92.2\t12.8%\n"
            words, status = ocr.scan(photo, 5)
            self.assertEqual(status, "ok")
            self.assertIn("11", run.call_args.args[0])
            self.assertEqual(pics.load(run.call_args.kwargs["input"]).size, size)
            self.assertEqual(words[0][2], (20, 40, 160, 80))
            self.assertLessEqual(run.call_args.kwargs["timeout"], 5)
            words, status = ocr.scan(document, 5)
            self.assertIn("6", run.call_args.args[0])
            self.assertEqual(pics.load(run.call_args.kwargs["input"]).size, (1080, 1464))
            self.assertEqual(words[0][2], (10, 20, 80, 40))
            self.assertEqual(run.call_count, 2)

    def test_dark_document_ocr_uses_light_background_and_native_resolution(self):
        im = Image.new("RGB", (960, 600), "black")
        ImageDraw.Draw(im).rectangle((50, 50, 145, 145), fill="white")
        with patch.object(ocr, "languages", return_value="chi_sim+eng"), patch.object(ocr.subprocess, "run") as run:
            run.return_value.stdout = b""
            self.assertEqual(ocr.scan(im, 3), ([], "empty"))
        self.assertIn("11", run.call_args.args[0])
        converted = pics.load(run.call_args.kwargs["input"])
        self.assertEqual(converted.size, im.size)
        self.assertEqual(converted.getpixel((200, 200)), (255, 255, 255))

    def test_only_allow_small_uniform_padding_differences(self):
        a = self.crop.copy()
        b = a.crop((0, 0, a.width, a.height-1))
        b.putpixel((80, 55), tuple(c-3 if c>=3 else c for c in b.getpixel((80, 55))))
        self.assertTrue(pics.same_render(a, b))
        self.assertTrue(pics.same_render(b, a))
        self.assertTrue(pics.same_render(a, a.crop((1, 2, a.width, a.height))))
        self.assertFalse(pics.same_render(a, a.crop((0, 0, a.width, a.height-3))))
        a.putpixel((40, a.height-1), (0, 0, 0))
        self.assertFalse(pics.same_render(a, b))
        b.putpixel((60, 40), (255, 0, 0))
        self.assertFalse(pics.same_render(self.crop, b))
