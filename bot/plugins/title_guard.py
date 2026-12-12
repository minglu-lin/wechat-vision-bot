"""Local, fail-closed title verification for the Linux WeChat desktop layout."""
from functools import lru_cache
import os

from PIL import Image, ImageChops, ImageDraw, ImageFont

from .runtime import allowed_peer

FONTS = (
    "/usr/share/fonts/winfonts/msyh.ttc",
    "/usr/share/fonts/winfonts/msyhbd.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/google-noto-cjk/NotoSansCJK-Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf",
)


def title_mask(img, w):
    """Only the heading is examined. No pixel leaves the host."""
    x, y = w["x"], w["y"]
    if w["width"] < 650 or w["height"] < 400:
        return None
    # Fixed left navigation column, followed by the conversation header.
    part = img.crop((x + 316, y + 40, x + min(w["width"] - 150, 700), y + 76))
    mask = part.convert("L").point(lambda value: 255 if value < 150 else 0)
    box = mask.getbbox()
    if not box or not 8 <= box[0] <= 26 or not 8 <= box[3] - box[1] <= 25:
        return None
    return mask.crop(box)


@lru_cache(maxsize=64)
def templates(label):
    if not label or len(label) > 30:
        return ()
    samples = []
    for path in FONTS:
        if not os.path.isfile(path) or ("dejavu" in path and not label.isascii()):
            continue
        for size in range(13, 20):
            try:
                font = ImageFont.truetype(path, size)
                im = Image.new("L", (640, 48))
                ImageDraw.Draw(im).text((2, 2), label, fill=255, font=font)
                ink = im.point(lambda v: 255 if v > 115 else 0)
                if ink.getbbox():
                    samples.append(ink.crop(ink.getbbox()))
            except (OSError, UnicodeError):
                continue
    return tuple(samples)


def score(mask, name):
    best = 0
    for sample in templates(name):
        if abs(mask.width - sample.width) > max(3, mask.width * .12) or abs(mask.height - sample.height) > 3:
            continue
        a = mask.resize((64, 24), Image.BILINEAR)
        b = sample.resize((64, 24), Image.BILINEAR)
        total = sum(a.getdata()) + sum(b.getdata())
        if total:
            best = max(best, 1 - sum(ImageChops.difference(a, b).getdata()) / total)
    return best


def group_label(mask):
    # Strip the parenthesized member count, never accept a bare private title as a group.
    splits = [x for x in range(1, mask.width) if not mask.crop((x, 0, x+1, mask.height)).getbbox()]
    for x in splits:
        suffix = mask.crop((x, 0, mask.width, mask.height))
        if not suffix.getbbox():
            continue
        suffix = suffix.crop(suffix.getbbox())
        if not 12 <= suffix.width <= 44:
            continue
        if max(score(suffix, "(" + n + ")") for n in ("7", "8", "1", "18", "88", "888")) < .66:
            continue
        left = mask.crop((0, 0, x, mask.height))
        if left.getbbox():
            return left.crop(left.getbbox())
    return None


@lru_cache(maxsize=64)
def _match(size, raw, focus, admins):
    mask = Image.frombytes("L", size, raw)
    label = group_label(mask)
    if label is not None:
        return "group:" + focus if focus and score(label, focus) >= .72 else ""
    ranked = sorted(((score(mask, name), name) for name in admins), reverse=True)
    if ranked and ranked[0][0] >= .76 and (len(ranked) == 1 or ranked[0][0] - ranked[1][0] >= .10):
        return "private:" + ranked[0][1]
    return ""


def identify(img, w, cfg):
    mask = title_mask(img, w)
    if mask is None:
        return ""
    focus = cfg.get("focus_chat") or ""
    admins = tuple(n for n in (cfg.get("admin_users") or []) if allowed_peer(cfg, n))
    return _match(mask.size, mask.tobytes(), focus, admins)
