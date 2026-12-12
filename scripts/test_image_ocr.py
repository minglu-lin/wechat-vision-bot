"""Exercise real local OCR, receipt matching, targeted verification and cache deletion on synthetic data."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bot"))
from core import ocr, pictures
from core.library import Library
from core.reader import Reader
from core.storage import Store


def run():
    if not ocr.languages():
        raise SystemExit("Install Tesseract with eng or chi_sim first")
    font = next((p for p in (os.environ.get("TEST_FONT"), "/usr/share/fonts/winfonts/msyh.ttc",
                             "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf",
                             "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                             "C:/Windows/Fonts/arial.ttf") if p and Path(p).is_file()), None)
    if not font:
        raise SystemExit("Provide a TrueType font with TEST_FONT")
    image = Image.new("RGB", (1120, 370), "white")
    draw = ImageDraw.Draw(image)
    for i, text in enumerate(("REPORT 2026", "TOTAL 12345.67", "COUNT 8600", "ID 99881")):
        draw.text((55, 18+i*80), text, font=ImageFont.truetype(font, 46), fill="black")
    crop = image.resize((336, 111), pictures.FILTER)
    calls = []
    routes = []

    def model(provider, name, messages, **kwargs):
        # The first extraction deliberately misses every value. No network call.
        blocks = messages[0]["content"]
        routes.append((provider, name))
        calls.append(sum(p["type"] == "image_url" for p in blocks))
        text = "10990" if len(calls) == 1 else "REPORT 2026 TOTAL 12345.67 COUNT 8600 ID 99881"
        answer = json.dumps({"quality": "high", "evidence": text})
        return {"choices": [{"message": {"content": answer}}]}

    with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, WECHAT_FILES_DIR=d):
        store = Store(str(Path(d)/"test.db"))
        owner = ("group:Example", "Test")
        lib = Library(store)
        info = dict(_img_bytes=pictures.png(crop), _stamp="test", ts=time.time())
        def inspect(*args):
            image.save(Path(d)/"received.png")
            return image.resize((672, 222), pictures.FILTER)
        reader = Reader(store, owner, {}, model, inspect, None, None)
        reader.photos([info], "提取全部数据", d)
        group = lib.snapshot(time.time()+.01, 1)["picture"]
        row = group["items"][0]
        assert row["source"] == "file" and row["acquisition"] == "downloaded"
        assert row["width"] == 1120 and row["ocr"] == "ok" and row["conflicts"] and row["zooms"], row
        assert routes == [("openai", "gpt-6.3-astra"), ("openai", "gpt-6.2-sol")], routes
        assert row["model"] == "gpt-6.2-sol" and row["gpt_matched"] < row["final_matched"], row
        assert len(calls) == 2 and calls[1] >= 2 and row["status"] == "ok", (row, calls)
        assert "12345.67" in str(reader.notes) and "12345.67" not in str(group)
        assert group["saved"]["n"] == 1
        lib.manage("reading_clear", row["id"], row["ts"])
        assert lib.snapshot(time.time()+.01, 1)["picture"]["saved"]["n"] == 0
        print("PASS local OCR", ocr.languages(), "pixels", row["width"], row["height"],
              "clarity", row["clarity"], "differences", row["conflicts"], "model image counts", calls,
              "routes", routes, "clear verified")


if __name__ == "__main__":
    run()
