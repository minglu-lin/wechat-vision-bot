"""Local matching, bounded high-resolution acquisition and visual layout."""
from pathlib import Path
import io
import json
import os
import re
import time

from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat
from .library import reference
from .paths import received_dir

FILTER = getattr(Image, "Resampling", Image).LANCZOS
MULTI = re.compile(r"多[张幅图]|[两二三四2-4][张幅图]|对比|比较|这几张|差异|区别|一起看")
INTENT = re.compile(r"长图|图里|图中|图上|看图|读图|这[张幅]|截图|照片|图片|这道题|刚才的图|上面.*图|上[一张幅]+图|提取|翻译")
VISIBLE = re.compile(r"这[张幅个](?:长图|图(?!表)|截图|图片|照片|封面|预览)|长图|截图里|图[里中上]|读图|看图|视频号.{0,6}(?:封面|预览)")
DETAIL = re.compile(r"提取|全部数据|长图|数字|原图|表格|公式|代码|高清|逐字|逐行|重新|再看|放大|坐标|看不清|仔细|细节|不对")


def load(data):
    with Image.open(io.BytesIO(data)) as im:
        if im.width * im.height > 20000000 or max(im.size) > 24000:
            raise ValueError("Image dimensions")
        return ImageOps.exif_transpose(im).convert("RGB")


def png(im):
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


def visual_match(crop, large):
    """Require matching geometry, colour and spatial detail, not just one hash."""
    if min(crop.size) < 70 or large.width < crop.width*1.12 or large.height < crop.height*1.12:
        return False
    if max(ImageStat.Stat(crop).stddev) < 12:
        return False
    for border in (0, 4, 8):
        inner = crop.crop((border, border, crop.width-border, crop.height-border))
        if abs(inner.width * large.height / (inner.height * large.width) - 1) > .045:
            continue
        small = large.resize(inner.size, FILTER)
        diff = ImageChops.difference(inner.convert("RGB"), small)
        if max(ImageStat.Stat(diff).mean) > 6:
            continue
        # Local changes (e.g. corrected digits) can be invisible to a global hash.
        if max(diff.convert("L").resize((24, 24), getattr(Image, "Resampling", Image).BOX).getdata()) <= 24:
            return True
    return False


def original(crop, ts):
    root = received_dir()
    if not root.is_dir() or not ts:
        return None
    deadline = time.monotonic()+.55
    candidates = []
    for folder, dirs, names in os.walk(root):
        if time.monotonic() > deadline:
            return None
        dirs[:] = [n for n in dirs if not n.startswith(".") and not (Path(folder)/n).is_symlink()]
        for name in names:
            if not name.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".bmp")):
                continue
            p = Path(folder)/name
            try:
                if (not p.is_symlink() and p.is_file() and root in p.resolve().parents
                        and abs(p.stat().st_mtime-ts) <= 75 and p.stat().st_size <= 10*1024*1024):
                    candidates.append(p)
            except OSError:
                continue
    if len(candidates) > 12:
        return None
    winner = None
    for path in candidates:
        try:
            im = load(path.read_bytes())
            if visual_match(crop, im):
                if winner is not None:
                    return None
                winner = im
        except (ValueError, OSError, Image.DecompressionBombError):
            continue
    return winner


def choose(records, sender, text, quote, now, limit=3600):
    quoted = bool(quote and quote.get("has_quote"))
    owner = str((quote or {}).get("quoted_sender") or "").strip() if quoted else sender
    if quoted:
        detail = str(quote.get("quoted_content", "")).lower()
        if detail and not re.search(r"图片|照片|截图|image|chart|缩略图", detail):
            return []
    if not owner:
        return []
    multi = bool(MULTI.search(text))
    if not quoted:
        if not (INTENT.search(text) or multi or not text or
                (len(text) <= 22 and re.search(r"看看|看下|分析|解释|异动|怎么回事|这个|这题|这只|报错|真假|怎么看|什么意思", text))):
            return []
        limit = min(limit, 600 if INTENT.search(text) or multi else 45)
    candidates = [r for r in records if r.get("sender", "").strip() == owner and now-r["ts"] <= limit
                  and ("表情" in text or "表情" not in r.get("image_type", "")) and os.path.isfile(r["image_path"])]
    if not candidates:
        return []
    if quoted and len(candidates) > 1:
        hint = re.sub(r"[\[【]?(图片|照片|截图|image|chart|缩略图)[\]】]?", "", detail).strip()
        hits = [r for r in candidates if len(hint) >= 4 and hint in r.get("ocr_and_detail", "").lower()]
        if len(hits) == 1:
            return hits
        if not multi and not re.search(r"最新|最后|第[一二三四1-4]张|上一张", text):
            return [{"ambiguous": True}]
    recent = [r for r in candidates if candidates[-1]["ts"]-r["ts"] <= 180][-4:]
    nth = re.search(r"第([一二三四1-4])张", text)
    if nth:
        index = "一二三四".find(nth[1])+1 if not nth[1].isdigit() else int(nth[1])
        return recent[index-1:index] or [{"ambiguous": True}]
    if "上一张" in text:
        return candidates[-2:-1] or [{"ambiguous": True}]
    if multi:
        return recent[-2:] if re.search(r"[两二2]张", text) else recent
    return candidates[-1:]


def classify(hint, im):
    for category, pattern in (("行情图", "股票|k线|走势|股价|蜡烛|成交量"), ("表格", "表格|报表|财务|excel"),
                              ("科研", "论文|公式|实验|应力|科研|显微"), ("聊天", "聊天|对话"),
                              ("表情", "表情|梗图"), ("文字", "代码|报错|文档|文字")):
        if re.search(pattern, hint, re.I):
            return category
    return "长图" if im.height > 2*im.width else "普通图片"


def tiles(im, limit):
    """Overlapping tiles, with coverage of both ends even when resampling is necessary."""
    w, h = im.size
    if limit < 2 or max(w, h) <= max(1400, min(w, h)*1.7):
        return [im]
    vertical = h >= w
    n = min(limit, (max(w, h)+1149)//1150)
    step = max(w, h)/n
    offset = min(100, int(step*.08))
    result = []
    for i in range(n):
        a, b = max(0, int(step*i)-offset), min(max(w, h), int(step*(i+1))+offset)
        result.append(im.crop((0, a, w, b) if vertical else (a, 0, b, h)))
    return result


def encoded(im):
    im = im.copy()
    im.thumbnail((1560, 1560), FILTER)
    if min(im.size) < 330 and max(im.size) <= 780:
        im = im.resize((im.width*2, im.height*2), FILTER).filter(ImageFilter.UnsharpMask(1, 100, 3))
    data = png(im)
    if len(data) > 1400000:
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=91)
        return "jpeg", buf.getvalue()
    return "png", data


def read_input(info, image_root):
    data = info.get("_img_bytes")
    if not data and info.get("local_path"):
        path = Path(info["local_path"])
        if (path.is_file() and not path.is_symlink() and Path(image_root).resolve() in path.resolve().parents
                and path.stat().st_size <= 12*1024*1024):
            data = path.read_bytes()
    return load(data) if data else None


def key_for(images):
    return reference(json.dumps([reference(im.tobytes())+str(im.size) for im in images]))
