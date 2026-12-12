"""Use only a fresh, verified bubble on the current desktop. No global hotkeys."""
import hashlib
import os
import subprocess
import time

from PIL import Image, ImageChops
from core.articles import urls
from core.paths import clipboard
from core.pictures import visual_match
from .desktop import serialized
from .runtime import current_chat, expired
from .title_guard import identify, score


def copy_position(frame):
    """Only a single unambiguous 'Copy link' row in a new popup qualifies."""
    mask = frame.convert("L").point(lambda p: 255 if p < 130 else 0)
    matches = []
    for block in (mask, ImageChops.invert(mask)):
        block = block.crop((6, 5, frame.width-6, frame.height-5))
        top = None
        for y, ink in enumerate(block.getprojection()[1]+[0]):
            if ink and top is None:
                top = y
            if not ink and top is not None:
                if 9 <= y-top <= 24:
                    row = block.crop((0, top, block.width, y))
                    box = row.getbbox()
                    if box and max(score(row.crop(box), t) for t in ("复制链接", "Copy Link", "Copy link")) >= .87:
                        matches.append((box[0]+9, (y+top)//2+5))
                top = None
    return matches[0] if len(matches) == 1 else None


def viewer_image(frame, crop):
    # Chrome and background around the displayed picture must never go into model input.
    for y1, y2 in ((0, 0), (40, 50), (45, 0)):
        canvas = frame.crop((0, y1, frame.width, frame.height-y2))
        bg = Image.new("RGB", canvas.size, canvas.getpixel((1, 1)))
        rect = ImageChops.difference(bg, canvas).convert("L").point(lambda p: 255 if p > 15 else 0).getbbox()
        for candidate in (canvas.crop(rect) if rect else canvas, canvas):
            if visual_match(crop, candidate):
                return candidate
    return None


def _clip():
    if not clipboard():
        return ""
    try:
        r = subprocess.run([clipboard(), "-o", "-selection", "clipboard", "-target", "UTF8_STRING"],
                           env=dict(os.environ, DISPLAY=":99"), capture_output=True, timeout=.7, check=True)
        return r.stdout.decode("utf8").strip() if len(r.stdout) < 3000 else ""
    except (ValueError, subprocess.SubprocessError, OSError):
        return ""


@serialized
def inspect_bubble(info, crop, config, capture, link=False):
    """Check focus, identity, timestamp and exact local pixels before interacting."""
    pos = info.get("_screen_pos")
    if not pos or not info.get("_bounds") or time.time()-info.get("_captured", 0) > 45 or expired():
        return None
    d = None
    opened = None
    try:
        from Xlib import display, X, XK
        from Xlib.ext import xtest
        d = display.Display(":99")
        root = d.screen().root
        frame, windows = capture()
        cfg = config()
        if not windows or cfg.get("auto_reply") is not True or not cfg.get("reading_desktop", True):
            return None
        w = windows[0]
        main = int(w["id"], 16)
        def focused():
            return getattr(d.get_input_focus().focus, "id", None)
        def same():
            return focused() == main and current_chat() and identify(frame, w, cfg) == current_chat()
        if not same() or not (w["x"]+320 < pos[0] < w["x"]+w["width"]-15 and
                              w["y"]+86 < pos[1] < w["y"]+w["height"]-142):
            return None
        if hashlib.sha256(frame.crop(info["_bounds"]).tobytes()).hexdigest() != info.get("_stamp"):
            return None
        existing = {win.id for win in root.query_tree().children if win.get_attributes().map_state == X.IsViewable}
        def click(x, y, button):
            xtest.fake_input(d, X.MotionNotify, x=x, y=y)
            xtest.fake_input(d, X.ButtonPress, button)
            xtest.fake_input(d, X.ButtonRelease, button)
            d.sync()
        old = _clip() if link else None
        frame, live = capture()
        cfg = config()
        if (not live or live[0]["id"] != w["id"] or cfg.get("auto_reply") is not True
                or not cfg.get("reading_desktop", True) or not same() or expired()
                or hashlib.sha256(frame.crop(info["_bounds"]).tobytes()).hexdigest() != info.get("_stamp")):
            return None
        click(*pos, 3 if link else 1)
        for _ in range(12):
            time.sleep(.1)
            for win in root.query_tree().children:
                if win.id in existing or win.get_attributes().map_state != X.IsViewable:
                    continue
                g = win.get_geometry()
                label = " ".join(win.get_wm_class() or ()).lower()
                if "wechat" not in label or "appex" in label or not 90 <= g.width <= 3200 or not 25 <= g.height <= 2400:
                    continue
                if link and g.width > 440:
                    continue
                if not link and (g.width < 400 or g.height < 300 or win.id != focused()):
                    continue
                opened = win.id
                raw = win.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xffffffff)
                image = Image.frombytes("RGB", (g.width, g.height), raw.data, "raw", "BGRX")
                if link:
                    coord = copy_position(image)
                    if not coord or focused() not in (main, win.id) or expired():
                        continue
                    point = root.translate_coords(win, *coord)
                    click(point.x, point.y, 1)
                    time.sleep(.16)
                    value = _clip()
                    if value != old and urls(value) == [value]:
                        return value
                    return None
                result = viewer_image(image, crop)
                if result:
                    return result
        return None
    except Exception:
        return None
    finally:
        if d:
            try:
                if opened and (focused() == opened or (link and focused() == main and any(
                        w.id == opened and w.get_attributes().map_state == X.IsViewable for w in root.query_tree().children))):
                    code = d.keysym_to_keycode(XK.XK_Escape)
                    xtest.fake_input(d, X.KeyPress, code)
                    xtest.fake_input(d, X.KeyRelease, code)
                    d.sync()
                    time.sleep(.15)
            finally:
                d.close()
