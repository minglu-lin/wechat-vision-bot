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


def _editor_box(x, y, width, height):
    # The first text baseline is above height-114. Stay below the divider
    # (height-147) and above the bottom toolbar (height-42).
    return (x + 318, y + height - 142, x + width - 12, y + height - 48)


def _caret(box):
    return box and box[0] < 32 and box[2]-box[0] <= 3 and 9 <= box[3]-box[1] <= 32


def _editor_empty(editor):
    # The insertion caret blinks while the asynchronous paste or send completes.
    ink = editor.convert("L").point(lambda v: 255 if v < 135 else 0)
    box = ink.getbbox()
    return not box or _caret(box)


def _text_pasted(before, after):
    delta = ImageChops.difference(before, after).convert("L").point(lambda v: 255 if v >= 45 else 0)
    return delta.histogram()[255] >= 20 and not _caret(delta.getbbox())


def _outgoing_text(before, after):
    """Require a new right-aligned WeChat bubble, not a change elsewhere in chat."""
    if before.size != after.size or min(after.size) < 96:
        return False
    # The chat crop ends 12 px from the right window edge. Exclude the avatar.
    w, h = after.size
    # A short conversation starts just below the header, not at the bottom.
    bounds = (max(0, w-200), 0, w-55, h)
    old, new = before.crop(bounds), after.crop(bounds)
    if _changes(old, new) < 60:
        return False

    def bubble(image):
        r, g, b = image.convert("RGB").split()
        green = ImageChops.subtract(g, ImageChops.lighter(r, b))
        return ImageChops.multiply(g.point(lambda v: 255 if v >= 210 else 0),
                                   green.point(lambda v: 255 if v >= 48 else 0))

    current = bubble(new)
    box = current.getbbox()
    if not box or box[2] < current.width-24 or current.histogram()[255] < 200:
        return False
    # An incoming message can scroll an older outgoing bubble up the viewport.
    prior = bubble(old).getbbox()
    if prior and box[3] < prior[3]-4:
        return False
    area = (0, max(0, box[3]-40), current.width, box[3])
    band = current.crop(area)
    edge = band.getbbox()
    return bool(edge and edge[2] >= band.width-24 and band.histogram()[255] >= 200
                and _changes(old.crop(area), new.crop(area)) >= 60)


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
            for y in range(height-h, -1, -1):
                box = (right-w, y, right, y+h)
                if sum(delta.crop(box).histogram()[18:]) < w*h*.23:
                    continue
                candidate = after.crop(box).resize(sample, Image.BILINEAR).crop((1, 1, 7, 7)).tobytes()
                if sum(abs(a-b) for a, b in zip(candidate, target)) >= len(target)*13:
                    continue
                # Check the whole frame too. A matching interior can be part of a different picture.
                bounds = tuple(round(v*scale) for v, scale in zip(box, (current.width/width, current.height/height)*2))
                full = current.crop(bounds).resize((16, 16), Image.BILINEAR).tobytes()
                if sum(abs(a-b) for a, b in zip(full, detail)) >= len(detail)*12:
                    continue
                # Rule out an existing copy moved up by an incoming message.
                for prior_y in range(y+1, height-h+1):
                    prior = before.crop((right-w, prior_y, right, prior_y+h))
                    pixels = prior.resize(sample, Image.BILINEAR).crop((1, 1, 7, 7)).tobytes()
                    if sum(abs(a-b) for a, b in zip(pixels, target)) < len(target)*13:
                        return False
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
        editor = _editor_box(x, y, width, height)
        chat_box = (x + width // 2, y + 96, x + width - 12, y + height - 160)
        previous = before.crop(editor)
        # Do not overwrite a pending manual draft, nor paste on top of a previous failed paste.
        if not _editor_empty(previous):
            return False, "draft"
        pasted_once = True
        press(XK.XK_v, ctrl=True)
        for attempt in range(7 if source else 8):
            time.sleep(.55 if source and attempt == 0 else .25)
            pasted, windows = capture()
            if not verified(pasted, windows):
                return False, "paste interrupted"
            draft = pasted.crop(editor)
            if (_changes(previous, draft) >= 100 if source else _text_pasted(previous, draft)):
                break
        else:
            return False, "paste unconfirmed"
        committed = True
        press(XK.XK_Return)
        baseline = (before if source else pasted).crop(chat_box)
        cleared = False
        # Observe late UI updates without ever submitting a second Return.
        for _ in range(18 if source else 22):
            time.sleep(.25 if source else .22)
            after, windows = capture()
            if not verified(after, windows):
                return False, "chat changed after enter"
            remaining = after.crop(editor)
            if (_changes(remaining, previous) > 45 if source else not _editor_empty(remaining)):
                continue
            cleared = True
            current = after.crop(chat_box)
            if source:
                if _outgoing_thumbnail(baseline, current, source):
                    return True, "UI confirmed"
            elif _outgoing_text(baseline, current):
                return True, "UI confirmed"
        if not cleared:
            return False, "editor not cleared"
        return False, "thumbnail missing" if source else "outgoing missing"
    except Exception:
        return False, "unconfirmed" if committed else "paste interrupted" if pasted_once else "desktop unavailable"
    finally:
        if d is not None:
            try:
                d.close()
            except Exception:
                pass
