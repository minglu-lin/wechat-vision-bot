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
PHOTO_QUOTE = re.compile(r"图片|照片|截图|image|chart|缩略图", re.I)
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


def usable(w, h):
    return min(w, h) >= 70 or (min(w, h) >= 32 and max(w, h) >= 165)


def _same_pixels(a, b):
    diff = ImageChops.difference(a, b)
    peak = max(hi for lo, hi in diff.getextrema())
    if not peak:
        return True
    if peak > 10 or max(ImageStat.Stat(diff).mean) > .12:
        return False
    # Qt can move the anti-aliased frame by a shade. Keep the stricter limit
    # on the actual content, so even an isolated changed stroke is preserved.
    if min(a.size) > 32:
        diff = diff.crop((10, 10, a.width-10, a.height-10))
    return max(hi for lo, hi in diff.getextrema()) <= 6 and max(ImageStat.Stat(diff).mean) <= .05


def _ink(image):
    return ImageChops.difference(image, Image.new("RGB", image.size, image.getpixel((0, 0)))).getbbox()


BUBBLE_PAD = 5


def _without_seam(im):
    """Ignore a stray scan line only outside the bubble, across a clean padding gap."""
    if min(im.size) < 64:
        return im
    result = im
    for row, start in ((0, 1), (im.height-1, im.height-4)):
        gap = im.crop((0, start, im.width, start+3))
        if any(lo != hi for lo, hi in gap.getextrema()):
            continue
        bg = gap.getpixel((0, 0))
        line = im.crop((0, row, im.width, row+1))
        box = ImageChops.difference(line, Image.new("RGB", line.size, bg)).getbbox()
        if box and 4 <= box[2]-box[0] <= im.width//2:
            if result is im:
                result = im.copy()
            result.paste(bg, (0, row, im.width, row+1))
    return result


def _resampled_bubble(a, b):
    """Allow a distributed repaint, never a local edit or a match from a hash alone."""
    if a.size != b.size or min(a.size) < 64 or max(a.size) > 720:
        return False
    diff = ImageChops.difference(a, b)
    if max(hi for _, hi in diff.getextrema()) > 90:
        return False
    stat = ImageStat.Stat(diff)
    if max(stat.mean) > 4.5 or max(stat.rms) > 10:
        return False
    # WeChat switches from a soft placeholder to a sharper render. Require
    # widespread edge changes across the image, with the same local structure.
    changed = diff.convert("L").point(lambda n: 255 if n >= 10 else 0)
    if changed.histogram()[255] < a.width*a.height*.05:
        return False
    regions = changed.resize((4, 4), getattr(Image, "Resampling", Image).BOX)
    if sum(regions.histogram()[5:]) < 8:
        return False
    smooth = ImageFilter.GaussianBlur(2)
    residual = ImageChops.difference(a.filter(smooth), b.filter(smooth))
    return max(hi for _, hi in residual.getextrema()) <= 21 and max(ImageStat.Stat(residual).rms) <= 3


def same_render(a, b):
    """Align the bubble edges. Never discard a non-background pixel to fit a full frame."""
    if a.size == b.size and _same_pixels(a, b):
        return True
    if max(abs(a.width-b.width), abs(a.height-b.height)) > BUBBLE_PAD:
        return False
    a, b = _without_seam(a), _without_seam(b)
    if a.size == b.size and _same_pixels(a, b):
        return True
    first, second = _ink(a), _ink(b)
    if not first or not second:
        return False
    dx, dy = first[0]-second[0], first[1]-second[1]
    # A larger change at the trailing edge alone could be a truncated scan.
    if (not dx and abs(a.width-b.width) > 2) or (not dy and abs(a.height-b.height) > 2):
        return False
    if max(abs(dx), abs(dy), abs(a.width-b.width-dx), abs(a.height-b.height-dy)) > BUBBLE_PAD:
        return False
    x, y = max(0, dx), max(0, dy)
    r, bottom = min(a.width, b.width+dx), min(a.height, b.height+dy)
    if first[2] > r or first[3] > bottom or second[2]+dx > r or second[3]+dy > bottom:
        return False
    aligned_a = a.crop((x, y, r, bottom))
    aligned_b = b.crop((x-dx, y-dy, r-dx, bottom-dy))
    return _same_pixels(aligned_a, aligned_b) or (
        first[2]-second[2] == dx and first[3]-second[3] == dy and _resampled_bubble(aligned_a, aligned_b)
    )


