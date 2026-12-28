"""Offline security & functional tests for Phase 2 Cloud Computer capabilities:
1. Kernel/AST-isolated Python sandbox (`run_python_sandbox`) + auto chart export
2. SSRF-guarded Headless Chromium fallback & `screenshot_webpage` plugin
3. Bilibili / YouTube video subtitle & hot-comment extractor (`media_extract.py`)
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bot"))

import bot_daemon as bot
from core import articles, browser_engine, media_extract
from core.metrics import monitor
from core.storage import Store
from plugins import image_tools
from plugins.browser_tools import WebpageScreenshotPlugin
from plugins.network import ReadWebpagePlugin
from plugins.python_sandbox import PythonSandboxPlugin, audit_python_code
from plugins.runtime import _sessions, reply_task


class CloudComputerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(str(self.root / "cloud_pc.db"))
        for p in (
            patch.dict(
                os.environ,
                BOT_BASE_DIR=str(self.root),
                CONFIG_PATH=str(self.root / "config.json"),
                OPENAI_API_KEY="SUPER_SECRET_KEY_NEVER_LEAK",
            ),
            patch.dict(_sessions, {}, clear=True),
            patch.object(monitor, "store", self.store),
            patch("urllib.request.urlopen", side_effect=AssertionError("unexpected external network")),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_python_sandbox_blocks_escapes_and_isolated_from_secrets(self):
        sbx = PythonSandboxPlugin()
        malicious_cases = [
            "import os\nprint(os.listdir('.'))",
            "import subprocess\nsubprocess.run(['id'])",
            "import socket\nsocket.socket()",
            "from urllib import request",
            "print(open('/etc/passwd').read())",
            "print( ().__class__.__bases__[0].__subclasses__() )",
            "__import__('os').system('id')",
            "eval('1+1')",
        ]
        for code in malicious_cases:
            self.assertIsNotNone(audit_python_code(code), f"Failed to block: {code}")
            res = sbx.execute(code=code)
            self.assertFalse(res["ok"])
            self.assertTrue(res.get("error"))

        # Valid compound-interest + statistical simulation runs cleanly without access to env secrets
        calc_code = (
            "import statistics, decimal\n"
            "rates = [0.042, 0.051, 0.038, 0.064]\n"
            "compound = 100000 * ((1 + statistics.mean(rates)) ** 10)\n"
            "print(f'10Y={compound:.2f}')\n"
        )
        ok_res = sbx.execute(code=calc_code)
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertIn("10Y=160960.66", ok_res["stdout"])
        self.assertNotIn("SUPER_SECRET_KEY", json.dumps(ok_res))

    def test_python_sandbox_chart_export_and_wechat_delivery(self):
        sbx = PythonSandboxPlugin()
        # Generate a valid PNG via PIL inside sandbox to verify chart export even on hosts without matplotlib
        chart_code = (
            "from PIL import Image, ImageDraw\n"
            "im = Image.new('RGB', (320, 200), 'white')\n"
            "draw = ImageDraw.Draw(im)\n"
            "draw.rectangle((40, 60, 120, 180), fill='#2563eb')\n"
            "draw.rectangle((160, 30, 240, 180), fill='#ea580c')\n"
            "im.save(CHART_PATH, 'PNG')\n"
            "print('chart_ready')\n"
        )
        sent_paths = []
        with patch.object(image_tools, "_IMAGE_SENDER", side_effect=lambda p: (sent_paths.append(p) or True, "UI confirmed")):
            res = sbx.execute(code=chart_code, send_chart=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res.get("image_sent_to_wechat"))
        self.assertEqual(len(sent_paths), 1)
        self.assertTrue(os.path.isfile(sent_paths[0]))

    def test_ssrf_blocked_on_browser_and_transparent_headless_fallback(self):
        # 1. Direct SSRF block before Playwright invocation (mock getaddrinfo so offline audit hook sees 0 DNS calls)
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 18890))]):
            for bad_url in ("http://127.0.0.1:18890/api/status", "http://localhost/admin", "file:///etc/passwd"):
                r_txt = browser_engine.render_page_text(bad_url)
                self.assertFalse(r_txt["ok"])
                self.assertIn("安全策略拦截", r_txt["error"])
                r_shot = browser_engine.capture_page_screenshot(bad_url, str(self.root / "bad.png"))
                self.assertFalse(r_shot["ok"])
                self.assertIn("安全策略拦截", r_shot["error"])

        # 2. Transparent fallback inside read_webpage when static HTML is an empty JS shell
        js_shell = b"<html><head><title>App</title></head><body><noscript>Please enable JavaScript to continue.</noscript></body></html>"
        rendered_mock = {
            "ok": True,
            "title": "Rendered Dynamic Leaderboard",
            "text": "Rank 1 | GPT-6.3 Astra | Score 96.4\nRank 2 | GPT-6.2 Sol | Score 92.1\n" * 4,
            "final_url": "https://example.org/leaderboard",
        }
        reader = ReadWebpagePlugin()
        with patch.dict(os.environ, BOT_DISABLE_HEADLESS="0"), \
             patch("plugins.network.safe_http_get_bytes",
                   return_value=(js_shell, "text/html; charset=utf-8", "https://example.org/leaderboard")), \
             patch("core.browser_engine.playwright_available", return_value=True), \
             patch("core.browser_engine.render_page_text", return_value=rendered_mock) as pw_render:
            out = reader.execute(url="https://example.org/leaderboard")
            self.assertEqual(out.get("doc_type"), "headless_html")
            self.assertIn("Score 96.4", out["content"])
            pw_render.assert_called_once()

    def test_webpage_screenshot_plugin_idempotency_and_delivery(self):
        def fake_capture(url, out_png, **kwargs):
            Image.new("RGB", (640, 480), "navy").save(out_png, "PNG")
            return {"ok": True, "title": "Live Dashboard", "final_url": url, "output_png": out_png}

        with reply_task("group:Team", {}), \
             patch("plugins.browser_tools.capture_page_screenshot", side_effect=fake_capture) as cap, \
             patch.object(image_tools, "_IMAGE_SENDER", return_value=(True, "UI confirmed")) as sender:
            res1 = bot.plugin_manager.execute_tool("screenshot_webpage", {"url": "https://example.org/board"})
            # Second identical call in the same reply_task is idempotent (never double-sends PNG)
            res2 = bot.plugin_manager.execute_tool("screenshot_webpage", {"url": "https://example.org/board"})
            self.assertTrue(res1["image_sent_to_wechat"])
            self.assertEqual(res1, res2)
            self.assertEqual(cap.call_count, 1)
            self.assertEqual(sender.call_count, 1)

    def test_bilibili_video_transcript_and_vtt_dedup(self):
        sample_vtt = (
            "WEBVTT\nKind: captions\nLanguage: zh-CN\n\n"
            "00:00:01.000 --> 00:00:03.500\n大家好 欢迎来到本期架构拆解\n\n"
            "00:00:03.500 --> 00:00:05.000\n大家好 欢迎来到本期架构拆解\n\n"
            "00:00:05.100 --> 00:00:08.200\n今天实测云端无头浏览器与沙盒性能\n"
        )
        cleaned = media_extract._clean_vtt_or_srt(sample_vtt)
        self.assertEqual(cleaned, "大家好 欢迎来到本期架构拆解 今天实测云端无头浏览器与沙盒性能")

        view_payload = json.dumps({
            "code": 0,
            "data": {
                "aid": 112233,
                "cid": 445566,
                "bvid": "BV1xx411c7mD",
                "title": "芯片封装深度科普",
                "pubdate": 1798400000,
                "duration": 625,
                "desc": "详解 CoWoS 与 HBM4 互联瓶颈",
                "owner": {"name": "硬核半导体"},
                "stat": {"view": 158000, "like": 12000, "coin": 6500, "favorite": 8900, "danmaku": 920, "reply": 340},
            },
        }).encode("utf-8")
        player_payload = json.dumps({
            "code": 0,
            "data": {"subtitle": {"subtitles": [{"subtitle_url": "//i0.hdslb.com/bfs/subtitle/sample.json"}]}},
        }).encode("utf-8")
        sub_payload = json.dumps({
            "body": [
                {"content": "CoWoS-L 通过局部硅桥提升良率"},
                {"content": "2027 年产能将翻倍增长"},
            ]
        }).encode("utf-8")
        reply_payload = json.dumps({
            "code": 0,
            "data": {
                "replies": [
                    {"like": 880, "member": {"uname": "课代表"}, "content": {"message": "省流：第4分钟讲清了硅中介层成本结构"}}
                ]
            },
        }).encode("utf-8")

        media_extract.reset_bilibili_cookie_cache()
        tags_payload = json.dumps({
            "code": 0,
            "data": [{"tag_name": "半导体"}, {"tag_name": "CoWoS"}, {"tag_name": "HBM4"}],
        }).encode("utf-8")

        def fake_bili_http(url, **kwargs):
            if "web-interface/view" in url:
                return view_payload, "application/json", url
            if "x/tag/archive/tags" in url:
                return tags_payload, "application/json", url
            if "x/player/v2" in url:
                return player_payload, "application/json", url
            if "subtitle/sample.json" in url:
                return sub_payload, "application/json", url
            if "x/v2/reply/main" in url:
                return reply_payload, "application/json", url
            raise AssertionError(f"Unexpected URL: {url}")

        reader = ReadWebpagePlugin()
        with patch("core.media_extract.safe_http_get_bytes", side_effect=fake_bili_http), \
             patch("core.media_extract._find_ytdlp_binary", return_value=None):
            v_res = reader.execute(url="https://www.bilibili.com/video/BV1xx411c7mD")
            self.assertEqual(v_res.get("doc_type"), "video")
            self.assertIn("硬核半导体", v_res["content"])
            self.assertIn("半导体 · CoWoS · HBM4", v_res["content"])
            self.assertIn("CoWoS-L 通过局部硅桥提升良率", v_res["content"])
            self.assertIn("省流：第4分钟讲清了硅中介层成本结构", v_res["content"])

            with reply_task("group:Team", {}, 30):
                art = articles.fetch("https://www.bilibili.com/video/BV1xx411c7mD")
                self.assertTrue(art["success"])
                self.assertEqual(art["status"], "full")
                self.assertIn("2027 年产能将翻倍增长", art["body"])

    def test_bilibili_412_waf_cookie_recovery_and_danmaku_fallback(self):
        import urllib.error
        import zlib

        media_extract.reset_bilibili_cookie_cache()
        spi_payload = json.dumps({
            "code": 0,
            "data": {"b_3": "TEST-BUVID3-UUID", "b_4": "TEST-BUVID4-TOKEN"},
        }).encode("utf-8")
        view_payload = json.dumps({
            "code": 0,
            "data": {
                "aid": 998877,
                "cid": 665544,
                "bvid": "BV1Ab4y1z9X2",
                "title": "云端架构实测二创",
                "pubdate": 1798410000,
                "duration": 395,
                "desc": "",
                "owner": {"name": "开源UP主"},
                "stat": {"view": 74327, "like": 3165, "coin": 3470, "favorite": 662, "share": 2228, "danmaku": 655, "reply": 694},
            },
        }).encode("utf-8")
        tags_payload = json.dumps({
            "code": 0,
            "data": [{"tag_name": "云原生"}, {"tag_name": "Linux"}],
        }).encode("utf-8")
        empty_player = json.dumps({"code": 0, "data": {"subtitle": {"subtitles": []}}}).encode("utf-8")
        reply_payload = json.dumps({
            "code": 0,
            "data": {"replies": [{"like": 44, "member": {"uname": "路人甲"}, "content": {"message": "剧情神还原"}}]},
        }).encode("utf-8")
        raw_xml = (
            '<?xml version="1.0" encoding="UTF-8"?><i>'
            '<d p="12.5,1,25,16777215,1798410100,0,abc,1">开局名场面</d>'
            '<d p="14.0,1,25,16777215,1798410105,0,def,2">开局名场面</d>'
            '<d p="185.2,1,25,16777215,1798410200,0,ghi,3">中段转折高能</d>'
            '<d p="360.8,1,25,16777215,1798410300,0,jkl,4">完结撒花致敬</d>'
            "</i>"
        ).encode("utf-8")
        deflated_dm = zlib.compress(raw_xml)[2:-4]  # raw deflate (-MAX_WBITS) as returned by comment.bilibili.com

        calls = {"view": 0, "spi": 0}

        def fake_waf_bili_http(url, headers=None, **kwargs):
            hdrs = headers or {}
            cookie = hdrs.get("Cookie", "")
            if "frontend/finger/spi" in url:
                calls["spi"] += 1
                return spi_payload, "application/json", url
            if "buvid3=TEST-BUVID3-UUID" not in cookie:
                raise urllib.error.HTTPError(url, 412, "Precondition Failed", {}, None)
            if "web-interface/view" in url:
                calls["view"] += 1
                return view_payload, "application/json", url
            if "x/tag/archive/tags" in url:
                return tags_payload, "application/json", url
            if "x/player/v2" in url:
                return empty_player, "application/json", url
            if "x/v2/reply/main" in url:
                return reply_payload, "application/json", url
            if "comment.bilibili.com/665544.xml" in url:
                return deflated_dm, "text/xml", url
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("core.media_extract.safe_http_get_bytes", side_effect=fake_waf_bili_http), \
             patch("core.media_extract._find_ytdlp_binary", return_value=None), \
             reply_task("group:Team", {}, 30):
            art = articles.fetch("https://www.bilibili.com/video/BV1Ab4y1z9X2")
            self.assertTrue(art["success"], art)
            self.assertEqual(art["status"], "partial")
            self.assertEqual(art["title"], "云端架构实测二创")
            self.assertEqual(calls["spi"], 1)
            self.assertEqual(calls["view"], 1)
            self.assertIn("云原生 · Linux", art["body"])
            self.assertIn("开局名场面(×2)", art["body"])
            self.assertIn("中段转折高能", art["body"])

            # Second fetch reuses cached buvid cookie without triggering another 412 or finger/spi roundtrip
            art2 = articles.fetch("https://www.bilibili.com/video/BV1Ab4y1z9X2")
            self.assertTrue(art2["success"])
            self.assertEqual(calls["spi"], 1)
            self.assertEqual(calls["view"], 2)

        # Also verify graceful fallback to yt-dlp if Bilibili API fails completely
        media_extract.reset_bilibili_cookie_cache()
        yt_fallback = {
            "ok": True,
            "title": "Fallback Title",
            "author": "UP",
            "date": "2026-12-28",
            "url": "https://www.bilibili.com/video/BV1Ab4y1z9X2",
            "text": "【视频信息】《Fallback Title》\n备份组件提取成功",
            "has_transcript": False,
        }
        with patch(
            "core.media_extract.safe_http_get_bytes",
            side_effect=urllib.error.HTTPError("https://api.bilibili.com", 412, "Precondition Failed", {}, None),
        ), patch("core.media_extract._find_ytdlp_binary", return_value="/usr/local/bin/yt-dlp"), \
             patch("core.media_extract._extract_via_ytdlp", return_value=yt_fallback) as yt_mock, \
             reply_task("group:Team", {}, 30):
            art3 = articles.fetch("https://www.bilibili.com/video/BV1Ab4y1z9X2")
            self.assertTrue(art3["success"])
            self.assertEqual(art3["title"], "Fallback Title")
            yt_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
