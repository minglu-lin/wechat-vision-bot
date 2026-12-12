"""Guard the single physical desktop. Never repeat an ambiguous Enter."""
import functools
import io
import os
from core.paths import clipboard
import subprocess
import threading
import time

from PIL import Image, ImageChops
from .runtime import current_chat, current_task, expired
from .title_guard import identify, title_mask

_lock = threading.RLock()


def serialized(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _lock:
            return fn(*args, **kwargs)
    return wrapper


def _clipboard(data, mime):
    binary = clipboard()
    if not binary:
        return False
    cmd = [binary, "-selection", "clipboard", "-target", mime]
    env = dict(os.environ, DISPLAY=":99")
    subprocess.run(cmd + ["-i"], input=data, check=True, timeout=4, env=env,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    result = subprocess.run(cmd + ["-o"], check=True, timeout=4, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    return result.stdout == data


def _changes(a, b):
    delta = ImageChops.difference(a, b).convert("L")
    return sum(delta.histogram()[45:])


def _outgoing_thumbnail(previous, current, source):
    """Compare the new right-aligned chat bubble to the actual PNG, ignoring rounded edges."""
    if current.size != previous.size or min(current.size) < 64:
        return False
    size = (current.width//8, current.height//8)
    before, after = (im.convert("RGB").resize(size, Image.BILINEAR) for im in (previous, current))
    delta = ImageChops.difference(before, after).convert("L")
    # An incoming text line or a spinner elsewhere in the chat is insufficient.
    if sum(delta.histogram()[18:]) < 24:
        return False
    sample = (8, 8)
    target = source.resize(sample, Image.BILINEAR).crop((1, 1, 7, 7)).tobytes()
    detail = source.resize((16, 16), Image.BILINEAR).tobytes()
    width, height = size
    # Compare in 8 px position steps. A coarser search needs a loose color tolerance
    # that can mistake a similar earlier image for a newly generated variant.
    for w in range(min(32, width-4), 8, -1):
        h = round(w * source.height/source.width)
        if not 8 <= h <= height:
            continue
        for right in range(width-4, max(w-1, width-11), -1):
            for y in range(height-h, max(-1, height-h-14), -1):
                box = (right-w, y, right, y+h)
                if sum(delta.crop(box).histogram()[18:]) < w*h*.23:
                    continue
                candidate = after.crop(box).resize(sample, Image.BILINEAR).crop((1, 1, 7, 7)).tobytes()
                if sum(abs(a-b) for a, b in zip(candidate, target)) >= len(target)*13:
                    continue
                # Check the whole frame too. A matching interior can be part of a different picture.
                bounds = tuple(round(v*scale) for v, scale in zip(box, (current.width/width, current.height/height)*2))
                full = current.crop(bounds).resize((16, 16), Image.BILINEAR).tobytes()
                if sum(abs(a-b) for a, b in zip(full, detail)) < len(detail)*12:
                    return True
    return False


@serialized
def deliver(data, mime, capture, load_config, click, display, xtest, X, XK):
    """Confirm a paste, the same window and local UI response. This is not a server ACK."""
    task = current_task()
    expected = current_chat()
    if task and (not expected or expired()):
        return False, "inactive"
    d = None
    committed = pasted_once = False
    try:
        source = None
        if mime == "image/png":
            with Image.open(io.BytesIO(data)) as original:
                original.thumbnail((128, 128))
                source = original.convert("RGB")
        img, wins = capture()
        if not wins or not data:
            return False, "no window or payload"
        w = wins[0]
        expected = expected or identify(img, w, load_config())
        if not expected:
            return False, "unverified chat"
        win_id = w["id"]
        x, y, width, height = (w[k] for k in ("x", "y", "width", "height"))
        header = title_mask(img, w)
        if header is None:
            return False, "unverified chat"
        d = display.Display(":99")

        def verified(frame, windows):
            cfg = load_config()
            if not windows or (task and (expired() or cfg.get("auto_reply") is not True)):
                return False
            current = windows[0]
            if any(current[k] != w[k] for k in ("id", "x", "y", "width", "height")):
                return False
            if identify(frame, current, cfg) != expected:
                return False
            title = title_mask(frame, current)
            focused = getattr(d.get_input_focus().focus, "id", None)
            return (title is not None and title.size == header.size and title.tobytes() == header.tobytes()
                    and focused == int(win_id, 16))

        def press(key, ctrl=False):
            modifier = d.keysym_to_keycode(XK.XK_Control_L)
            code = d.keysym_to_keycode(key)
            if ctrl:
                xtest.fake_input(d, X.KeyPress, modifier)
            try:
                xtest.fake_input(d, X.KeyPress, code)
                xtest.fake_input(d, X.KeyRelease, code)
            finally:
                if ctrl:
                    xtest.fake_input(d, X.KeyRelease, modifier)
                d.sync()

        if not verified(img, wins):
            return False, "target changed"
        if not _clipboard(data, mime):
            return False, "clipboard"
        if not verified(*capture()):
            return False, "target changed"
        click(x + int(width * .65), y + height - 75)
        time.sleep(.15)
        before, windows = capture()
        if not verified(before, windows):
            return False, "target changed"
        editor = (x + 318, y + height - 114, x + width - 12, y + height - 50)
        chat_box = (x + width // 2, y + 96, x + width - 12, y + height - 160)
        previous = before.crop(editor)
        # Do not overwrite a pending manual draft, nor paste on top of a previous failed paste.
        if sum(previous.convert("L").histogram()[:135]) > 45:
            return False, "draft"
        pasted_once = True
        press(XK.XK_v, ctrl=True)
        for attempt in range(7 if source else 1):
            time.sleep(.55 if source and attempt == 0 else .25)
            pasted, windows = capture()
            if not verified(pasted, windows):
                return False, "paste interrupted"
            if _changes(previous, pasted.crop(editor)) >= (100 if source else 20):
                break
        else:
            return False, "paste unconfirmed"
        committed = True
        press(XK.XK_Return)
        baseline = before.crop(chat_box)
        for _ in range(18 if source else 8):
            time.sleep(.25 if source else .22)
            after, windows = capture()
            if not verified(after, windows):
                return False, "unconfirmed"
            if _changes(after.crop(editor), previous) > 45:
                continue
            current = after.crop(chat_box)
            if source:
                if _outgoing_thumbnail(baseline, current, source):
                    return True, "UI confirmed"
            elif _changes(current, pasted.crop(chat_box)) >= 60:
                return True, "UI confirmed"
        return False, "thumbnail missing" if source else "unconfirmed"
    except Exception:
        return False, "unconfirmed" if committed else "paste interrupted" if pasted_once else "desktop unavailable"
    finally:
        if d is not None:
            try:
                d.close()
            except Exception:
                pass