def scrolled_fragment(full, visible):
    """A header-clipped rescan must match the bottom of a larger, recent bubble."""
    w, h = visible.size
    if (w < 70 or abs(w-full.width) > 4 or h < max(54, full.height*.45)
            or h > full.height-3 or max(full.size) > 720):
        return False
    # Exclude only the detector padding and header seam. Compare at native
    # scale within a few pixels of bottom alignment, never an arbitrary crop.
    inner = visible.crop((6, 6, w-6, h-6))
    if max(ImageStat.Stat(inner).stddev) < 12:
        return False
    for dx in range(-3, 4):
        if abs(full.width-w-dx) > 3:
            continue
        for offset in range(-3, 4):
            dy = full.height-h+offset
            region = full.crop((6+dx, 6+dy, w-6+dx, h-6+dy))
            if _same_pixels(region, inner):
                return True
    return False


def visual_match(crop, large):
    """Require matching geometry, colour and spatial detail, not just one hash."""
    if not usable(*crop.size) or large.width < crop.width*1.12 or large.height < crop.height*1.12:
        return False
    if max(ImageStat.Stat(crop).stddev) < 12:
        return False
    for left, top, right, bottom in ((0, 0, 0, 0), (4, 4, 6, 4), (4, 4, 4, 4), (8, 8, 8, 8)):
        inner = crop.crop((left, top, crop.width-right, crop.height-bottom))
        if abs(inner.width * large.height / (inner.height * large.width) - 1) > .045:
            continue
        small = large.resize(inner.size, FILTER)
        diff = ImageChops.difference(inner.convert("RGB"), small)
        if max(ImageStat.Stat(diff).mean) > 6:
            continue
        # Local changes (e.g. corrected digits) can be invisible to a global hash.
        if diff.convert("L").resize((24, 24), getattr(Image, "Resampling", Image).BOX).getextrema()[1] <= 24:
            return True
    return False


def copied_match(crop, large):
    """Also allow Qt resampling jitter for a freshly copied or scope-cached image only."""
    if visual_match(crop, large):
        return True
    w, h = crop.size
    if (min(w, h) < 72 or max(w, h) > 520 or large.width < 1.12*w or large.height < 1.12*h
            or max(ImageStat.Stat(crop).stddev) < 12):
        return False
    # The detector pads the left/right by 4/6 px and the top/bottom by 4/4.
    # Match the interior without chat padding or rounded corners, never stretch by >2%.
    blurred = crop.filter(ImageFilter.GaussianBlur(1))
    for dx, dy in ((0, 0), (-1, 2), (-1, 0), (1, 0), (0, 2), (0, -2), (2, 2), (-2, -2), (2, 0), (-2, 0)):
        width, height = w-10+dx, h-8+dy
        if abs(width * large.height / (height * large.width) - 1) > .02:
            continue
        thumb = large.resize((width, height), FILTER).filter(ImageFilter.GaussianBlur(1))
        thumb = thumb.crop((6, 6, width-6, height-6))
        for left in (4, 5, 3, 6, 2):
            for top in (4, 5, 3, 6, 2):
                reg = (left+6, top+6, left+width-6, top+height-6)
                diff = ImageChops.difference(blurred.crop(reg), thumb)
                if max(ImageStat.Stat(diff).mean) > 5:
                    continue
                if diff.convert("L").resize((24, 24), getattr(Image, "Resampling", Image).BOX).getextrema()[1] <= 18:
                    return True
    return False


def received_image(path):
    """Only read stable ordinary image files in the configured WeChat storage."""
    root = received_dir()
    path = Path(path)
    if path.is_symlink() or root not in path.resolve().parents or not path.is_file():
        return None
    before = path.stat()
    if not 0 < before.st_size <= 16*1024*1024:
        return None
    with path.open("rb") as f:
        head = f.read(12)
        if not head.startswith((b"\x89PNG\r\n", b"\xff\xd8\xff", b"BM", b"RIFF", b"GIF8")):
            return None
        raw = head+f.read(before.st_size)
    if len(raw) == before.st_size and path.stat().st_mtime_ns == before.st_mtime_ns:
        return load(raw)


