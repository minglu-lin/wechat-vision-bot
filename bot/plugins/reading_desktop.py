"""Use only a fresh, verified bubble on the current desktop. No global hotkeys."""
import hashlib
import os
import subprocess
import time
import tempfile
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageChops
from core import ocr
from core.articles import urls
from core.paths import clipboard
from core.pictures import copied_match, load, received_image, visual_match
from .desktop import serialized
from .runtime import current_chat, expired
from .title_guard import identify, score


def copy_position(frame, labels=("复制链接", "Copy Link", "Copy link")):
    """Require one unambiguous matching label in the selected area."""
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
                    if box and max(score(row.crop(box), t) for t in labels) >= .87:
                        matches.append((box[0]+9, (y+top)//2+5))
                top = None
    return matches[0] if len(matches) == 1 else None


def _verified_view(frame, crop):
    # Return the outer extent as well so that no text inside an image is clickable.
    for y1, y2 in ((0, 0), (40, 50), (45, 0)):
        canvas = frame.crop((0, y1, frame.width, frame.height-y2))
        bg = Image.new("RGB", canvas.size, canvas.getpixel((1, 1)))
        rect = ImageChops.difference(bg, canvas).convert("L").point(lambda p: 255 if p > 15 else 0).getbbox()
        if rect and visual_match(crop, canvas.crop(rect)):
            return canvas.crop(rect), rect[3]+y1
        if visual_match(crop, canvas):
            return canvas, frame.height-y2
    return None, 0


def viewer_image(frame, crop):
    return _verified_view(frame, crop)[0]


def original_button(frame, bottom):
    """Only a unique, exact original-download label outside the verified picture."""
    y = max(bottom+2, frame.height-66)
    if frame.height-y < 13:
        return None
    area = frame.crop((0, y, frame.width, frame.height))
    # Inspect the middle of the toolbar, excluding controls at the corners.
    margin = area.width//4
    center = area.crop((margin, 0, area.width-margin, area.height))
    match = copy_position(center, ("查看原图", "下载原图", "View Original", "View original"))
    return (match[0]+margin, match[1]+y) if match else None


def _selection(d):
    owner = d.get_selection_owner(d.intern_atom("CLIPBOARD"))
    return getattr(owner, "id", 0)


def image_copy_position(frame):
    """Read only the new client popup. Never guess an action by menu row number."""
    words, status = ocr.scan(frame, 2)
    if status != "ok":
        return None
    lines = []
    for word, confidence, (x, y, r, b) in sorted(words, key=lambda v: v[2][1]):
        cy = (y+b)//2
        if not lines or cy-lines[-1][0] >= 9:
            lines.append((cy, []))
        lines[-1][1].append((x, r, word, confidence))
    targets = []
    for cy, items in lines:
        items.sort()
        label = "".join(q[2] for q in items).replace(" ", "")
        if label in ("复制", "复制图片", "复制原图", "Copy", "CopyImage", "Copyimage"):
            if min(q[3] for q in items) < 82:
                return None
            targets.append(((items[0][0]+items[-1][1])//2, cy))
    return targets[0] if len(targets) == 1 else None


def _copy_image(d, active, crop, xtest, X, XK, action=None):
    """Copy from a verified viewer or bubble menu. Reject stale, ambiguous or unrelated data."""
    binary = clipboard()
    if not binary:
        return None
    def read(target, limit):
        if not active() or current != _selection(d):
            return b""
        with tempfile.TemporaryFile() as dest:
            try:
                subprocess.run([binary, "-o", "-selection", "clipboard", "-target", target], stdout=dest,
                               stderr=subprocess.DEVNULL, timeout=1.1, check=True, env=dict(os.environ, DISPLAY=":99"))
                if dest.tell() <= limit and active() and current == _selection(d):
                    dest.seek(0)
                    return dest.read(limit)
            except (OSError, subprocess.SubprocessError):
                pass
        return b""

    # Some Qt clients reuse their selection owner. A changed X11 timestamp
    # is also proof of a new selection. Never compare or read old image bytes.
    old = current = _selection(d)
    old_stamp = read("TIMESTAMP", 64) if old else b""
    if not active():
        return None
    if action:
        if not action():
            return None
    else:
        ctrl = d.keysym_to_keycode(XK.XK_Control_L)
        key = d.keysym_to_keycode(XK.XK_c)
        xtest.fake_input(d, X.KeyPress, ctrl)
        try:
            xtest.fake_input(d, X.KeyPress, key)
            xtest.fake_input(d, X.KeyRelease, key)
        finally:
            xtest.fake_input(d, X.KeyRelease, ctrl)
            d.sync()
    for _ in range(10):
        time.sleep(.06)
        current = _selection(d)
        if current and current != old:
            break
    else:
        if not old_stamp or not current:
            return None
        stamp = read("TIMESTAMP", 64)
        if not stamp or stamp == old_stamp:
            return None

    types = read("TARGETS", 8192).split()
    for mime in ("text/uri-list", "image/png", "image/jpeg", "image/bmp"):
        if mime.encode() not in types:
            continue
        try:
            if mime == "text/uri-list":
                lines = read(mime, 4096).decode().strip().splitlines()
                uri = urlsplit(lines[0]) if len(lines) == 1 else None
                if not uri or uri.scheme != "file" or uri.netloc or uri.query or uri.fragment:
                    continue
                candidate = received_image(unquote(uri.path))
            else:
                raw = read(mime, 16*1024*1024)
                candidate = load(raw) if raw else None
            if candidate and (copied_match if action else visual_match)(crop, candidate):
                return candidate
        except (ValueError, OSError, Image.DecompressionBombError):
            continue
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
    info["_acquisition"] = "stale"
    if not pos or not info.get("_bounds") or time.time()-info.get("_captured", 0) > 45 or expired():
        return None
    d = None
    info["_acquisition"] = "unverified"
    opened = None
    popup = link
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
        info["_acquisition"] = "no_viewer"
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
                result, bottom = _verified_view(image, crop)
                if not result:
                    info["_acquisition"] = "mismatch"
                    continue
                info["_acquisition"] = "viewer_only"
                if not cfg.get("reading_original", True):
                    return result

                def active():
                    return not expired() and focused() == win.id and win.get_attributes().map_state == X.IsViewable

                coord = original_button(image, bottom)
                if coord and active():
                    # Recheck viewer pixels to avoid stale button coordinates.
                    now = win.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xffffffff)
                    if now.data != raw.data or not active():
                        return result
                    point = root.translate_coords(win, *coord)
                    click(point.x, point.y, 1)
                    info["_requested_original"] = True
                    for _ in range(10):
                        time.sleep(.18)
                        if not active():
                            return result
                        shot = win.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xffffffff)
                        fresh = Image.frombytes("RGB", image.size, shot.data, "raw", "BGRX")
                        newer, edge = _verified_view(fresh, crop)
                        if newer and not original_button(fresh, edge):
                            result = newer
                            break
                if active():
                    try:
                        copied = _copy_image(d, active, crop, xtest, X, XK)
                        if copied and copied.width >= result.width and copied.height >= result.height:
                            info["_acquisition"] = "copied"
                            return copied
                    except (OSError, ValueError, subprocess.SubprocessError):
                        pass
                return result
        # Some Linux WeChat builds have no independent viewer. The bubble
        # menu still exports a full-sized file and image via the X selection.
        if link or opened or not cfg.get("reading_original", True) or not clipboard():
            return None

        def unchanged():
            nonlocal frame, cfg
            frame, live = capture()
            cfg = config()
            return (live and live[0]["id"] == w["id"] and same() and not expired()
                    and cfg.get("auto_reply") is True and cfg.get("reading_desktop", True)
                    and cfg.get("reading_original", True) and time.time()-info["_captured"] <= 45
                    and hashlib.sha256(frame.crop(info["_bounds"]).tobytes()).hexdigest() == info["_stamp"])

        def new_windows():
            return [v for v in root.query_tree().children if v.id not in existing
                    and v.get_attributes().map_state == X.IsViewable]

        if not unchanged() or new_windows():
            return None
        click(*pos, 3)
        for _ in range(8):
            time.sleep(.08)
            wins = new_windows()
            if wins:
                break
        if len(wins) != 1 or focused() != main:
            return None
        win = wins[0]
        g = win.get_geometry()
        label = " ".join(win.get_wm_class() or ()).lower()
        if ("wechat" not in label or "appex" in label or not win.get_attributes().override_redirect
                or not 90 <= g.width <= 440 or not 65 <= g.height <= 850
                or not g.x-12 <= pos[0] <= g.x+g.width+12 or not g.y-12 <= pos[1] <= g.y+g.height+12):
            return None
        popup, opened = True, win.id
        info["_acquisition"] = "menu_unverified"
        time.sleep(.22)
        raw = win.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xffffffff)
        coord = image_copy_position(Image.frombytes("RGB", (g.width, g.height), raw.data, "raw", "BGRX"))
        if not coord:
            return None

        def menu_active():
            return focused() == main and not expired() and current_chat() and config().get("auto_reply") is True

        def copy_action():
            if not menu_active() or [v.id for v in new_windows()] != [opened]:
                return False
            check = win.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xffffffff)
            point = root.translate_coords(win, *coord)
            if check.data != raw.data or (point.x, point.y) != (g.x+coord[0], g.y+coord[1]):
                return False
            click(point.x, point.y, 1)
            info["_acquisition"] = "copy_unverified"
            return True

        copied = _copy_image(d, menu_active, crop, xtest, X, XK, action=copy_action)
        if copied and not new_windows() and unchanged():
            info["_acquisition"] = "bubble_copy"
            return copied
        return None
    except Exception:
        return None
    finally:
        if d:
            try:
                if opened and (focused() == opened or (popup and focused() == main and any(
                        w.id == opened and w.get_attributes().map_state == X.IsViewable for w in root.query_tree().children))):
                    code = d.keysym_to_keycode(XK.XK_Escape)
                    xtest.fake_input(d, X.KeyPress, code)
                    xtest.fake_input(d, X.KeyRelease, code)
                    d.sync()
                    time.sleep(.15)
            finally:
                d.close()
