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


    def scan_card(self, frame, source, title, box):
        import json
        from core.vision import recognize
        result = dict(sender="Alice", is_incoming=True, content="转发 "+title,
                      article_card=dict(is_card=True, source=source, title=title, url="", box_2d=box,
                                        _preview_bytes="untrusted", _video=False))
        answer = {"choices": [{"message": {"content": json.dumps([result])}}]}
        return recognize(lambda: {}, lambda *a: None, lambda *a, **k: answer, lambda *a: False,
                         frame, ["bot"], chat_box=(320, 86, 320+frame.width, 86+frame.height))[0]

    def batch(self, frame, messages):
        with patch.object(bot, "save_msg"):
            return bot._process_batch(messages, frame, self.key, False, {}, session(), ["bot"],
                                      False, "", "mention_only", lambda *_: False)[1]

    def test_video_preview_then_extract(self):
        frame = sample(1200)
        video = self.scan_card(frame, "视频号 · Example", "公开课海报", [0, 0, 1000, 850])
        self.assertFalse(self.batch(frame, [video]))
        ask = dict(sender="Alice", content="@bot 提取这张长图里面的全部数据", is_incoming=True)
        target = self.batch(frame, [video, ask])[0]
        info = target["image"]
        self.assertEqual(info["image_type"], "视频号预览")
        self.assertEqual(bot.pictures.load(info["_img_bytes"]).size, (272, 160))
        answer = {"choices": [{"message": {"content": '{"evidence":"Total 1200","quality":"high"}'}}]}
        with patch.object(bot, "_complete_turn", return_value="记录为 1200") as final, \
                patch.object(bot, "call_routed_llm", return_value=answer), \
                patch.object(bot, "inspect_bubble") as inspect, \
                patch.object(bot.plugin_manager, "execute_tool") as tool:
            text = bot.generate_reply_with_search("Alice", ask["content"], {}, [], image_info=info)
            self.assertIn("仅识别视频号预览可见部分", text)
            self.assertIn("1200", final.call_args.args[4])
            self.assertTrue(any(p["type"] == "image_url" for p in final.call_args.args[-1]))
            inspect.assert_not_called()
            tool.assert_not_called()
        from core.library import Library
        self.assertEqual(Library(self.store).snapshot(time.time(), 1)["picture"]["summary"][0]["source"], "video")

    def test_video_missing_crop_not_an_old_image_or_other_user(self):
        frame = sample(5)
        video = self.scan_card(frame, "视频号", "课程介绍", [0, 0, 100, 100])
        self.batch(frame, [video])
        ask = dict(sender="Alice", content="@bot 提取这张长图的数据", is_incoming=True)
        self.assertTrue(self.batch(frame, [dict(ask, sender="Bob", content="@bot 读图，长图里是什么")])[0]["image"]["missing"])
        info = self.batch(frame, [ask])[0]["image"]
        with patch.object(bot, "_complete_turn") as final:
            text = bot.generate_reply_with_search("Alice", ask["content"], {}, [], image_info=info)
            self.assertIn("视频号预览", text)
            self.assertIn("课程介绍", text)
            final.assert_not_called()
        session().cards[-1]["seen"] -= 121
        self.assertIsNone(bot._recent_preview("Alice", []))

    def test_card_refresh_and_article_routing(self):
        frame = sample(500)
        first = self.scan_card(frame, "期刊", "年度分析", [100, 0, 900, 800])
        self.batch(frame, [first])
        orig = session().cards[-1]["seen"]
        second = self.scan_card(frame, "期刊", "年度分析", [0, 0, 800, 800])
        ask = dict(sender="Alice", content="@bot 总结这篇公众号文章，并分析里面的图表", is_incoming=True)
        target = self.batch(frame, [second, ask])[0]
        self.assertFalse(target["image"])
        self.assertEqual(len(session().cards), 1)
        self.assertEqual(session().cards[-1]["seen"], orig)
        self.assertEqual(session().cards[-1]["_bounds"], second["article_card"]["_bounds"])
        with patch.object(bot, "inspect_bubble", return_value=URL) as inspect, \
                patch("plugins.base.safe_http_get_bytes", return_value=(article("正文"), "text/html", URL)), \
                patch.object(bot, "_complete_turn", return_value="已读取"):
            history = [dict(sender="Alice", content="[分享文章卡片: 《年度分析》 来源: 期刊]", ts=time.time(), time="10:30")]
            text = bot.generate_reply_with_search("Alice", ask["content"], {}, history)
            self.assertIn("未取得文内图表", text)
            self.assertEqual(inspect.call_args.args[0]["_bounds"], second["article_card"]["_bounds"])

    def test_publisher_and_late_result_beyond_snippet(self):
        from core.reader import Reader
        title = "新产品完成跨平台系统适配"
        link = "https://www.cls.cn/detail/1234567"
        page = ('<title>'+title+'</title><nav>无关栏目</nav><section class="content-box">'
                '<div class="content">权威正文<img data-src="/chart.png"></div></section><div>其他推荐</div>')
        hits = [dict(title=title, snippet="二手摘要", url="https://example.org/index"),
                dict(title=title, url=link)]
        r = Reader(self.store, (self.key, "Alice"), {"reading_figures": False}, None, None,
                   lambda _: {"results": hits}, lambda *a: None)
        with patch("core.articles.latest_bulletin", return_value=None), \
                patch("plugins.base.safe_http_get_bytes", return_value=(
                    page.encode(), "text/html", link.replace("www.", "m."))) as fetch:
            r.articles([dict(title=title, source="财联社")], "总结")
            self.assertEqual(fetch.call_count, 1)
        self.assertIn("发布方官网", r.prefix())
        self.assertIn("权威正文", str(r.notes))
        for unwanted in ("二手摘要", "其他推荐", "无关栏目"):
            self.assertNotIn(unwanted, str(r.notes))

    def test_publisher_redirect_and_wrong_title_rejected(self):
        from core.articles import official_page
        link = "https://m.cls.cn/detail/1234567"
        card = dict(title="新产品完成跨平台系统适配", source="财联社")
        for url, title in (("https://example.org/detail/1234567", card["title"]), (link, card["title"]+"存疑")):
            page = '<title>'+title+'</title><div class="content">不应使用</div>'
            with patch("plugins.base.safe_http_get_bytes", return_value=(page.encode(), "text/html", url)):
                self.assertIsNone(official_page(card, link))
        with patch("plugins.base.safe_http_get_bytes") as http:
            self.assertIsNone(official_page(card, "https://m.cls.cn.example.com/detail/1234567"))
            http.assert_not_called()

    def test_new_bulletin_before_index_and_cache_reload(self):
        import json
        from core.library import Library
        from core.reader import Reader
        from unittest.mock import Mock
        title = "芯片 A3.1 Pro 最新测试结果"
        row = dict(title=title, content="【"+title+"】已验证", id=1234567, ctime=1700000000)
        link = "https://m.cls.cn/detail/1234567"

        def http(url, **kw):
            if url == "https://m.cls.cn/telegraph":
                data = {"props": {"initialState": {"roll_data": [row]}}}
                return ("<script> __NEXT_DATA__ = "+json.dumps(data)+";</script>").encode(), "text/html", url
            self.assertEqual(url, link)
            return ("<title>"+title+'</title><div class="content">主文，测试结果 1024</div>').encode(), "text/html", url

        search = Mock()
        reader = Reader(self.store, (self.key, "Alice"), {}, None, None, search, lambda *a: None)
        card = dict(source="财联社", title=title.replace(" ", ""))
        with patch("plugins.base.safe_http_get_bytes", side_effect=http):
            reader.articles([card], "总结这篇公众号文章，并分析里面的图表")
            self.assertIn("发布方官网", reader.prefix())
            self.assertIn("未取得文内图表", reader.prefix())
            self.assertIn("1024", str(reader.notes))
            lib = Library(self.store)
            saved = lib.snapshot(time.time(), 1)["article"]["items"][0]
            lib.manage("reading_reload", saved["id"], saved["ts"])
            self.assertEqual(reader._article(card, False)[0]["source"], "publisher")
            self.assertEqual(reader._article(card, True)[0]["source"], "publisher")
        search.assert_not_called()

    def test_bulletin_feed_rejects_ambiguity_or_different_version(self):
        import json
        from core.articles import latest_bulletin, matches
        card = dict(source="财联社", title="产品 A1.2 最新测试结果")
        row = dict(title=card["title"], content="【"+card["title"]+"】已验证", id=1234567, ctime=1700000000)
        wrong = dict(row, title="产品 A1.3 最新测试结果")
        self.assertFalse(matches(card, wrong))
        for items in ([row, dict(row, id=1234568)], [wrong], [], [dict(row, id="bad")]):
            data = {"props": {"initialState": {"roll_data": items}}}
            feed = ("<script>__NEXT_DATA__="+json.dumps(data)+";</script>").encode()
            with patch("plugins.base.safe_http_get_bytes", return_value=(feed, "text/html", "https://m.cls.cn/telegraph")) as http:
                self.assertIsNone(latest_bulletin(card))
                http.assert_called_once()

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
        self.assertEqual([c.args[:2] for c in infer.call_args_list],
                         [("openai", "gpt-6.3-astra"), ("openai", "gpt-6.2-sol")])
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

    def test_delayed_local_file_beats_cached_article_and_supports_dup_or_ellipsis(self):
        from core.library import Library, reference
        from core.reader import Reader

        owner = (self.key, "Alice")
        lib = Library(self.store)
        lib.save(owner, "article", reference(URL), dict(
            status="full", source="link", title="HentaiPark 项目介绍", author="", url=URL,
            body="HentaiPark 聚合客户端无关正文", image_count=4, read_images=0, cached_at=time.time(),
        ))

        # 1. File bubble arrives before WeChat finishes writing the large file to disk.
        file_msg = dict(
            sender="Alice",
            content="[发送文件: 138_PuzzleCodeBench_A_Visual_t.pdf]",
            is_incoming=True,
            is_mentioned=False,
            file_attachment=dict(has_file=True, file_name="138_PuzzleCodeBench_A_Visual_t.pdf", file_size="19.0M"),
        )
        with patch("time.sleep"):
            self.assertFalse(self.batch(sample(1), [file_msg]))

        # 2. WeChat finishes downloading (even with duplicate (1) suffix) before the follow-up prompt.
        dl_dir = self.folder / "account/msg/file/2026-12"
        dl_dir.mkdir(parents=True, exist_ok=True)
        local_doc = dl_dir / "138_PuzzleCodeBench_A_Visual_t(1).txt"
        # Use a real PDF-named file via patched parse_file_content to verify end-to-end local folder rescan.
        local_pdf = dl_dir / "138_PuzzleCodeBench_A_Visual_t(1).pdf"
        local_pdf.write_bytes(b"%PDF-1.4 PuzzleCodeBench benchmark")
        local_doc.unlink(missing_ok=True)

        ask = dict(sender="Alice", content="@Albot 读一下这篇论文", is_incoming=True, is_mentioned=True)
        with patch.object(bot, "parse_file_content", return_value="PuzzleCodeBench: A Visual Code Benchmark for Multimodal LLMs"):
            targets = self.batch(sample(2), [ask])
            self.assertEqual(len(targets), 1)
            self.assertTrue(targets[0]["file"]["has_file"])
            self.assertIn("PuzzleCodeBench", targets[0]["file"]["file_content"])

            with patch.object(bot, "_complete_turn", return_value="这是一篇评测视觉代码推理的数据集论文") as turn:
                reply = bot.generate_reply_with_search(
                    "Alice", ask["content"], {}, [], file_info=targets[0]["file"])
                prompt_sent = turn.call_args.args[4]
                self.assertIn("PuzzleCodeBench", prompt_sent)
                self.assertNotIn("HentaiPark", prompt_sent)
                self.assertNotIn("正文已完整提取", reply)

        # 3. Follow-up ("告诉我他干了啥") and cross-user isolation ("Bob")
        with patch.object(bot, "_complete_turn", return_value="做视觉谜题代码评测") as turn:
            bot.generate_reply_with_search("Alice", "@Albot 告诉我他干了啥", {}, [])
            self.assertIn("PuzzleCodeBench", turn.call_args.args[4])
        self.assertIsNone(bot.resolve_file_for_turn("Bob", "@Albot 读一下这篇论文", {}, None, [], {}))

        # 4. Middle-ellipsis filename matching & cross-chat ownership isolation
        full_file = dl_dir / "2026_Deep_Reasoning_Architecture_Long_Report_Final.txt"
        full_file.write_text("Deep Reasoning Full Text", encoding="utf8")
        found = bot.find_received_file("2026_Deep_Reasoning...Report_Final.txt", max_wait_sec=0.1)
        self.assertEqual(Path(found).name, full_file.name)
        with chat("private:Bob"):
            self.assertIsNone(bot.find_received_file(full_file.name, max_wait_sec=0.1))

        # 5. Multi-day-old article cache never leaks into unnamed follow-ups or paper queries
        with self.store.db() as db:
            db.execute("UPDATE reading_cache SET ts=? WHERE chat=? AND sender=?", (time.time() - 2 * 86400, *owner))
        r = Reader(self.store, owner, {}, None, None, None, lambda *a: None)
        r.articles([], "总结一下这篇文章")
        self.assertFalse(r.notes)

    def test_quoted_image_disambiguates_fuzzy_hint_and_stale_gap(self):
        old_p = self.folder / "old_img.png"
        new_p = self.folder / "new_img.png"
        old_p.write_bytes(png(sample(111)))
        new_p.write_bytes(png(sample(222)))
        now = time.time()
        session().recent_image_records.extend([
            dict(ts=now - 1920, sender="Alice", image_path=str(old_p), image_type="screenshot",
                 ocr_and_detail="Q4财报营收汇总表", content="[附图: screenshot] 聊天记录截图"),
            dict(ts=now - 2, sender="Alice", image_path=str(new_p), image_type="screenshot",
                 ocr_and_detail="标题为【代征For GG】00后女 base北京 择偶要求", content="[附图: screenshot] 征友信息"),
        ])
        # Fuzzy CJK token overlap ("一张征友帖截图" -> "征友帖" -> "征友")
        q_fuzzy = dict(has_quote=True, quoted_sender="Alice", quoted_content="一张征友帖截图")
        matched = bot.image_matches("自带带基金是什么意思 @Albot", q_fuzzy, "Bob")
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["image_path"], str(new_p))

        # Generic "[图片]" quote still resolves to the fresh (<3m) image when the older one is >30m stale
        q_plain = dict(has_quote=True, quoted_sender="Alice", quoted_content="[图片]")
        matched_plain = bot.image_matches("这是什么意思", q_plain, "Bob")
        self.assertEqual(len(matched_plain), 1)
        self.assertEqual(matched_plain[0]["image_path"], str(new_p))

        # Explicit hint matching the 32-minute-old screenshot still selects the older screenshot
        q_old = dict(has_quote=True, quoted_sender="Alice", quoted_content="一张财报营收截图")
        matched_old = bot.image_matches("核对一下数字", q_old, "Bob")
        self.assertEqual(len(matched_old), 1)
        self.assertEqual(matched_old[0]["image_path"], str(old_p))


if __name__ == "__main__":
    unittest.main()