def original(crop, ts, since=None):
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
            if time.monotonic() > deadline:
                return None
            if not name.lower().endswith((".png", ".jpg", ".jpeg", ".webp", ".bmp", ".dat")):
                continue
            p = Path(folder)/name
            try:
                if (not p.is_symlink() and p.is_file() and root in p.resolve().parents
                        and (abs(p.stat().st_mtime-ts) <= 75 or (since and since-1 <= p.stat().st_mtime <= time.time()+1))
                        and p.stat().st_size <= 16*1024*1024):
                    candidates.append(p)
            except OSError:
                continue
    if len(candidates) > 48:
        return None
    winner = None
    for path in candidates:
        try:
            if time.monotonic() > deadline+1.25:
                return None
            im = received_image(path)
            if im and visual_match(crop, im):
                if winner is not None:
                    return None
                winner = im
        except (ValueError, OSError, Image.DecompressionBombError):
            continue
    return winner


def _match_quote_thumbnail(data, candidates):
    """A tiny quoted image can select a bubble, but is never itself the reading source."""
    if len(candidates) > 12:
        return None
    try:
        thumb = load(data)
        if min(thumb.size) < 18 or max(thumb.size) > 112 or max(ImageStat.Stat(thumb).stddev) < 9:
            return None
        # Compare the original aspect ratio and WeChat's centred square preview.
        inner = (2, 2, thumb.width-2, thumb.height-2)
        reference = thumb.crop(inner)
        scores = []
        previews = []
        for record in candidates:
            with Image.open(record["image_path"]) as src:
                if max(src.size) > 4096:
                    return None
                native = max(src.size) <= 512
                src.thumbnail((512, 512))
                src = src.convert("RGB")
            previews.append(src if native else None)
            best = float("inf")
            for pad in (0, 4):
                if min(src.size) <= 2*pad:
                    continue
                crop = src.crop((pad, pad, src.width-pad, src.height-pad))
                sample = ImageOps.fit(crop, thumb.size, method=FILTER)
                diff = ImageChops.difference(reference, sample.crop(inner))
                best = min(best, sum(ImageStat.Stat(diff).mean)/3)
            scores.append(best)
    except (OSError, ValueError, TypeError, Image.DecompressionBombError):
        return None
    best = min(scores)
    if best > 15:
        return None
    # A repost can be a different message but the same visible picture. Only
    # resolve a tie when the full crops agree, including small numeric details.
    reference_index = winner = scores.index(best)
    for index, score in enumerate(scores):
        if index == reference_index:
            continue
        if (previews[reference_index] is not None and previews[index] is not None
                and same_render(previews[reference_index], previews[index])):
            if candidates[index]["ts"] > candidates[winner]["ts"]:
                winner = index
        elif score-best < 5:
            return None
    return candidates[winner]


def choose(records, sender, text, quote, now, limit=3600):
    quoted = bool(quote and quote.get("has_quote"))
    owner = str((quote or {}).get("quoted_sender") or "").strip() if quoted else sender
    if quoted:
        detail = str(quote.get("quoted_content", "")).lower()
        if detail and not PHOTO_QUOTE.search(detail):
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
    ordered = re.search(r"最新|最后|第[一二三四1-4]张|上一张", text)
    if quoted and not multi and not ordered and quote.get("_thumbnail"):
        match = _match_quote_thumbnail(quote["_thumbnail"], candidates)
        if match is not None:
            return [match]
        return [{"ambiguous": True}] if len(candidates) > 1 else []
    if quoted and len(candidates) > 1 and not multi and not ordered:
        hint = re.sub(r"[\[【]?(?:附图[:：]\s*\S+|图片|照片|截图|image|chart|缩略图)[\]】]?", "", detail).strip()
        hint = re.sub(r"^(?:一[张幅个份段条]|这[张幅个]|那[张幅个]|发了?(?:一[张幅])?|关于)\s*", "", hint).strip()

        def _hay(rec):
            return (str(rec.get("ocr_and_detail", "")) + " " + str(rec.get("content", ""))).lower()

        hits = [r for r in candidates if len(hint) >= 3 and hint in _hay(r)]
        if len(hits) == 1:
            return hits
        if len(hint) >= 2 and not hits:
            tokens = set(re.findall(r"[a-z0-9]{2,}", hint))
            cjk = re.sub(r"[^\u4e00-\u9fff]", "", hint)
            tokens.update(cjk[i:i+2] for i in range(len(cjk) - 1))
            if tokens:
                scored = [(sum(t in _hay(r) for t in tokens), idx, r) for idx, r in enumerate(candidates)]
                scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
                best_score = scored[0][0]
                second_score = scored[1][0] if len(scored) > 1 else 0
                if best_score >= 1 and best_score >= second_score + 1 and (second_score == 0 or best_score >= second_score * 2):
                    return [scored[0][2]]
        if now - candidates[-1]["ts"] <= 180 and candidates[-1]["ts"] - candidates[-2]["ts"] > 300:
            return [candidates[-1]]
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


