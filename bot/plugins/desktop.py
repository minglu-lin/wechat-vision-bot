"""Guard the single physical desktop. Never repeat an ambiguous Enter."""
import functools
import os
import shutil
import subprocess
import threading
import time

from PIL import ImageChops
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
    binary = shutil.which("xclip")
    if not binary and os.access("/usr/local/bin/xclip", os.X_OK):
        binary = "/usr/local/bin/xclip"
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


@serialized
def deliver(data, mime, capture, load_config, click, display, xtest, X, XK):
    """Confirm a paste, the same window and local UI response. This is not a server ACK."""
    task = current_task()
    expected = current_chat()
    if task and (not expected or expired()):
        return False, "inactive"
    d = None
    committed = False
    try:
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
        press(XK.XK_v, ctrl=True)
        time.sleep(.55 if mime == "image/png" else .25)
        pasted, windows = capture()
        if not verified(pasted, windows):
            return False, "target changed"
        pasted_editor = pasted.crop(editor)
        if _changes(previous, pasted_editor) < 20:
            return False, "paste unconfirmed"
        committed = True
        press(XK.XK_Return)
        for _ in range(8):
            time.sleep(.22)
            after, windows = capture()
            if not verified(after, windows):
                break
            if (_changes(after.crop(editor), previous) <= 45 and
                    _changes(after.crop(chat_box), pasted.crop(chat_box)) >= 60):
                return True, "UI confirmed"
        return False, "unconfirmed"
    except Exception:
        return False, "unconfirmed" if committed else "desktop unavailable"
    finally:
        if d is not None:
            try:
                d.close()
            except Exception:
                pass
