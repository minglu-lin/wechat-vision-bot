"""Synthetic messages, local images and fake HTTP content only."""
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))
import bot_daemon as bot
from plugins.runtime import chat, session

URL = "https://mp.weixin.qq.com/s/AbcdEfgh12345JKlmn"
OTHER = "https://mp.weixin.qq.com/s/different_6789"


def sample(value):
    im = Image.new("RGB", (320, 160), "white")
    draw = ImageDraw.Draw(im)
    draw.rectangle((5, 5, 315, 155), outline="black")
    draw.text((20, 40), "Report Q4", fill="black")
    draw.text((20, 80), "Total = " + str(value), fill="black")
    return im


def png(im):
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def article(text):
    return ('<html><head><meta content="年度分析" property="og:title">'
            '<meta property="og:article:author" content="期刊"></head>'
            '<body><div id="js_content">'+text+'</div><p>无关推荐</p></body></html>').encode()


class Reading(unittest.TestCase):
    def setUp(self):
        from core.storage import Store
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.folder = Path(td.name)
        self.store = Store(str(self.folder / "sample.db"))
        self.key = "group:" + self.folder.name
        for ctx in (chat(self.key), patch.object(bot.monitor, "store", self.store),
                    patch.object(bot, "IMAGES_DIR", td.name), patch.object(bot, "log_msg"),
                    patch.object(bot, "load_config", return_value={}),
                    patch.dict(os.environ, WECHAT_FILES_DIR=td.name)):
            ctx.__enter__()
            self.addCleanup(ctx.__exit__, None, None, None)

    def test_card_and_punctuation(self):
        self.assertEqual(bot.extract_urls("[分享文章卡片: 《年度分析》 链接: "+URL+"]"), [URL])
        self.assertEqual(bot.extract_urls("请分析"+URL+"，再总结。"), [URL])
        self.assertFalse(bot.extract_urls("https://mp.weixin.qq.com/s/0"))
        link = "https://mp.weixin.qq.com/s?__biz=abc&amp;mid=123&amp;sn=DEF"
        self.assertEqual(bot.extract_urls(link), [link.replace("&amp;", "&")])

    def test_blocked_and_empty(self):
        for raw in (b"<title>Verification</title><p>captcha</p>", article('<img data-src="https://example.org/a.jpg">')):
            with patch("plugins.base.safe_http_get_bytes", return_value=(raw, "text/html", URL)), \
                    patch.object(bot, "safe_http_get_bytes", return_value=(raw, "text/html", URL)):
                self.assertFalse(bot.articles.fetch(URL)["success"])

    def test_no_sender_substrings(self):
        for name in ("Alice", "Alice2"):
            path = self.folder / name
            path.write_bytes(png(sample(name)))
            session().recent_image_records.append(dict(ts=time.time(), sender=name, image_path=str(path)))
        quote = dict(has_quote=True, quoted_sender="Alice", quoted_content="[图片]")
        self.assertEqual(bot.find_image_for_query("这张图", quote, self.key, asker="Bob")["sender"], "Alice")

    def test_distinct_numbers_are_new(self):
        a, b = sample(1200), sample(9800)
        bot.save_incoming_image("Alice", {"_img_bytes": png(a)}, a)
        self.assertIsNone(bot.match_seen_image_ts("Alice", {"_img_bytes": png(b)}))
        self.assertIsNone(bot.match_seen_image_ts("Bob", {"_img_bytes": png(a)}))
        self.assertTrue(bot.match_seen_image_ts("Alice", {"_img_bytes": png(a)}))

    def test_card_wins_over_another_senders_link(self):
        from core import articles
        unrelated = [{"sender": "B", "ts": time.time(), "content": OTHER}]
        card = {"title": "年度分析", "url": URL, "source": "期刊"}
        self.assertEqual(articles.select("帮我总结", "A", {}, card, unrelated), [card])
        self.assertEqual(articles.select(URL, "A", {}, {}, unrelated), [{"url": URL}])
        self.assertFalse(articles.select("这篇文章", "A", {}, {}, unrelated))
        self.assertEqual(articles.select("对比一下", "A", {"has_quote": True, "quoted_content": URL}, {}, unrelated),
                         [{"url": URL}])

    def test_direct_article_and_figure_filter(self):
        from core.articles import fetch
        raw = article("<p>原文</p><div><p>第二段</p></div><img data-src='https://example.org/fig.png' "
                      "src='blank.gif'><img src='https://example.org/avatar.png'><p>图 1 说明</p>")
        with patch("plugins.base.safe_http_get_bytes", return_value=(raw, "text/html", URL)):
            page = fetch(URL)
        self.assertEqual((page["status"], page["author"], page["title"]), ("full", "期刊", "年度分析"))
        self.assertIn("第二段", page["body"])
        self.assertNotIn("无关推荐", page["body"])
        self.assertIn("图 1", page["pictures"][0]["caption"])
        self.assertEqual(page["images"], ["https://example.org/fig.png"])

    def test_long_article_followup_and_reload(self):
        import json
        from core.library import Library
        from core.reader import Reader
        from unittest.mock import Mock
        owner = self.key, "Alice"
        infer = Mock(return_value={"choices": [{"message": {"content": "分段概括"}}]})
        raw = article("<p>"+"甲乙"*5500+"关键锚点"+"旧文"*6000+"结论是 712</p>")
        def read():
            return Reader(self.store, owner, {}, infer, None, None, lambda *a: None)
        with patch("plugins.base.safe_http_get_bytes", return_value=(raw, "text/html", URL)) as http:
            r = read()
            r.articles([dict(url=URL)], "总结全文")
            self.assertIn("仅部分正文", r.prefix())
            self.assertIn("结论是 712", str(r.notes))
            self.assertEqual(infer.call_count, 3)
            r = read()
            r.articles([], "原文的关键锚点是啥")
            self.assertIn("关键锚点", str(r.notes))
            self.assertEqual((http.call_count, infer.call_count), (1, 3))
            lib = Library(self.store)
            self.assertFalse(lib.recent((self.key, "Bob"), "article"))
            snapshot = lib.snapshot(time.time(), 1)
            self.assertNotIn("关键锚点", json.dumps(snapshot, ensure_ascii=False))
            self.assertNotIn(URL, str(snapshot))
            row = snapshot["article"]["items"][0]
            http.return_value = (article("更新材料"), "text/html", URL)
            lib.manage("reading_reload", row["id"], row["ts"])
            self.assertEqual(lib.recent(owner, "article")[0]["body"], "更新材料")
            with self.assertRaises(ValueError):
                lib.manage("reading_delete", row["id"], row["ts"])
            self.store.forget(*owner)
            self.assertFalse(lib.recent(owner, "article"))

    def test_search_snippet_not_original(self):
        from core.reader import Reader
        r = Reader(self.store, (self.key, "Alice"), {}, None, None,
                   lambda q: {"results": [{"title": "年度分析", "url": OTHER, "snippet": "新闻摘要"}]}, None)
        with patch("plugins.base.safe_http_get_bytes", return_value=(article("不同来源"), "text/html", OTHER)):
            r.articles([dict(title="年度分析", source="不同刊物")], "分析文章")
        self.assertIn("仅搜索摘要", r.prefix())
        self.assertNotIn("不同来源", str(r.notes))

    def test_image_cache_and_retry(self):
        from unittest.mock import Mock
        from core.reader import Reader
        from core.library import Library
        infer = Mock(side_effect=[ValueError("malformed"), {"choices":[{"message":{"content":
                     '{"quality":"high","evidence":"TOTAL: 1200"}'}}]}])
        def read():
            r = Reader(self.store, (self.key, "Alice"), dict(reading_hd=False), infer, None, None, None)
            r.photos([{"_img_bytes": png(sample(1200)), "image_type": "报表"}], "这张图是什么", self.folder)
            return r
        self.assertIn("TOTAL: 1200", str(read().notes))
        self.assertIn("TOTAL: 1200", str(read().notes))
        self.assertEqual([c.args[0] for c in infer.call_args_list], ["openai", "gemini"])
        snap = Library(self.store).snapshot(time.time(), 1)["picture"]
        self.assertEqual(sum(r["hits"] for r in snap["summary"]), 1)
        self.assertNotIn("TOTAL", str(snap))

    def test_burst_dedup_and_ambiguous_quote(self):
        def batch(n):
            item = dict(sender="Alice", content="[图片]", is_incoming=True,
                        referenced_image={"has_image": True, "_crop_box": (0, 0, 320, 160)})
            return bot._process_batch([item], sample(n), self.key, False, {}, session(), ["bot"],
                                      False, "", "mention_only", lambda *_: False)
        with patch.object(bot, "save_msg"):
            self.assertEqual([batch(x)[0] for x in (1200, 9800, 9800)], [1, 1, 0])
        rec = bot.image_matches("对比这两张图", {}, "Alice")
        self.assertEqual(len(rec), 2)
        quote = dict(has_quote=True, quoted_sender="Alice", quoted_content="[图片]")
        self.assertTrue(bot.image_matches("这是什么", quote, "Bob")[0]["ambiguous"])
        self.assertEqual(bot.image_matches("第一张", quote, "Bob")[0], rec[0])

    def test_original_viewer_and_tiling(self):
        from core.pictures import original, tiles, FILTER
        from plugins.reading_desktop import viewer_image
        large = sample(1199).resize((960, 480), FILTER)
        mini = large.resize((320, 160), FILTER)
        large.save(self.folder/"one.png")
        self.assertEqual(original(mini, time.time()).size, large.size)
        self.assertIsNone(original(mini, time.time()-600))
        large.save(self.folder/"two.png")
        self.assertIsNone(original(mini, time.time()))
        self.assertEqual(viewer_image(large, mini).size, large.size)
        slices = tiles(Image.new("RGB", (640, 4000)), 5)
        self.assertEqual(len(slices), 4)
        self.assertGreater(sum(im.height for im in slices), 4000)

    def test_article_fallback_is_explicit_in_reply(self):
        with patch("plugins.base.safe_http_get_bytes", return_value=(b"<title>captcha</title>", "text/html", URL)), \
                patch.object(bot, "_complete_turn") as answer:
            result = bot.generate_reply_with_search("Alice", "请总结 "+URL, {}, [])
            self.assertIn("访问受限", result)
            answer.assert_not_called()

    def test_card_with_visible_url_never_searches_title(self):
        with patch("plugins.base.safe_http_get_bytes", return_value=(article("第一段"),"text/html",URL)) as fetch, \
                patch.object(bot, "_complete_turn", return_value="ok"), \
                patch.object(bot.plugin_manager, "execute_tool") as tool:
            result = bot.generate_reply_with_search("Alice", "总结一下", {}, [{"time": "12:00", "ts": time.time(), "content": OTHER,
                      "sender": "Alice"}], card_info={"is_card": True, "title": "年度分析", "url": URL})
            self.assertIn("正文已完整提取", result)
            tool.assert_not_called()
            self.assertEqual(fetch.call_args.args[0], URL)

    def test_image_file_and_conflicting_ocr(self):
        from core.reader import Reader
        from unittest.mock import Mock
        file = self.folder / "account/msg/file/2026-12/report.png"
        file.parent.mkdir(parents=True)
        sample(9800).save(file)
        item = dict(sender="Alice", content="[发送文件: report.png]", is_incoming=True, is_mentioned=True,
                    file_attachment=dict(has_file=True, file_name=file.name))
        with patch.object(bot, "save_msg"):
            _, targets = bot._process_batch([item], sample(1), self.key, False, {}, session(), ["bot"],
                                            False, "", "all", lambda *_: False)
        info = targets[0]["image"]
        self.assertTrue(info["_attachment"])
        info["ocr_and_detail"] = "Total 9800"
        infer = Mock(side_effect=[{"choices": [{"message": {"content": '{"evidence":"1200","quality":"high"}'}}]},
                                  {"choices": [{"message": {"content": '{"evidence":"9800","quality":"high"}'}}]}])
        r = Reader(self.store, (self.key, "Alice"), {}, infer, None, None, None)
        r.photos([info], "检查数据", self.folder)
        self.assertEqual(infer.call_count, 2)
        self.assertIn("9800", str(r.notes))
        self.assertIn("匹配文件", str(r.notes))

    def test_multi_article_and_no_cache(self):
        from core.reader import Reader
        from core.library import Library
        def http(u, **kw):
            return article("第一篇内容" if u == URL else "第二篇内容"), "text/html", u
        with patch("plugins.base.safe_http_get_bytes", side_effect=http):
            r = Reader(self.store, (self.key, "Alice"), {"reading_cache": False}, None, None, None, lambda *a: None)
            r.articles([dict(url=URL), dict(url=OTHER)], "比较两篇文章")
            self.assertIn("第一篇内容", r.notes[0])
            self.assertIn("第二篇内容", r.notes[1])
            self.assertFalse(Library(self.store).recent((self.key, "Alice"), "article"))

    def test_read_webpage_also_rejects_verification(self):
        from plugins.network import ReadWebpagePlugin
        with patch("plugins.base.safe_http_get_bytes", return_value=("<title>安全验证</title>".encode(),"text/html",URL)):
            self.assertIn("访问受限", ReadWebpagePlugin().execute(URL)["error"])

    def test_last_article_image_is_scoped(self):
        from plugins.runtime import reply_task
        from plugins.image_tools import get_last_webpage_info, set_last_webpage_info
        with reply_task(self.key, {"sender": "Alice"}):
            set_last_webpage_info(URL, "文章", ["https://example.org/photo.png"])
            self.assertEqual(get_last_webpage_info()["url"], URL)
        with reply_task(self.key, {"sender": "Bob"}):
            self.assertFalse(get_last_webpage_info())

    def test_verified_clipboard_title_rejects_different_article(self):
        from core.reader import Reader
        r = Reader(self.store, (self.key, "Alice"), {}, None, lambda *a: URL, None, None)
        with patch("plugins.base.safe_http_get_bytes", return_value=(article("无关正文"),"text/html",URL)):
            r.articles([dict(title="完全不同的标题", _stamp="stamp")], "总结")
        self.assertIn("未核实", r.direct)
        self.assertNotIn("无关正文", str(r.notes))

    def test_article_figures_batch_and_reuse(self):
        from core.reader import Reader
        from unittest.mock import Mock
        raw = article('<p>正文内容</p><img data-src="https://example.org/1.png">'
                      '<p>第一张图</p><img data-src="https://example.org/2.png">')
        def http(url, **kw):
            if url == URL:
                return raw, "text/html", url
            return png(sample(url[-5])), "image/png", url
        infer = Mock(return_value={"choices": [{"message": {"content":
                      '{"quality":"high","evidence":"原文图1和原文图2的内容"}'}}]})
        with patch("plugins.base.safe_http_get_bytes", side_effect=http) as req:
            for _ in range(2):
                r = Reader(self.store, (self.key, "Alice"), {}, infer, None, None, lambda *a: None)
                r.articles([dict(url=URL)], "分析这篇文章")
                self.assertIn("配图取用 2/2", r.prefix())
                self.assertIn("原文图1", str(r.notes))
            self.assertEqual(req.call_count, 3)
            self.assertEqual(infer.call_count, 1)
            parts = infer.call_args.args[2][0]["content"]
            self.assertEqual(sum(p["type"] == "image_url" for p in parts), 2)