def clarity(im):
    """0–100 heuristic for readable detail, not a probability of recognition."""
    gray = im.convert("L")
    gray.thumbnail((1200, 1200), FILTER)
    if min(gray.size) < 5:
        return 0
    edges = gray.filter(ImageFilter.FIND_EDGES).crop((1, 1, gray.width-1, gray.height-1))
    hist = edges.histogram()
    contrast = min(1, ImageStat.Stat(gray).stddev[0]/42)
    energy = min(1, ImageStat.Stat(edges).rms[0]/45)
    ink = min(1, sum(hist[35:]) / (edges.width*edges.height*.035))
    pixels = min(1, min(im.size)/680)
    return round((.22*contrast+.48*energy+.30*ink)*(55+45*pixels))


def dense_region(im):
    # Find the busiest part of an image when no word coordinates were recognized.
    small = im.convert("L").resize((300, 300), FILTER).filter(ImageFilter.FIND_EDGES)
    _, i, j = max((ImageStat.Stat(small.crop((x+1, y+1, x+99, y+99))).mean[0], x//100, y//100)
                  for x in (0, 100, 200) for y in (0, 100, 200))
    return (max(0, (i*2-1)*im.width//6), max(0, (j*2-1)*im.height//6),
            min(im.width, (i*2+3)*im.width//6), min(im.height, (j*2+3)*im.height//6))


def _split_positions(im, n, vertical):
    # Move seams to nearby whitespace or flat rows to avoid bisecting text and cells.
    gray = im.convert("L")
    if not vertical:
        gray = gray.transpose(getattr(Image, "Transpose", Image).TRANSPOSE)
    gray = gray.resize((72, gray.height), getattr(Image, "Resampling", Image).BOX)
    step = gray.height/n
    cuts = [0]
    for i in range(1, n):
        target = round(step*i)
        radius = min(110, round(step*.10))
        def cost(y):
            band = gray.crop((0, y-2, 72, y+3))
            return ImageStat.Stat(band).stddev[0]+abs(target-y)*.07
        cuts.append(min(range(target-radius, target+radius+1, 3), key=cost))
    return cuts+[gray.height]


def regions(im, limit, smart=True):
    """Bounded, overlapping regions in reading order with no gaps at the edges."""
    w, h = im.size
    if limit < 2:
        return [(0, 0, w, h)]
    if max(w, h) <= max(1400, min(w, h)*1.7):
        if smart and limit >= 4 and min(w, h) >= 1600:
            return [(x, y, r, b) for y, b in ((0, h//2+64), (h//2-64, h))
                    for x, r in ((0, w//2+64), (w//2-64, w))]
        return [(0, 0, w, h)]
    vertical = h >= w
    length = max(w, h)
    n = min(limit, (length+1149)//1150)
    cuts = _split_positions(im, n, vertical) if smart else [round(i*length/n) for i in range(n+1)]
    offset = min(100, int(length/n*.08))
    result = []
    for start, end in zip(cuts, cuts[1:]):
        a, b = max(0, start-offset), min(length, end+offset)
        result.append((0, a, w, b) if vertical else (a, 0, b, h))
    return result


def tiles(im, limit, smart=True):
    return [im.crop(box) for box in regions(im, limit, smart)]


def zoom(im, box):
    part = im.crop(box)
    factor = min(3, 1500/max(part.size))
    size = tuple(max(1, round(n*factor)) for n in part.size)
    return part.resize(size, FILTER).filter(ImageFilter.UnsharpMask(1, 105, 3))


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
