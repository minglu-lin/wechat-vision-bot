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
