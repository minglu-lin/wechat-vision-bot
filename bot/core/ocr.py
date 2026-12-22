"""Independent local OCR. No chat frames, filenames or model credentials enter Tesseract."""
from functools import lru_cache
import os
import re
import shutil
import subprocess
import time

from PIL import ImageFilter, ImageOps
from . import pictures as pics


def _env():
    # Limit CPU use on the desktop host. Do not inherit provider keys.
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TESSDATA_PREFIX", "LANG") if k in os.environ}
    env["OMP_THREAD_LIMIT"] = "1"
    return env


@lru_cache(maxsize=1)
def languages():
    exe = shutil.which("tesseract")
    if exe:
        try:
            p = subprocess.run([exe, "--list-langs"], capture_output=True, timeout=2, env=_env(), check=True)
            available = (p.stdout+p.stderr).decode("utf8", "ignore").splitlines()
            return "+".join(k for k in ("chi_sim", "eng") if k in available)
        except (OSError, subprocess.SubprocessError):
            pass
    return ""


def parse_tsv(data, width, height, scale):
    words = []
    for row in data.decode("utf8", "replace").splitlines()[:5000]:
        fields = row.split("\t", 11)
        if len(fields) != 12 or fields[0] != "5" or not fields[11].strip():
            continue
        try:
            x, y, w, h = (round(int(n)/scale) for n in fields[6:10])
            conf = int(float(fields[10]))
            if w > 0 and h > 0 and 0 <= x < width and 0 <= y < height and 0 <= conf <= 100:
                words.append((fields[11].strip()[:100], conf, (x, y, min(width, x+w), min(height, y+h))))
        except (ValueError, OverflowError):
            continue
    return words


def scan(im, timeout):
    lang = languages()
    if not lang:
        return [], "unavailable"
    if timeout < .35:
        return [], "timeout"
    deadline = time.monotonic()+timeout
    # A bounded overview is only used to locate regions. The visual model gets native-resolution tiles.
    scale = min(2, 3400/max(im.size), (2900000/(im.width*im.height))**.5)
    gray = ImageOps.grayscale(im)
    # Dense dark-mode screenshots otherwise consume the entire budget trying
    # to segment the background. Keep native glyphs and use sparse text mode.
    hist = gray.histogram()
    dark = sum(hist[:64]) > gray.width*gray.height*.65 and sum(hist[130:]) > gray.width*gray.height*.005
    # Textured photos in the short OCR budget otherwise make Tesseract
    # segment thousands of enlarged edges as a full page. Keep flat documents
    # and small chat crops on the detailed path, even if they contain colour.
    textured = False
    if not dark and min(im.size) >= 320 and max(im.size) < 900 and gray.entropy() >= 7:
        edges = gray.filter(ImageFilter.FIND_EDGES).histogram()
        textured = sum(edges[45:]) > gray.width*gray.height*.20
    if textured or (dark and max(im.size) >= 900):
        scale = min(1, scale)
    if abs(scale-1) > .001:
        gray = gray.resize(tuple(max(1, round(n*scale)) for n in im.size), pics.FILTER)
    try:
        if dark:
            gray = gray.point(lambda p: 255 if p < 105 else 0)
            if lang == "chi_sim+eng":
                lang = "eng+chi_sim"
        raw = pics.png(ImageOps.autocontrast(gray))
        result = subprocess.run([shutil.which("tesseract") or "tesseract", "stdin", "stdout",
                                 "-l", lang, "--psm", "11" if dark or textured else "6", "tsv"], input=raw, capture_output=True, check=True,
                                timeout=max(.1, deadline-time.monotonic()), env=_env())
        words = parse_tsv(result.stdout, im.width, im.height, scale)
        return words, "ok" if words else "empty"
    except subprocess.TimeoutExpired:
        return [], "timeout"
    except (OSError, subprocess.SubprocessError):
        return [], "error"


def scan_regions(im, boxes, timeout):
    if len(boxes) < 2 or max(im.size) <= 3400:
        return scan(im, timeout)
    # Avoid shrinking very long documents until the glyphs disappear.
    deadline = time.monotonic()+timeout
    words, incomplete = [], False
    for i, (x, y, r, b) in enumerate(boxes):
        remaining = deadline-time.monotonic()
        if remaining < .35:
            incomplete = True
            break
        found, outcome = scan(im.crop((x, y, r, b)), remaining)
        if outcome not in ("ok", "empty"):
            if not words:
                return [], outcome
            incomplete = True
            break
        for text, conf, (l, t, right, bottom) in found:
            rect = (x+l, y+t, x+right, y+bottom)
            # Assign overlapping words to the first region covering their center.
            cx, cy = x+(l+right)/2, y+(t+bottom)/2
            if not any(a <= cx < c and h <= cy < d for a, h, c, d in boxes[:i]):
                words.append((text, conf, rect))
    return words, "partial" if incomplete else "ok" if words else "empty"


def numbers(text):
    # Keep the sign, decimal point and units such as percent. Ignore thousands separators.
    text = text.replace("−", "-").replace("％", "%")
    return set(re.findall(r"[-+]?(?:\d+\.\d+|\d{2,}|\d(?=%))%?", re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)))


def issues(words, evidence):
    reported = numbers(evidence)
    # An omitted value may be a summary. Require a recheck, never replace it blindly.
    return [(text, box) for text, conf, box in words
            if conf >= 82 and numbers(text) - reported]


def region(im, words, evidence):
    uncertain = issues(words, evidence)
    if uncertain:
        box = uncertain[0][1]
    elif words:
        box = min(words, key=lambda w: w[1])[2]
    else:
        return pics.dense_region(im)
    x, y, r, b = box
    dx, dy = max(90, min(400, im.width//4)), max(44, (b-y)*4)
    return (max(0, x-dx), max(0, y-dy), min(im.width, r+dx), min(im.height, b+dy))
