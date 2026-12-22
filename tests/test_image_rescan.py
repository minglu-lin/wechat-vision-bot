"""Exercise the same image when it moves, is clipped by the chat header or reappears."""
from contextlib import ExitStack, closing
from pathlib import Path
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))
import bot_daemon as bot
from core import pictures
from plugins.runtime import chat, current_chat, session, _sessions


def frames():
    # A one-pixel x/y shift followed by a partial view of the bottom of the bubble.
    paper = Image.new("RGB", (197, 166), "white")
    draw = ImageDraw.Draw(paper)
    for i in range(9):
        draw.rectangle((6+5*i, i*17+6, 184-i, i*17+10), fill=(22, 49+i*15, 80))
    draw.text((30, 111), "1200.00", fill="black")
    a = Image.new("RGB", (207, 174), "#efefef")
    a.paste(paper, (5, 4))
    b = Image.new("RGB", (207, 175), "#efefef")
    b.paste(paper, (6, 3))
    # Anti-aliasing at the bubble border.
    ImageDraw.Draw(b).line((6, 3, 202, 3), fill=(249, 249, 249))
    b.putpixel((6, 4), (246, 246, 246))
    c = Image.new("RGB", (209, 107), "#efefef")
    c.paste(paper.crop((0, 66, 197, 166)), (8, 4))
    return a, b, c


class RescanTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        base = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.dict(os.environ, BOT_BASE_DIR=str(base)))
        stack.enter_context(patch.multiple(bot, DB_PATH=str(base/"chat.db"), IMAGES_DIR=str(base/"data"/"images")))
        stack.enter_context(patch.object(bot.monitor, "store", None))
        stack.enter_context(patch.object(bot, "log_msg"))
        stack.enter_context(patch.dict(_sessions, {}, clear=True))
        self.key = "group:Rescan"
        stack.enter_context(chat(self.key))
        bot.init_db()
        self.start = time.time()-60
        self.a, self.b, self.c = frames()

    def scan(self, image, y=40, seconds=0, sender="Alice", prefix=None):
        frame = Image.new("RGB", (510, 535), "white")
        frame.paste(image, (48, y))
        box = (48, y, 48+image.width, y+image.height)
        item = dict(sender=sender, content="[图片]", is_incoming=True,
                    referenced_image=dict(has_image=True, _crop_box=box, _bounds=box, _stamp=str(y),
                                          _captured=self.start+seconds, _screen_pos=(140, y+image.height//2)))
        with patch.object(time, "time", return_value=self.start+seconds):
            count, replies = bot._process_batch((prefix or [])+[item], frame, current_chat(), False, {}, session(),
                                                ["bot"], False, "", "mention_only", lambda *_: False)
        self.assertFalse(replies)
        return count

    def test_resampled_bubble_preserves_changed_numbers(self):
        from PIL import ImageFilter

        old = self.a.filter(ImageFilter.GaussianBlur(.42))
        self.assertTrue(pictures.same_render(old, self.a))
        self.assertEqual(self.scan(old, 205), 1)
        self.assertEqual(self.scan(self.a, 105, 16), 0)
        edited = self.a.copy()
        ImageDraw.Draw(edited).rectangle((41, 114, 48, 121), fill="black")
        self.assertFalse(pictures.same_render(old, edited))
        self.assertEqual(self.scan(edited, 56, 26), 1)

    def test_resend_and_same_quoted_question_have_their_own_turn(self):
        # A past image and the identical question were restored from disk.
        q = "@Albot 查证一下这个图"
        old = self.start-3450
        p = bot.save_incoming_image("Alice", {"_img_bytes": pictures.png(self.a)}, self.a, old)
        bot.save_msg("Alice", "[附图: 截图] 原图", image_path=p, msg_ts=old)
        bot.save_msg("Alice", "[引用 Alice: 图片] "+q, msg_ts=old+10, is_mentioned=True)
        bot.save_msg("bot", "old reply", is_bot=True, msg_ts=old+27)
        _sessions.clear()
        bot.init_db()
        quote = dict(has_quote=True, quoted_sender="Alice", quoted_content="[图片]",
                     _thumbnail=pictures.png(self.a.resize((50, 42), pictures.FILTER)))
        def ask(seconds, picture=None):
            items = []
            if picture:
                items.append(dict(sender="Alice", content="[图片]", is_incoming=True,
                                  referenced_image=dict(has_image=True, _crop_box=(0, 0, *picture.size))))
            items.append(dict(sender="Alice", content=q, is_incoming=True, is_mentioned=True, quote=quote))
            with patch.object(time, "time", return_value=self.start+seconds):
                return bot._process_batch(items, picture or self.a, self.key, False, {}, session(),
                                          ["bot"], False, "", "mention_only", lambda *_: False)[1]
        targets = ask(0, self.b)
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["image"]["ts"], self.start)
        self.assertFalse(ask(15, self.b))
        self.assertFalse(ask(21))
        # A different photo may arrive in one scan, and the same question in the next.
        new = self.a.copy()
        ImageDraw.Draw(new).rectangle((10, 15, 180, 117), fill="forestgreen")
        self.scan(new, seconds=29)
        quote["_thumbnail"] = pictures.png(new.resize((50, 42), pictures.FILTER))
        targets = ask(40)
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["image"]["ts"], self.start+29)
        self.assertFalse(ask(51))

    def test_equivalent_reposts_do_not_tie_in_quote_selection(self):
        for im, age in [(self.a, 2400), (self.b, 13)]:
            bot.save_incoming_image("Alice", {"_img_bytes": pictures.png(im)}, im, self.start-age)
        quote = dict(has_quote=True, quoted_sender="Alice", quoted_content="图片",
                     _thumbnail=pictures.png(self.a.resize((50, 42), pictures.FILTER)))
        result = bot.image_matches("查证一下这个图", quote, "Bob")
        self.assertEqual(result[0]["ts"], self.start-13)

    def test_quote_after_separator_and_after_restart(self):
        # The same bubble was scanned 15 seconds apart. The first crop includes a
        # line from the previous message above a clean gap, and the frame repaints.
        a = Image.new("RGB", (177, 187), "#fafafa")
        draw = ImageDraw.Draw(a)
        draw.rectangle((5, 8, 170, 183), fill="white")
        draw.text((16, 75), "GWI 12.8%", fill="black")
        b = a.copy()
        draw.line((7, 0, 40, 0), fill="#a6a6ad")
        ImageDraw.Draw(b).line((8, 8, 166, 8), fill="#fafafa")
        ImageDraw.Draw(b).line((8, 183, 166, 183), fill="#fafafa")
        self.assertTrue(pictures.same_render(a, b))
        self.assertEqual(self.scan(a, 215), 1)
        self.assertEqual(self.scan(b, 145, 15), 0)
        self.assertEqual(session().recent_image_records[-1]["_stamp"], "145")
        # Existing rows from an earlier version remain on disk.
        t = self.start + 15
        p = bot.save_incoming_image("Alice", {"_img_bytes": pictures.png(b)}, b, t)
        bot.save_msg("Alice", "[附图: 统计截图] AI付费率", msg_ts=t, image_path=p)
        bot.save_msg("Alice", "[引用 Alice: [图片]] @Albot 查证一下这个图", msg_ts=t, is_mentioned=True)
        _sessions.clear()
        bot.init_db()
        self.assertEqual(len(session().recent_image_records), 1)
        self.assertEqual(len(session().duplicate_image_ids), 1)
        # An exact rescan of the second crop is still the same message after a long idle period.
        with patch.object(time, "time", return_value=t+1200):
            self.assertEqual(bot.match_seen_image_ts("Alice", {"_img_bytes": pictures.png(b)}), self.start)
        self.assertEqual(bot.match_and_consume_seen_ts("Alice", "@Albot 查证一下这个图", 0, {}), t)
        q = dict(has_quote=True, quoted_sender="Alice", quoted_content="图片")
        selected = bot.image_matches("查证一下这个图", q, "Alice")
        self.assertEqual([r["ts"] for r in selected], [self.start])
        with closing(sqlite3.connect(bot.DB_PATH)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 3)
        b.putpixel((64, 81), (10, 55, 37))
        self.assertFalse(pictures.same_render(a, b))

    def test_padding_is_not_permission_to_drop_content(self):
        a = Image.new("RGB", (175, 180), "white")
        ImageDraw.Draw(a).rectangle((8, 0, 163, 110), fill="navy")
        changed = a.copy()
        changed.putpixel((60, 0), (0, 0, 0))
        self.assertFalse(pictures.same_render(a, changed))
        paper = a.crop((8, 1, 165, 115))
        left, right = Image.new("RGB", (168, 126), "white"), Image.new("RGB", (172, 127), "white")
        left.paste(paper, (4, 4))
        right.paste(paper, (8, 5))
        self.assertTrue(pictures.same_render(left, right))
        right.putpixel((100, 35), (255, 255, 255))
        self.assertFalse(pictures.same_render(left, right))

    def test_thumbnail_selects_quoted_photo_not_just_latest(self):
        first = self.a.copy()
        second = self.a.copy()
        ImageDraw.Draw(second).rectangle((20, 20, 170, 140), fill="darkred")
        self.scan(first, seconds=0)
        self.scan(second, seconds=14)
        self.scan(first, seconds=15, sender="Eve")
        q = dict(has_quote=True, quoted_sender="Alice", quoted_content="[图片]")
        def choose():
            return bot.image_matches("查证一下这个图", q, "Bob")[0]
        self.assertTrue(choose()["ambiguous"])
        q["_thumbnail"] = pictures.png(first.resize((50, 42), pictures.FILTER))
        self.assertEqual(choose()["ts"], self.start)
        q["_thumbnail"] = pictures.png(second.resize((50, 42), pictures.FILTER))
        self.assertEqual(choose()["ts"], self.start + 14)
        q["_thumbnail"] = pictures.png(Image.new("RGB", (50, 42), "white"))
        self.assertTrue(choose()["ambiguous"])
        q["_thumbnail"] = b"invalid"
        self.assertTrue(choose()["ambiguous"])
        q["quoted_sender"] = "Eve"
        q["_thumbnail"] = pictures.png(second.resize((50, 42), pictures.FILTER))
        self.assertEqual(bot.image_matches("查证一下这个图", q, "Bob"), [])
        q["quoted_sender"] = "Unknown"
        self.assertEqual(bot.image_matches("查证一下这个图", q, "Bob"), [])

    def test_quote_preview_is_local_and_does_not_become_another_message(self):
        import json
        from core.vision import recognize

        self.scan(self.a)
        other = self.a.copy()
        ImageDraw.Draw(other).rectangle((20, 20, 170, 125), fill="darkgreen")
        self.scan(other, seconds=8)
        frame = Image.new("RGB", (500, 500), "white")
        frame.paste(self.a.resize((75, 65), pictures.FILTER), (80, 65))
        for field in ("quote", "referenced_image"):
            row = dict(sender="Bob", is_incoming=True, is_mentioned=True,
                       content="@Albot 查证一下这个图",
                       quote=dict(has_quote=True, quoted_sender="Alice", quoted_content="[图片]",
                                  _thumbnail="untrusted"), referenced_image=dict(has_image=True))
            row[field]["box_2d"] = [130, 160, 260, 310]
            answer = {"choices": [{"message": {"content": json.dumps([row])}}]}
            result = recognize(lambda: {}, lambda *a: None, lambda *a, **k: answer, lambda *a: True,
                               frame, ["bot"], chat_box=(320, 86, 820, 586))[0]
            self.assertFalse(result["referenced_image"]["has_image"])
            self.assertEqual(pictures.load(result["quote"]["_thumbnail"]).size, (75, 65))
            self.assertEqual(bot.image_matches(result["content"], result["quote"], "Bob")[0]["ts"], self.start)

    def test_quote_of_missing_photo_never_falls_back_to_text(self):
        q = dict(has_quote=True, quoted_sender="Alice", quoted_content="图片")
        item = dict(sender="Bob", content="@Albot 查证一下这个图", is_incoming=True, is_mentioned=True, quote=q)
        _, replies = bot._process_batch([item], self.a, current_chat(), False, {}, session(),
                                        ["bot"], False, "", "mention_only", lambda *_: False)
        self.assertEqual(replies[0]["image"], {"missing": True})

    def test_thumbnail_tie_does_not_guess_a_digit(self):
        changed = self.a.copy()
        changed.putpixel((94, 110), (255, 0, 0))
        self.scan(self.a, seconds=0)
        self.scan(changed, seconds=14)
        q = dict(has_quote=True, quoted_sender="Alice", quoted_content="图片",
                 _thumbnail=pictures.png(self.a.resize((54, 45), pictures.FILTER)))
        self.assertTrue(bot.image_matches("查证一下这个图", q, "Alice")[0]["ambiguous"])
        self.assertEqual(bot.image_matches("第2张", q, "Alice")[0]["ts"], self.start+14)

    def test_full_shift_then_header_clipping_only_stores_one_image(self):
        self.assertEqual(self.scan(self.a, 205), 1)
        self.assertEqual(self.scan(self.b, 145, 9), 0)
        rec = session().recent_image_records[-1]
        self.assertEqual((rec["ts"], rec["_stamp"]), (self.start, "145"))
        self.assertEqual(self.scan(self.c, 54, 52), 0)
        self.assertNotEqual(rec.get("_stamp"), "54")
        self.assertEqual(len(session().recent_image_records), 1)
        self.assertEqual(len(bot.get_recent()), 1)
        self.assertEqual(len(list(Path(bot.IMAGES_DIR).glob("*.png"))), 1)
        with closing(sqlite3.connect(bot.DB_PATH)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT status,count(*) FROM reading_events GROUP BY status").fetchall(),
                             [("duplicate", 2)])

    def test_changed_pixels_and_separate_sends_survive(self):
        self.assertEqual(self.scan(self.a, 210), 1)
        self.b.putpixel((95, 110), (255, 0, 0))
        self.assertEqual(self.scan(self.b, 132, 9), 1)
        self.c.putpixel((112, 66), (255, 0, 0))
        self.assertEqual(self.scan(self.c, 55, 52), 1)

    def test_fragment_requires_top_of_scroll_and_same_sender(self):
        self.scan(self.a, 205)
        self.assertEqual(self.scan(self.c, 47, 5, sender="Bob"), 1)
        self.assertEqual(self.scan(self.c, 200, 7), 1)

    def test_not_a_scrolled_fragment_if_preceded_by_a_new_message(self):
        self.scan(self.a, 210)
        prefix = [dict(sender="Carol", content="new", is_incoming=True)]
        self.assertEqual(self.scan(self.c, 54, 6, prefix=prefix), 2)

    def test_shifted_repeated_columns_can_change_the_whole_image_hash(self):
        stripes = Image.new("RGB", (197, 166), "white")
        for x in range(1, 197, 6):
            ImageDraw.Draw(stripes).rectangle((x, 2, x+2, 157), fill="navy")
        a = Image.new("RGB", (207, 174), "#efefef")
        b = Image.new("RGB", (207, 175), "#efefef")
        a.paste(stripes, (4, 4))
        b.paste(stripes, (6, 3))
        self.assertEqual(self.scan(a, 201), 1)
        self.assertEqual(self.scan(b, 133, 6), 0)

    def test_shared_footer_of_different_images_is_ambiguous(self):
        changed = self.a.copy()
        ImageDraw.Draw(changed).rectangle((25, 20, 100, 38), fill="red")
        self.assertEqual(self.scan(self.a, 210), 1)
        self.assertEqual(self.scan(changed, 160, 7), 1)
        self.assertEqual(self.scan(self.c, 46, 50), 1)

    def test_partial_match_does_not_cross_session_time_or_message_floor(self):
        self.scan(self.a, 205)
        with chat("group:Other"):
            self.assertEqual(self.scan(self.c, 50, 2), 1)
        with patch.object(time, "time", return_value=self.start+10):
            rec, _ = bot._seen_image("Alice", {"_img_bytes": pictures.png(self.c)},
                                     min_ts=self.start+5, top_clip=True)
            self.assertIsNone(rec)
        self.assertEqual(self.scan(self.b, 160, 3900), 1)

    def test_uninformative_or_wrong_part_is_not_a_match(self):
        self.assertFalse(pictures.scrolled_fragment(self.a, self.a.crop((0, 0, 207, 108))))
        self.assertFalse(pictures.scrolled_fragment(Image.new("RGB", (200, 170)), Image.new("RGB", (200, 108))))
        self.assertFalse(pictures.scrolled_fragment(self.a, self.a.crop((0, 161, 207, 174))))

    def test_restart_collapses_previous_scans_without_rewriting_messages(self):
        for image, seconds in ((self.a, 0), (self.b, 9), (self.c, 52)):
            if seconds == 52:
                bot.save_msg("bot", "reply", is_bot=True, msg_ts=self.start+45)
            path = bot.save_incoming_image("Alice", {"_img_bytes": pictures.png(image)}, image, self.start+seconds)
            bot.save_msg("Alice", "[附图: 图片] test", msg_ts=self.start+seconds, image_path=path)
        _sessions.clear()
        bot.init_db()
        self.assertEqual(len(session().recent_image_records), 1)
        self.assertEqual([m["content"] for m in bot.get_recent(2)], ["[附图: 图片] test", "reply"])
        with closing(sqlite3.connect(bot.DB_PATH)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM messages").fetchone()[0], 4)
