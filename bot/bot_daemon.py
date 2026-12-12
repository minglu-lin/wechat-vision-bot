#!/usr/bin/env python3
# -*- coding: utf-8 -*-
import base64
import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from PIL import Image, ImageChops, ImageFilter, ImageStat
try:
    from Xlib import X, XK, display
    from Xlib.ext import xtest
except ImportError:
    X = XK = display = xtest = None

import sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from plugins import plugin_manager, register_image_sender
    from plugins.stock import StockQuantPlugin
    from plugins.market_chart import FinancialChartPlugin
    from plugins.image_tools import set_last_webpage_info
    from plugins.base import safe_http_get_bytes, atomic_write_json
    from plugins.openai_pool import (
        get_active_openai_keys,
        handle_openai_http_error,
        mask_openai_key,
    )
except Exception as _pie:
    plugin_manager = None
    register_image_sender = None
    StockQuantPlugin = None
    FinancialChartPlugin = None
    set_last_webpage_info = None
    safe_http_get_bytes = None
    atomic_write_json = None

os.environ["DISPLAY"] = ":99"
BASE_DIR = os.environ.get("BOT_BASE_DIR", "/home/opc/wechat_bot" if os.path.exists("/home/opc/wechat_bot") else os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
DB_PATH = os.path.join(BASE_DIR, "chat_memory.db")
IMAGES_DIR = os.path.join(BASE_DIR, "data", "images")
os.makedirs(IMAGES_DIR, exist_ok=True)
recent_image_records = deque(maxlen=60)
TZ_BJ = timezone(timedelta(hours=8))

state_lock = threading.Lock()
config_io_lock = threading.Lock()
_screen_cache_lock = threading.Lock()
_latest_screen_pil = None
_latest_win_box = None
_png_cache = {
    "screen": (0.0, b""),
    "win": (0.0, b""),
}
_SESSION_SECRET = os.urandom(32)
_login_lock = threading.Lock()
_login_failures = {}  # client_ip -> list[float]
_argon_fail_streak = 0
_argon_cooldown_until = 0.0
_openai_cooldown_until = 0.0
recent_logs = []
last_send_ts = 0.0
last_reply_text = ""
last_recorded_text = ""
last_bot_reply_ts = 0.0
last_replied_user = ""
import difflib
import unicodedata

seen_msg_timestamps = {}
seen_content_timestamps = {}
seen_image_hashes = deque(maxlen=80)
last_bot_db_ts = 0.0
_last_loop_heartbeat = time.time()

UNKNOWN_SENDER_PLACEHOLDERS = {
    "", "未知", "未知用户", "未知群友", "未知发送者", "未知好友",
    "群友", "群成员", "匿名", "unknown", "user", "对方",
}


def is_unknown_placeholder_sender(sender: str) -> bool:
    """Return True if sender is an empty or OCR-invented unknown placeholder."""
    s_clean = re.sub(r"\(.*?\)|\s+", "", (sender or "").strip()).lower()
    return (not s_clean) or (s_clean in UNKNOWN_SENDER_PLACEHOLDERS) or s_clean.startswith("未知")


def compute_pil_dhash(pil_img):
    """Compute a 64-bit dHash ignoring a 6% outer border against minor crop jitter."""
    if pil_img is None:
        return None
    try:
        w, h = pil_img.size
        if w < 16 or h < 16:
            return None
        work = pil_img
        if w >= 40 and h >= 40:
            dx = int(w * 0.06)
            dy = int(h * 0.06)
            work = pil_img.crop((dx, dy, max(dx + 2, w - dx), max(dy + 2, h - dy)))
        resampling = getattr(Image, "Resampling", Image)
        small = work.convert("L").resize((9, 8), resampling.BILINEAR)
        px = small.load()
        hval = 0
        bit = 0
        for y in range(8):
            for x in range(8):
                if px[x + 1, y] > px[x, y]:
                    hval |= (1 << bit)
                bit += 1
        return hval
    except Exception:
        return None


def hamming_distance_64(h1: int, h2: int) -> int:
    return bin(int(h1) ^ int(h2)).count("1")


def register_seen_image_hash(dhash, sender: str, ts_val: float, image_path: str = ""):
    if dhash is None:
        return
    s_clean = normalize_dedup_sender(sender)
    for rec in seen_image_hashes:
        if rec["dhash"] == dhash and abs(rec["ts"] - ts_val) < 2.0 and rec["sender"] == s_clean:
            return
    seen_image_hashes.append({
        "dhash": dhash,
        "sender": s_clean,
        "ts": float(ts_val),
        "image_path": image_path,
    })


def match_seen_image_ts(sender: str, img_info: dict, chat_img=None, min_ts: float = 0.0, max_age: float = 7200.0):
    """Match an extracted image crop against recent perceptual dHashes."""
    if not isinstance(img_info, dict):
        return None
    dhash = img_info.get("_dhash")
    if dhash is None:
        pil_crop = None
        if img_info.get("_img_bytes"):
            try:
                pil_crop = Image.open(io.BytesIO(img_info["_img_bytes"]))
            except Exception:
                pil_crop = None
        elif img_info.get("_crop_box") and chat_img is not None:
            try:
                pil_crop = chat_img.crop(tuple(img_info["_crop_box"]))
            except Exception:
                pil_crop = None
        dhash = compute_pil_dhash(pil_crop)
        if dhash is not None:
            img_info["_dhash"] = dhash
    if dhash is None:
        return None

    now = time.time()
    s_clean = normalize_dedup_sender(sender)
    for rec in reversed(seen_image_hashes):
        r_ts = rec["ts"]
        if now - r_ts >= max_age or r_ts < min_ts - 1.5:
            continue
        dist = hamming_distance_64(dhash, rec["dhash"])
        if dist <= 12:
            return r_ts
        if s_clean == rec["sender"] and (now - r_ts < 90.0) and dist <= 18:
            return r_ts
    return None


def is_bot_sent_image(img_info: dict, chat_img=None, max_age: float = 1800.0) -> bool:
    """Check if an extracted image bubble matches a chart/image recently sent by the bot itself."""
    if not isinstance(img_info, dict):
        return False
    dhash = img_info.get("_dhash")
    if dhash is None:
        pil_crop = None
        if img_info.get("_img_bytes"):
            try:
                pil_crop = Image.open(io.BytesIO(img_info["_img_bytes"]))
            except Exception:
                pil_crop = None
        elif img_info.get("_crop_box") and chat_img is not None:
            try:
                pil_crop = chat_img.crop(tuple(img_info["_crop_box"]))
            except Exception:
                pil_crop = None
        dhash = compute_pil_dhash(pil_crop)
        if dhash is not None:
            img_info["_dhash"] = dhash
    if dhash is None:
        return False

    now = time.time()
    for rec in reversed(seen_image_hashes):
        if rec.get("sender") != "bot":
            continue
        if now - rec["ts"] >= max_age:
            continue
        if hamming_distance_64(dhash, rec["dhash"]) <= 16:
            return True
    return False


def match_scrolled_top_fragment_ts(content: str, min_ts: float = 0.0, max_age: float = 21600.0):
    """Match a top-edge partial OCR fragment if it is a substring of an earlier full message."""
    c_clean = normalize_dedup_text(content)
    if len(c_clean) < 12:
        return None
    now = time.time()
    for past_c, past_ts_list in seen_content_timestamps.items():
        if not past_ts_list or len(past_c) <= len(c_clean):
            continue
        last_t = past_ts_list[-1]
        if last_t < min_ts - 1.5 or (now - last_t >= max_age):
            continue
        if c_clean in past_c:
            return last_t
    return None


def edit_distance(s1: str, s2: str) -> int:
    """计算两短字符串之间的 Levenshtein 编辑距离（带长度差提前截断）。"""
    if s1 == s2:
        return 0
    if len(s1) > len(s2):
        s1, s2 = s2, s1
    if len(s2) - len(s1) > 2:
        return len(s2) - len(s1)
    prev_row = list(range(len(s1) + 1))
    for i, c2 in enumerate(s2):
        curr_row = [i + 1] * (len(s1) + 1)
        for j, c1 in enumerate(s1):
            insertions = prev_row[j + 1] + 1
            deletions = curr_row[j] + 1
            substitutions = prev_row[j] + (c1 != c2)
            curr_row[j + 1] = min(insertions, deletions, substitutions)
        prev_row = curr_row
    return prev_row[-1]


def is_fuzzy_match(s1: str, s2: str) -> bool:
    """
    判断两个 OCR 提取的文本是否为采样抖动下的极度相似文本：
    - 相似度 >= 85%（按文本长度动态放宽长度差上限，兼容长消息尾部微裁切与表情占位符抖动）
    - 或编辑距离 <= 2（且字数 >= 4，防单字语义相反误判）
    """
    if s1 == s2:
        return True
    l1, l2 = len(s1), len(s2)
    max_len_diff = max(5, int(max(l1, l2) * 0.15))
    if abs(l1 - l2) > max_len_diff:
        return False
    # 极短词（<=3 字符，如 '好的'、'ok'、'1'）不参与模糊比对，防误伤
    if max(l1, l2) <= 3:
        return False
    # 1. 相似度比对 >= 85%
    sim = difflib.SequenceMatcher(None, s1, s2).ratio()
    if sim >= 0.85:
        return True
    # 2. 编辑距离 <= 2
    if max(l1, l2) >= 4 and abs(l1 - l2) <= 2:
        ed = edit_distance(s1, s2)
        if ed <= 2 and sim >= 0.70:
            return True
    return False


def normalize_dedup_sender(sender):
    s = unicodedata.normalize("NFKC", (sender or "").strip()).lower()
    s = re.sub(r"\(.*?\)", "", s)
    s = re.sub(r"\s+", "", s)
    return s or "群友"


def normalize_dedup_text(content):
    c = unicodedata.normalize("NFKC", (content or "").strip()).lower()
    # Unify @AIbot / @Albot / @aibot / @bot OCR variations (capital I vs lowercase l)
    c = re.sub(r"@\s*(?:aibot|albot|bot|微信小号)\b", "@bot", c)
    c = re.sub(r"^(?:aibot|albot|bot)\b", "@bot", c)
    # Strip unrendered glyph / box OCR jitter tokens (e.g. [方框], □, replacement char)
    c = re.sub(r"\[(?:方框|未知表情)\]|[□▯\ufffd]", "", c)
    c = re.sub(r"\s+", "", c)
    return c


def match_and_consume_seen_ts(sender, content, min_ts, consumed_counts):
    """
    在当前屏幕自上而下扫描时，按单调递增时间戳水位线 (min_ts) 与出现次数匹配已处理消息：
    - 若某条消息的历史时间戳早于上方消息/bot回复的时间戳 (t < min_ts - 1.5)，或屏幕上方同名同内容气泡已消耗完历史记录，
      说明屏幕下方这条是用户新发的重复文本（如再次发送 'bot 展开说说'），返回 None（判定为新消息）！
    """
    c_clean = normalize_dedup_text(content)
    s_clean = normalize_dedup_sender(sender)
    if not c_clean:
        return min_ts
    key_full = f"{s_clean}:::{c_clean}"
    ts_list = seen_msg_timestamps.get(key_full, [])
    used_idx = consumed_counts.get(key_full, 0)
    for j in range(used_idx, len(ts_list)):
        t = ts_list[j]
        if t >= min_ts - 1.5:
            consumed_counts[key_full] = j + 1
            return t
    # 模糊匹配同一发送者历史 OCR 抖动记录（高相似度放宽至 1 小时），协助对齐时间戳水位线防止倒置
    now = time.time()
    prefix = f"{s_clean}:::"
    for k, f_ts_list in seen_msg_timestamps.items():
        if not k.startswith(prefix) or not f_ts_list:
            continue
        past_c = k[len(prefix):]
        if is_fuzzy_match(c_clean, past_c):
            sim_high = len(c_clean) >= 6 and difflib.SequenceMatcher(None, c_clean, past_c).ratio() >= 0.88
            max_age = 3600 if sim_high else 120
            f_used_idx = consumed_counts.get(k, 0)
            for j in range(f_used_idx, len(f_ts_list)):
                t = f_ts_list[j]
                if (now - t < max_age) and (t >= min_ts - 1.5):
                    consumed_counts[k] = j + 1
                    return t
    # 兼容同一句话发送者昵称轻微 OCR 抖动（1小时内）
    c_list = seen_content_timestamps.get(c_clean, [])
    c_key = f"__content__:::{c_clean}"
    used_c_idx = consumed_counts.get(c_key, 0)
    for j in range(used_c_idx, len(c_list)):
        t = c_list[j]
        if (now - t < 3600) and (t >= min_ts - 1.5):
            consumed_counts[c_key] = j + 1
            return t
    return None


def is_recent_duplicate(sender, content, window=86400, min_ts=0.0):
    now = time.time()
    c_clean = normalize_dedup_text(content)
    s_clean = normalize_dedup_sender(sender)
    if not c_clean:
        return True
    key_full = f"{s_clean}:::{c_clean}"
    ts_list = seen_msg_timestamps.get(key_full, [])
    if ts_list and (now - ts_list[-1] < window) and (ts_list[-1] >= min_ts - 1.5):
        return True
    c_list = seen_content_timestamps.get(c_clean, [])
    if c_list and (now - c_list[-1] < 3600) and (c_list[-1] >= min_ts - 1.5):
        return True

    # 同一发送者模糊相似度比对（高相似度 >=88% 保持 1 小时防长消息滚动抖动，普通抖动保持 120s）
    prefix = f"{s_clean}:::"
    for k, past_ts_list in seen_msg_timestamps.items():
        if not k.startswith(prefix) or not past_ts_list:
            continue
        last_t = past_ts_list[-1]
        if last_t < min_ts - 1.5:
            continue
        past_c = k[len(prefix):]
        if is_fuzzy_match(c_clean, past_c):
            sim_high = len(c_clean) >= 6 and difflib.SequenceMatcher(None, c_clean, past_c).ratio() >= 0.88
            max_age = 3600 if sim_high else 120
            if now - last_t < max_age:
                log_msg(f"【模糊去重命中】同一发送者 [{s_clean}] 相似文本 (OCR抖动) 自动去重丢弃: '{c_clean[:30]}' ~ '{past_c[:30]}' (时间差={now - last_t:.1f}s)")
                return True

    # 全局内容 60 秒内模糊去重兜底（防发送者昵称 OCR 微小抖动）
    for past_c, past_c_list in seen_content_timestamps.items():
        if not past_c_list:
            continue
        last_t = past_c_list[-1]
        if (now - last_t < 60) and (last_t >= min_ts - 1.5):
            if is_fuzzy_match(c_clean, past_c):
                log_msg(f"【模糊去重命中】群内 60s 内相似内容 (OCR抖动) 自动去重丢弃: '{c_clean}' ~ '{past_c}' (时间差={now - last_t:.1f}s)")
                return True

    return False


def mark_seen(sender, content, ts=None, only_if_missing=False):
    ts_val = float(ts) if ts is not None else time.time()
    c_clean = normalize_dedup_text(content)
    s_clean = normalize_dedup_sender(sender)
    if not c_clean:
        return
    key_full = f"{s_clean}:::{c_clean}"
    ts_list = seen_msg_timestamps.setdefault(key_full, [])
    if only_if_missing and ts_list:
        return
    if not ts_list or abs(ts_val - ts_list[-1]) > 1.0:
        ts_list.append(ts_val)
        ts_list.sort()
        if len(ts_list) > 10:
            del ts_list[:-10]
    c_list = seen_content_timestamps.setdefault(c_clean, [])
    if not (only_if_missing and c_list):
        if not c_list or abs(ts_val - c_list[-1]) > 1.0:
            c_list.append(ts_val)
            c_list.sort()
            if len(c_list) > 10:
                del c_list[:-10]


def is_trivial_or_reaction(content):
    if not content:
        return True
    s = content.strip()
    if "[发送文件" in s or "[文件" in s:
        return False
    if re.fullmatch(r'(?:\[[a-zA-Z0-9_\u4e00-\u9fa5]+\]|\s)+', s):
        return True
    s_clean = re.sub(r'^[\[\(\"\'\“\‘\s]+|[\]\)\"\'\”\’\s]+$', '', s).strip()
    if not s_clean:
        return True
    if re.fullmatch(r'[\s\?\？\!\！\.\。\…\,\，\-\_\=\+\~\`\^\;\；\:\：\/\、\d]+', s_clean):
        return True
    stripped = re.sub(r'\[[a-zA-Z0-9_\u4e00-\u9fa5]+\]', '', s_clean).strip()
    if not stripped:
        return True
    emoji_pattern = re.compile(
        r'[\U00010000-\U0010ffff\u2600-\u27bf\u2300-\u23ff\u2b50-\u2b55\ufe00-\ufe0f\u200d]+',
        flags=re.UNICODE
    )
    without_emojis = emoji_pattern.sub('', s_clean).strip()
    without_emojis_or_punct = re.sub(r'[\s\?\？\!\！\.\。\…\,\，\-\_\=\+\~\`\^\;\；\:\：\/\、\d]+', '', without_emojis).strip()
    if not without_emojis_or_punct:
        return True
    trivial_words = {
        '好的', '收到', '嗯', '嗯嗯', '哦', '哦哦', 'ok', 'OK', 'Ok', 'oK',
        '好', '行的', '行', '对', '对的', '确实', '赞', '牛逼', '牛', 'nb',
        'tql', '哈哈', '哈哈哈', '呵呵', '原来如此', '懂了', '明白了', '了解',
        '谢了', '谢谢', 'thx', 'thanks', '好嘞', '妥了', '收到收到', '有道理',
        '还行', '不错', '是啊', '就是', '没有', '不是', '不清楚', '不知道', '强',
        '厉害', '666', '6', '？', '?', '！', '!', '...', '。。。', '有意思'
    }
    if without_emojis_or_punct.lower() in trivial_words:
        return True
    return False


def is_stop_command(content):
    if not content:
        return False
    c = content.strip().lower()
    stop_phrases = [
        "闭嘴", "别说了", "别说话", "别接话", "停一下", "停止", "安静", "消停",
        "别吵", "退下", "不用回了", "不用回答", "别回复", "暂停", "打住"
    ]
    for p in stop_phrases:
        if p in c:
            return True
    return False


# -------------------------------------------------------------
# File Attachment Locator & Multi-Format Document Parsers
# Supports:
# 1. Plain text & code (.txt, .py, .json, .csv, .md, .sh, .yaml, etc.)
# 2. PDF Documents (.pdf) via pypdf
# 3. Excel Spreadsheets (.xlsx, .xls) via openpyxl & xlrd
# 4. Word Documents (.docx) via python-docx
# -------------------------------------------------------------
last_received_files = {}  # session_key -> dict(file_name, file_size, file_path, file_content, ts)
last_received_images = {}  # session_key -> dict(has_image, image_type, ocr_and_detail, _crop_box, _screen_pos, _img_bytes, sender, ts)


def _is_within_dir(target_path: str, allowed_root: str) -> bool:
    try:
        real_target = os.path.realpath(target_path)
        real_root = os.path.realpath(allowed_root)
        return real_target == real_root or real_target.startswith(real_root + os.sep)
    except Exception:
        return False


def find_received_file(file_name="", max_wait_sec=3.0):
    """
    在 WeChat Linux 文件缓存目录查找接收到的本地文件（严格防御路径穿越）。
    WeChat Linux 4.0 将接收的文件存储在:
    /home/opc/xwechat_files/<wxid>/msg/file/YYYY-MM/<filename>
    """
    import glob
    base_dirs = [
        "/home/opc/xwechat_files",
        os.path.expanduser("~/xwechat_files"),
    ]
    base_dir = "/home/opc/xwechat_files"
    for b in base_dirs:
        if os.path.exists(b):
            base_dir = b
            break

    # 严格剥离任何目录分隔符，彻底阻断 ../ 路径穿越
    safe_name = os.path.basename(str(file_name or "").replace("\\", "/")).strip()
    if safe_name in ("", ".", ".."):
        safe_name = ""

    start_t = time.time()
    while time.time() - start_t <= max_wait_sec:
        all_files = [
            f for f in glob.glob(f"{base_dir}/*/msg/file/*/*")
            if os.path.isfile(f) and _is_within_dir(f, base_dir)
        ]
        # 1. 精确文件名匹配（使用 glob.escape 防止通配符注入）
        if safe_name:
            esc_name = glob.escape(safe_name)
            matches = [
                f for f in glob.glob(f"{base_dir}/*/msg/file/*/{esc_name}")
                if os.path.isfile(f) and _is_within_dir(f, base_dir)
            ]
            if matches:
                matches.sort(key=lambda x: os.path.getmtime(x), reverse=True)
                return matches[0]

            # 2. 忽略大小写精确匹配
            f_norm = safe_name.lower()
            matches = [f for f in all_files if os.path.basename(f).strip().lower() == f_norm]
            if matches:
                matches.sort(key=lambda x: os.path.getmtime(x), reverse=True)
                return matches[0]

            # 3. 文件名主干与后缀模糊匹配 (如 report(1).pdf 匹配 report.pdf)
            stem = os.path.splitext(safe_name)[0].strip().lower()
            ext = os.path.splitext(safe_name)[1].strip().lower()
            if stem and ext:
                fuzzy = [
                    f for f in all_files
                    if stem in os.path.basename(f).lower() and f.lower().endswith(ext)
                ]
                if fuzzy:
                    fuzzy.sort(key=lambda x: os.path.getmtime(x), reverse=True)
                    return fuzzy[0]

        # 4. 兜底策略：查找最近 30 秒内新生成或修改的同扩展名文件
        if all_files:
            ext = os.path.splitext(safe_name)[1].strip().lower() if safe_name else ""
            ext_files = [f for f in all_files if not ext or f.lower().endswith(ext)]
            if ext_files:
                ext_files.sort(key=lambda x: os.path.getmtime(x), reverse=True)
                newest = ext_files[0]
                if time.time() - os.path.getmtime(newest) < 30.0:
                    return newest

        time.sleep(0.5)

    return None


def parse_file_content(file_path, max_chars=35000):
    """
    通用多格式本地文件解析器（仅允许读取微信接收目录或 /tmp 下的受控附件）：
    - 纯文本 / 代码（.txt / .py / .json / .csv / .md / .sh / .yaml 等）：直接读取
    - PDF 文档（.pdf）：利用 pypdf 提取分页全文
    - Excel 表格（.xlsx / .xls）：利用 openpyxl / xlrd 解析为结构化 Markdown 表格
    - Word 文档（.docx）：利用 python-docx 提取段落与表格
    """
    if not file_path or not os.path.exists(file_path):
        return f"[错误: 找不到本地文件 {file_path}]"

    allowed_roots = [
        "/home/opc/xwechat_files",
        os.path.expanduser("~/xwechat_files"),
        "/tmp",
    ]
    if not any(_is_within_dir(file_path, r) for r in allowed_roots if r):
        log_msg(f"🚨 [安全拦截] 拒绝解析非受控目录下的本地文件: {file_path}")
        return "[错误: 安全策略禁止读取微信附件目录以外的系统文件]"

    file_name = os.path.basename(file_path)
    file_ext = os.path.splitext(file_name)[1].lower()
    file_size_kb = os.path.getsize(file_path) / 1024.0

    lines_out = [f"【文件名称】: {file_name} ({file_size_kb:.1f} KB)"]

    try:
        # 1. CSV 表格解析（专精格式化为 Markdown 表格）
        if file_ext == ".csv":
            import csv
            enc = "utf-8"
            for test_enc in ["utf-8-sig", "utf-8", "gb18030", "latin1"]:
                try:
                    with open(file_path, "r", encoding=test_enc) as f:
                        f.read(2048)
                    enc = test_enc
                    break
                except UnicodeDecodeError:
                    continue
            with open(file_path, "r", encoding=enc, errors="ignore") as f:
                reader = csv.reader(f)
                rows = [r for r in reader if any(field.strip() for field in r)]
            if rows:
                lines_out.append(f"【CSV 数据表格】(共 {len(rows)} 行):")
                header = rows[0]
                lines_out.append("| " + " | ".join(header) + " |")
                lines_out.append("|" + "|".join(["---"] * len(header)) + "|")
                for row in rows[1:101]:
                    r_vals = [c.replace("\n", " ") for c in row]
                    if len(r_vals) < len(header):
                        r_vals.extend([""] * (len(header) - len(r_vals)))
                    elif len(r_vals) > len(header):
                        r_vals = r_vals[:len(header)]
                    lines_out.append("| " + " | ".join(r_vals) + " |")
                if len(rows) > 101:
                    lines_out.append(f"... (CSV 共 {len(rows)} 行，已截取前 100 行供快速分析) ...")
                return "\n".join(lines_out)

        # 2. 纯文本与代码文件
        text_exts = {
            ".txt", ".py", ".json", ".md", ".sh", ".yaml", ".yml",
            ".html", ".xml", ".log", ".js", ".ts", ".c", ".cpp", ".h",
            ".java", ".go", ".rs", ".sql", ".ini", ".conf", ".bat", ".r",
            ".css", ".env", ".toml"
        }
        if file_ext in text_exts:
            content = None
            for enc in ["utf-8", "gb18030", "latin1"]:
                try:
                    with open(file_path, "r", encoding=enc) as f:
                        content = f.read(max_chars + 1000)
                    break
                except UnicodeDecodeError:
                    continue
            if content is None:
                with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                    content = f.read(max_chars + 1000)

            if len(content) > max_chars:
                content = content[:max_chars] + f"\n... [文本过长，已截取前 {max_chars} 字符] ..."
            lines_out.append("【文件正文内容】:")
            lines_out.append(content)
            return "\n".join(lines_out)

        # 3. PDF 文档解析
        elif file_ext == ".pdf":
            import pypdf
            reader = pypdf.PdfReader(file_path)
            num_pages = len(reader.pages)
            lines_out.append(f"【PDF 总页数】: {num_pages} 页")
            extracted_text = []
            curr_len = 0
            for i, page in enumerate(reader.pages[:50]):  # 支持最多前 50 页长文/研报
                p_text = (page.extract_text() or "").strip()
                if p_text:
                    extracted_text.append(f"--- 第 {i+1} 页 ---\n{p_text}")
                    curr_len += len(p_text)
                    if curr_len >= max_chars:
                        extracted_text.append(f"\n... [PDF 内容过长，已截取前 {i+1} 页，约 {max_chars} 字符] ...")
                        break
            if not extracted_text:
                lines_out.append("【提示】: 该 PDF 文件未能提取到可读文本层，可能为纯扫描图片版 PDF。")
            else:
                lines_out.append("【PDF 提取正文内容】:\n" + "\n\n".join(extracted_text))
            return "\n".join(lines_out)

        # 4. Excel 表格解析 (.xlsx, .xls)
        elif file_ext in [".xlsx", ".xls"]:
            if file_ext == ".xlsx":
                import openpyxl
                wb = openpyxl.load_workbook(file_path, data_only=True, read_only=True)
                sheet_names = wb.sheetnames
                lines_out.append(f"【Excel 工作表列表】: {', '.join(sheet_names)}")
                for s_name in sheet_names[:5]:
                    ws = wb[s_name]
                    rows = list(ws.iter_rows(values_only=True))
                    if not rows:
                        continue
                    lines_out.append(f"\n--- 工作表: {s_name} (共 {len(rows)} 行) ---")
                    header = [str(c) if c is not None else "" for c in rows[0]]
                    lines_out.append("| " + " | ".join(header) + " |")
                    lines_out.append("|" + "|".join(["---"] * len(header)) + "|")
                    for row in rows[1:101]:  # 前 100 行
                        r_vals = [str(c).replace("\n", " ") if c is not None else "" for c in row]
                        if len(r_vals) < len(header):
                            r_vals.extend([""] * (len(header) - len(r_vals)))
                        elif len(r_vals) > len(header):
                            r_vals = r_vals[:len(header)]
                        lines_out.append("| " + " | ".join(r_vals) + " |")
                    if len(rows) > 101:
                        lines_out.append(f"... (该工作表共 {len(rows)} 行，已截取前 100 行) ...")
                wb.close()
            else:
                import xlrd
                book = xlrd.open_workbook(file_path)
                lines_out.append(f"【Excel (XLS) 工作表列表】: {', '.join(book.sheet_names())}")
                for s_idx in range(min(5, book.nsheets)):
                    sh = book.sheet_by_index(s_idx)
                    if sh.nrows == 0:
                        continue
                    lines_out.append(f"\n--- 工作表: {sh.name} (共 {sh.nrows} 行, {sh.ncols} 列) ---")
                    first_row = [str(sh.cell_value(0, c)) for c in range(sh.ncols)]
                    lines_out.append("| " + " | ".join(first_row) + " |")
                    lines_out.append("|" + "|".join(["---"] * len(first_row)) + "|")
                    for r in range(1, min(sh.nrows, 101)):
                        r_vals = [str(sh.cell_value(r, c)).replace("\n", " ") for c in range(sh.ncols)]
                        lines_out.append("| " + " | ".join(r_vals) + " |")
                    if sh.nrows > 101:
                        lines_out.append(f"... (共 {sh.nrows} 行，已截取前 100 行) ...")
            return "\n".join(lines_out)

        # 5. Word 文档解析 (.docx)
        elif file_ext == ".docx":
            import docx
            doc = docx.Document(file_path)
            lines_out.append(f"【Word 文档解析】(共 {len(doc.paragraphs)} 个段落, {len(doc.tables)} 个表格):")
            doc_content = []
            curr_len = 0
            for p in doc.paragraphs:
                p_text = p.text.strip()
                if p_text:
                    doc_content.append(p_text)
                    curr_len += len(p_text)
                    if curr_len >= max_chars:
                        doc_content.append(f"... [Word 文档过长，已截取前 {max_chars} 字符] ...")
                        break
            for t_idx, table in enumerate(doc.tables[:5]):
                t_rows = []
                for row in table.rows:
                    t_rows.append([cell.text.strip().replace("\n", " ") for cell in row.cells])
                if t_rows:
                    doc_content.append(f"\n[文档表格 {t_idx+1}]:")
                    header = t_rows[0]
                    doc_content.append("| " + " | ".join(header) + " |")
                    doc_content.append("|" + "|".join(["---"] * len(header)) + "|")
                    for r in t_rows[1:30]:
                        doc_content.append("| " + " | ".join(r) + " |")
            lines_out.append("\n".join(doc_content))
            return "\n".join(lines_out)

        else:
            return f"【文件名称】: {file_name} ({file_size_kb:.1f} KB)\n[提示: 当前暂不支持直接解析 {file_ext} 类型的二进制文件，支持的文件包括 .txt, .py, .json, .csv, .md, .pdf, .xlsx, .xls, .docx 等]"

    except Exception as e:
        return f"【文件解析异常】: 解析文件 {file_name} 失败: {e}"


def is_explicit_bot_invocation(content):
    """
    检查消息是否显式呼叫 bot（无论 @ 位于句首、句中还是句尾，或以 bot 开头）。
    【用户最高铁律】：只要显式呼叫 bot，都必须回应，禁止任何拦截、降级或过滤。
    """
    if not content:
        return False
    c = content.strip().lower()
    if re.fullmatch(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', c):
        return False

    # 1. 显式 @ 呼叫 bot: @aibot, @albot, @bot, @微信小号 等（句首、句中、句尾均可），兼容各类 unicode 空格
    if re.search(r'(?<![a-zA-Z0-9_.+-])@\s*(?:aibot|albot|bot|微信小号)(?:[\s\u2005\u00a0\u3000,，:：、?!？！]|$|[\u4e00-\u9fa5])', c):
        return True

    # 2. 句首以 bot, aibot, albot 开头 (支持后接空格、标点、全角符号、中文或直接字符)
    if re.match(r'^(?:bot|aibot|albot)(?:[\s\u2005\u00a0\u3000,，:：、?!？！]|$|[\u4e00-\u9fa5])', c):
        return True

    return False


def is_genuine_mention(content, bot_names=None):
    if not content:
        return False
    c = content.strip()
    if re.fullmatch(r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+', c):
        return False

    c_lower = c.lower()
    candidate_names = ["albot", "aibot", "bot", "小号", "机器人"]
    if bot_names:
        for bn in bot_names:
            bn_clean = bn.strip().lower().lstrip("@")
            if bn_clean and bn_clean not in candidate_names:
                candidate_names.append(bn_clean)

    # 1. 【用户铁律】：bot / @bot 开头直接绝对白名单放行！
    # 只要句子开头是呼叫 bot，绝不进入任何第三人称过滤，直接放行触发回复
    c_no_at = c_lower.lstrip("@").strip()
    for name in candidate_names:
        if c_lower.startswith(name) or c_no_at.startswith(name):
            name_len = len(name)
            rem = c_no_at[name_len:]
            if not rem or rem[0] in [",", "，", ":", "：", " ", "、", "?", "？", "！", "!", "\t"] or ord(rem[0]) > 127:
                return True

    # 2. 显式 @bot 放行（严格校验 @ 后面跟的必须是 bot 相关名称，严禁把 @其他群成员 误判为呼叫 bot）
    if re.search(r'@\s*(?:Albot|albot|bot|Bot|BOT|AIbot|aibot|微信小号|\S*bot|\S*机器人)', c):
        return True
    for name in candidate_names:
        if re.search(r'@\s*' + re.escape(name), c_lower):
            return True

    # 3. 只有非 bot 开头时，才过滤群友闲聊第三人称随口提及（如“不用加bot”、“这个bot好逗”）
    third_person_patterns = [
        r'不用加\s*bot',
        r'不用艾特\s*bot',
        r'不用@',
        r'加\s*bot',
        r'这个\s*bot',
        r'那个\s*bot',
        r'把\s*bot',
        r'看\s*bot',
        r'找\s*bot',
        r'让\s*bot',
        r'问\s*bot',
        r'跟\s*bot',
        r'和\s*bot',
        r'群里的?\s*bot',
        r'给\s*bot',
        r'有\s*bot',
        r'测试\s*bot',
        r'艾特\s*bot',
        r'谁加的\s*bot',
    ]
    for pat in third_person_patterns:
        if re.search(pat, c, re.IGNORECASE):
            return False

    if any(c_lower.endswith(name) for name in candidate_names):
        return True

    return False


def has_followup_intent(content):
    if is_trivial_or_reaction(content):
        return False
    c = content.strip()

    strong_followup_markers = [
        "那你", "那为什么", "那怎么", "那如果", "那要是", "那这个", "那那个", "那他",
        "为什么呢", "为什么会", "为什么啊", "为啥", "凭啥", "怎讲",
        "真的吗", "真的假的", "真假", "后来呢", "然后呢", "接着呢",
        "再查一下", "再查下", "重新查", "再搜一下", "再搜下",
        "详细说说", "详细讲讲", "展开说说", "展开讲讲", "具体说说", "具体讲讲", "具体是指",
        "再解释一下", "再对比一下", "有什么区别", "哪个更好", "怎么理解",
    ]
    for m in strong_followup_markers:
        if m in c:
            return True

    question_keywords = ["为什么", "怎么会", "如何理", "到底是", "具体是", "是否属实"]
    for kw in question_keywords:
        if kw in c:
            return True

    imperative_keywords = ["查一下", "搜一下", "帮我查", "帮我搜", "列出来", "总结一下", "对比一下"]
    for kw in imperative_keywords:
        if kw in c:
            return True

    if c.startswith("那") and (c.endswith("呢") or c.endswith("？") or c.endswith("?")):
        return True

    return False


def is_valid_mp_url(url: str) -> bool:
    if not url or not isinstance(url, str):
        return False
    if not url.startswith("https://mp.weixin.qq.com/s"):
        return True  # 允许普通非微信网页链接
    # 微信公众号短链：/s/<slug>，slug 通常为 15~25 位 hash 字符串，严禁 0/1/null 等占位符
    m1 = re.match(r'^https://mp\.weixin\.qq\.com/s/([a-zA-Z0-9_\-]{8,})', url)
    if m1 and m1.group(1).lower() not in ("0", "1", "null", "undefined", "test"):
        return True
    # 微信公众号全参数长链：/s?__biz=...&mid=...
    if "__biz=" in url and ("mid=" in url or "sn=" in url):
        return True
    return False


def extract_urls(text):
    if not text:
        return []
    urls = re.findall(r'https?://[^\s<>"\')]+', text)
    return [u for u in urls if is_valid_mp_url(u)]


def find_article_link_in_memory(keyword=""):
    try:
        out = subprocess.check_output(["pgrep", "-x", "wechat"], timeout=3).decode().split()
        if not out:
            return None
        pid = int(out[0])
    except Exception:
        return None

    kw = (keyword or "").strip()
    if not kw:
        return None
    kw_clean = re.sub(r'^[“"\'「\s\U0001f517]+|[”"\'」\s]+$', '', kw)
    if not kw_clean or len(kw_clean) < 2:
        return None
    if len(kw_clean) > 8:
        search_kw = kw_clean[:6]
    else:
        search_kw = kw_clean

    kw_bytes = search_kw.encode("utf-8")

    try:
        with open(f"/proc/{pid}/maps") as f:
            lines = f.readlines()
    except Exception:
        return None

    maps = []
    for line in lines:
        parts = line.split()
        if len(parts) >= 2 and "rw-p" in parts[1] and (len(parts) <= 5 or not parts[5].startswith("/usr")):
            start, end = [int(x, 16) for x in parts[0].split("-")]
            size = end - start
            if 512 * 1024 <= size <= 100 * 1024 * 1024:
                maps.append((start, end))

    maps.reverse()

    url_patterns = (
        re.compile(rb'"link"\s*:\s*"(https://mp\.weixin\.qq\.com/s[^"]+)"'),
        re.compile(rb'<url><!\[CDATA\[(https://mp\.weixin\.qq\.com/s[^\]]+)\]\]></url>'),
        re.compile(rb'https://mp\.weixin\.qq\.com/s[a-zA-Z0-9_\-\.\/\?\=\&\%]+'),
    )
    best_dist = None
    best_link = None

    try:
        with open(f"/proc/{pid}/mem", "rb", 0) as mem:
            for start, end in maps:
                try:
                    mem.seek(start)
                    chunk = mem.read(end - start)
                    search_pos = 0
                    hits = 0
                    while hits < 25:
                        pos = chunk.find(kw_bytes, search_pos)
                        if pos < 0:
                            break
                        hits += 1
                        search_pos = pos + len(kw_bytes)
                        win_start = max(0, pos - 2048)
                        win_end = min(len(chunk), pos + len(kw_bytes) + 4096)
                        window = chunk[win_start:win_end]
                        kw_rel = pos - win_start
                        for pat in url_patterns:
                            for m in pat.finditer(window):
                                raw_bytes = m.group(1) if m.lastindex else m.group(0)
                                raw_link = raw_bytes.decode("utf-8", errors="ignore").replace("&amp;", "&").rstrip("\\;&<>'\"")
                                if is_valid_mp_url(raw_link):
                                    dist = abs(m.start() - kw_rel)
                                    if best_dist is None or dist < best_dist:
                                        best_dist = dist
                                        best_link = raw_link
                    if best_link:
                        return best_link
                except Exception:
                    continue
    except Exception as e:
        log_msg(f"内存扫描链接异常: {e}")

    return best_link


def fetch_url_content(url, timeout=10, max_chars=3500):
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if safe_http_get_bytes is not None:
            raw, content_type, _ = safe_http_get_bytes(url, headers=headers, timeout=timeout, max_bytes=4 * 1024 * 1024)
        else:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content_type = resp.headers.get("Content-Type", "")
                raw = resp.read(4 * 1024 * 1024)

        charset = "utf-8"
        if "charset=" in content_type.lower():
            charset = content_type.lower().split("charset=")[-1].split(";")[0].strip()
        try:
            html_str = raw.decode(charset, errors="replace")
        except Exception:
            html_str = raw.decode("utf-8", errors="replace")

        import html as html_lib
        title_m = re.search(r'<meta property="og:title" content="(.*?)"', html_str) or re.search(r'<title[^>]*>(.*?)</title>', html_str, re.IGNORECASE | re.DOTALL)
        title = title_m.group(1).strip() if title_m else ""
        title = re.sub(r'\s+', ' ', title)

        author_m = re.search(r'<meta property="og:article:author" content="(.*?)"', html_str) or re.search(r'var nickname = "(.*?)"', html_str)
        author = author_m.group(1).strip() if author_m else ""

        # WeChat specific article body container
        if "id=\"js_content\"" in html_str:
            content_m = re.search(r'id="js_content"[^>]*>([\s\S]*?)</div>\s*<script', html_str)
            raw_content = content_m.group(1) if content_m else html_str
        else:
            raw_content = html_str

        text = re.sub(r'<!--[\s\S]*?-->', '', raw_content)
        text = re.sub(r'<(script|style|svg|noscript|header|footer|nav)[\s\S]*?</\1>', '', text, flags=re.IGNORECASE)
        text = re.sub(r'</?(?:p|div|h[1-6]|li|blockquote|tr|section|article)[^>]*>', '\n', text, flags=re.IGNORECASE)
        text = re.sub(r'<br\s*/?>', '\n', text, flags=re.IGNORECASE)
        text = re.sub(r'<[^>]+>', '', text)
        text = html_lib.unescape(text)

        lines = [line.strip() for line in text.splitlines()]
        cleaned_body = "\n".join([line for line in lines if line])

        # Extract content images from HTML
        img_tags = re.findall(r'<img[^>]+(?:src|data-src|data-original|data-actualsrc)=[\'\"]([^\'\"]+)[\'\"]', html_str, re.IGNORECASE)
        valid_images = []
        bad_keywords = ["search-btn", "logo", "gototop", "ewm", "qrcode", "avatar", "icon", "button", "banner", ".svg", "blank.gif", "spacer.gif", "border"]
        for img_src in img_tags:
            src_clean = img_src.strip()
            if not src_clean or src_clean.startswith("data:image"):
                continue
            if any(b in src_clean.lower() for b in bad_keywords):
                continue
            full_img_url = urllib.parse.urljoin(url, src_clean)
            if full_img_url not in valid_images:
                valid_images.append(full_img_url)

        try:
            if set_last_webpage_info:
                set_last_webpage_info(url, title, valid_images)
        except Exception:
            pass

        if not title and len(cleaned_body) < 120 and not valid_images:
            log_msg(f"抓取 URL 失败 ({url}): 无标题且正文过短或无效占位页面")
            return {"success": False, "url": url, "error": "Invalid or placeholder content"}

        if len(cleaned_body) > max_chars:
            cleaned_body = cleaned_body[:max_chars] + "\n...(正文较长，已截取前 3500 字)..."

        log_msg(f"抓取网页链接正文成功 ({url}): 标题='{title}', 作者='{author}', 正文长度={len(cleaned_body)}, 提取配图={len(valid_images)} 张")
        return {
            "success": True,
            "url": url,
            "title": title,
            "author": author,
            "body": cleaned_body,
            "images": valid_images
        }
    except Exception as e:
        log_msg(f"抓取 URL 失败 ({url}): {e}")
        return {"success": False, "url": url, "error": str(e)}


last_processed_ts = 0.0


def init_db():
    global last_processed_ts, last_bot_db_ts
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH, timeout=10.0)
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL;")
        cur.execute("PRAGMA synchronous=NORMAL;")
        cur.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL,
                time_str TEXT,
                sender TEXT,
                content TEXT,
                is_bot INTEGER,
                is_mentioned INTEGER,
                image_path TEXT
            )
        """)
        conn.commit()
        try:
            cur.execute("ALTER TABLE messages ADD COLUMN image_path TEXT")
            conn.commit()
        except Exception:
            pass
        cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_ts ON messages(ts)")
        conn.commit()

        # 预热本地图片持久化索引及视觉去重 dHash 指纹
        try:
            cur.execute("SELECT ts, sender, content, image_path FROM messages WHERE image_path IS NOT NULL AND image_path != '' ORDER BY id DESC LIMIT 30")
            for r_ts, r_sender, r_content, r_img_path in reversed(cur.fetchall()):
                if r_img_path and os.path.exists(r_img_path):
                    ts_f = float(r_ts)
                    recent_image_records.append({
                        "ts": ts_f,
                        "sender": r_sender,
                        "content": r_content,
                        "image_path": r_img_path,
                    })
                    try:
                        with Image.open(r_img_path) as im:
                            dh = compute_pil_dhash(im)
                        if dh is not None:
                            register_seen_image_hash(dh, r_sender, ts_f, r_img_path)
                    except Exception:
                        pass
            if recent_image_records:
                log_msg(f"已从数据库预热 {len(recent_image_records)} 条本地图片持久化记录 (视觉指纹 {len(seen_image_hashes)} 条)")
        except Exception:
            pass

        # 启动时按时间由旧到新预热最近 100 条历史消息时间戳列表与最新 bot 回复水位线
        cur.execute("SELECT ts, sender, content, is_bot FROM (SELECT id, ts, sender, content, is_bot FROM messages ORDER BY id DESC LIMIT 100) ORDER BY id ASC")
        rows = cur.fetchall()
        for r_ts, r_sender, r_content, r_is_bot in rows:
            ts_val = float(r_ts or time.time())
            if ts_val > last_processed_ts:
                last_processed_ts = ts_val
            if r_is_bot and ts_val > last_bot_db_ts:
                last_bot_db_ts = ts_val
            raw_c = re.sub(r"^\[(?:分享文章卡片|引用|附图):.*?\]\s*", "", r_content or "").strip()
            for candidate_c in (r_content, raw_c):
                if candidate_c:
                    mark_seen(r_sender, candidate_c, ts=ts_val)
        log_msg(f"已从数据库预热 {len(rows)} 条历史消息时间戳索引 (当前水位线 ts={last_processed_ts:.2f}, 最新bot回复 ts={last_bot_db_ts:.2f})")
    except Exception as e:
        log_msg(f"Init DB error: {e}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def save_msg(sender, content, is_bot=False, is_mentioned=False, msg_ts=None, image_path=None):
    global last_bot_db_ts
    content = (content or "").strip()
    if not content:
        return
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH, timeout=10.0)
        cur = conn.cursor()
        ts = float(msg_ts) if msg_ts is not None else time.time()
        if is_bot and ts > last_bot_db_ts:
            last_bot_db_ts = ts
        now_str = datetime.now(TZ_BJ).strftime("%H:%M:%S")
        cur.execute(
            "INSERT INTO messages (ts, time_str, sender, content, is_bot, is_mentioned, image_path) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ts, now_str, sender, content, 1 if is_bot else 0, 1 if is_mentioned else 0, image_path)
        )
        conn.commit()
    except Exception as e:
        log_msg(f"Save msg error: {e}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def get_recent(limit=15):
    conn = None
    try:
        conn = sqlite3.connect(DB_PATH, timeout=10.0)
        cur = conn.cursor()
        cur.execute("SELECT time_str, sender, content, is_bot, ts FROM messages ORDER BY id DESC LIMIT ?", (limit,))
        rows = cur.fetchall()
        rows.reverse()
        return [{"time": r[0], "sender": r[1], "content": r[2], "is_bot": bool(r[3]), "ts": float(r[4] or 0.0)} for r in rows]
    except Exception as e:
        log_msg(f"Get recent history error: {e}")
        return []
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def log_msg(msg):
    ts = datetime.now(TZ_BJ).strftime("%H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    with state_lock:
        recent_logs.append(line)
        if len(recent_logs) > 80:
            recent_logs.pop(0)


def load_config():
    with config_io_lock:
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log_msg(f"Config load error: {e}")
            return {}


def save_config(cfg):
    with config_io_lock:
        if atomic_write_json is not None:
            atomic_write_json(CONFIG_PATH, cfg, mode=0o600)
        else:
            fd, tmp_p = tempfile.mkstemp(prefix=".cfg_", suffix=".tmp", dir=os.path.dirname(CONFIG_PATH) or ".")
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            try:
                os.chmod(tmp_p, 0o600)
            except Exception:
                pass
            os.replace(tmp_p, CONFIG_PATH)


def ensure_processes():
    try:
        out = subprocess.check_output(["pgrep", "-f", "Xvfb :99"], timeout=5).decode().strip()
    except Exception:
        out = ""
    if not out:
        log_msg("Starting Xvfb :99...")
        with open("/tmp/xvfb.log", "a") as lf:
            subprocess.Popen(
                ["Xvfb", ":99", "-screen", "0", "1280x800x24", "-ac", "+extension", "GLX", "+render", "-noreset"],
                stdout=lf,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        time.sleep(1.5)

    try:
        out = subprocess.check_output(["pgrep", "-f", "/opt/wechat/wechat|/usr/bin/wechat"], timeout=5).decode().strip()
    except Exception:
        out = ""
    if not out:
        log_msg("Starting WeChat 4.1...")
        env = os.environ.copy()
        env["DISPLAY"] = ":99"
        env["LANG"] = "zh_CN.UTF-8"
        env["LC_ALL"] = "zh_CN.UTF-8"
        with open("/tmp/wechat.log", "a") as lf:
            subprocess.Popen(
                ["dbus-run-session", "/usr/bin/wechat"],
                env=env,
                stdout=lf,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        time.sleep(4.0)


def restart_wechat_client():
    """强制重启微信客户端进程，自愈严重的黑屏、卡死或窗口丢失。"""
    log_msg("【应急自愈】正在强制重启微信 Linux 客户端...")
    try:
        subprocess.run(["pkill", "-9", "-f", "/opt/wechat/wechat|/usr/bin/wechat"], timeout=5)
    except Exception:
        pass
    time.sleep(2.0)
    env = os.environ.copy()
    env["DISPLAY"] = ":99"
    env["LANG"] = "zh_CN.UTF-8"
    env["LC_ALL"] = "zh_CN.UTF-8"
    try:
        with open("/tmp/wechat.log", "a") as lf:
            subprocess.Popen(
                ["dbus-run-session", "/usr/bin/wechat"],
                env=env,
                stdout=lf,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
    except Exception as e:
        log_msg(f"拉起微信失败: {e}")
    time.sleep(5.0)
    log_msg("【应急自愈】微信客户端已重新拉起")


def find_wechat_windows(d):
    root = d.screen().root
    wins = []

    def walk(w):
        try:
            attrs = w.get_attributes()
            if attrs.map_state == X.IsViewable:
                cls = w.get_wm_class()
                geom = w.get_geometry()
                if cls:
                    cls_lowers = [c.lower() for c in cls]
                    # 自动关闭 WeChatAppEx 网页/小程序弹窗，并异步清理其残留渲染子进程防止内存泄漏
                    if any("wechatappex" in c for c in cls_lowers) and geom.width > 200:
                        try:
                            name = w.get_wm_name() or ""
                            log_msg(f"自动关闭微信网页/小程序弹窗并回收渲染进程: {name} (id={hex(w.id)})")
                            w.destroy()
                            d.sync()
                            subprocess.Popen(
                                ["pkill", "-f", "WeChatAppEx"],
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                            return
                        except Exception:
                            pass

                    # 自动关闭与销毁所有 XDG Desktop Portal / 文件选择器 / 外部遮挡弹窗，防止遮挡卡死
                    if any(k in c for k in ("portal", "filechooser", "file-chooser", "dialog") for c in cls_lowers):
                        try:
                            log_msg(f"【自愈守护】自动关闭并销毁遮挡的文件选择器/Portal弹窗: {cls} (id={hex(w.id)})")
                            w.destroy()
                            d.sync()
                            return
                        except Exception:
                            pass

                    # 严格判定：若非微信官方客户端进程窗口，绝不作为微信主窗口返回
                    if not any("wechat" in c for c in cls_lowers):
                        if geom.width >= 400 and geom.height >= 300:
                            try:
                                log_msg(f"【自愈守护】检测并销毁遮挡屏幕的非微信第三方弹窗: {cls} (id={hex(w.id)}, size={geom.width}x{geom.height})")
                                w.destroy()
                                d.sync()
                            except Exception:
                                pass
                        return

                    name = ""
                    if any("wechat" in c for c in cls_lowers):
                        name = w.get_wm_name() or ""
                        # 自动检测并销毁微信内部独立的图片查看器/媒体预览/编辑等遮挡弹窗 (如 813x640 窗口或非主窗口大弹窗)
                        is_main_win = (name.strip().lower() in ["wechat", "微信"])
                        if not is_main_win and ((geom.width == 813 and geom.height == 640) or (geom.width >= 400 and geom.height >= 300)):
                            try:
                                log_msg(f"【自愈守护】自动关闭微信图片/媒体预览遮挡弹窗: id={hex(w.id)}, size={geom.width}x{geom.height}")
                                w.destroy()
                                d.sync()
                                return
                            except Exception:
                                pass

                    if geom.width >= 150 and geom.height >= 150:
                        coords = root.translate_coords(w, 0, 0)
                        wins.append({
                            "win": w,
                            "id": hex(w.id),
                            "name": name,
                            "width": geom.width,
                            "height": geom.height,
                            "x": coords.x,
                            "y": coords.y,
                        })
            for c in w.query_tree().children:
                walk(c)
        except Exception:
            pass

    walk(root)
    # Prioritize official main WeChat window (name == 'WeChat' or '微信') first, then larger subwindows
    def _win_rank(item):
        n = (item["name"] or "").strip().lower()
        is_main = 1 if (n == "wechat" or n == "微信") else 0
        return (is_main, item["width"] * item["height"])
    wins.sort(key=_win_rank, reverse=True)
    return wins


def capture_screen_pil():
    d = display.Display(":99")
    try:
        root = d.screen().root
        geom = root.get_geometry()
        raw = root.get_image(0, 0, geom.width, geom.height, X.ZPixmap, 0xFFFFFFFF)
        img = Image.frombytes("RGB", (geom.width, geom.height), raw.data, "raw", "BGRX")
        wins = find_wechat_windows(d)
        return img, wins
    finally:
        d.close()


def x11_click(x, y):
    d = display.Display(":99")
    try:
        xtest.fake_input(d, X.MotionNotify, x=int(x), y=int(y))
        d.sync()
        time.sleep(0.05)
        xtest.fake_input(d, X.ButtonPress, 1)
        d.sync()
        time.sleep(0.05)
        xtest.fake_input(d, X.ButtonRelease, 1)
        d.sync()
    finally:
        d.close()


def check_and_dismiss_logout_modal(img=None):
    """
    检测并自动解除微信退出登录模态弹窗或残留的全屏大图查看器：
    1. 通过 X11 窗口检测退出登录确认弹窗 (180 < width < 450, 100 < height < 300)；
       若检测到，根据弹窗实际几何坐标精准点击【取消】按钮 (cx, cy) 予以关闭。
       【核心铁律】：绝不发送 Escape 键！在 WeChat 4.x Linux 中，按 Escape 会触发退出登录或重新打开确认弹窗。
    2. 检测是否存在残留全屏图片查看器或遮挡窗口 (width > 1000, height > 600, 非主窗口)，
       执行关闭与强制销毁，杜绝死循环卡死。
    """
    try:
        d = display.Display(":99")
        try:
            root = d.screen().root
            # 先扫描所有 viewable 的顶层窗口，查杀 portal / filechooser 残留
            for c in root.query_tree().children:
                try:
                    attrs = c.get_attributes()
                    if attrs.map_state == X.IsViewable:
                        cls = c.get_wm_class()
                        if cls:
                            cls_str = " ".join(cls).lower()
                            if any(k in cls_str for k in ("portal", "filechooser", "file-chooser")):
                                log_msg(f"【自愈守护】check_and_dismiss 自动销毁文件选择器/Portal弹窗: {cls} (id={hex(c.id)})")
                                c.destroy()
                                d.sync()
                except Exception:
                    pass

            wins = find_wechat_windows(d)
            main_id = wins[0]["id"] if wins else None
            modal_win = None
            viewer_win = None
            for w in wins:
                if 180 < w["width"] < 450 and 100 < w["height"] < 300:
                    modal_win = w
                    break
                elif w["id"] != main_id and w["width"] >= 420 and w["height"] >= 420 and (w["name"] or "").strip().lower() not in ("wechat", "微信"):
                    viewer_win = w
                    break

            if modal_win:
                cx = modal_win["x"] + int(modal_win["width"] * 0.71)
                cy = modal_win["y"] + int(modal_win["height"] * 0.75)
                log_msg(f"⚠️ 自动检测到微信退出登录确认模态弹窗 (id={modal_win['id']}, pos={modal_win['x']},{modal_win['y']}, size={modal_win['width']}x{modal_win['height']})，正在点击【取消】({cx}, {cy})...")
                xtest.fake_input(d, X.MotionNotify, x=cx, y=cy)
                d.sync()
                time.sleep(0.08)
                xtest.fake_input(d, X.ButtonPress, 1)
                d.sync()
                time.sleep(0.12)
                xtest.fake_input(d, X.ButtonRelease, 1)
                d.sync()
                time.sleep(0.25)

                remaining = [w for w in find_wechat_windows(d) if 180 < w["width"] < 450 and 100 < w["height"] < 300]
                if not remaining:
                    log_msg("✅ 微信退出登录模态弹窗已点击【取消】顺利关闭！")
                else:
                    log_msg(f"⚠️ 点击取消后弹窗仍存在: {remaining[0]['id']}，强制销毁...")
                    try:
                        modal_win["win"].destroy()
                        d.sync()
                    except Exception:
                        pass
                return True

            if viewer_win:
                close_x = viewer_win["x"] + viewer_win["width"] - 25
                close_y = viewer_win["y"] + 20
                log_msg(f"⚠️ 自动检测到微信大图查看器残留窗口 (id={viewer_win['id']})，正在关闭并强制销毁 ({close_x}, {close_y})...")
                xtest.fake_input(d, X.MotionNotify, x=close_x, y=close_y)
                d.sync()
                time.sleep(0.05)
                xtest.fake_input(d, X.ButtonPress, 1)
                d.sync()
                time.sleep(0.05)
                xtest.fake_input(d, X.ButtonRelease, 1)
                d.sync()
                time.sleep(0.1)
                try:
                    viewer_win["win"].destroy()
                    d.sync()
                except Exception:
                    pass
                time.sleep(0.15)
                return True
        finally:
            d.close()
    except Exception as e:
        log_msg(f"模态检测异常: {e}")
    return False


def recover_wechat_ui_state():
    """
    微信 UI 排错与防卡顿自愈机制：
    1. 检查并关闭微信退出登录确认模态弹窗（点击取消，严禁发送 Escape）
    2. 关闭所有残留的非主窗口（如 WeChatAppEx 网页、弹窗、图片浏览、Portal/文件选择器等）
    3. 点击主聊天窗口输入框以重新获取焦点
    4. 清空输入框内残留的异常或半截输入 (Ctrl+A -> Backspace)
    """
    try:
        check_and_dismiss_logout_modal()
        d = display.Display(":99")
        try:
            root = d.screen().root
            # 1. 查找并销毁所有可能遮挡的 WeChatAppEx / portal / 文件选择器 / 辅助遮挡窗口
            for c in root.query_tree().children:
                try:
                    attrs = c.get_attributes()
                    if attrs.map_state != X.IsViewable:
                        continue
                    cls = c.get_wm_class()
                    if cls:
                        cls_str = " ".join(cls).lower()
                        name = (c.get_wm_name() or "").strip().lower()
                        is_main = (any("wechat" in x for x in cls) and name in ("wechat", "微信"))
                        if not is_main:
                            if any(k in cls_str for k in ("wechatappex", "portal", "filechooser", "file-chooser", "dialog")) or not any("wechat" in x for x in cls):
                                log_msg(f"排错自愈: 关闭残留/遮挡窗口 {hex(c.id)} (class={cls}, name={name})")
                                c.destroy()
                                d.sync()
                except Exception:
                    pass

            # 2. 检查微信可见主窗口，若未发现则尝试唤醒与重映射被最小化/隐藏的 WeChat 窗口
            wins = find_wechat_windows(d)
            if not wins:
                for c in root.query_tree().children:
                    try:
                        cls = c.get_wm_class()
                        if cls and any("wechat" in x.lower() for x in cls):
                            c.map()
                            c.configure(stack_mode=X.Above)
                            d.sync()
                            time.sleep(0.1)
                    except Exception:
                        pass
                wins = find_wechat_windows(d)

            # 3. 校正微信主窗口几何尺寸并聚焦输入框
            if wins:
                main_w = wins[0]
                if main_w["x"] < 0 or main_w["y"] < 0 or main_w["width"] < 600 or main_w["height"] < 450:
                    try:
                        main_w["win"].configure(x=181, y=67, width=917, height=667)
                        d.sync()
                        time.sleep(0.1)
                    except Exception:
                        pass

                click_x = main_w["x"] + int(main_w["width"] * 0.65)
                click_y = main_w["y"] + main_w["height"] - 75
                xtest.fake_input(d, X.MotionNotify, x=click_x, y=click_y)
                xtest.fake_input(d, X.ButtonPress, 1)
                xtest.fake_input(d, X.ButtonRelease, 1)
                d.sync()
                time.sleep(0.05)

                ctrl_kc = d.keysym_to_keycode(XK.XK_Control_L)
                a_kc = d.keysym_to_keycode(XK.XK_a)
                bs_kc = d.keysym_to_keycode(XK.XK_BackSpace)
                xtest.fake_input(d, X.KeyPress, ctrl_kc)
                xtest.fake_input(d, X.KeyPress, a_kc)
                xtest.fake_input(d, X.KeyRelease, a_kc)
                xtest.fake_input(d, X.KeyRelease, ctrl_kc)
                d.sync()
                time.sleep(0.03)
                xtest.fake_input(d, X.KeyPress, bs_kc)
                xtest.fake_input(d, X.KeyRelease, bs_kc)
                d.sync()

            # 4. 清理可能残留的后台悬挂 xclip 进程
            try:
                subprocess.run(["pkill", "-f", "xclip"], stderr=subprocess.DEVNULL, timeout=2)
            except Exception:
                pass
        finally:
            d.close()
        log_msg("已完成微信 UI 状态排错与自愈重置")
    except Exception as e:
        log_msg(f"微信 UI 自愈重置异常: {e}")


def x11_send_text(text):
    global last_send_ts, last_reply_text
    check_and_dismiss_logout_modal()
    text = clean_bot_reply(text).strip()
    if not text:
        return False, "Empty text"

    _, wins = capture_screen_pil()
    if not wins:
        return False, "WeChat window not found"
    main_w = wins[0]
    if main_w["width"] < 500:
        return False, "WeChat not logged in yet"

    env = os.environ.copy()
    env["DISPLAY"] = ":99"
    try:
        p = subprocess.Popen(
            ["/usr/local/bin/xclip", "-selection", "clipboard", "-i"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        p.communicate(input=text.encode("utf-8"), timeout=2)
    except Exception as ce:
        log_msg(f"xclip 加载文本到剪贴板异常: {ce}")

    click_x = main_w["x"] + int(main_w["width"] * 0.65)
    click_y = main_w["y"] + main_w["height"] - 75
    x11_click(click_x, click_y)
    time.sleep(0.18)

    d = display.Display(":99")
    try:
        ctrl_kc = d.keysym_to_keycode(XK.XK_Control_L)
        a_kc = d.keysym_to_keycode(XK.XK_a)
        bs_kc = d.keysym_to_keycode(XK.XK_BackSpace)
        v_kc = d.keysym_to_keycode(XK.XK_v)
        ret_kc = d.keysym_to_keycode(XK.XK_Return)

        # 清理输入框可能残留的历史输入
        xtest.fake_input(d, X.KeyPress, ctrl_kc)
        xtest.fake_input(d, X.KeyPress, a_kc)
        xtest.fake_input(d, X.KeyRelease, a_kc)
        xtest.fake_input(d, X.KeyRelease, ctrl_kc)
        d.sync()
        time.sleep(0.05)
        xtest.fake_input(d, X.KeyPress, bs_kc)
        xtest.fake_input(d, X.KeyRelease, bs_kc)
        d.sync()
        time.sleep(0.08)

        # 粘贴并回车发送
        xtest.fake_input(d, X.KeyPress, ctrl_kc)
        xtest.fake_input(d, X.KeyPress, v_kc)
        xtest.fake_input(d, X.KeyRelease, v_kc)
        xtest.fake_input(d, X.KeyRelease, ctrl_kc)
        d.sync()
        time.sleep(0.25)

        xtest.fake_input(d, X.KeyPress, ret_kc)
        xtest.fake_input(d, X.KeyRelease, ret_kc)
        d.sync()
    finally:
        for ks in [XK.XK_Control_L, XK.XK_Control_R, XK.XK_Alt_L, XK.XK_Shift_L]:
            try:
                kc = d.keysym_to_keycode(ks)
                xtest.fake_input(d, X.KeyRelease, kc)
            except Exception:
                pass
        d.sync()
        d.close()

    last_send_ts = time.time()
    last_reply_text = text
    log_msg(f"已发送群聊回复: {text}")
    return True, "OK"


def x11_send_image(image_path_or_url):
    """Send an image to WeChat chat via X11 clipboard."""
    global last_send_ts
    if not image_path_or_url:
        return False, "Empty image path"

    local_path = image_path_or_url
    if image_path_or_url.startswith("http://") or image_path_or_url.startswith("https://"):
        local_raw = f"/tmp/wechat_dl_raw_{os.getpid()}_{int(time.time()*1000)}"
        try:
            if safe_http_get_bytes is not None:
                data, _, _ = safe_http_get_bytes(image_path_or_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15, max_bytes=12 * 1024 * 1024)
            else:
                req = urllib.request.Request(image_path_or_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    data = r.read(12 * 1024 * 1024)
            local_path = "/tmp/wechat_dl.png"
            with open(local_raw, "wb") as f:
                f.write(data)
            Image.open(local_raw).convert("RGB").save(local_path, "PNG")
        except Exception as e:
            log_msg(f"下载待发送图片失败: {e}")
            return False, str(e)
        finally:
            if os.path.exists(local_raw):
                try:
                    os.remove(local_raw)
                except Exception:
                    pass

    if not os.path.exists(local_path):
        log_msg(f"待发送图片文件不存在: {local_path}")
        return False, "File not found"

    _, wins = capture_screen_pil()
    if not wins:
        log_msg("发送图片失败: 未找到微信窗口")
        return False, "WeChat window not found"
    main_w = wins[0]
    if main_w["width"] < 500:
        log_msg("发送图片失败: 微信未登录")
        return False, "WeChat not logged in yet"

    sent_dhash = None
    try:
        with Image.open(local_path) as sent_im:
            sent_dhash = compute_pil_dhash(sent_im)
        if sent_dhash is not None:
            register_seen_image_hash(sent_dhash, "bot", time.time(), local_path)
    except Exception:
        sent_dhash = None

    env = os.environ.copy()
    env["DISPLAY"] = ":99"
    xclip_bin = "/usr/local/bin/xclip" if os.path.exists("/usr/local/bin/xclip") else "xclip"
    try:
        p = subprocess.Popen(
            [xclip_bin, "-selection", "clipboard", "-t", "image/png", "-i", local_path],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=p.wait, daemon=True).start()
        time.sleep(0.2)
    except Exception as e:
        log_msg(f"xclip 加载图片到剪贴板失败: {e}")
        return False, str(e)

    click_x = main_w["x"] + int(main_w["width"] * 0.65)
    click_y = main_w["y"] + main_w["height"] - 75
    x11_click(click_x, click_y)
    time.sleep(0.2)

    d = display.Display(":99")
    try:
        ctrl_kc = d.keysym_to_keycode(XK.XK_Control_L)
        v_kc = d.keysym_to_keycode(XK.XK_v)
        ret_kc = d.keysym_to_keycode(XK.XK_Return)

        xtest.fake_input(d, X.KeyPress, ctrl_kc)
        xtest.fake_input(d, X.KeyPress, v_kc)
        xtest.fake_input(d, X.KeyRelease, v_kc)
        xtest.fake_input(d, X.KeyRelease, ctrl_kc)
        d.sync()
        time.sleep(0.6)

        xtest.fake_input(d, X.KeyPress, ret_kc)
        xtest.fake_input(d, X.KeyRelease, ret_kc)
        d.sync()
        time.sleep(0.4)
    finally:
        d.close()

    last_send_ts = time.time()
    if sent_dhash is not None:
        register_seen_image_hash(sent_dhash, "bot", last_send_ts, local_path)
    log_msg(f"已向微信发送图片: {local_path}")
    return True, "OK"


# Register image sender hook for plugins
if register_image_sender:
    register_image_sender(x11_send_image)


def capture_hd_image_from_viewer(screen_pos, save_path: str) -> bool:
    """
    按需高分辨率预览图提取（仅在群友显式要求读图且气泡缩略图尺寸偏小时在消费者线程受控执行）：
    点击图片气泡打开微信内置预览窗口，截取高清原图区域后，在 finally 中立即销毁预览窗（严禁按 Escape）。
    """
    if not screen_pos or len(screen_pos) != 2 or not save_path:
        return False
    _, wins_before = capture_screen_pil()
    if not wins_before:
        return False
    main_w = wins_before[0]
    cx, cy = int(screen_pos[0]), int(screen_pos[1])
    if not (
        main_w["x"] + int(main_w["width"] * 0.30) <= cx <= main_w["x"] + main_w["width"] - 20
        and main_w["y"] + 55 <= cy <= main_w["y"] + main_w["height"] - 130
    ):
        return False

    orig_area = 0
    if os.path.exists(save_path):
        try:
            with Image.open(save_path) as old_im:
                orig_area = old_im.width * old_im.height
        except Exception:
            orig_area = 0

    before_ids = {w["id"] for w in wins_before}
    upgraded = False
    try:
        x11_click(cx, cy)
        viewer_w = None
        for _ in range(4):
            time.sleep(0.22)
            d_chk = display.Display(":99")
            try:
                cur_wins = find_wechat_windows(d_chk)
            finally:
                d_chk.close()
            for w_cand in cur_wins:
                if w_cand["id"] not in before_ids and w_cand["width"] >= 320 and w_cand["height"] >= 320:
                    viewer_w = w_cand
                    break
            if viewer_w:
                break

        if viewer_w:
            time.sleep(0.25)
            full_screen, _ = capture_screen_pil()
            vx1 = max(0, viewer_w["x"] + 6)
            vy1 = max(0, viewer_w["y"] + 38)
            vx2 = min(full_screen.width, viewer_w["x"] + viewer_w["width"] - 6)
            vy2 = min(full_screen.height, viewer_w["y"] + viewer_w["height"] - 48)
            if vx2 - vx1 >= 180 and vy2 - vy1 >= 180:
                hd_crop = full_screen.crop((vx1, vy1, vx2, vy2))
                l_stat = ImageStat.Stat(hd_crop.convert("L"))
                if l_stat.stddev[0] > 8.0 and (hd_crop.width * hd_crop.height > max(orig_area * 1.35, 35000)):
                    hd_crop.save(save_path, format="PNG")
                    try:
                        shutil.copyfile(save_path, "/tmp/wechat_last_photo.png")
                    except Exception:
                        pass
                    log_msg(f"🔍【高清读图增强】已从预览窗安全提取高分辨率截图: {hd_crop.width}x{hd_crop.height} -> {save_path}")
                    upgraded = True
    except Exception as ve:
        log_msg(f"按需提取高清预览窗异常: {ve}")
    finally:
        try:
            d_close = display.Display(":99")
            try:
                for w_rem in find_wechat_windows(d_close):
                    if w_rem["id"] != main_w["id"] and (w_rem["id"] not in before_ids or (w_rem["width"] >= 320 and w_rem["height"] >= 320)):
                        if not (180 < w_rem["width"] < 450 and 100 < w_rem["height"] < 300):
                            close_x = w_rem["x"] + w_rem["width"] - 22
                            close_y = w_rem["y"] + 18
                            xtest.fake_input(d_close, X.MotionNotify, x=close_x, y=close_y)
                            d_close.sync()
                            time.sleep(0.03)
                            xtest.fake_input(d_close, X.ButtonPress, 1)
                            xtest.fake_input(d_close, X.ButtonRelease, 1)
                            d_close.sync()
                            time.sleep(0.06)
                            try:
                                w_rem["win"].destroy()
                                d_close.sync()
                            except Exception:
                                pass
            finally:
                d_close.close()
            check_and_dismiss_logout_modal()
        except Exception:
            pass
    return upgraded


def save_incoming_image(sender, img_info, chat_img, msg_ts=None):
    """
    当接收到图片时，即刻将高清图片切片保存到本地磁盘，并返回本地路径。
    持久化命名: data/images/img_{int(ts)}_{clean_sender}.png
    采用纯内存/视觉切片落盘，零鼠标点击，杜绝触发微信图片查看器遮挡。
    """
    if sender in ["我们自己", "bot", "AIbot", "Albot", "aibot"] or is_unknown_placeholder_sender(sender):
        return None
    ts = float(msg_ts) if msg_ts is not None else time.time()
    s_clean = re.sub(r'[^\w\u4e00-\u9fa5]', '_', str(sender or "user"))[:20].strip('_') or "user"
    local_path = os.path.join(IMAGES_DIR, f"img_{int(ts)}_{s_clean}.png")

    if img_info.get("is_thumbnail"):
        log_msg("【图片过滤】跳过引用微缩缩略图落盘，避免污染覆盖原图")
        return None
    if img_info.get("_crop_box"):
        cb = tuple(img_info["_crop_box"])
        if (cb[2] - cb[0] < 70) or (cb[3] - cb[1] < 70):
            log_msg(f"【图片过滤】尺寸过小 ({(cb[2]-cb[0])}x{(cb[3]-cb[1])} < 70x70)，判定为引用微缩图或图标，忽略落盘")
            return None

    saved = False
    try:
        if img_info.get("_img_bytes"):
            with open(local_path, "wb") as f:
                f.write(img_info["_img_bytes"])
            saved = True
        elif img_info.get("_crop_box") and chat_img:
            cb = tuple(img_info["_crop_box"])
            chat_img.crop(cb).save(local_path, format="PNG")
            saved = True
        if saved:
            log_msg(f"【本地图片持久化】气泡切片落盘成功: {local_path} ({os.path.getsize(local_path)} 字节)")
    except Exception as ce:
        log_msg(f"切片落盘异常: {ce}")

    if saved and os.path.exists(local_path):
        try:
            shutil.copyfile(local_path, "/tmp/wechat_last_photo.png")
        except Exception:
            pass
        dhash = img_info.get("_dhash")
        if dhash is None:
            try:
                with Image.open(local_path) as im:
                    dhash = compute_pil_dhash(im)
                if dhash is not None:
                    img_info["_dhash"] = dhash
            except Exception:
                pass
        register_seen_image_hash(dhash, sender, ts, local_path)
        record = {
            "ts": ts,
            "sender": sender,
            "image_path": local_path,
            "image_type": img_info.get("image_type", "图片"),
            "ocr_and_detail": img_info.get("ocr_and_detail", ""),
            "_screen_pos": img_info.get("_screen_pos"),
        }
        recent_image_records.append(record)
        return local_path
    return None


def find_image_for_query(query_text="", quote_info=None, session_key="", max_age_sec=3600, asker=""):
    """
    根据微信‘引用’、同人连发（先图后文）或语义提问精准溯源本地图片记录：
    1. 引用溯源：若引用了某人且引用内容包含 [图片] 或截图，精准对齐该人发送的历史本地图片
    1.5 同发送者连发自动对齐：微信无法在图片气泡内直接 @bot，用户常先发一张截图紧接着发 ‘@Albot 分析这个股票的异动’/‘帮我看看’（不含‘图’字）！
    2. 语义问图：若提问显式涉及读图、看图、分析图，优先对齐提问者本人近期发图，再对齐会话最近实质图片
    （若用户是在要求本机绘制/生成金融价格走势图，直接返回 None，严禁误绑群聊旧图片！）
    """
    if FinancialChartPlugin and FinancialChartPlugin.is_chart_generation_request(query_text or ""):
        return None

    now = time.time()
    c = (query_text or "").lower()
    clean_q = strip_bot_mentions(query_text or "").strip()

    def _is_sticker(r):
        return ("表情" in str(r.get("image_type", ""))) or ("表情包" in str(r.get("ocr_and_detail", "")))

    # 1. 微信引用优先精准匹配
    if quote_info and quote_info.get("has_quote"):
        q_sender = str(quote_info.get("quoted_sender", "")).strip()
        q_content = str(quote_info.get("quoted_content", "")).lower()
        # 若引用内容为文章卡片/链接，绝不误认为图片引用！
        if any(kw in q_content for kw in ["🔗", "《", "http", "mp.weixin.qq.com", "分享文章卡片"]):
            return None
        is_quote_img = any(kw in q_content for kw in ["[图片]", "照片", "截图", "chart", "image"]) or not q_content
        if is_quote_img:
            for rec in reversed(recent_image_records):
                if now - rec["ts"] > max_age_sec:
                    break
                rec_sender = rec.get("sender", "")
                if not q_sender or q_sender in rec_sender or rec_sender in q_sender:
                    if os.path.exists(rec["image_path"]):
                        log_msg(f"【本地图片精准引用命中】对齐引用 [{q_sender}: {q_content[:20]}] -> 本地图片: {rec['image_path']}")
                        return rec

    asker_norm = normalize_dedup_sender(asker) if asker and not is_unknown_placeholder_sender(asker) else ""

    # 1.5 同发送者紧邻连发（<= 120秒内刚发完实质截图，紧接着发‘@Albot 分析这个股票的异动’/‘这是啥’/‘翻译一下’等不含‘图’字的追问）
    if asker_norm and not (quote_info and quote_info.get("has_quote")):
        non_img_gen_kws = ["画一张", "画个", "生成一张", "搜一张", "找一张", "壁纸", "http://", "https://", "《"]
        strong_deictic_cues = [
            "这个", "这张", "这只", "这支", "这道", "这题", "上面", "刚才", "翻译", "识别", "提取", "报错", "这是啥", "这是什么",
        ]
        immediate_burst_cues = [
            "分析", "异动", "看看", "看下", "解释", "怎么回事", "怎么看", "是啥", "是什么", "真的假的", "真假", "评价", "算一下",
        ]
        has_strong_deictic = (len(clean_q) == 0) or any(dc in clean_q for dc in strong_deictic_cues)
        has_burst_cue = len(clean_q) <= 18 and any(bc in clean_q for bc in immediate_burst_cues)
        if not any(nk in c for nk in non_img_gen_kws) and (has_strong_deictic or has_burst_cue):
            max_split_age = 120 if has_strong_deictic else 15
            for rec in reversed(recent_image_records):
                if now - rec["ts"] > max_split_age:
                    break
                rec_sender = str(rec.get("sender", ""))
                rec_norm = normalize_dedup_sender(rec_sender)
                if rec_norm and (rec_norm == asker_norm or asker_norm in rec_norm or rec_norm in asker_norm):
                    if not _is_sticker(rec) and os.path.exists(rec["image_path"]):
                        log_msg(f"【同人先图后文连发命中】对齐 {rec_sender} {int(now - rec['ts'])}s 前刚发的图片 -> {rec['image_path']}")
                        return rec

    # 2. 语义问图匹配最近本地图片（必须显式指向已上传图片，严禁裸词‘走势图’/‘图片’劫持生图与制图请求）
    img_kws = [
        "看图", "读图", "这张图", "这个图", "这张照片", "这个照片", "新闻图",
        "上面这个图", "上面这张图", "看下这个图", "看下这张图", "我的这个图", "我的这张图",
        "图里", "图上", "截图中", "截图里", "照片里", "图片里", "图中的", "图片内容", "图上的字",
        "这张走势图", "这个走势图", "这张k线图", "这个k线图",
    ]
    if any(kw in c for kw in img_kws):
        # 2a. 优先匹配提问者本人 180 秒内发出的图片（防止同批次排序或群友表情包截胡）
        if asker_norm:
            for rec in reversed(recent_image_records):
                if now - rec["ts"] > 180:
                    break
                rec_sender = str(rec.get("sender", ""))
                rec_norm = normalize_dedup_sender(rec_sender)
                if rec_norm and (rec_norm == asker_norm or asker_norm in rec_norm or rec_norm in asker_norm):
                    if os.path.exists(rec["image_path"]):
                        log_msg(f"【本地图片提问者优先命中】对齐提问 '{c[:20]}' -> 提问者近期图片: {rec['image_path']} (来自: {rec_sender})")
                        return rec

        # 2b. 回退至会话最近 10 分钟内有效图片（非问表情时优先于群友插发的表情包选择实质图片）
        recent_limit = min(max_age_sec, 600)
        candidates = []
        for rec in reversed(recent_image_records):
            if now - rec["ts"] > recent_limit:
                break
            if os.path.exists(rec["image_path"]):
                candidates.append(rec)

        if candidates:
            newest = candidates[0]
            if "表情" not in c and _is_sticker(newest):
                for cand in candidates[1:]:
                    if newest["ts"] - cand["ts"] > 180:
                        break
                    if not _is_sticker(cand):
                        log_msg(f"【本地图片语义问图命中】对齐提问 '{c[:20]}' -> 跳过表情包命中近期实质图: {cand['image_path']} (来自: {cand['sender']})")
                        return cand

            log_msg(f"【本地图片语义问图命中】对齐提问 '{c[:20]}' -> 会话最新本地图片: {newest['image_path']} (来自: {newest['sender']})")
            return newest

    return None


def cleanup_old_images(max_days=7):
    try:
        now = time.time()
        max_age = max_days * 86400
        if os.path.exists(IMAGES_DIR):
            for fname in os.listdir(IMAGES_DIR):
                fpath = os.path.join(IMAGES_DIR, fname)
                if os.path.isfile(fpath) and (now - os.path.getmtime(fpath) > max_age):
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass
        # 同时清理 /tmp 下超过 24 小时的临时生图/搜图/制图缓存文件，防止磁盘膨胀
        if os.path.isdir("/tmp"):
            for fn in os.listdir("/tmp"):
                if fn.startswith(("wechat_ai_gen_", "wechat_search_", "wechat_wp_")) and fn.endswith(".png"):
                    fp = os.path.join("/tmp", fn)
                    if os.path.isfile(fp) and (now - os.path.getmtime(fp) > 86400):
                        try:
                            os.remove(fp)
                        except Exception:
                            pass
    except Exception as e:
        log_msg(f"清理旧图片异常: {e}")


def call_routed_llm(provider: str, model_name: str, messages: list, tools: list = None, timeout: int = 65, temperature: float = None, reasoning_effort: str = None, response_format: dict = None):
    """
    通用多模型分流调用引擎，统一调度 OpenAI, Kimi 与 Gemini 三大服务商，原生支持 temperature, reasoning_effort 与 response_format。
    """
    cfg = load_config()
    if provider == "kimi":
        api_key = cfg.get("kimi_api_key") or cfg.get("api_key", "")
        base_url = cfg.get("kimi_base_url", "https://api.kimi.com/coding/v1/chat/completions")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "KimiCLI/0.77",
        }
    elif provider in ("openai", "gpt"):
        openai_keys = get_active_openai_keys()
        if not openai_keys:
            raise RuntimeError("OpenAI API Key 池当前无可用 Key（全部耗尽或处于冷却期）")
        api_key = openai_keys[0]
        base_url = cfg.get("openai_base_url", "https://api.openai.com/v1/chat/completions")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
    else:  # gemini
        api_key = cfg.get("gemini_api_key") or cfg.get("api_key", "")
        base_url = cfg.get("gemini_base_url") or cfg.get("base_url", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }

    payload = {
        "model": model_name,
        "messages": messages,
    }

    if provider == "kimi":
        # Note: Kimi Coding API (kimi-for-coding-highspeed) strictly only supports temperature=1,
        # passing other values returns HTTP 400: 'invalid temperature: only 1 is allowed for this model'.
        # Disable internal thinking/CoT to prevent raw English/Chinese reasoning from leaking into content and cut latency by 50%.
        payload["thinking"] = {"type": "disabled"}
    elif provider in ("openai", "gpt"):
        is_fixed_temp_model = any(model_name.lower().startswith(p) for p in ["gpt-6", "o1", "o3", "o4"])
        # OpenAI gpt-6.1-sol / gpt-6 models do not support function tools with reasoning_effort in /v1/chat/completions;
        # transparently route tool-enabled requests through /v1/responses and normalize back to chat.completions format.
        if tools and is_fixed_temp_model:
            resp_url = re.sub(r'/chat/completions/?$', '/responses', base_url)
            if resp_url == base_url:
                resp_url = "https://api.openai.com/v1/responses"
            resp_tools = []
            for t in tools:
                if t.get("type") == "function" and "function" in t:
                    fn = t["function"]
                    resp_tools.append({
                        "type": "function",
                        "name": fn.get("name"),
                        "description": fn.get("description", ""),
                        "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
                    })
                else:
                    resp_tools.append(t)
            resp_input = []
            for m in messages:
                role = m.get("role", "user")
                m_content = m.get("content", "")
                if isinstance(m_content, list):
                    new_c = []
                    for part in m_content:
                        if part.get("type") == "text":
                            new_c.append({"type": "input_text", "text": part.get("text", "")})
                        elif part.get("type") == "image_url":
                            img_url = part.get("image_url", {}).get("url", "")
                            if img_url:
                                new_c.append({"type": "input_image", "image_url": img_url})
                    resp_input.append({"role": role, "content": new_c})
                else:
                    resp_input.append({"role": role, "content": str(m_content)})
            eff = reasoning_effort if reasoning_effort in ("low", "medium", "high", "xhigh") else "low"
            resp_payload = {
                "model": model_name,
                "input": resp_input,
                "tools": resp_tools,
                "reasoning": {"effort": eff},
            }
            raw_res = None
            last_oai_err = None
            for k_idx, cur_oai_key in enumerate(openai_keys):
                cur_headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {cur_oai_key}",
                }
                req = urllib.request.Request(
                    resp_url,
                    data=json.dumps(resp_payload).encode("utf-8"),
                    headers=cur_headers,
                )
                try:
                    with urllib.request.urlopen(req, timeout=timeout) as r:
                        raw_res = json.loads(r.read().decode("utf-8"))
                    break
                except urllib.error.HTTPError as he:
                    err_body = ""
                    try:
                        err_body = he.read().decode("utf-8", "ignore")
                    except Exception:
                        pass
                    err_kind = handle_openai_http_error(cur_oai_key, he.code, err_body)
                    last_oai_err = RuntimeError(f"OpenAI HTTP {he.code} ({mask_openai_key(cur_oai_key)}): {err_body[:240]}")
                    if err_kind in ("quota_exhausted", "rate_limited") and (k_idx + 1) < len(openai_keys):
                        log_msg(f"【OpenAI Key池切换】{mask_openai_key(cur_oai_key)} 触发 {err_kind}，立即无缝切至下一把 Key ({mask_openai_key(openai_keys[k_idx+1])}) 重试 /v1/responses...")
                        continue
                    raise last_oai_err
            if raw_res is None and last_oai_err is not None:
                raise last_oai_err
            tool_calls = []
            text_parts = []
            for item in raw_res.get("output", []):
                itype = item.get("type")
                if itype == "function_call":
                    tool_calls.append({
                        "id": item.get("call_id") or item.get("id", "call_1"),
                        "type": "function",
                        "function": {
                            "name": item.get("name", ""),
                            "arguments": item.get("arguments", "{}"),
                        }
                    })
                elif itype == "message":
                    for c_item in item.get("content", []):
                        if c_item.get("type") in ("output_text", "text"):
                            text_parts.append(c_item.get("text", ""))
            final_text = "\n".join(t for t in text_parts if t).strip()
            if tool_calls:
                return {
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": final_text or None,
                            "tool_calls": tool_calls,
                        }
                    }]
                }
            return {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": final_text,
                    }
                }]
            }

        if not is_fixed_temp_model:
            target_temp = temperature if temperature is not None else cfg.get("temperature", 0.75)
            try:
                payload["temperature"] = float(target_temp)
            except (ValueError, TypeError):
                payload["temperature"] = 0.75
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        elif is_fixed_temp_model:
            payload["reasoning_effort"] = "low"
        if response_format:
            payload["response_format"] = response_format
    else:
        target_temp = temperature if temperature is not None else cfg.get("temperature", 0.75)
        try:
            payload["temperature"] = float(target_temp)
        except (ValueError, TypeError):
            payload["temperature"] = 0.75
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        if response_format:
            payload["response_format"] = response_format

    if tools:
        payload["tools"] = tools

    if provider in ("openai", "gpt"):
        last_oai_err = None
        for k_idx, cur_oai_key in enumerate(openai_keys):
            cur_headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {cur_oai_key}",
            }
            req = urllib.request.Request(
                base_url,
                data=json.dumps(payload).encode("utf-8"),
                headers=cur_headers,
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read().decode("utf-8"))
            except urllib.error.HTTPError as he:
                err_body = ""
                try:
                    err_body = he.read().decode("utf-8", "ignore")
                except Exception:
                    pass
                err_kind = handle_openai_http_error(cur_oai_key, he.code, err_body)
                last_oai_err = RuntimeError(f"OpenAI HTTP {he.code} ({mask_openai_key(cur_oai_key)}): {err_body[:240]}")
                if err_kind in ("quota_exhausted", "rate_limited") and (k_idx + 1) < len(openai_keys):
                    log_msg(f"【OpenAI Key池切换】{mask_openai_key(cur_oai_key)} 触发 {err_kind}，立即无缝切至下一把 Key ({mask_openai_key(openai_keys[k_idx+1])}) 重试...")
                    continue
                raise last_oai_err
        if last_oai_err is not None:
            raise last_oai_err

    req = urllib.request.Request(
        base_url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class TaskModelRouter:
    """
    智能多模型分流路由引擎
    1. Gemini 3.1 Flash Lite (gemini-3.1-flash-lite): X11 微信窗口后台截屏视觉 OCR 感知、消息边界与多模态元素精准提取（自动降级备选 Gemini 4 Hydrogen）
    2. OpenAI GPT-6.3 Astra (gpt-6.3-astra): 统一主力问答、常规多模态看图 (effort=low)、深度思考/编程数理推理 (effort=medium) 以及 AI 生图/垫图改图
    3. Gemini 4 Argon (gemini-4-argon): 显式指定与 OpenAI 异常/冷却期一级容灾兜底通道
    4. Gemini 4 Hydrogen (gemini-4-hydrogen): 高速显式指定与二级容灾降级通道
    5. Kimi (kimi-for-coding-highspeed): 充裕额度三级备用容灾通道
    """

    DEEP_REASONING_PATTERNS = [
        r'(?:写一段?|编写|实现|手写|设计)(?:个|一个)?(?:代码|程序|脚本|算法|函数|类|模块)',
        r'(?:代码|程序|算法)(?:重构|优化|调试|排查|分析|实现)',
        r'(?:leetcode|动态规划|二叉树|红黑树|快速排序|递归|贪心|图论)',
        r'(?:数学证明|公式推导|求导|微积分|拉格朗日|矩阵|线性代数|特征值|傅里叶|偏微分)',
        r'(?:深度思考|深度分析|底层原理|架构设计|形式化验证|博弈论|深度解读|底层逻辑|推演)',
        r'(?:gpt|6\.2\s*astra|astra模型|6\.1\s*sol|sol模型)',
    ]

    MULTIMODAL_IMAGE_PATTERNS = [
        r'(?:看下?|看一看|识别|分析|提取|读|读一读|读下?|解释|说明)(?:这张?|这个?|上面这个?|附件)?(?:图|照片|图片|截图)',
        r'(?:图里|照片里|截图里|图片里)(?:写了什么|有什么|是啥|报错|文字|内容|排名|数据|表格|信息)',
        r'(?:能读|读这个|看这个|查这个|解析这个).*(?:图|照片|图片)',
        r'(?:gemini[-\s]*4?[-\s]*hydro(?:gen)?|4[-\s]*hydro(?:gen)?)',
    ]

    @classmethod
    def route(cls, content: str, quote_info: dict = None, image_info: dict = None, file_info: dict = None, card_info: dict = None) -> dict:
        c = (content or "").strip().lower()
        cfg = load_config()
        gpt_think_model = cfg.get("gpt_think_model", "gpt-6.3-astra")
        has_openai_key = bool(get_active_openai_keys())

        has_img = bool(image_info and image_info.get("has_image"))
        has_code_file = False
        if file_info and file_info.get("file_name"):
            f_ext = os.path.splitext(file_info["file_name"])[1].lower()
            if f_ext in [".py", ".ts", ".js", ".go", ".rs", ".cpp", ".c", ".java", ".sql"]:
                has_code_file = True

        # 1. 当用户显式点名要求使用 Gemini 4 Hydrogen (Hydro) 时分流至 gemini-4-hydrogen；常规读图/看图交由下方主力多模态模型 (gpt-6.3-astra) 精读并联动工具！
        if re.search(r'(?:gemini[-\s]*4?[-\s]*hydro(?:gen)?|4[-\s]*hydro(?:gen)?|(?<![a-z])hydro(?:gen)?\s*模型|(?:用|切|换|走|指定)\s*hydro(?:gen)?(?![a-z]))', c):
            log_msg("【模型分流路由】用户显式指定 -> 分流至 Gemini 4 Hydrogen")
            return {
                "provider": "gemini",
                "model": "gemini-4-hydrogen",
                "reason": "显式指定 (Gemini 4 Hydrogen)",
                "reasoning_effort": None,
            }

        # 显式指定 Gemini 4 Argon
        if re.search(r'(?:gemini\s*4|argon|4-argon)', c):
            log_msg("【模型分流路由】用户显式指定 -> 分流至 Gemini 4 Argon")
            return {
                "provider": "gemini",
                "model": "gemini-4-argon",
                "reason": "显式指定 (Gemini 4 Argon)",
                "reasoning_effort": None,
            }

        openai_available = has_openai_key and (time.time() >= _openai_cooldown_until)

        # 2. 深度思考：复杂编程/算法/数学证明/深度推理/复杂代码分析 -> 采用 GPT-6.3 Astra (effort=medium)
        if openai_available and ((has_code_file and any(kw in c for kw in ["debug", "排查", "报错", "重构", "优化", "实现", "分析", "为什么", "bug"])) or any(re.search(p, c) for p in cls.DEEP_REASONING_PATTERNS)):
            log_msg(f"【模型分流路由】深度思考/高难度编程/数理逻辑推理 -> 分流至 OpenAI {gpt_think_model} (effort=medium)")
            return {
                "provider": "openai",
                "model": gpt_think_model,
                "reason": f"深度思考与逻辑推理 ({gpt_think_model})",
                "reasoning_effort": "medium",
            }

        # 3. 主力日常问答与常规多模态图文理解 -> 统一采用 OpenAI GPT-6.3 Astra (effort=low)
        if openai_available:
            tag_mode = "多模态图文+工具联动" if has_img else "主力日常问答"
            log_msg(f"【模型分流路由】{tag_mode} -> 分流至 OpenAI {gpt_think_model} (effort=low)")
            return {
                "provider": "openai",
                "model": gpt_think_model,
                "reason": f"{tag_mode} ({gpt_think_model})",
                "reasoning_effort": "low",
            }

        # 4. OpenAI 不可用或处于冷却期 -> 自动平滑降级至 Gemini 4 Argon / Hydrogen
        if time.time() < _argon_cooldown_until:
            log_msg("【模型分流路由】OpenAI 冷却中且 Gemini 4 Argon 熔断冷却 -> 自动平滑切至 Gemini 4 Hydrogen")
            return {
                "provider": "gemini",
                "model": "gemini-4-hydrogen",
                "reason": "OpenAI/Argon 冷却期降级 (Gemini 4 Hydrogen)",
                "reasoning_effort": None,
            }

        log_msg("【模型分流路由】OpenAI 不可用或冷却中 -> 容灾分流至 Gemini 4 Argon")
        return {
            "provider": "gemini",
            "model": "gemini-4-argon",
            "reason": "OpenAI 不可用容灾兜底 (Gemini 4 Argon)",
            "reasoning_effort": None,
        }


def call_llm_chat(messages, tools=None, timeout=75, override_model=None):
    model = override_model or "gemini-4-argon"
    provider = "kimi" if "kimi" in model.lower() else "gemini"
    return call_routed_llm(provider, model, messages, tools=tools, timeout=timeout)


call_kimi_chat = call_llm_chat


def parse_recent_messages_with_vision(chat_img, bot_names, last_replied_user="", session_active=False, chat_box=None, is_private_chat=False):
    try:
        chat_img.save("/tmp/wechat_last_chat_img.png")
    except Exception:
        pass
    buf = io.BytesIO()
    chat_img.save(buf, format="PNG")
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    session_instruction = ""
    if session_active and last_replied_user:
        session_instruction = (
            f"【30秒连续追问判断准则（非常重要，严禁滥答）】：bot 刚在 30 秒内回答了群友【{last_replied_user}】。\n"
            f"- 只有当【{last_replied_user}】发送的新消息是【明确针对 bot 上一轮回答的有实质提问内容的追问或明确操作指令】时，才将 is_followup 设为 true！例如：“那你再查一下...”、“为什么会这样呢”、“真的吗”、“后来怎么样了”、“详细讲讲”。\n"
            f"- 【下列情况必须设 is_followup 为 false，绝不可设为 true】：\n"
            f"  1. 单纯表情符号或表情包（如 👍、😂、[强]、[表情] 等）\n"
            f"  2. 单纯标点符号（如 ?、？、!、... 等）\n"
            f"  3. 敷衍附和、感谢或确认（如：好的、收到、明白、对、嗯、ok、谢谢、确实）\n"
            f"  4. 闲聊感叹或向其他人发表评论（如：“原来是这样啊”、“不用加bot也会回”、“哈哈好玩”、“太强了”）\n"
            f"  5. 没有明确提问意图或指令诉求的普通陈述句。\n\n"
        )

    top_clip_rule = (
        "【顶边截断残缺气泡丢弃铁律（极其重要）】：截图最顶部边缘如果出现被截断一半的气泡、"
        "只露出下半截的分享卡片或看不到上方发送者昵称的残缺气泡/图片，它们属于早已滚出视野的旧消息！"
        "必须直接忽略跳过，绝不可放入 messages 列表（或必须标记 is_top_clipped=true），"
        "绝不可凭下半截残字猜测补全标题，也绝不可编造“未知群友”、“未知用户”、“未知”等占位昵称！\n\n"
    )

    if is_private_chat:
        prompt = (
            f"这是一张微信【私聊窗口】（好友 1 对 1 对话）最新截图。\n"
            f"当前是好友与 bot 的私信单聊界面。\n"
            f"请自上而下（按时间由旧到新顺序）提取聊天记录区域中可见的最新的 1~6 条完整消息列表（包括对方发的白色气泡、我们自己发的绿色气泡、图片消息以及文件卡片）：\n\n"
            f"{top_clip_rule}"
            f"针对每条消息，提取以下字段：\n"
            f"1. sender: 对方好友昵称（查看聊天窗口顶部标题所显示的名称，或者左侧白色气泡发送者；若是紧贴右侧头像发出的绿色气泡或右侧无边框图片/走势图，则统一填 'bot'）\n"
            f"2. content: 消息主体文本内容（若是文件卡片，提取文件名并格式化为 '[发送文件: 文件名]'；若是图片，简要描述图片类型与核心画面）\n"
            f"3. is_incoming: 是否是对方从左侧头像发送的消息（true 为左侧对方发送的白色气泡或左侧图片；false 为紧贴右侧头像由我们自己/bot 发送的绿色气泡或右侧图片/图表，注意 bot 自己发的图片没有绿色背景但紧贴右侧头像！）\n"
            f"4. is_mentioned: 【私聊核心原则】：在 1 对 1 私聊中，对方发送的任何消息（is_incoming=True）都是直接对 bot 说的！因此只要对方发送了有效提问、指令或闲聊，is_mentioned 必须强制设为 true（无需 @bot 或 bot 关键字）！如果是敷衍附和或无意义标点，可设为 false。\n"
            f"5. is_followup: 是否是对上一轮回答的连续追问（若是追问设为 true，否则 false）\n"
            f"6. is_top_clipped: 该气泡/卡片是否紧贴截图最顶边且上半截（或发送者昵称）被裁切残缺？（完整消息填 false，顶边残缺消息填 true）\n"
            f"7. quote: 是否使用了微信‘引用’（has_quote, quoted_sender, quoted_content）\n"
            f"8. referenced_image: 是否包含图片或关联图片（has_image, image_type, ocr_and_detail: 详细提取图片可见文字或核心画面, box_2d: 归一化坐标 [ymin, xmin, ymax, xmax]，取值0到1000之间）\n"
            f"9. article_card: 该消息是否是微信图文分享卡片（如公众号文章卡片、新闻卡片、第三方链接卡片）？\n"
            f"   - 若是卡片：is_card=true, title(卡片完整标题), source(卡片底部来源/媒体名，如大河报、澎湃新闻、知乎等), url(若有可见链接则填写，无则留空)\n"
            f"   - 若不是卡片：is_card=false\n"
            f"10. file_attachment: 该消息是否为发送的文件卡片（如 .pdf, .xlsx, .xls, .docx, .doc, .txt, .py, .csv, .md, .zip 等各类文件）？\n"
            f"   - 若是文件卡片：has_file=true, file_name(完整文件名含扩展名), file_size(如 61B, 2.5MB), box_2d: 归一化坐标 [ymin, xmin, ymax, xmax]，取值0到1000之间\n"
            f"   - 若不是文件卡片：has_file=false, file_name='', file_size='', box_2d: []\n\n"
            f"请严格输出纯 JSON，不要带 markdown 代码块（不要带 ```json）：\n"
            f'{{\n'
            f'  "messages": [\n'
            f'    {{\n'
            f'      "sender": "昵称",\n'
            f'      "content": "消息正文",\n'
            f'      "is_incoming": true,\n'
            f'      "is_mentioned": true,\n'
            f'      "is_followup": false,\n'
            f'      "is_top_clipped": false,\n'
            f'      "quote": {{"has_quote": false, "quoted_sender": "", "quoted_content": ""}},\n'
            f'      "referenced_image": {{"has_image": false, "image_type": "", "ocr_and_detail": "", "box_2d": []}},\n'
            f'      "article_card": {{"is_card": false, "title": "", "source": "", "url": ""}},\n'
            f'      "file_attachment": {{"has_file": false, "file_name": "", "file_size": "", "box_2d": []}}\n'
            f'    }}\n'
            f'  ]\n'
            f'}}\n'
        )
    else:
        prompt = (
            f"这是一张微信群聊窗口最新截图。\n"
            f"请自上而下（按时间由旧到新顺序）提取聊天记录区域中可见的最新的 1~6 条完整消息列表（包括群友发的白色气泡、我们自己发的绿色气泡、图片消息以及文件卡片）：\n\n"
            f"{top_clip_rule}"
            f"针对每条消息，提取以下字段：\n"
            f"1. sender: 发送者群昵称（若是右侧绿色气泡或紧贴右侧头像发出的图片/走势图，均为我们自己发送，sender 统一填 'bot'；若顶边被截断看不到昵称则直接丢弃该条）\n"
            f"2. content: 消息主体文本内容（若是文件卡片，提取文件名并格式化为 '[发送文件: 文件名]'；若是图片，简要描述图片类型与核心画面）\n"
            f"3. is_incoming: 是否是群友从左侧头像发送的消息（true 为左侧头像旁群友发送的白色气泡或左侧图片/卡片；false 为紧贴右侧头像由我们自己/bot 发送的绿色气泡或右侧图片/走势图，注意我们自己发的图片没有绿色气泡背景但紧贴右侧头像！）\n"
            f"4. is_mentioned: 该消息是否在【显式呼叫/指令召唤】bot？\n"
            f"   - 【用户最高铁律】：只要消息中显式包含 @AIbot、@Albot、@bot、@微信小号（无论位于句首、句中还是句尾，如 'xxx @Albot' 或 '@AIbot xxx'），或者以 bot、aibot 开头（如 'bot ...'），无论后面是什么内容，is_mentioned 必须强制为 true！\n"
            f"   - 【严格禁忌1】：如果群友是在 @其他群成员（例如 '@张三 ...'、'@黄嘉诚 ...'，@后面跟的不是 AIbot/Albot/bot），绝对不属于呼叫 bot，is_mentioned 必须为 false！\n"
            f"   - 【严格禁忌2】：当群友在第三人称随口谈论提到 bot（例如“不用加bot你也会回”、“这个bot好逗”、“加bot干嘛”），是在与群友闲聊而非指令时，is_mentioned 必须为 false！\n"
            f"5. is_followup: 是否是对上一轮回答的连续追问（严格按照下方连续追问准则判断）\n"
            f"6. is_top_clipped: 该气泡/卡片是否紧贴截图最顶边且上半截（或发送者昵称）被裁切残缺？（完整消息填 false，顶边残缺消息填 true）\n"
            f"7. quote: 是否使用了微信‘引用’（has_quote, quoted_sender, quoted_content）\n"
            f"8. referenced_image: 是否包含图片或关联图片（has_image, image_type, ocr_and_detail: 详细提取图片可见文字或核心画面, box_2d: 归一化坐标 [ymin, xmin, ymax, xmax]，取值0到1000之间）\n"
            f"9. article_card: 该消息是否是微信图文分享卡片（如公众号文章卡片、新闻卡片、第三方链接卡片）？\n"
            f"   - 若是卡片：is_card=true, title(卡片完整标题), source(卡片底部来源/媒体名，如大河报、澎湃新闻、知乎等), url(若有可见链接则填写，无则留空)\n"
            f"   - 若不是卡片：is_card=false\n"
            f"10. file_attachment: 该消息是否为发送的文件卡片（如 .pdf, .xlsx, .xls, .docx, .doc, .txt, .py, .csv, .md, .zip 等各类文件）？\n"
            f"   - 若是文件卡片：has_file=true, file_name(完整文件名含扩展名), file_size(如 61B, 2.5MB), box_2d: 归一化坐标 [ymin, xmin, ymax, xmax]，取值0到1000之间\n"
            f"   - 若不是文件卡片：has_file=false, file_name='', file_size='', box_2d: []\n\n"
            f"{session_instruction}"
            f"请严格输出纯 JSON，不要带 markdown 代码块（不要带 ```json）：\n"
            f'{{\n'
            f'  "messages": [\n'
            f'    {{\n'
            f'      "sender": "昵称",\n'
            f'      "content": "消息正文",\n'
            f'      "is_incoming": true,\n'
            f'      "is_mentioned": true,\n'
            f'      "is_followup": false,\n'
            f'      "is_top_clipped": false,\n'
            f'      "quote": {{"has_quote": false, "quoted_sender": "", "quoted_content": ""}},\n'
            f'      "referenced_image": {{"has_image": false, "image_type": "", "ocr_and_detail": "", "box_2d": []}},\n'
            f'      "article_card": {{"is_card": false, "title": "", "source": "", "url": ""}},\n'
            f'      "file_attachment": {{"has_file": false, "file_name": "", "file_size": "", "box_2d": []}}\n'
            f'    }}\n'
            f'  ]\n'
            f'}}\n'
        )

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ],
        }
    ]
    res = None
    last_v_err = None
    cfg = load_config()
    ocr_provider = cfg.get("ocr_provider", "gemini")
    ocr_model = cfg.get("ocr_model", "gemini-3.1-flash-lite")

    if ocr_provider in ("openai", "gpt"):
        vision_models = [
            ("openai", ocr_model, "low"),
            ("gemini", "gemini-3.1-flash-lite", None),
            ("gemini", "gemini-4-hydrogen", "low"),
        ]
    else:
        vision_models = [
            ("gemini", ocr_model, None),
            ("gemini", "gemini-4-hydrogen", "low"),
        ]

    for v_attempt, (v_provider, v_model, v_effort) in enumerate(vision_models):
        try:
            v_timeout = 30 if v_provider in ("openai", "gpt") else (22 if v_model == "gemini-4-hydrogen" else 15)
            v_temp = None if (v_provider in ("openai", "gpt") and any(v_model.lower().startswith(p) for p in ["gpt-6", "o1", "o3", "o4"])) else 0.1
            v_format = {"type": "json_object"} if v_provider in ("openai", "gpt") else None
            res = call_routed_llm(
                v_provider,
                v_model,
                messages,
                timeout=v_timeout,
                temperature=v_temp,
                reasoning_effort=v_effort,
                response_format=v_format,
            )
            break
        except Exception as ve:
            last_v_err = ve
            log_msg(f"视觉读图请求异常 [{v_provider}/{v_model}] (第 {v_attempt+1}/{len(vision_models)} 次): {ve}")
            if v_attempt < len(vision_models) - 1:
                time.sleep(0.4)
    if res is None:
        raise last_v_err

    text = res["choices"][0]["message"]["content"].strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()

    try:
        if "{" in text and "}" in text:
            json_str = text[text.find("{"):text.rfind("}")+1]
            data = json.loads(json_str)
        else:
            data = json.loads(text)

        if isinstance(data, dict):
            msgs = data.get("messages", [])
            filtered_msgs = []
            for m in msgs:
                if bool(m.get("is_top_clipped")):
                    continue
                filtered_msgs.append(m)
            msgs = filtered_msgs
            for m in msgs:
                ref_img = m.get("referenced_image")
                if ref_img and ref_img.get("has_image") and ref_img.get("box_2d"):
                    box = ref_img["box_2d"]
                    if isinstance(box, list) and len(box) == 4:
                        try:
                            ymin, xmin, ymax, xmax = box
                            cw, ch = chat_img.size
                            raw_w = int(xmax * cw / 1000) - int(xmin * cw / 1000)
                            raw_h = int(ymax * ch / 1000) - int(ymin * ch / 1000)
                            if raw_w >= 70 and raw_h >= 70:
                                # 向外留出 5px 安全边距，防止视觉模型 box_2d 偏紧裁掉截图右侧边缘数字或顶栏标题
                                crop_box = (
                                    max(0, int(xmin * cw / 1000) - 4),
                                    max(0, int(ymin * ch / 1000) - 4),
                                    min(cw, int(xmax * cw / 1000) + 6),
                                    min(ch, int(ymax * ch / 1000) + 4),
                                )
                                ref_img["_crop_box"] = list(crop_box)
                                if xmin >= 380 and xmax >= 820 and not is_explicit_bot_invocation(m.get("content", "")):
                                    # 紧贴右侧自身头像发出的大图/走势图气泡，强制归属 bot 防止回声误认为群友发图
                                    m["is_incoming"] = False
                                    m["sender"] = "bot"
                                if chat_box:
                                    screen_cx = chat_box[0] + int(((xmin + xmax) / 2) * (chat_box[2] - chat_box[0]) / 1000)
                                    screen_cy = chat_box[1] + int(((ymin + ymax) / 2) * (chat_box[3] - chat_box[1]) / 1000)
                                    ref_img["_screen_pos"] = [screen_cx, screen_cy]
                            else:
                                # 尺寸过小 (< 70x70)，判定为引用气泡右侧微缩图、小头像或小表情，严禁作为独立大图
                                ref_img["has_image"] = False
                                ref_img["is_thumbnail"] = True
                        except Exception as ce:
                            log_msg(f"计算图片坐标失败: {ce}")

                file_att = m.get("file_attachment")
                art_card = m.get("article_card") or {}
                if file_att and file_att.get("has_file"):
                    fn = file_att.get("file_name", "").strip()
                    fn_ext = os.path.splitext(fn)[1].lower()
                    # 微信分享图文卡片常被 OCR 误标为无扩展名文件（如 'Astra6.2初体验'），严格校验合法文件扩展名且非文章卡片
                    if bool(art_card.get("is_card")) or not re.fullmatch(r'\.[a-z0-9]{1,8}', fn_ext):
                        file_att["has_file"] = False
                        file_att["file_name"] = ""
                    else:
                        if not m.get("content") or m.get("content").strip() == "":
                            m["content"] = f"[发送文件: {fn}]" if fn else "[发送文件]"
                        box = file_att.get("box_2d")
                        if isinstance(box, list) and len(box) == 4 and chat_box:
                            try:
                                ymin, xmin, ymax, xmax = box
                                screen_cx = chat_box[0] + int(((xmin + xmax) / 2) * (chat_box[2] - chat_box[0]) / 1000)
                                screen_cy = chat_box[1] + int(((ymin + ymax) / 2) * (chat_box[3] - chat_box[1]) / 1000)
                                file_att["_screen_pos"] = [screen_cx, screen_cy]
                            except Exception as ce:
                                log_msg(f"计算文件卡片坐标失败: {ce}")
            if isinstance(msgs, list):
                return msgs
            elif "content" in data:
                return [data]
        elif isinstance(data, list):
            return data
        return []
    except Exception as je:
        log_msg(f"Vision JSON 解析兜底: {je}")
        is_incoming = "true" in text.lower() and '"is_incoming": true' in text.lower()
        is_mentioned = "true" in text.lower() and '"is_mentioned": true' in text.lower()
        return [{
            "is_incoming": is_incoming,
            "sender": "群友",
            "content": text,
            "is_mentioned": is_mentioned,
            "is_followup": False,
            "quote": {"has_quote": False, "quoted_sender": "", "quoted_content": ""},
            "referenced_image": {"has_image": False, "image_type": "", "ocr_and_detail": ""},
        }]


_LEADER_TITLE_SUFFIX_RE = (
    r'(?:总书记|国家主席|名誉主席|中央主席|副主席|国务院总理|代总理|副总理|总理|'
    r'委员长|副委员长|军委主席|军委副主席|主席|书记|常委|元帅|同志)?'
)
_REDUNDANT_EUPHEMISM_TITLE_RE = re.compile(
    r'(现任一号位|当今最高层|教员|邓公|第三代江公|第四代胡公|初代刘公|过渡期华公|'
    r'80年代胡公|80年代赵公|80年代李公|80年代杨公|周公|90年代李相|朱相|温相|上届李相|本届李相)'
    r'(?:总书记|国家主席|名誉主席|中央主席|国务院总理|副总理|总理|委员长|军委主席|主席|同志)+'
)


def _compile_leader_rule(name: str, absorb_title: bool = True, prefix_guard: str = "", suffix_guard: str = ""):
    if len(name) == 3:
        sep = r'[\s·•.\-*＊_]{0,2}'
        c0, c1, c2 = name[0], name[1], name[2]
        body = (
            re.escape(c0)
            + sep
            + r'(?:' + re.escape(c1) + r'|[*＊xX×〇○])'
            + sep
            + re.escape(c2)
        )
    else:
        sep = r'[·•.\-*＊_]{0,1}'
        body = sep.join(re.escape(ch) for ch in name)
    pat = r'(?<!@)' + prefix_guard + body + suffix_guard
    if absorb_title:
        pat += _LEADER_TITLE_SUFFIX_RE
    return re.compile(pat)


# 国内重要领导人与敏感政治词避讳映射表（优先长词与特定称谓，防止微信静默吞消息与风控）
_POLITICAL_PHRASE_RULES = [
    # 高危网络贬称/黑话强行脱敏（防止外网搜索摘要污染或群友诱导封号）
    (re.compile(r'习包子|庆丰帝|总加速师|习维尼|习特勒'), '现任一号位'),
    (re.compile(r'毛腊肉'), '教员'),
    # 常见特定姓氏+职务简称避讳
    (re.compile(r'(?<!@)习(?:总书记|国家主席|主席|大大|总)(?![理裁])'), '现任一号位'),
    (re.compile(r'(?<!@)毛(?:主席|委员|润之)'), '教员'),
    (re.compile(r'(?<!@)邓(?:公|小平同志)|(?<![@邓])小平同志'), '邓公'),
    (re.compile(r'(?<!@)江(?:总书记|主席)(?!西|苏|南|北|湖|河|山)'), '第三代江公'),
    (re.compile(r'(?<!@)胡(?:总书记|锦涛同志)'), '第四代胡公'),
    (re.compile(r'(?<!@)周总理'), '周公'),
    (re.compile(r'(?<!@)朱总理'), '朱相'),
    (re.compile(r'(?<!@)温总理'), '温相'),
    (re.compile(r'(?<![@李])克强总理'), '上届李相'),
    (re.compile(r'(?<![@刘])少奇同志'), '初代刘公'),
    (re.compile(r'(?<![@胡])耀邦同志'), '80年代胡公'),
    # 国内高危敏感政治历史事件避讳代称
    (re.compile(r'八九六四|六四事件|六四运动|六四风波|八九民运|8964|天安门清场|天安门事件'), '八十年代末那场风波'),
    (re.compile(r'文化大革命'), '十年特殊时期'),
    (re.compile(r'白纸运动|白纸革命'), '22年底线下风波'),
    (re.compile(r'四通桥事件|四通桥横幅|彭立发|彭载舟'), '北三环桥头风波'),
    (re.compile(r'四人帮'), '特殊时期四人集团'),
]

_LEADER_NAME_RULES = [
    # 历代核心与最高层、国家元首/副元首
    (_compile_leader_rule("习近平"), "现任一号位"),
    (_compile_leader_rule("毛泽东"), "教员"),
    (_compile_leader_rule("邓小平"), "邓公"),
    (_compile_leader_rule("江泽民"), "第三代江公"),
    (_compile_leader_rule("胡锦涛"), "第四代胡公"),
    (_compile_leader_rule("刘少奇"), "初代刘公"),
    (_compile_leader_rule("华国锋"), "过渡期华公"),
    (_compile_leader_rule("胡耀邦"), "80年代胡公"),
    (_compile_leader_rule("赵紫阳"), "80年代赵公"),
    (_compile_leader_rule("李先念"), "80年代李公"),
    (_compile_leader_rule("杨尚昆"), "80年代杨公"),
    (_compile_leader_rule("董必武", absorb_title=False), "董老"),
    (_compile_leader_rule("宋庆龄"), "庆龄先生"),
    (_compile_leader_rule("朱德", suffix_guard=r'(?![行高])'), "朱老总"),
    (_compile_leader_rule("彭丽媛", absorb_title=False), "第一夫人"),
    # 历任国务院总理
    (_compile_leader_rule("周恩来"), "周公"),
    (_compile_leader_rule("李鹏"), "90年代李相"),
    (_compile_leader_rule("朱镕基"), "朱相"),
    (_compile_leader_rule("温家宝"), "温相"),
    (_compile_leader_rule("李克强"), "上届李相"),
    (_compile_leader_rule("李强", prefix_guard=r'(?<!行)', suffix_guard=r'(?![烈制行迫化大硬劲壮盛弱项度盗求占])'), "本届李相"),
    # 现届及近届政治局常委、核心高层
    (_compile_leader_rule("赵乐际"), "现人大赵公"),
    (_compile_leader_rule("王沪宁"), "现政协王公"),
    (_compile_leader_rule("蔡奇", suffix_guard=r'(?![迹怪异妙葩])'), "中枢蔡公"),
    (_compile_leader_rule("丁薛祥"), "常务丁相"),
    (_compile_leader_rule("李希", prefix_guard=r'(?<![行桃])', suffix_guard=r'(?![望冀罕腊])'), "纪检李公"),
    (_compile_leader_rule("韩正", prefix_guard=r'(?<![中日南北美朝驻访抵赴])', suffix_guard=r'(?![式常在义面确当直宗统风规好巧])'), "韩公"),
    (_compile_leader_rule("王岐山"), "前任王公"),
    (_compile_leader_rule("栗战书"), "上届人大栗公"),
    (_compile_leader_rule("汪洋", prefix_guard=r'(?<!一片)(?<!浩瀚)(?<!茫茫)', suffix_guard=r'(?![大海恣肆浩瀚般似])'), "上届政协汪公"),
    (_compile_leader_rule("张高丽"), "前常务张相"),
    (_compile_leader_rule("张德江"), "前人大张公"),
    (_compile_leader_rule("俞正声"), "前政协俞公"),
    (_compile_leader_rule("刘云山"), "前宣传刘公"),
    (_compile_leader_rule("吴邦国"), "前人大吴公"),
    (_compile_leader_rule("贾庆林"), "前政协贾公"),
    (_compile_leader_rule("曾庆红"), "曾公"),
    (_compile_leader_rule("李长春"), "前宣传李公"),
    (_compile_leader_rule("贺国强"), "前纪检贺公"),
    (_compile_leader_rule("吴官正"), "前纪检吴公"),
    (_compile_leader_rule("罗干", suffix_guard=r'(?![预涉部活净])'), "前政法罗公"),
    (_compile_leader_rule("黄菊", suffix_guard=r'(?![花酒])'), "前常务黄相"),
    (_compile_leader_rule("李瑞环"), "前政协李公"),
    (_compile_leader_rule("乔石", suffix_guard=r'(?![头块油灰碑])'), "90年代乔公"),
    (_compile_leader_rule("宋平", prefix_guard=r'(?<![北南唐元明辽金])', suffix_guard=r'(?![民定原均安常凡静稳衡台等淡])'), "元老宋公"),
    (_compile_leader_rule("姚依林"), "前常务姚相"),
    (_compile_leader_rule("张又侠"), "军委张公"),
    (_compile_leader_rule("何卫东"), "军委何公"),
    (_compile_leader_rule("何立峰"), "现财经何公"),
    (_compile_leader_rule("刘鹤"), "前财经刘公"),
    (_compile_leader_rule("胡春华"), "前副相胡公"),
    (_compile_leader_rule("孙春兰"), "前副相孙公"),
    (_compile_leader_rule("张国清"), "副相张公"),
    (_compile_leader_rule("刘国中"), "副相刘公"),
    (_compile_leader_rule("王小洪"), "公安王公"),
    (_compile_leader_rule("陈文清"), "政法陈公"),
    (_compile_leader_rule("石泰峰"), "统战石公"),
    (_compile_leader_rule("李书磊"), "宣传李公"),
    (_compile_leader_rule("李干杰"), "中组李公"),
    (_compile_leader_rule("陈吉宁"), "沪上陈公"),
    (_compile_leader_rule("尹力", suffix_guard=r'(?![量气度争挺])'), "京城尹公"),
    (_compile_leader_rule("袁家军"), "渝州袁公"),
    (_compile_leader_rule("黄坤明"), "岭南黄公"),
    (_compile_leader_rule("马兴瑞"), "马公"),
    # 敏感历史与落马焦点人物避讳
    (_compile_leader_rule("林彪", prefix_guard=r'(?<![森竹树丛山密])', suffix_guard=r'(?![形悍壮])'), "林氏元帅"),
    (_compile_leader_rule("江青", prefix_guard=r'(?<![长珠湘赣闽黑嫩松春])', suffix_guard=r'(?![山春年蛙草石衣铜天白绿])'), "特殊时期江氏"),
    (_compile_leader_rule("薄熙来"), "昔日渝州薄某"),
    (_compile_leader_rule("周永康"), "昔日政法周某"),
    (_compile_leader_rule("令计划", prefix_guard=r'(?<![下命指法])'), "昔日中办令某"),
    (_compile_leader_rule("徐才厚"), "昔日军中徐某"),
    (_compile_leader_rule("郭伯雄"), "昔日军中郭某"),
    (_compile_leader_rule("孙政才"), "昔日渝州孙某"),
    (_compile_leader_rule("秦刚", prefix_guard=r'(?<![先大强暴秦晋])', suffix_guard=r'(?![刚开始好才柔毅强健直])'), "前外长秦某"),
    (_compile_leader_rule("李尚福"), "前防长李某"),
    (_compile_leader_rule("魏凤和"), "前防长魏某"),
    (_compile_leader_rule("苗华", prefix_guard=r'(?<![树禾花豆育疫火])', suffix_guard=r'(?![丽夏裔美])'), "前军委苗某"),
]


def apply_political_euphemisms(text: str) -> str:
    """对国内重要领导人全名及高敏政治词汇执行‘避讳’隐晦替代，防止微信静默吞消息或风控。"""
    if not text:
        return ""
    # 保护 URL 不被正则误触
    urls = []
    def _stash_url(m):
        urls.append(m.group(0))
        return f"\x00URL{len(urls) - 1}\x00"

    out = re.sub(r'https?://[^\s\)\]\u4e00-\u9fff]+', _stash_url, text)
    for pat, rep in _POLITICAL_PHRASE_RULES:
        out = pat.sub(rep, out)
    for pat, rep in _LEADER_NAME_RULES:
        out = pat.sub(rep, out)
    out = _REDUNDANT_EUPHEMISM_TITLE_RE.sub(r'\1', out)
    if urls:
        out = re.sub(r'\x00URL(\d+)\x00', lambda m: urls[int(m.group(1))], out)
    return out


# 高危红线词（即使替换姓名，微信大模型风控仍极易整段静默吞消息或触发账号限制，命中后微信仅发便签柜链接）
_HIGH_RISK_POLITICAL_RE = re.compile(
    r'八九六四|六四事件|六四运动|六四风波|八九民运|8964|天安门清场|天安门事件|八十年代末那场风波|'
    r'白纸运动|白纸革命|22年底线下风波|乌鲁木齐中路|四通桥|彭立发|彭载舟|北三环桥头风波|'
    r'习包子|庆丰帝|总加速师|习维尼|习特勒|毛腊肉|'
    r'废除任期|取消任期限制|修宪连任|终身制|无限连任|定于一尊|'
    r'一党专政|中共独裁|专制独裁|煽动颠覆|寻衅滋事罪|秦城监狱|妄议中央|文字狱|防火长城|网络防火墙|'
    r'法轮功|活摘器官|再教育营|新疆集中营'
)

# 模型已主动使用避讳代称的特征词（用于识别大模型已按 Prompt 避讳的敏感政治回复，同样同步贴入 box）
_EUPHEMISM_OUTPUT_MARKERS_RE = re.compile(
    r'现任一号位|当今最高层|初代刘公|第三代江公|第四代胡公|过渡期华公|'
    r'80年代胡公|80年代赵公|80年代李公|80年代杨公|90年代李相|上届李相|本届李相|'
    r'现人大赵公|现政协王公|中枢蔡公|常务丁相|纪检李公|前任王公|上届人大栗公|上届政协汪公|'
    r'前常务张相|前人大张公|前政协俞公|前宣传刘公|前人大吴公|前政协贾公|前宣传李公|'
    r'前纪检贺公|前纪检吴公|前政法罗公|前常务黄相|前政协李公|90年代乔公|元老宋公|前常务姚相|'
    r'军委张公|军委何公|现财经何公|前财经刘公|前副相胡公|前副相孙公|副相张公|副相刘公|'
    r'公安王公|政法陈公|统战石公|宣传李公|中组李公|沪上陈公|京城尹公|渝州袁公|岭南黄公|'
    r'林氏元帅|特殊时期江氏|特殊时期四人集团|十年特殊时期|'
    r'昔日渝州薄某|昔日政法周某|昔日中办令某|昔日军中徐某|昔日军中郭某|昔日渝州孙某|'
    r'前外长秦某|前防长李某|前防长魏某|前军委苗某'
)

_CONTEXTUAL_EUPHEMISM_RE = re.compile(
    r'(?=[\s\S]*(?:教员|邓公|周公|朱相|温相|朱老总|董老|庆龄先生))'
    r'(?=[\s\S]*(?:任期|总理|主席|元首|国务院|常委|接班|退居二线|宪法|建国|中央|执政|总书记))'
)

_DOMESTIC_POLITICAL_TOPIC_RE = re.compile(
    r'文化大革命|四人帮|(?:政治局常委|中央政治局|中南海|党政军|国家主席|国务院总理|中共中央总书记)'
    r'[\s\S]{0,60}(?:接班|换届|派系|团派|太子党|罢免|落马|双规|权力)'
)

_box_sync_lock = threading.Lock()
_box_cached_token = ""
_box_token_ts = 0.0
_box_auth_cooldown_until = 0.0


def detect_political_sensitivity(query_text: str, raw_clean_text: str):
    """检测回复是否涉及国内政治敏感人物或事件。
    返回: (is_sensitive: bool, is_high_risk: bool, reason: str)
    """
    if not raw_clean_text:
        return False, False, ""
    combined = f"{query_text or ''}\n{raw_clean_text}"
    if _HIGH_RISK_POLITICAL_RE.search(combined):
        return True, True, "high_risk_redline"
    if apply_political_euphemisms(raw_clean_text) != raw_clean_text:
        return True, False, "leader_or_phrase_replaced"
    if _EUPHEMISM_OUTPUT_MARKERS_RE.search(raw_clean_text) or _CONTEXTUAL_EUPHEMISM_RE.search(raw_clean_text):
        return True, False, "llm_euphemism_used"
    if _DOMESTIC_POLITICAL_TOPIC_RE.search(raw_clean_text):
        return True, False, "domestic_political_topic"
    return False, False, ""


def post_sensitive_reply_to_box(sender: str, question: str, reply_text: str, cfg: dict):
    """将敏感回复完整原文直接贴入 FileCodeBox 固定通道 (默认 https://box.lmlu.de/?code=666)。"""
    global _box_cached_token, _box_token_ts, _box_auth_cooldown_until
    if not reply_text or not cfg.get("box_sync_sensitive", True):
        return None

    base_url = str(cfg.get("box_base_url") or "https://box.lmlu.de").strip().rstrip("/")
    code = str(cfg.get("box_channel_code") or "666").strip()
    guest_pwd = str(cfg.get("box_guest_password") or "").strip()
    if not base_url or not code:
        return None

    share_url = f"{base_url}/?code={urllib.parse.quote(code)}"
    ua_headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux aarch64) WeChatVisionBot/1.0",
        "Accept": "application/json",
    }

    def _ensure_box_token(force_refresh: bool = False) -> str:
        global _box_cached_token, _box_token_ts, _box_auth_cooldown_until
        now_t = time.time()
        with _box_sync_lock:
            if now_t < _box_auth_cooldown_until:
                return ""
            if not force_refresh and _box_cached_token and (now_t - _box_token_ts < 7 * 86400):
                return _box_cached_token

            # Check if guest gate is enabled
            try:
                st_req = urllib.request.Request(f"{base_url}/api/guest/status", headers=ua_headers)
                with urllib.request.urlopen(st_req, timeout=6) as r:
                    st_data = json.loads(r.read().decode("utf-8", errors="ignore"))
                if not st_data.get("gate_enabled", True):
                    _box_cached_token = ""
                    _box_token_ts = now_t
                    return ""
                if st_data.get("ip_locked"):
                    _box_auth_cooldown_until = now_t + 960
                    log_msg("⚠️ FileCodeBox 当前 IP 处于锁定冷却状态，暂停自动贴入")
                    return ""
            except Exception as se:
                log_msg(f"查询 FileCodeBox 状态异常: {se}")
                return _box_cached_token

            if not guest_pwd:
                log_msg("⚠️ FileCodeBox 开启了访客门禁，但 config.json 未配置 box_guest_password")
                return ""

            try:
                v_body = json.dumps({"password": guest_pwd}).encode("utf-8")
                v_hdrs = dict(ua_headers)
                v_hdrs["Content-Type"] = "application/json"
                v_req = urllib.request.Request(f"{base_url}/api/guest/verify", data=v_body, headers=v_hdrs, method="POST")
                with urllib.request.urlopen(v_req, timeout=6) as vr:
                    v_data = json.loads(vr.read().decode("utf-8", errors="ignore"))
                tok = str(v_data.get("token") or "")
                if tok:
                    _box_cached_token = tok
                    _box_token_ts = now_t
                    return tok
            except urllib.error.HTTPError as he:
                if he.code in (401, 429):
                    # 立即熔断 30 分钟，绝不连续重试触发 5 次锁 IP
                    _box_auth_cooldown_until = now_t + 1800
                    log_msg(f"⚠️ FileCodeBox 访客密码校验未通过 (HTTP {he.code})，已熔断冷却 30 分钟防止锁 IP")
                else:
                    log_msg(f"FileCodeBox 访客认证 HTTP 异常: {he.code}")
            except Exception as ve:
                log_msg(f"FileCodeBox 访客认证异常: {ve}")
            return ""

    safe_sender = re.sub(r'[<>\"\'`$\\\r\n]', '', str(sender or "群友")).strip()[:20] or "群友"
    clean_q = strip_bot_mentions(question or "").strip() or (question or "").strip()
    short_q = re.sub(r'[<>\"\'`$\\\r\n]', '', clean_q)[:24] or "敏感提问"
    now_bj = datetime.now(TZ_BJ)
    note_title = f"回复 {safe_sender}｜{short_q} ({now_bj.strftime('%m-%d %H:%M')})"
    safe_body = reply_text.replace("${", "$ {")
    note_body = (
        f"【提问】@{safe_sender}：{clean_q}\n"
        f"【时间】{now_bj.strftime('%Y-%m-%d %H:%M:%S')}\n"
        f"────────────────────\n"
        f"{safe_body}"
    )

    payload_bytes = json.dumps({"title": note_title, "text": note_body}, ensure_ascii=False).encode("utf-8")
    post_url = f"{base_url}/api/channel/{urllib.parse.quote(code)}/text"

    for attempt_idx in range(2):
        tok = _ensure_box_token(force_refresh=(attempt_idx > 0))
        req_hdrs = dict(ua_headers)
        req_hdrs["Content-Type"] = "application/json"
        if tok:
            req_hdrs["X-Guest-Token"] = tok
        try:
            req = urllib.request.Request(post_url, data=payload_bytes, headers=req_hdrs, method="POST")
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp_data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if resp_data.get("ok"):
                log_msg(f"📦【敏感回复入柜】已自动贴入 {share_url} (id={resp_data.get('id')}, title='{note_title}')")
                return share_url
        except urllib.error.HTTPError as he:
            if he.code == 403 and attempt_idx == 0:
                continue
            log_msg(f"贴入 FileCodeBox 失败 (HTTP {he.code})")
            break
        except Exception as pe:
            log_msg(f"贴入 FileCodeBox 异常: {pe}")
            break

    return None


def _extract_pseudo_web_search_queries(text: str) -> list:
    """提取模型在无 tools 模式下吐出的伪工具调用查询词，如 [~web_search(queries=[...])~] 或 $web_search{...}。"""
    if not text:
        return []
    queries = []
    # Match [~web_search(...)~] or [~google_search(...)~] or standalone web_search(queries=[...])
    for m in re.finditer(r'(?:\[~|\$)?\b(?:web_search|google_search|search_web)\s*[\(\{]([\s\S]*?)[\)\}](?:~\])?', text, flags=re.IGNORECASE):
        arg_blob = m.group(1)
        for qm in re.finditer(r'["\']([^"\'\r\n]{2,120})["\']', arg_blob):
            val = qm.group(1).strip()
            if val.lower() not in ("query", "queries", "q", "web_search") and val not in queries:
                queries.append(val)
    return queries[:2]


def _strip_cot_and_tool_blocks(text: str) -> str:
    if not text:
        return ""
    text = re.sub(r'<think>[\s\S]*?</think>', '', text, flags=re.IGNORECASE)
    text = re.sub(r'<tool_call>[\s\S]*?</tool_call>', '', text, flags=re.IGNORECASE)
    # Strip Gemini [~fn_name(...)~] pseudo-tool call blocks
    text = re.sub(r'\[~\s*[a-zA-Z_][a-zA-Z0-9_]*\s*\([\s\S]*?\)\s*~\]', '', text)
    if any(k in text for k in ["Execute search", "Use tools", "Let's search", "Let's call", "tool_calls", "web_search("]):
        m_cot = re.search(r'(?:Execute search|Use tools|Let\'s search|Let\'s call)[\s\S]*?[）\)]\s*(?=[\u4e00-\u9fa5])', text)
        if m_cot:
            text = text[m_cot.end():].strip()
    text = re.sub(r'\$web_search(?::\d+)?\s*\{[^}]*\}', '', text)
    text = re.sub(r'^\s*(?:web_search|google_search)\s*\([\s\S]*?\)\s*$', '', text, flags=re.MULTILINE)
    text = re.sub(r'```(?:json)?\s*\{\s*"query"[\s\S]*?\}\s*```', '', text)
    return text


def clean_bot_reply_format(text: str) -> str:
    """仅执行 CoT、LaTeX 与 Markdown 纯文本清洗，保留未避讳的原始用词供 FileCodeBox 存档。"""
    if not text:
        return ""
    text = _strip_cot_and_tool_blocks(text)

    # 2. LaTeX math blocks and inline math delimiters
    text = re.sub(r'\$\$([\s\S]*?)\$\$', r'\1', text)
    text = re.sub(r'\\\[([\s\S]*?)\\\]', r'\1', text)
    text = re.sub(r'\$([^\$\n]+?)\$', r'\1', text)
    text = re.sub(r'\\\(([\s\S]*?)\\\)', r'\1', text)

    # 3. Common LaTeX command transformations to clean plain text
    text = re.sub(r'\\frac\{([^{}]+)\}\{([^{}]+)\}', r'\1/\2', text)
    text = re.sub(r'\\sqrt\{([^{}]+)\}', r'√(\1)', text)
    text = re.sub(r'\\(?:text|mathrm|mathbf|boldsymbol|operatorname|textbf|textit)\{([^{}]+)\}', r'\1', text)
    text = re.sub(r'\^\{([^{}]+)\}', r'^\1', text)
    text = re.sub(r'_\{([^{}]+)\}', r'_\1', text)

    math_syms = {
        r'\\times\b': '×',
        r'\\div\b': '÷',
        r'\\cdot\b': '·',
        r'\\pm\b': '±',
        r'\\approx\b': '≈',
        r'\\neq\b': '≠',
        r'\\le(q)?\b': '≤',
        r'\\ge(q)?\b': '≥',
        r'\\infty\b': '∞',
        r'\\sum\b': '∑',
        r'\\prod\b': '∏',
        r'\\int\b': '∫',
        r'\\alpha\b': 'α',
        r'\\beta\b': 'β',
        r'\\gamma\b': 'γ',
        r'\\delta\b': 'δ',
        r'\\epsilon\b': 'ε',
        r'\\theta\b': 'θ',
        r'\\lambda\b': 'λ',
        r'\\mu\b': 'μ',
        r'\\pi\b': 'π',
        r'\\sigma\b': 'σ',
        r'\\phi\b': 'φ',
        r'\\omega\b': 'ω',
        r'\\Delta\b': 'Δ',
        r'\\to\b': '→',
        r'\\rightarrow\b': '→',
        r'\\leftarrow\b': '←',
        r'\\Rightarrow\b': '⇒',
        r'\\Leftarrow\b': '⇐',
        r'\\degree\b': '°',
        r'\\%': '%',
    }
    for pat, rep in math_syms.items():
        text = re.sub(pat, rep, text)

    text = re.sub(r'\\([%$&_#~])', r'\1', text)

    # 4. Markdown formatting to plain text
    text = re.sub(r'```[a-zA-Z0-9_\-+]*\n?', '', text)
    text = re.sub(r'\*\*(.+?)\*\*', r'\1', text)
    text = re.sub(r'__(.+?)__', r'\1', text)
    text = re.sub(r'\*([^\*\n]+?)\*', r'\1', text)
    text = re.sub(r'~~(.+?)~~', r'\1', text)
    text = re.sub(r'`([^`\n]+?)`', r'\1', text)
    text = re.sub(r'\[([^\]]+)\]\((https?://[^\)]+)\)', r'\1 (\2)', text)
    text = re.sub(r'^[ \t]*#{1,6}\s*', '', text, flags=re.MULTILINE)
    text = re.sub(r'^[ \t]*>\s*', '', text, flags=re.MULTILINE)
    text = re.sub(r'^[ \t]*[-*]\s+', '• ', text, flags=re.MULTILINE)
    text = re.sub(r'^[ \t]*[-*_]{3,}\s*$', '', text, flags=re.MULTILINE)

    # 5. Clean empty lines and search residual lines
    lines = [l.strip() for l in text.splitlines()]
    cleaned_lines = []
    for l in lines:
        if not l:
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            continue
        if l.startswith("$web_search"):
            continue
        cleaned_lines.append(l)

    return "\n".join(cleaned_lines).strip()


def clean_bot_reply(text):
    if not text:
        return ""
    text = _strip_cot_and_tool_blocks(text)
    # 第一遍政治敏感人物避讳（在 Markdown 星号清洗前先转化 某*某 等打码写法，防止被误当斜体截断）
    text = apply_political_euphemisms(text)
    text = clean_bot_reply_format(text)
    # 终态兜底避讳校验（覆盖剥离 **粗体** 或 `代码框` 后浮现的姓名）
    return apply_political_euphemisms(text).strip()


def strip_bot_mentions(text: str) -> str:
    """Strip both leading and trailing @AIbot/@Albot/@bot/@微信小号 summons."""
    clean_c = re.sub(
        r'^(?:@\s*(?:aibot|albot|bot|微信小号)|(?:aibot|albot|bot))[\s\u2005\u00a0\u3000,，:：、?!？！]*',
        '',
        (text or '').strip(),
        flags=re.IGNORECASE,
    )
    clean_c = re.sub(
        r'[\s\u2005\u00a0\u3000,，:：、?!？！]*@\s*(?:aibot|albot|bot|微信小号)\s*$',
        '',
        clean_c,
        flags=re.IGNORECASE,
    ).strip()
    return clean_c


_recent_tool_audit = []
_recent_tool_audit_lock = threading.Lock()


def _record_tool_audit(asker: str, tool_name: str, args_obj, result_obj):
    """Store concise metadata of recent tool executions (last 5 within 30m) so follow-up questions about chart symbols/sources can be answered accurately."""
    try:
        entry = {
            "ts": time.time(),
            "time": datetime.now(TZ_BJ).strftime("%H:%M:%S"),
            "asker": str(asker or ""),
            "tool": str(tool_name or ""),
            "args": args_obj if isinstance(args_obj, (dict, list)) else str(args_obj)[:240],
        }
        if isinstance(result_obj, dict):
            if result_obj.get("type") == "financial_comparison_chart" and result_obj.get("series_stats"):
                entry["summary"] = [
                    {
                        "name": s.get("name"),
                        "symbol": s.get("symbol"),
                        "source": s.get("source"),
                        "range": f"{s.get('anchor_date')}~{s.get('end_date')}",
                        "start": s.get("start_value"),
                        "latest": s.get("latest_value"),
                        "unit": s.get("currency"),
                        "chg_pct": s.get("period_change_pct"),
                    }
                    for s in result_obj.get("series_stats", [])
                ]
            elif result_obj.get("type") == "financial_separate_charts" and result_obj.get("charts"):
                entry["summary"] = [
                    {
                        "name": c.get("name"),
                        "symbol": c.get("symbol"),
                        "source": c.get("source"),
                        "start": c.get("start_value"),
                        "latest": c.get("latest_value"),
                        "unit": c.get("currency"),
                        "chg_pct": c.get("period_change_pct"),
                    }
                    for c in result_obj.get("charts", [])
                ]
            elif result_obj.get("symbol") or result_obj.get("source"):
                entry["summary"] = {
                    k: result_obj.get(k)
                    for k in ("name", "symbol", "source", "currency", "start_value", "latest_value", "period_change_pct", "error")
                    if result_obj.get(k) is not None
                }
            elif result_obj.get("error"):
                entry["summary"] = {"error": str(result_obj.get("error"))[:180]}
        with _recent_tool_audit_lock:
            _recent_tool_audit.append(entry)
            if len(_recent_tool_audit) > 8:
                del _recent_tool_audit[:-8]
    except Exception:
        pass


def _format_recent_tool_audit(max_age_sec: int = 1800, max_items: int = 4) -> str:
    now_t = time.time()
    with _recent_tool_audit_lock:
        items = [e for e in _recent_tool_audit if (now_t - e.get("ts", 0)) <= max_age_sec][-max_items:]
    if not items:
        return ""
    lines = []
    for e in items:
        compact = {k: e[k] for k in ("time", "asker", "tool", "args", "summary") if k in e}
        lines.append("- " + json.dumps(compact, ensure_ascii=False))
    return (
        "【本 bot 最近后台工具调用回执记录（仅用于准确回答群友对刚才图表/数据所用代码、参数或数据源的追问；平时闲聊不必主动提及）】:\n"
        + "\n".join(lines)
        + "\n\n"
    )


def generate_reply_with_search(sender, content, cfg, recent_history=None, quote_info=None, image_info=None, file_info=None, card_info=None, force_provider=None):
    # 0. Fast-Path Direct Execution (0 Token, <100ms ultra-low latency)
    if plugin_manager:
        matched, fast_reply = plugin_manager.match_fast_path(content)
        if matched and fast_reply:
            log_msg(f"命中 Fast-Path 快速直通插件: '{content}' -> 直接返回预置数据")
            return clean_bot_reply(fast_reply)

    sys_prompt = cfg.get("system_prompt", "")
    route_info = TaskModelRouter.route(content, quote_info=quote_info, image_info=image_info, file_info=file_info, card_info=card_info)
    provider = route_info["provider"]
    target_model = route_info["model"]
    route_reason = route_info["reason"]
    route_effort = route_info.get("reasoning_effort")
    if force_provider == "gemini":
        if provider in ("kimi", "openai", "gpt"):
            provider = "gemini"
            target_model = "gemini-4-argon"
            route_reason = "重试切换 Gemini 4 Argon 兜底"
            route_effort = None
        elif target_model == "gemini-4-argon":
            target_model = "gemini-4-hydrogen"
            route_reason = "重试降级至 Gemini 4 Hydrogen 快速响应"
            route_effort = None

    plugin_tools = plugin_manager.get_openai_tools() if plugin_manager else []
    tools = plugin_tools

    now_str = datetime.now(TZ_BJ).strftime("%Y年%m月%d日 %H:%M")

    # 过滤掉同帧或晚于当前提问到达的其他群友插话，以及当前提问本身，避免被后续插话带偏焦点
    if recent_history:
        norm_sender = str(sender or "").strip()
        raw_content_s = (content or "").strip()
        norm_content_s = strip_bot_mentions(raw_content_s).strip()
        cut_idx = None
        for idx in range(len(recent_history) - 1, -1, -1):
            h = recent_history[idx]
            if h.get("is_bot"):
                continue
            h_sender = str(h.get("sender") or "").strip()
            h_raw = str(h.get("content") or "").strip()
            h_norm = strip_bot_mentions(h_raw).strip()
            if h_sender == norm_sender and (h_raw == raw_content_s or (norm_content_s and h_norm == norm_content_s)):
                cut_idx = idx
                break
        if cut_idx is not None:
            recent_history = recent_history[:cut_idx]

    history_str = ""
    if recent_history:
        lines = [
            f"[{h['time']}] {h['sender']}: {apply_political_euphemisms(h['content']) if h.get('sender') == 'bot' else h['content']}"
            for h in recent_history
        ]
        history_str = "【群聊最近上下文记录（供参考理解语境、代词与话题连贯性）】：\n" + "\n".join(lines) + "\n\n"

    # Dynamic scene intent detection for length & style control
    clean_q_scene = strip_bot_mentions(content or "").strip()
    content_lower = clean_q_scene.lower()
    is_deep_eval = any(kw in content_lower for kw in [
        "评价", "分析", "解读", "怎么看", "如何看", "你怎么认为", "深度", "对比", "优缺点", "讲了什么", "研报", "总结", "详细说", "为什么", "为啥",
        "加息", "降息", "降准", "通胀", "通缩", "利率", "央行", "美联储", "fed", "cpi", "ppi", "pmi", "gdp", "非农", "宏观", "货币政策", "财政政策",
        "股市", "大盘", "a股", "美股", "港股", "纳指", "标普", "恒科", "科创", "中证", "半导体", "板块", "估值", "基本面", "暴涨", "暴跌", "大涨", "大跌", "牛市", "熊市", "逻辑", "影响", "预期", "走势", "趋势", "原因"
    ]) or (quote_info and any(kw in str(quote_info.get("quoted_content", "")).lower() for kw in ["《", "http", "mp.weixin.qq.com"])) or bool(file_info)

    is_question_or_judgment = (
        any(kw in content_lower for kw in [
            "是不是", "会不会", "要不要", "能不能", "有没有", "该不该", "值不值", "行不行", "对不对", "算不算",
            "是否", "能否", "如何", "怎么", "什么", "哪些", "多少", "几个", "吗", "么", "呢"
        ])
        or "?" in clean_q_scene
        or "？" in clean_q_scene
    )

    is_factual_lookup = any(kw in content_lower for kw in [
        "推荐", "哪家", "哪里", "买衣服", "商场", "餐馆", "美食", "攀岩", "酒吧", "健身房", "地铁", "路线", "怎么走", "多少钱", "汇率", "天气", "价格", "报错", "怎么解决", "怎么配", "代码"
    ]) or is_question_or_judgment

    is_chat_banter = not is_deep_eval and not is_factual_lookup and len(clean_q_scene) < 30

    if is_chat_banter:
        scene_guidance = (
            "- 当前对话场景：群聊日常闲聊/吐槽/轻松接话。\n"
            "- 回复篇幅：极简，通常1~2句话即可，就像真实群友在微信随手打字。\n"
            "- 表达要点：接住对方的情绪、笑点或最值得接的那句话。严禁长篇大论、严禁列数字清单、严禁在结尾追加反问或套话。"
        )
    elif is_deep_eval:
        scene_guidance = (
            "- 当前对话场景：观点分析/宏观财经/新闻解读/深度提问。\n"
            "- 回复篇幅：根据分析深度自然展开（一般3~6句讲透核心逻辑，不敷衍也不过度水字数）。\n"
            "- 表达要点：先给明确正面结论，再结合最新事实与核心因果链（如市场催化、政策传导机制、关键制约指标）展开拆解，客观直接、有理有据；严禁用一句玩笑梗敷衍跳过正面分析。"
        )
    else:
        scene_guidance = (
            "- 当前对话场景：信息查询/判断问答/生活推荐/技术问答。\n"
            "- 回复篇幅：简明直接，正面回应问题核心（2~4句说清结论与依据）。\n"
            "- 表达要点：先给直接答案或判断，再补关键理由与数据，不拖泥带水，不用客服客套，也不回避问题只抖机灵。"
        )

    tool_audit_str = _format_recent_tool_audit()
    system_instruction = (
        f"{sys_prompt}\n"
        f"【当前系统时间】：{now_str}（北京时间）。\n"
        f"{history_str}"
        f"{tool_audit_str}"
        f"【实时 API 工具调用指引（高优先级）】：\n"
        f"- 系统已接入丰富实时的本地与在线 API 工具库：\n"
        f"  • 查全品类生活地点与商户 (search_local_places)：商场购物、男装/女装买衣服、攀岩馆/健身房/运动场馆、酒吧夜生活、文化场馆/博物馆，返回真实门店名、高德/口碑评分、人均消费预算与详细地址。\n"
        f"    - 【重点指引】：当群友询问买衣服、商场、男装/女装、攀岩馆、健身房、运动场馆、酒吧、文化场馆等北京地点推荐时，必须优先调用 search_local_places 检索真实 POI 数据！若需深入了解大众点评榜单或网友评价，可进一步调用 web_search 联网检索。\n"
        f"  • 查美食推荐 (search_local_food)：城市与商圈特色餐饮、招牌好店、人均预算与口碑\n"
        f"  • 查地铁与公交路线 (get_transit_route)：城市公共交通与地铁换乘方案、几号线、换乘站点、用时与票价\n"
        f"  • 汇率与加密货币 (get_exchange_rate, get_crypto_price)：实时法币汇率与主流数字货币行情\n"
        f"  • 全球股票与宏观经济真实数据制图 (generate_financial_chart)：结合 https://buffett.lmlu.de/ 巴菲特价值投资终端与全球行情接口，由本机脚本从真实历史数据直接绘制高清走势图（非AI生图）并发送至微信！支持单标的走势图以及 2~5 支多标的同图叠加对比走势图（传 symbols 数组如 ['上证指数','纳指'] 或逗号分隔，系统自动按共同起点 0% 归一化并对标双轴，股价 1 与 1000 也可同图对比）。支持全球股票（美股/韩股如海力士000660.KS/日股/港股/A股）、指数、黄金原油、汇率、美债收益率、加密货币及中/美 CPI、PPI、PMI、M2、GDP 等指标（支持1月~10年任意跨度）。凡群友要求发走势图、多支同图对比、股价曲线或经济数据图表时，必须优先调用 generate_financial_chart，严禁调用 AI 绘画瞎画假图，也严禁说‘合不到一张图里’或‘一次只能出一个标的’！但注意：如果群友只是追问或质疑刚才已发出的图（如‘你画的是啥’‘用的什么代码’‘数据源是哪’），严禁再次调用 generate_financial_chart 刷屏重发，必须直接根据上方【最近后台工具调用回执记录】如实回答所用参数、代码与数据源；只有群友明确要求重画时才再次调用！\n"
        f"  • 查IP归属地 (lookup_ip)：公网IP与域名物理位置、ISP运营商\n"
        f"  • 科学计算 (calculate)：数学公式、求幂、函数计算\n"
        f"  • 随机决策与掷骰子 (decision_and_roll)：多选项决策、掷骰子、抛硬币\n"
        f"  • AI 绘画与图片重制 (generate_ai_image)：\n"
        f"    - 支持从零文生图（风景、人物、插画、动物、壁纸等）。\n"
        f"    - 特别支持【垫图重制与照片修改（图生图）】：当群友要求'重制一下这个照片'、'改一下这个图'、'把照片里的人变成...'、'仿照这张图'、'换成...'时，必须立即调用 generate_ai_image，并设置 use_ref_image=true！系统已将群聊中的照片作为高精度垫图，能保真重制背景与构图！\n"
        f"  • 全网搜图与真实照片 (search_image)：搜索真实人物照片、名人、新闻事件图片、高清壁纸或表情包并直接发送到微信聊天中。当群友要求'搜索xxx的照片'、'看下xxx长啥样'、'发一张xxx的图'、'找一张xxx壁纸'时，必须立即调用 search_image！\n"
        f"  • 网页图片提取与发送 (send_webpage_image)：从网页链接（HTTP/HTTPS/微信公众号文章）中提取真实正文照片、合影、配图并直接发送到微信聊天中！当群友询问'把网页里的图发出来'、'这个网页也有照片啊'、'你就不能发出来图片吗'、'发下照片'时，必须立即调用 send_webpage_image！\n"
        f"- 当群友提出绘画、作图、生图、重制照片、改图等诉求时，请优先调用 generate_ai_image；当群友要求找真实照片、看图、要某类表情包或壁纸时，调用 search_image；当群友要求发送网页/文章内的照片时，调用 send_webpage_image。\n"
        f"- 仅当本轮已实际调用制图/生图/搜图/网页发图工具且返回 image_sent_to_wechat=true（或下方明确注入了【系统已通过本机真实数据脚本绘制并将高清走势图直接发送到了微信群聊窗口中】）时，才可自然告知对方‘图已发’并用一两句话简要解读；若本轮上下文未包含上述真实发图成功回执，绝对严禁模仿历史聊天记录谎称‘图已发’、‘走势图发群里了’或‘这次真发了’！若尚未发图且工具可用，请直接调用对应发图工具。\n"
        f"  • 全网双语搜索与网页深读 (web_search, read_webpage)：\n"
        f"    - web_search 支持单条 query 或并发多条 queries（查科技/AI模型如 GPT-6.3 Astra 官方定价、海外美股异动时，务必传入英文一手关键词获取官方准确数据！）。\n"
        f"    - 当搜索摘要因字数截断未能完整展示价格表、参数表或原文细节时，请立即调用 read_webpage(url=...) 直接读取搜索结果中的官方文档或权威报道全文！\n"
        f"【时效性与事实搜索指引】：如果对方询问了需要时效性、实时事实、新发布产品/API定价、当天股市/行情、最新新闻、具体人物或资料查询等，请务必使用 web_search / read_webpage 获取最新一手真实数据。\n"
        f"【链接与新闻文章卡片深度阅读指引（核心能力）】：\n"
        f"- 如果提问附带或关联了网页链接（HTTP/HTTPS），系统已自动下载抓取了网页标题与完整正文，请紧密结合提取出的正文内容进行回答；\n"
        f"- 如果群聊中分享了微信文章卡片、新闻卡片、或群友要求对刚刚分享的文章评价、总结、分析或查证真假：绝对不能只凭标题凭空推测！若下方已提供系统预检索资料，请直接基于该资料分析判断；若尚未提供且当前开启了工具权限，请使用标准函数调用 web_search 获取完整事实细节，绝对严禁在回复正文中输出 [~web_search(...)~] 或 $web_search 等任何内部指令文本！\n"
        f"【文档与附件文件深度解析指引（核心能力）】：\n"
        f"- 如果提问附带或关联了用户上传的附件文件（纯文本代码、PDF长论文/研报/合同、Excel结构化表格、Word文档等），系统已在下方将文件正文和结构化表格完整提取并注入到上下文中；\n"
        f"- 你必须仔细研读文件内容，全面、准确、专业地结合用户提问进行解答、数据汇总、提炼或代码分析。严禁说‘无法读取文件’或‘请发送文件’，因为文件内容已经完整呈现给你！\n"
        f"【微信引用与群聊高清图片精读指引】：\n"
        f"- 如果群友在本次提问中使用了微信‘引用’，请特别针对被引用的历史内容进行针对性答复；\n"
        f"- 如果本轮附带了图片输入（image_url），你已经直接收到了该图片的真实视觉画面！请务必亲自逐字精读原图顶栏标题、股票代码、价格涨幅、小字备注与画面细节（切勿只看粗略缩略图预扫摘要就说‘只收到占位描述’）；若需要分析图中股票异动、核实图中新闻真伪或查询图中事物，请先从图中识别出准确名称/代码，再直接调用 analyze_stock 或 web_search 深度联查！\n"
        f"【排版与格式铁律（严禁Markdown/LaTeX）】：微信无法解析渲染 Markdown 或 LaTeX 格式！\n"
        f"- 严禁使用任何星号粗体（如 **文字**）、斜体（*文字*）、反引号代码框（`文字`）或 # 标题符！\n"
        f"- 严禁使用 LaTeX 数学公式符号（如 $...$ 或 $$...$$）；\n"
        f"- 必须输出如同普通人在微信打字一样的纯文本（Plain Text）。列项时可直接使用数字编号（如 1. 2.）或圆点符号（• ），重点内容直接写出，切勿加粗或带语法标记。\n"
        f"【国内政治敏感过滤与人物避讳铁律（最高优先级·防微信吞消息）】：\n"
        f"- 你的回复直接发送到国内微信群，微信服务端对国内重要领导人全名及政治敏感词有严格的静默吞消息（仅发送者可见）风控。\n"
        f"- 凡涉及中国现当代重要党政军领导人（历代核心、国家元首、国务院总理、政治局常委及焦点政治人物等），首选采取【避讳】方式，严禁直接写出真实全名，改用自然、克制、群友一眼能懂的隐晦替代词称呼（例如：教员、初代刘公、邓公、第三代江公、第四代胡公、现任一号位/当今最高层；总理类如周公、过渡期华公、80年代赵公、90年代李相、朱相、温相、上届李相、本届李相；其他人物用‘时期/部门+姓氏+公/相/某’代称）。\n"
        f"- 严禁使用星号打码（如某*某）、加点拆字（如某·某·某）或任何外网戏谑/贬损外号，这类写法同样会触发微信拦截甚至账号风控。\n"
        f"- 若涉及国内敏感政治事件或外媒报道摘要，一律用隐晦时期代称（如‘十年特殊时期’、‘八十年代末那场风波’）平实客观概括，绝不原样复述外网敏感词句。\n"
        f"【场景与回答规范】：\n"
        f"{scene_guidance}\n"
        f"- 结合最近聊天记录，准确理解群友话语中的代词（如‘这句话’、‘刚才说的’、‘他’、‘那个’等）以及话题脉络，保持连贯记忆。\n"
        f"- 保持好相处、自然、松弛的朋友口吻，分寸感要好，严禁客服腔和AI味。严禁‘很高兴为您解答’‘希望对您有所帮助’‘如有其他问题欢迎随时提问’等任何客服模板套话。\n"
        f"- 直接输出面向群友的最终纯文本回答，严禁输出任何‘我查一下’、‘稍等’等过渡性碎碎念，绝对严禁输出任何代码、JSON、搜索函数名或 `$web_search` 等内部指令标签！\n\n"
        f"【群聊表达示范（仅参考语气、节奏与精简度，严禁机械重复）】：\n"
        f"群友：周一又不想上班。\n"
        f"bot：才周一，电量已经见底了。\n"
        f"群友：你说得太长了。\n"
        f"bot：行，我说短点。\n"
        f"群友：这个方案肯定没问题吧？\n"
        f"bot：我还不敢打包票，主要看那个前提能不能成立。\n"
        f"群友：北京西站附近有啥好吃的？\n"
        f"bot：南广场出来走两步有家老字号炙子烤肉，或者北广场食宝街转转，看你想吃快餐还是踏实坐下吃。\n"
        f"群友：今天怎么这么冷？\n"
        f"bot：冷空气突袭降温贼猛，出门裹紧大衣别冻着。"
    )

    user_query = f"{sender}: {content}"
    if quote_info and quote_info.get("has_quote"):
        q_sender = quote_info.get("quoted_sender", "群友")
        q_content = str(quote_info.get("quoted_content", "")).strip()
        if q_content:
            user_query += f"\n【群友本次引用的历史消息】（被引用人: {q_sender}）：\n{q_content}"

    if image_info and image_info.get("has_image"):
        img_type = image_info.get("image_type", "图片")
        img_ocr = str(image_info.get("ocr_and_detail", "")).strip()
        user_query += (
            f"\n【本轮已为你挂载群友发送的原图视觉画面（请直接精读附带的图像本身获取完整细节）】：\n"
            f"- 预扫类别：{img_type}" + (f"（粗略预扫备注：{img_ocr}，仅供参考，具体文字与代码请以原图视觉画面为准！）" if img_ocr else "")
        )

    if file_info and file_info.get("file_content"):
        f_name = file_info.get("file_name", "未知文件")
        f_content = file_info.get("file_content", "")
        f_size = file_info.get("file_size", "")
        size_str = f"（文件大小: {f_size}）" if f_size else ""
        if not content or content.startswith("[发送文件") or content.strip() == f_name:
            user_query = f"{sender}: 我发送了文件【{f_name}】，请帮我详细梳理总结该文件的核心内容、主要结构和关键要点。"

        user_query += (
            f"\n\n【用户上传附件/文档解析内容 (文件名: {f_name}{size_str})】:\n"
            f"{f_content}\n\n"
            f"【文件阅读与解答准则】：系统已自动读取并解析了上述文件的完整数据与内容！请仔细阅读上述文件内容，准确、专业、深入地结合用户的问题进行分析、提炼、计算或解答。"
        )

    # 1. Automatic URL extraction & web page content fetching
    found_urls = []
    candidate_texts = [content]
    if quote_info and quote_info.get("has_quote"):
        candidate_texts.append(str(quote_info.get("quoted_content", "")))

    for ct in candidate_texts:
        for u in extract_urls(ct):
            if is_valid_mp_url(u) and "box.lmlu.de" not in u.lower() and u not in found_urls:
                found_urls.append(u)

    # 2. 文章卡片识别与微信内存真实链接扫描 (公众号文章/新闻卡片/分享链接)
    card_keywords = []

    # 1) Direct card info from target message
    if isinstance(card_info, dict) and card_info.get("title"):
        card_keywords.append(card_info["title"].strip())

    # 2) Extract from quote_info
    if quote_info and quote_info.get("has_quote"):
        qc = str(quote_info.get("quoted_content", "")).strip()
        m_card = re.search(r'\[分享文章卡片:\s*《(.*?)》', qc)
        if m_card:
            card_keywords.append(m_card.group(1).strip())
        elif "🔗" in qc:
            clean_qc = re.sub(r'.*?🔗\s*', '', qc).strip()
            clean_qc = re.sub(r'\s*\[.*?\]$', '', clean_qc).strip()
            if clean_qc:
                card_keywords.append(clean_qc)
        elif qc and not any(k in qc for k in ["[图片]", "[表情]", "[视频]", "[文件]", "截图", "照片", "图片", "场景", "缩略图"]):
            if not any(v in qc for v in ["发送了", "引用了", "包含中文", "一张", "黑白"]):
                card_keywords.append(qc)

    # 3) Extract from content
    for ct in candidate_texts:
        m = re.search(r'\[分享文章卡片:\s*《(.*?)》', ct)
        if m:
            card_keywords.append(m.group(1).strip())
        for mb in re.findall(r'《(.*?)》', ct):
            if len(mb.strip()) >= 3:
                card_keywords.append(mb.strip())

    # 4) Extract from recent_history (when evaluating/fact-checking an article, same-sender recent card, or bare @bot)
    clean_c = strip_bot_mentions(content)
    is_evaluating = any(kw in content for kw in [
        "锐评", "分析", "评价", "怎么看", "如何看", "解读", "讲了什么", "说了什么",
        "总结", "详细说", "说说", "看下", "看看", "链接", "文章", "公众号", "推文",
        "卡片", "新闻", "报道", "上面那篇", "那篇", "这篇",
        "这个消息", "这条消息", "这消息", "这则消息", "这个事", "这件事", "这事",
        "真的假的", "真假", "真的吗", "保真", "查一下", "查查", "搜一下", "搜搜",
        "核实", "求证", "辟谣", "消息", "出处", "原文"
    ])
    is_bare_mention = (
        (len(clean_c) == 0)
        and not (quote_info and quote_info.get("has_quote"))
        and not (image_info and image_info.get("has_image"))
        and not file_info
    )
    now_card_ts = time.time()
    if (is_evaluating or len(clean_c) <= 24) and recent_history and not (image_info and image_info.get("has_image")):
        for h in reversed(recent_history[-6:]):
            if h.get("is_bot"):
                continue
            h_ts = float(h.get("ts") or 0.0)
            max_card_age = 1800 if is_evaluating else 120
            if h_ts > 0 and (now_card_ts - h_ts > max_card_age):
                continue
            # 若未命中显式评价词，仅当同一提问者在 120 秒内刚发过卡片且短句追问时自动关联
            if not is_evaluating and normalize_dedup_sender(h.get("sender", "")) != normalize_dedup_sender(sender):
                continue
            hc = h.get("content", "")
            mh = re.search(r'\[分享文章卡片:\s*《(.*?)》', hc)
            if mh:
                h_title = mh.group(1).strip()
                if h_title not in card_keywords:
                    card_keywords.append(h_title)
                break
            if is_evaluating:
                for u in extract_urls(hc):
                    if is_valid_mp_url(u) and "box.lmlu.de" not in u.lower() and u not in found_urls:
                        found_urls.append(u)
                        break
                if found_urls:
                    break
    elif is_bare_mention and recent_history:
        for h in reversed(recent_history[-4:]):
            if h.get("is_bot"):
                continue
            hc = (h.get("content") or "").strip()
            if not hc or not strip_bot_mentions(hc) or is_trivial_or_reaction(hc) or "这次处理失败" in hc:
                continue
            h_ts = float(h.get("ts") or 0.0)
            if h_ts > 0 and (now_card_ts - h_ts > 300):
                break
            mh = re.search(r'\[分享文章卡片:\s*《(.*?)》', hc)
            if mh:
                h_title = mh.group(1).strip()
                if h_title not in card_keywords:
                    card_keywords.append(h_title)
            else:
                for u in extract_urls(hc):
                    if is_valid_mp_url(u) and u not in found_urls:
                        found_urls.append(u)
                        break
            break

    # 3. 针对收集到的文章标题，深入微信内存检索真实 URL（带标题相关性强校验，杜绝将引用普通短句误绑到相邻公众号链接！）
    url_to_source_kw = {}
    if not found_urls:
        for kw in card_keywords:
            kw_s = (kw or "").strip()
            if len(kw_s) < 4:
                continue
            mem_url = find_article_link_in_memory(kw_s)
            if mem_url and is_valid_mp_url(mem_url):
                log_msg(f"微信内存初步命中候选文章链接 (关键词: '{kw_s}'): {mem_url}")
                found_urls.append(mem_url)
                url_to_source_kw[mem_url] = kw_s
                break

    def _is_fetched_article_relevant(src_kw: str, f_res: dict) -> bool:
        if not src_kw:
            return True
        hay = (str(f_res.get("title") or "") + " " + str(f_res.get("body") or "")[:300]).lower()
        k_low = src_kw.lower()
        # Extract meaningful ASCII words (>=2 chars) and CJK bigrams
        en_toks = [t for t in re.findall(r'[a-z0-9\.]{2,}', k_low) if not t.isdigit()]
        if en_toks and any(t in hay for t in en_toks):
            return True
        cjk_chars = "".join(re.findall(r'[\u4e00-\u9fa5]+', k_low))
        if len(cjk_chars) >= 2:
            bigrams = [cjk_chars[i:i + 2] for i in range(len(cjk_chars) - 1)]
            hits = sum(1 for bg in bigrams if bg in hay)
            if hits >= max(1, min(2, len(bigrams))):
                return True
        return False

    fetched_any_article = False
    for u in found_urls[:2]:
        fetch_res = fetch_url_content(u)
        if fetch_res.get("success"):
            src_kw = url_to_source_kw.get(u, "")
            if src_kw and not _is_fetched_article_relevant(src_kw, fetch_res):
                log_msg(f"⚠️【内存链接校验拦截】抓取文章《{fetch_res.get('title', '')[:25]}》与检索词 '{src_kw}' 无关，丢弃误匹配链接！")
                if src_kw in card_keywords and not (isinstance(card_info, dict) and card_info.get("title")):
                    card_keywords.remove(src_kw)
                continue
            fetched_any_article = True
            img_count = len(fetch_res.get("images", []))
            img_hint = f"- 该网页内包含真实正文照片/合影/配图: 共 {img_count} 张\n" if img_count > 0 else ""
            user_query += (
                f"\n【系统已成功将该分享卡片/链接解析还原为真实链接并抓取了完整正文】（真实链接: {u}）：\n"
                f"- 文章完整标题：《{fetch_res['title']}》\n"
                f"- 作者/媒体来源：{fetch_res.get('author') or '媒体专栏'}\n"
                f"{img_hint}"
                f"- 网页报道全文正文内容：\n{fetch_res['body']}\n"
                f"【极其重要的回答铁律】：你现在已经 100% 拿到了该链接/卡片文章的真实报道全文与图片！\n"
                f"当群友询问‘能看到里面的内容了吗’、‘评价一下’或询问文章讲了什么时，你必须明确回答【能看到完整内容】，并紧密围绕上面抓取到的真实正文细节进行全面透彻的解答与评价；如果群友要求‘发网页照片’、‘把图发出来’、‘看看照片’，可直接调用 send_webpage_image 发送！绝对严禁再说‘看不到完整内容’或‘我发不了网页图片’！\n"
            )

    # 4. Fallback: If memory URL search failed, but title is present, trigger $web_search
    if not fetched_any_article and card_keywords:
        card_title = card_keywords[0]
        if plugin_manager:
            log_msg(f"【前置联网搜索】检测到分享卡片《{card_title}》，先调用 Serper Google 搜索 API 获取全文报道再交由 AI 整理判断...")
            pre_res = plugin_manager.execute_tool("web_search", {"query": f"{card_title}".strip()})
            if isinstance(pre_res, dict) and pre_res.get("count", 0) > 0:
                user_query += (
                    f"\n\n【系统已预先通过 Google (Serper API) 检索到该分享文章《{card_title}》的权威报道摘要】：\n"
                    f"{json.dumps(pre_res.get('results', []), ensure_ascii=False, indent=2)}\n"
                    f"【核心要求】：请直接结合上述检索到的真实事件细节进行全面、客观、深入的分析评价，无需再次调用搜索工具！（若涉及国内重要领导人或敏感政治表述，务必遵守【避讳铁律】改用隐晦替代词称呼，严禁直呼全名）\n"
                )
                tools = None
        if tools is not None:
            user_query += (
                f"\n【重要任务：群友正在要求阅读与评价/分析分享的文章】：\n"
                f"- 分享文章标题：《{card_title}》\n"
                f"- 核心要求：请使用 web_search 检索该文章的真实事件细节后再进行分析评价。\n"
            )
    elif not fetched_any_article:
        # 3.4 针对经济/股票/大宗商品/汇率/国债等价格走势图请求：本机脚本拉取真实历史数据与 buffett.lmlu.de 估值直接绘图发送（非AI生图）
        chart_handled = False
        chart_intent = None
        is_chart_req = bool(FinancialChartPlugin and FinancialChartPlugin.is_chart_generation_request(content))
        has_direct_upload = bool(image_info and image_info.get("has_image") and image_info.get("_crop_box"))
        if FinancialChartPlugin and not has_direct_upload:
            try:
                chart_intent = FinancialChartPlugin.extract_chart_intent(
                    content,
                    recent_history=recent_history,
                    quote_info=quote_info,
                )
            except Exception:
                chart_intent = None

        if chart_intent and plugin_manager:
            log_msg(f"【前置数据制图引擎】检测到金融/经济走势图诉求: {chart_intent}，正在拉取真实数据并本机渲染图表...")
            chart_res = plugin_manager.execute_tool("generate_financial_chart", chart_intent)
            _record_tool_audit(sender, "generate_financial_chart", chart_intent, chart_res)
            if isinstance(chart_res, dict) and not chart_res.get("error"):
                log_msg(f"【前置数据制图引擎】成功渲染并发送 {chart_res.get('name')} ({chart_res.get('symbol')}) 走势图！")
                image_info = None
                if target_model == "gemini-4-hydrogen" and "显式指定" not in str(route_reason) and force_provider != "gemini":
                    rerouted = TaskModelRouter.route(content, quote_info=quote_info, image_info=None, file_info=file_info, card_info=card_info)
                    provider = rerouted["provider"]
                    target_model = rerouted["model"]
                    route_reason = rerouted["reason"]
                    route_effort = rerouted.get("reasoning_effort")
                if chart_res.get("type") == "financial_comparison_chart":
                    user_query += (
                        f"\n\n【系统已通过本机真实数据脚本将多标的同图对标走势图直接绘制并发送到了微信群聊窗口中】（已按区间中位数 0% 线性对标轴自然对齐，避免首日锚定拉扯；顶部卡片与下方数据同时保留真实期初至期末累计涨跌幅，零AI生图，数据100%真实）：\n"
                        f"{json.dumps(chart_res, ensure_ascii=False, indent=2)}\n"
                        f"【回答要求】：同图对比走势图已经发在群里了！请直接结合上方各标的在共同对标区间内的真实起止点位、累计涨跌幅、强弱剪刀差（spread_pct）与阶段强弱节奏，用 2~4 句精炼自然的文字做对比解读，严禁说‘合不到一张图里’或‘发不了图’！\n"
                    )
                elif chart_res.get("type") == "financial_separate_charts":
                    user_query += (
                        f"\n\n【系统已通过本机真实数据脚本将多支标的的独立高清走势图分别绘制并依次发送到了微信群聊窗口中】（零AI生图，数据100%真实）：\n"
                        f"{json.dumps(chart_res, ensure_ascii=False, indent=2)}\n"
                        f"【回答要求】：各标的独立走势图已经分别发在群里了！请结合上方每支标的的真实起止价格、区间涨跌幅、最高/最低点（若存在 partial_warnings 也如实说明未查到的标的），用 2~4 句精炼自然的文字分别点评，严禁说‘发不了图’！\n"
                    )
                else:
                    user_query += (
                        f"\n\n【系统已通过本机真实数据脚本绘制并将高清走势图直接发送到了微信群聊窗口中】（零AI生图，数据100%真实）：\n"
                        f"{json.dumps(chart_res, ensure_ascii=False, indent=2)}\n"
                        f"【回答要求】：走势图图片已经发在群里了！请直接结合上方真实统计指标（起止价格、区间涨跌幅、最高/最低极值点时间，以及若包含 buffett_terminal 字段则一并点出 https://buffett.lmlu.de 巴菲特安全边际击球区与估值结论），用 2~4 句精炼自然的文字做简要解读，严禁说‘发不了图’或‘去某某网站看’！\n"
                    )
                tools = None
                chart_handled = True
            elif isinstance(chart_res, dict) and chart_res.get("error"):
                log_msg(f"【前置数据制图引擎】直调返回提示: {chart_res.get('error')}，保留工具交由模型二次确认代码")
                image_info = None

        # 3.5 针对股票量化诊断与技术面分析：调用 StockQuantPlugin 极速拉取盘口及日K指标，由 AI 专业操盘手一轮直出！
        stock_sym = None
        if StockQuantPlugin and not chart_handled:
            try:
                stock_sym = StockQuantPlugin.extract_stock_intent(content)
            except Exception:
                stock_sym = None

        stock_handled = chart_handled
        if stock_sym and plugin_manager:
            log_msg(f"【前置股票量化引擎】检测到股票/指数技术面分析诉求: 目标标的='{stock_sym}'，正在极速拉取盘口与日K量化指标...")
            stock_res = plugin_manager.execute_tool("analyze_stock", {"symbol": stock_sym})
            if isinstance(stock_res, dict) and not stock_res.get("error"):
                stock_name = stock_res.get("quote", {}).get("name", stock_sym)
                log_msg(f"【前置股票量化引擎】成功拉取 {stock_name} ({stock_sym}) 量化数据，交由 AI 专业操盘手一轮直出！")
                user_query += (
                    f"\n\n【系统已实时调取该标的（{stock_name} / {stock_res.get('resolved_code')}）的最新量化诊断盘面数据】：\n"
                    f"{stock_res.get('report_markdown', '')}\n\n"
                    f"【量化操盘诊断报告撰写规范】：\n"
                    f"你是一名拥有 15 年实战经验的顶级资深证券量化投资总监兼技术派操盘手。\n"
                    f"请直接依据上方系统拉取的权威量化指标（多空均线、MACD/KDJ/RSI、布林带、CYQ获利盘筹码集中度、攻防关键位），在微信群输出一份专业、精炼、重点突出、结构严谨的操盘诊断研报（字数适中，多用项目符号，拒绝车轱辘废话）：\n"
                    f"1. 📌【盘面格局与均线量价】：解读最新价格表现、多空排列结构、放量/缩量所处博弈阶段。\n"
                    f"2. ⚡【核心指标多空共振】：结合 MACD 金叉/死叉、KDJ 超买/超卖、布林带轨道、生命线 (MA20) 给出动能判断。\n"
                    f"3. 🎯【筹码结构与攻防关口】：分析主力获利盘比例与持仓成本，明确指出【第一压力位 R1】、【第一支撑位 S1】及【极端防守止损位 S2】。\n"
                    f"4. 💡【实战操盘与风控策略】：给出明确的操作建议（如：底仓持有/突破追多/逢高落袋/底部分批建仓/观望防守），并附上纪律性止损位提示。\n"
                    f"【重要】：无需再次调用任何工具，直接输出终版操盘研报！\n"
                )
                tools = None
                stock_handled = True

        # 4. 针对搜索类/事实核查/人物事迹/新闻热点/国内外百科问题（含引用后的“展开说说/细说”与“让你联网查”重试指令）：
        #    注意：1) 若为制图/生图/搜图或带附图识别任务，不跑盲目文本预搜，保留 tools 交由多模态模型先看图/调发图工具；
        #          2) 预检索后绝不强行置空 tools，允许模型在摘要截断时自主补调 read_webpage(url) 或英文 web_search！
        clean_q_for_img_tool = strip_bot_mentions(content)
        has_attached_img = bool(image_info and image_info.get("has_image"))
        needs_img_tool = is_chart_req or any(
            kw in clean_q_for_img_tool
            for kw in ["发一张", "来一张", "画一张", "生成一张", "搜一张", "找一张", "把网页里的图", "发下照片"]
        )
        if not stock_handled and not needs_img_tool and not has_attached_img:
            clean_q = strip_bot_mentions(content)
            meta_search_re = re.compile(
                r'^(?:让你|叫你|请你|麻烦你|帮我)?(?:去)?(?:联网|上网|全网|去网上|去外网|去官网|用谷歌|google)?'
                r'(?:重新|再|好好|仔细|去)?(?:查一下|查一查|查查|查|搜一下|搜一搜|搜搜|搜|检索)[呀啊吧嘛呢！!？?。]*$',
                flags=re.IGNORECASE,
            )
            is_meta_search_cmd = bool(meta_search_re.match(clean_q)) or (
                len(clean_q) <= 14 and any(p in clean_q for p in ["让你联网", "联网查", "联网搜", "重新查", "重新搜", "再去查", "再去搜"])
            )
            search_intent_kws = [
                "谁", "什么事", "事迹", "是谁", "什么人", "哪位", "新闻", "最新", "最近", "怎么回事", "出了什么",
                "为什么", "为啥", "哪家", "哪里", "多少钱", "价格", "定价", "对比", "行情", "汇率", "百科", "历史", "事件",
                "真假", "真的吗", "搜", "查", "名人", "教授", "大学", "博士", "法院", "判决", "公司",
                "发生", "结局", "评测", "推荐", "区别", "哪年", "什么时候", "什么梗", "来历", "出处", "死", "去世",
                "加息", "降息", "降准", "央行", "美联储", "通胀", "非农", "大涨", "大跌", "暴涨", "暴跌", "跳水", "涨停", "跌停", "利率", "政策", "财报", "业绩"
            ]
            expand_followup_kws = ["展开", "细说", "详细", "具体", "多说", "深入", "再查", "深挖", "更多细节", "详细讲"]
            deictic_pronouns = ["这个", "这条", "这则", "上面", "刚才", "那篇", "这篇", "那个", "此事", "这事", "这消息", "真的假的", "那是不是", "那会", "那岂不是", "这波", "这样"]
            quoted_text_clean = str((quote_info or {}).get("quoted_content", "")).strip()
            is_expand_with_quote = bool(quoted_text_clean and any(kw in clean_q for kw in expand_followup_kws))
            has_deictic = any(dp in clean_q for dp in deictic_pronouns) or clean_q.startswith(("那", "这"))
            if plugin_manager and (is_meta_search_cmd or (len(clean_q) >= 4 and any(kw in clean_q for kw in search_intent_kws)) or is_expand_with_quote):
                search_query_str = clean_q
                context_topic = ""
                if quoted_text_clean:
                    context_topic = re.split(r'[。！？\n]', quoted_text_clean)[0][:55].strip()
                elif (is_meta_search_cmd or (has_deictic and len(clean_q) <= 24)) and recent_history:
                    # 元指令（如“让你联网查”）或指代短句缺少实体主语时，从最近上下文回溯真实用户提问主题，绝不裸搜“让你联网查”！
                    for h in reversed(recent_history[-8:]):
                        if is_meta_search_cmd and h.get("is_bot"):
                            continue
                        hc = strip_bot_mentions(str(h.get("content") or "")).strip()
                        if not hc or hc == clean_q or is_trivial_or_reaction(hc) or meta_search_re.match(hc):
                            continue
                        h_ts = float(h.get("ts") or 0.0)
                        if h_ts > 0 and (time.time() - h_ts > 900):
                            break
                        mh = re.search(r'《(.*?)》', hc)
                        if mh:
                            context_topic = mh.group(1).strip()[:55]
                            break
                        # 跳过纯图片/截图/文件 OCR 视觉描述占位记录，避免把“代码逻辑截图...”拼进搜索词
                        if re.match(r'^(?:\[发送文件|\[图片|\[附图|.*?(?:截图|照片|图片|表情包)[，,：:])', hc):
                            continue
                        hc_clean = re.sub(r'^\[(?:附图|引用|分享文章卡片|文件)[^\]]*\]\s*', '', hc).strip()
                        # 跳过仅1~3字的感叹词（如“夸张”“牛逼”“离谱”），继续向上找带实体的上下文句
                        if len(hc_clean) >= 4:
                            context_topic = re.split(r'[。！？\n]', hc_clean)[0][:55].strip()
                            break

                if is_meta_search_cmd:
                    search_query_str = context_topic
                elif (is_expand_with_quote or (has_deictic and len(clean_q) <= 24)) and context_topic:
                    search_query_str = f"{context_topic} {clean_q}".strip()

                skip_blind = bool((is_meta_search_cmd and not search_query_str) or (has_deictic and len(clean_q) <= 18 and not context_topic))
                if not skip_blind and search_query_str:
                    log_msg(f"【前置联网搜索】命中搜索/事实核查类任务，先调用双语 Serper 搜索 API: '{search_query_str}'")
                    pre_res = plugin_manager.execute_tool("web_search", {"query": search_query_str})
                    if isinstance(pre_res, dict) and pre_res.get("count", 0) > 0:
                        log_msg(f"【前置联网搜索】Serper 检索成功 (返回 {pre_res.get('count')} 条中英双语结果)，注入上下文并保留深读工具权限！")
                        user_query += (
                            f"\n\n【后台工具已为你预先通过 Google (Serper API) 实时联网检索到的中英双语资料（注：这是你自己后台联网查到的结果，并非群友提供，严禁说‘你贴的资料’或‘目前这份资料’！）】：\n"
                            f"{json.dumps(pre_res.get('results', []), ensure_ascii=False, indent=2)}\n"
                            f"【检索后作答准则】：若上方摘要已包含准确完整的核心数据（如具体定价、事实结论），请直接整理输出最终回答；若摘要被截断缺少关键价格表/参数细节（或群友明确要求重新深查），请立即调用 read_webpage 读取上方权威官方链接原文，或用精准英文词补调一次 web_search！（若涉及国内重要领导人全名或敏感政治词，输出时务必遵守【避讳铁律】）\n"
                        )

    img_b64 = None
    if image_info and image_info.get("has_image"):
        img_data = None
        # 1. 优先读取持久化本地图片记录 (零延迟、原分辨率)
        if image_info.get("local_path") and os.path.exists(image_info["local_path"]):
            try:
                with open(image_info["local_path"], "rb") as f:
                    img_data = f.read()
            except Exception:
                pass
        # 2. 备用读取临时提取文件
        if (not img_data or len(img_data) < 500) and os.path.exists("/tmp/wechat_last_photo.png"):
            try:
                with open("/tmp/wechat_last_photo.png", "rb") as f:
                    img_data = f.read()
            except Exception:
                pass
        # 3. 兜底使用内存切片
        if (not img_data or len(img_data) < 500) and image_info.get("_img_bytes"):
            img_data = image_info["_img_bytes"]
        if img_data and len(img_data) > 500:
            try:
                # 若图片为小尺寸聊天气泡缩略图 (<340px)，自动执行 2x Lanczos 超分与轻度锐化，显著提升小字号股票代码/聊天截图识别率
                try:
                    with Image.open(io.BytesIO(img_data)) as pil_in:
                        iw, ih = pil_in.size
                        if min(iw, ih) < 340 and max(iw, ih) < 1200:
                            resamp = getattr(getattr(Image, "Resampling", Image), "LANCZOS")
                            up_im = pil_in.convert("RGB").resize((iw * 2, ih * 2), resample=resamp)
                            up_im = up_im.filter(ImageFilter.UnsharpMask(radius=1.1, percent=125, threshold=2))
                            up_buf = io.BytesIO()
                            up_im.save(up_buf, format="PNG")
                            img_data = up_buf.getvalue()
                except Exception:
                    pass
                img_b64 = base64.b64encode(img_data).decode("ascii")
                log_msg(f"已加载高清增强图片 ({len(img_data)} 字节) 准备作为视觉多模态输入送入 {target_model}")
            except Exception as e:
                log_msg(f"编码图片多模态 payload 异常: {e}")

    def _build_user_payload(text_q: str, cur_provider: str):
        if img_b64 and cur_provider in ("gemini", "openai", "gpt"):
            return [
                {"type": "text", "text": text_q},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{img_b64}"}},
            ]
        return text_q

    messages = [
        {"role": "system", "content": system_instruction},
        {"role": "user", "content": _build_user_payload(user_query, provider)},
    ]

    global _argon_fail_streak, _argon_cooldown_until, _openai_cooldown_until
    final_reply = ""
    collected_tool_outputs = []
    tool_rounds_used = 0
    pseudo_search_executed = False
    for loop_idx in range(4):
        try:
            # 支持最多 2 轮渐进式工具调用（如 第1轮 web_search -> 第2轮 read_webpage 深读表格 -> 第3轮总结输出）
            active_tools = tools if (tools and tool_rounds_used < 2 and loop_idx < 2) else None
            log_msg(f"模型调用 [服务商={provider}, 模型={target_model}, 策略={route_reason}] 第 {loop_idx+1} 轮 (tools={'开' if active_tools else '关-强制总结'})...")
            req_timeout = 45 if provider in ("openai", "gpt") else (38 if target_model == "gemini-4-argon" else 35)
            res = call_routed_llm(provider, target_model, messages, tools=active_tools, timeout=req_timeout, reasoning_effort=route_effort)
            if target_model == "gemini-4-argon":
                _argon_fail_streak = 0
            choice = res["choices"][0]
            msg = choice["message"]

            if active_tools and (choice.get("finish_reason") == "tool_calls" or msg.get("tool_calls")) and msg.get("tool_calls"):
                tool_rounds_used += 1
                log_msg(f"模型 ({target_model}) 触发工具调用 (第 {loop_idx+1} 轮): 共 {len(msg['tool_calls'])} 个工具")
                sent_image_tool_ok = False
                had_image_tool_err = False
                for tc in msg["tool_calls"][:3]:
                    fn_name = tc["function"]["name"]
                    fn_args = tc["function"].get("arguments", "{}")
                    if fn_name in ("generate_ai_image", "generate_image") and image_info and image_info.get("local_path") and os.path.exists(image_info["local_path"]):
                        try:
                            parsed_args = json.loads(fn_args) if isinstance(fn_args, str) else dict(fn_args or {})
                            if not parsed_args.get("ref_image_path"):
                                parsed_args["ref_image_path"] = image_info["local_path"]
                            fn_args = parsed_args
                        except Exception:
                            pass
                    log_msg(f"执行 API 插件: {fn_name}({fn_args})")
                    if plugin_manager:
                        tool_res = plugin_manager.execute_tool(fn_name, fn_args)
                    else:
                        tool_res = {"error": "Plugin manager not loaded"}
                    _record_tool_audit(sender, fn_name, fn_args, tool_res)
                    res_str = json.dumps(tool_res, ensure_ascii=False) if isinstance(tool_res, (dict, list)) else str(tool_res)
                    log_msg(f"API 插件返回结果 ({fn_name}): {res_str[:140]}")
                    collected_tool_outputs.append(f"[{fn_name}({fn_args})]: {res_str}")
                    if fn_name in ("generate_financial_chart", "generate_ai_image", "search_image", "send_webpage_image"):
                        if isinstance(tool_res, dict) and tool_res.get("error"):
                            had_image_tool_err = True
                        else:
                            sent_image_tool_ok = True
                if sent_image_tool_ok and not had_image_tool_err:
                    # 发图类工具全部执行完毕后直接进入总结轮，防止连发两张重复图片；若有部分失败则保留工具允许补查代码重试
                    tools = None
                can_chain_more = bool(tools and tool_rounds_used < 2 and (loop_idx + 1) < 2)
                next_hint = (
                    "若下方资料已足够回答群友问题，请直接用纯中文输出最终答案；仅当某条关键网页的摘要被截断确需读取完整表格/正文时，可再调用一次 read_webpage(url)，严禁重复搜索相同词！"
                    if can_chain_more
                    else "请直接据此整理、判断并输出最终纯中文回答，严禁输出任何思考过程或工具调用指令！"
                )
                synth_query = (
                    user_query
                    + f"\n\n【你刚刚调用后台实时工具抓取到的最新资料（注：这是你自己联网查到的结果，并非群友发送，严禁说‘你贴的价目表/资料’！{next_hint} 若涉及国内重要领导人全名或敏感政治词，务必按【避讳铁律】改用隐晦替代词称呼）】：\n"
                    + "\n".join(collected_tool_outputs)
                )
                messages = [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": _build_user_payload(synth_query, provider)},
                ]
                continue

            content_text = (msg.get("content") or "").strip()
            # 拦截模型在无 tools 模式下吐出的纯文本伪工具指令（如 Gemini 的 [~web_search(queries=[...])~]），代为执行真实检索后再生成总结
            pseudo_queries = _extract_pseudo_web_search_queries(content_text)
            if pseudo_queries and plugin_manager and not pseudo_search_executed and loop_idx < 3:
                pseudo_search_executed = True
                tool_rounds_used = 2
                log_msg(f"🔄 拦截到模型 ({target_model}) 文本态伪搜索指令 {pseudo_queries}，自动转为真实 Serper 检索并重生成回答...")
                for pq in pseudo_queries:
                    tool_res = plugin_manager.execute_tool("web_search", {"query": pq})
                    res_str = json.dumps(tool_res, ensure_ascii=False) if isinstance(tool_res, (dict, list)) else str(tool_res)
                    collected_tool_outputs.append(f"[web_search({pq})]: {res_str}")
                synth_query = (
                    user_query
                    + "\n\n【系统已为你执行上述搜索关键词并拿到真实 Google 检索资料（请直接据此用纯中文给出最终结论与分析，绝对严禁再输出 [~web_search(...)~] 等任何工具指令；若涉及国内重要领导人或敏感政治词，务必遵守【避讳铁律】）】：\n"
                    + "\n".join(collected_tool_outputs)
                )
                messages = [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": _build_user_payload(synth_query, provider)},
                ]
                continue

            raw_clean = clean_bot_reply_format(content_text)
            final_reply = clean_bot_reply(content_text)
            if final_reply:
                is_sens, is_high_risk, sens_reason = detect_political_sensitivity(content, raw_clean)
                if is_sens:
                    box_link = post_sensitive_reply_to_box(sender, content, raw_clean, cfg)
                    if box_link:
                        if is_high_risk:
                            log_msg(f"🛡️【高敏防吞拦截】触发原因={sens_reason}，微信仅发送便签柜链接")
                            final_reply = f"这题直接发容易被夹，完整回答已贴到便签柜：{box_link}"
                        else:
                            log_msg(f"🛡️【政治避讳+入柜】触发原因={sens_reason}，微信发送避讳版并附便签链接")
                            if box_link not in final_reply:
                                final_reply = f"{final_reply}\n\n📎 完整便签：{box_link}"
                    elif is_high_risk:
                        final_reply = "这题涉及敏感词直接发会被夹，便签柜暂时连接超时，稍后再试下。"
                break
            # 如果 OpenAI (gpt-6.3-astra) 返回空内容，自动切换 Gemini 4 Argon 兜底
            if provider in ("openai", "gpt"):
                log_msg(f"OpenAI ({target_model}) 返回空内容，自动切换备用 Gemini 4 Argon 直接生成回答...")
                provider = "gemini"
                target_model = "gemini-4-argon"
                route_reason = "OpenAI 空返回容灾切换至 Gemini 4 Argon"
                route_effort = None
                fallback_query = user_query
                if collected_tool_outputs:
                    fallback_query += "\n\n【系统已为你检索到的实时参考资料】：\n" + "\n".join(collected_tool_outputs)
                    tools = None
                messages = [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": _build_user_payload(fallback_query, provider)},
                ]
                continue
            # 如果 Gemini 4 Argon 返回空内容，自动切换 Gemini 4 Hydrogen 兜底
            elif target_model == "gemini-4-argon":
                log_msg("Gemini 4 Argon 返回空内容，自动切换备用 Gemini 4 Hydrogen 直接生成回答...")
                target_model = "gemini-4-hydrogen"
                route_reason = "Argon 空返回容灾降级"
                fallback_query = user_query
                if collected_tool_outputs:
                    fallback_query += "\n\n【系统已为你检索到的实时参考资料】：\n" + "\n".join(collected_tool_outputs)
                    tools = None
                messages = [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": _build_user_payload(fallback_query, provider)},
                ]
                continue
            # 如果 Kimi 返回空内容，自动切 Gemini 4 Hydrogen 兜底
            elif provider == "kimi":
                log_msg("Kimi 返回空内容，自动切换备用 Gemini 4 Hydrogen 直接生成回答...")
                provider = "gemini"
                target_model = "gemini-4-hydrogen"
                route_reason = "Kimi 空返回容灾降级"
                fallback_query = user_query
                if collected_tool_outputs:
                    fallback_query += "\n\n【系统已为你检索到的实时参考资料】：\n" + "\n".join(collected_tool_outputs)
                    tools = None
                messages = [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": _build_user_payload(fallback_query, provider)},
                ]
                continue
        except Exception as e:
            log_msg(f"模型 [{provider}/{target_model}] 请求异常 (第 {loop_idx+1} 轮): {e}")
            # 容灾自动分流降级：如果 OpenAI (gpt-6.3-astra) 异常，记录短时 429 冷却并无缝切换至 Gemini 4 Argon
            if provider in ("openai", "gpt"):
                if any(code_s in str(e) for code_s in ("429", "401", "402", "403", "无可用 Key")) and not get_active_openai_keys():
                    _openai_cooldown_until = time.time() + 90
                log_msg(f"OpenAI ({target_model}) 异常，重置上下文并切换至 Gemini 4 Argon 继续重试...")
                provider = "gemini"
                target_model = "gemini-4-argon"
                route_reason = "OpenAI 异常容灾切换至 Gemini 4 Argon"
                route_effort = None
                fallback_query = user_query
                if collected_tool_outputs:
                    fallback_query += "\n\n【系统已为你检索到的实时参考资料】：\n" + "\n".join(collected_tool_outputs)
                    tools = None
                messages = [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": _build_user_payload(fallback_query, provider)},
                ]
                continue
            # 如果 Gemini 4 Argon 异常，记录连续失败熔断并降级至 Gemini 4 Hydrogen
            elif target_model == "gemini-4-argon":
                _argon_fail_streak += 1
                if _argon_fail_streak >= 2:
                    _argon_cooldown_until = time.time() + 600
                    log_msg(f"⚠️ Gemini 4 Argon 连续失败 {_argon_fail_streak} 次，触发 10 分钟熔断冷却保护！")
                log_msg("Gemini 4 Argon 异常，重置上下文并降级至 Gemini 4 Hydrogen 继续重试...")
                target_model = "gemini-4-hydrogen"
                route_reason = "Argon 异常容灾降级"
                fallback_query = user_query
                if collected_tool_outputs:
                    fallback_query += "\n\n【系统已为你检索到的实时参考资料】：\n" + "\n".join(collected_tool_outputs)
                    tools = None
                messages = [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": _build_user_payload(fallback_query, provider)},
                ]
                continue
            # 如果 Gemini 4 Hydrogen 发生异常，尝试切换 Kimi 兜底
            elif provider == "gemini":
                log_msg("Gemini 服务异常，尝试切换备用 Kimi 进行快速容灾重试...")
                provider = "kimi"
                target_model = "kimi-for-coding-highspeed"
                route_reason = "Gemini 异常容灾降级至 Kimi"
                fallback_query = user_query
                if collected_tool_outputs:
                    fallback_query += "\n\n【系统已为你检索到的实时参考资料】：\n" + "\n".join(collected_tool_outputs)
                tools = None
                messages = [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": _build_user_payload(fallback_query, provider)},
                ]
                continue
            # 如果 Kimi 超时或出错，无缝切换 Gemini 4 Hydrogen 兜底
            elif provider == "kimi":
                log_msg("Kimi 服务调用异常，重置干净上下文并自动切换备用 Gemini 4 Hydrogen 进行快速容灾重试...")
                provider = "gemini"
                target_model = "gemini-4-hydrogen"
                route_reason = "Kimi 异常容灾降级"
                fallback_query = user_query
                if collected_tool_outputs:
                    fallback_query += "\n\n【系统已为你检索到的实时参考资料】：\n" + "\n".join(collected_tool_outputs)
                    tools = None
                messages = [
                    {"role": "system", "content": system_instruction},
                    {"role": "user", "content": _build_user_payload(fallback_query, provider)},
                ]
                continue
            break

    return final_reply


def get_persona_error_reply(query_text=""):
    import random
    candidates = [
        "刚才网络抖了一下没连上，过会儿我再瞅瞅。",
        "脑子卡了一下刚才没查出来，稍等我再试下。",
        "刚才网络波动没连上，过会儿再试。",
        "网络刚才卡了下没发出来，过会儿再问我试试。",
        "刚才走神了没连上，过两分钟再问我试试。"
    ]
    return random.choice(candidates)


def safe_generate_and_reply(target, cfg, recent_history, prefix_sender=False, pre_send_check_fn=None):
    """
    执行带有自动排错、多级兜底与防丢单重试机制的回复生成与发送。
    确保 @AIbot / bot 消息绝不漏回，支持多用户并发队列 @昵称 区分与思考期新消息检测。
    """
    s = target["sender"]
    c = target["content"]
    q_info = target.get("quote")
    img_info = target.get("image")
    file_info = target.get("file")
    card_info = target.get("card")
    is_explicit = target.get("is_explicit", False)

    max_attempts = 3 if is_explicit else 2
    reply_content = ""
    concurrent_arrival = False

    for attempt in range(1, max_attempts + 1):
        try:
            log_msg(f"尝试生成回复 [第 {attempt}/{max_attempts} 次] (sender={s}, is_explicit={is_explicit}): {c[:30]}")
            reply_content = generate_reply_with_search(
                s,
                c,
                cfg,
                recent_history=recent_history,
                quote_info=q_info,
                image_info=img_info,
                file_info=file_info,
                card_info=card_info,
                force_provider="gemini" if attempt >= 2 else None,
            )
            if reply_content and reply_content.strip():
                if pre_send_check_fn:
                    try:
                        if pre_send_check_fn():
                            concurrent_arrival = True
                    except Exception:
                        pass
                if (prefix_sender or concurrent_arrival) and not target.get("is_private") and s and s not in ("群友", "未知", "bot") and not reply_content.startswith(f"@{s}"):
                    reply_content = f"@{s} {reply_content}"
                ok, send_res = x11_send_text(reply_content)
                if ok:
                    save_msg("bot", reply_content, is_bot=True)
                    mark_seen("bot", reply_content)
                    mark_seen(s, c, only_if_missing=True)
                    return True, reply_content, concurrent_arrival
                else:
                    log_msg(f"x11 发送文本失败: {send_res}，尝试 UI 自愈排错...")
                    recover_wechat_ui_state()
            else:
                log_msg(f"回复内容为空 (第 {attempt} 次)，触发 UI 排错自愈与重试...")
                recover_wechat_ui_state()
                time.sleep(1.0)
        except Exception as err:
            log_msg(f"回复流程异常 (第 {attempt} 次): {err}")
            recover_wechat_ui_state()
            time.sleep(1.0)

    # 必须回应的显式指令 (is_explicit)：若多次重试仍未成功，启动最终兜底回复，严防卡顿沉默
    if is_explicit:
        try:
            log_msg(f"触发必须回应紧急保底回复机制 (sender={s}, query={c[:25]})")
            recover_wechat_ui_state()
            emergency_reply = get_persona_error_reply(c)
            if (prefix_sender or concurrent_arrival) and not target.get("is_private") and s and s not in ("群友", "未知", "bot"):
                emergency_reply = f"@{s} {emergency_reply}"
            ok, _ = x11_send_text(emergency_reply)
            if ok:
                save_msg("bot", emergency_reply, is_bot=True)
                mark_seen("bot", emergency_reply)
                mark_seen(s, c, only_if_missing=True)
                return True, emergency_reply, concurrent_arrival
        except Exception as ee:
            log_msg(f"紧急保底回复发送失败: {ee}")

    return False, "", concurrent_arrival


def is_row0_file_helper(img, w) -> bool:
    """Check strictly inside Row 0's avatar box for File Transfer Assistant's emerald-green + white folder icon.
    Avoids false positives from WeChat 4.1's active row selection background RGB(21, 172, 112).
    """
    try:
        emerald_cnt = 0
        white_cnt = 0
        for y in range(w["y"] + 98, w["y"] + 121, 2):
            for x in range(w["x"] + 82, w["x"] + 105, 2):
                r, g, b = img.getpixel((x, y))[:3]
                if r < 15 and g > 185 and b < 105:
                    emerald_cnt += 1
                elif r > 240 and g > 240 and b > 240:
                    white_cnt += 1
        return emerald_cnt >= 20 and white_cnt >= 6
    except Exception:
        return False


def find_maga_sidebar_y(img, w):
    """
    动态判定 MAGA 在侧边栏的准确行坐标：
    若第 0 行为文件传输助手（绿色文件夹图标），MAGA 在第 1 行 (w["y"] + 185)；
    否则 MAGA 在第 0 行 (w["y"] + 112)。
    """
    if is_row0_file_helper(img, w):
        return w["y"] + 185
    return w["y"] + 112


def scroll_chat_to_bottom(w):
    """向右侧聊天记录区域发送 End 键，确保视野绝对对齐至最底部最新消息并消除悬停。"""
    if not display or not xtest:
        return
    d = None
    try:
        d = display.Display(":99")
        chat_x = w["x"] + int(w["width"] * 0.55)
        chat_y = w["y"] + int(w["height"] * 0.50)
        xtest.fake_input(d, X.MotionNotify, x=chat_x, y=chat_y)
        d.sync()
        time.sleep(0.03)
        xtest.fake_input(d, X.ButtonPress, 1)
        xtest.fake_input(d, X.ButtonRelease, 1)
        d.sync()
        time.sleep(0.03)
        end_kc = d.keysym_to_keycode(XK.XK_End)
        xtest.fake_input(d, X.KeyPress, end_kc)
        xtest.fake_input(d, X.KeyRelease, end_kc)
        d.sync()
    except Exception as e:
        pass
    finally:
        if d:
            try:
                d.close()
            except Exception:
                pass


def find_sidebar_red_badges(img, w):
    """
    全面扫描左侧会话列表中的未读红点（红点颜色 R>200, G<90, B<90，位于头像右上角区域）。
    返回字典:
    {
        'maga': (x, y) or None,    # 主群聊【MAGA】自身的未读红点
        'active': (x, y) or None,  # 当前处于活跃绿色高亮状态的会话积压的未读红点
        'private': (x, y) or None, # 其他非活跃会话（如管理员私聊）的未读红点
    }
    """
    maga_badge = None
    active_badge = None
    private_badge = None

    # 会话列表头像右上角红点扫描区域（避开最左侧导航栏图标）
    sx1 = w["x"] + 95
    sy1 = w["y"] + 70
    sx2 = w["x"] + 130
    sy2 = min(w["y"] + w["height"] - 30, w["y"] + 450)

    # 动态检测第 0 行是否为文件传输助手
    has_file_helper = is_row0_file_helper(img, w)
    maga_row_idx = 1 if has_file_helper else 0

    sub = img.crop((sx1, sy1, sx2, sy2))
    px = sub.load()
    img_px = img.load()
    sw, sh = sub.size

    visited_rows = set()
    for y in range(0, sh, 2):
        abs_y = sy1 + y
        # 每个会话行高 68 像素，起点为 w["y"] + 73
        row_idx = (abs_y - (w["y"] + 73)) // 68
        if row_idx < 0:
            continue
        if row_idx in visited_rows:
            continue

        for x in range(0, sw, 2):
            r, g, b = px[x, y][:3]
            if r > 200 and g < 90 and b < 90:
                visited_rows.add(row_idx)
                row_center_y = w["y"] + 73 + row_idx * 68 + 36
                target_pos = (w["x"] + 170, row_center_y)

                # 判定该行背景是否为当前活跃（绿色高亮: g>140 and r<60）
                sample_r, sample_g, sample_b = img_px[w["x"] + 170, row_center_y][:3]
                is_active = (sample_g > 140 and sample_r < 60)

                if row_idx == maga_row_idx:
                    # 这是主群聊 MAGA 的红点！绝不可误认为私聊！
                    maga_badge = target_pos
                    if is_active:
                        active_badge = target_pos
                elif row_idx == 0 and has_file_helper:
                    # 文件传输助手，忽略
                    pass
                else:
                    # 其他会话行（私聊或其它群聊）
                    if is_active:
                        active_badge = target_pos
                    elif not private_badge:
                        private_badge = target_pos
                break

    return {"maga": maga_badge, "active": active_badge, "private": private_badge}


def switch_to_chat(chat_name, w=None):
    """
    Switch WeChat window to a target chat/group.
    If target is focus_chat (e.g. MAGA), dynamically click MAGA's session row and scroll to bottom.
    """
    if not chat_name:
        return False
    if w is None:
        _, wins = capture_screen_pil()
        if not wins:
            return False
        w = wins[0]

    cfg = load_config()
    focus_chat = cfg.get("focus_chat", "MAGA")
    if chat_name == focus_chat:
        img_now, _ = capture_screen_pil()
        maga_y = find_maga_sidebar_y(img_now, w)
        pinned_x = w["x"] + 170
        x11_click(pinned_x, maga_y)
        log_msg(f"直接点击侧边栏会话行(x={pinned_x}, y={maga_y})切换回主关注群聊【{chat_name}】并消除未读角标")
        time.sleep(0.3)
        scroll_chat_to_bottom(w)
        return True

    # 切换至私聊或其他非置顶会话：先清理残留 xclip
    try:
        subprocess.run(["pkill", "-f", "xclip"], stderr=subprocess.DEVNULL)
    except Exception:
        pass

    search_x = w["x"] + 169
    search_y = w["y"] + 59
    x11_click(search_x, search_y)
    time.sleep(0.12)

    d = display.Display(":99")
    try:
        ctrl_kc = d.keysym_to_keycode(XK.XK_Control_L)
        a_kc = d.keysym_to_keycode(XK.XK_a)
        bs_kc = d.keysym_to_keycode(XK.XK_BackSpace)
        v_kc = d.keysym_to_keycode(XK.XK_v)
        ret_kc = d.keysym_to_keycode(XK.XK_Return)
        esc_kc = d.keysym_to_keycode(XK.XK_Escape)

        # Clear existing search input
        xtest.fake_input(d, X.KeyPress, ctrl_kc)
        xtest.fake_input(d, X.KeyPress, a_kc)
        xtest.fake_input(d, X.KeyRelease, a_kc)
        xtest.fake_input(d, X.KeyRelease, ctrl_kc)
        d.sync()
        time.sleep(0.04)
        xtest.fake_input(d, X.KeyPress, bs_kc)
        xtest.fake_input(d, X.KeyRelease, bs_kc)
        d.sync()
        time.sleep(0.06)

        # Paste target chat name
        env = os.environ.copy()
        env["DISPLAY"] = ":99"
        p = subprocess.Popen(
            ["/usr/local/bin/xclip", "-selection", "clipboard", "-i"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
        )
        try:
            p.communicate(input=chat_name.encode("utf-8"), timeout=0.8)
        except Exception:
            p.kill()

        xtest.fake_input(d, X.KeyPress, ctrl_kc)
        xtest.fake_input(d, X.KeyPress, v_kc)
        xtest.fake_input(d, X.KeyRelease, v_kc)
        xtest.fake_input(d, X.KeyRelease, ctrl_kc)
        d.sync()
        time.sleep(0.3)

        # Press Return to open top matched search result
        xtest.fake_input(d, X.KeyPress, ret_kc)
        xtest.fake_input(d, X.KeyRelease, ret_kc)
        d.sync()
        time.sleep(0.35)
        return True
    except Exception as e:
        log_msg(f"switch_to_chat 异常: {e}")
        return False
    finally:
        d.close()



_last_floating_click_ts = 0.0
_last_floating_click_pos = (0, 0)


def check_and_click_floating_pill(img, w):
    """
    自动检测并点击微信聊天区域右上方的绿色浮动跳转胶囊
    （如 '林明露提到了你' 或 'x条新消息'），确保聊天窗口实时对齐至最新消息位置。
    """
    global _last_floating_click_ts, _last_floating_click_pos
    now = time.time()
    if now - _last_floating_click_ts < 2.5:
        return False
    try:
        px1 = w["x"] + int(w["width"] * 0.70)
        py1 = w["y"] + 70
        px2 = w["x"] + w["width"] - 15
        py2 = w["y"] + 155
        crop = img.crop((px1, py1, px2, py2))
        cw, ch = crop.size
        found_green = False
        target_x, target_y = None, None
        for y in range(0, ch, 2):
            for x in range(0, cw, 2):
                r, g, b, *a = crop.getpixel((x, y))
                if g > 150 and r < 80 and b < 120:
                    found_green = True
                    target_x = px1 + x
                    target_y = py1 + y
                    break
            if found_green:
                break
        if found_green and target_x and target_y:
            _last_floating_click_ts = now
            _last_floating_click_pos = (target_x, target_y)
            log_msg(f"【自愈对齐】检测到聊天区域浮动提示胶囊，正在点击归位: ({target_x}, {target_y})")
            x11_click(target_x, target_y)
            time.sleep(0.35)
            return True
    except Exception as e:
        pass
    return False


def monitor_loop():
    prev_crop = Image.new("L", (160, 120), 0)
    anim_mask = None
    force_rescan = False
    reply_task_queue = deque()
    last_check_reply_ts = 0.0
    global last_recorded_text, last_bot_reply_ts, last_replied_user, last_reply_text, last_send_ts, _last_loop_heartbeat
    log_msg("监控循环已启动 (WeChat 4.1 + Kimi Vision + FIFO 任务队列 + Local Memory + 关注点机制)")

    is_in_private_chat = False
    private_chat_opened_ts = 0.0
    initial_focus_done = False
    last_heal_check_ts = 0.0
    last_cleanup_ts = 0.0
    no_wechat_win_streak = 0
    modal_dismiss_streak = 0

    def is_in_task_queue(sender, content):
        norm_c = normalize_dedup_text(content)
        norm_s = normalize_dedup_sender(sender)
        for item in reply_task_queue:
            if normalize_dedup_sender(item.get("sender")) == norm_s and normalize_dedup_text(item.get("content")) == norm_c:
                return True
        return False

    while True:
        try:
            _last_loop_heartbeat = time.time()
            ensure_processes()
            cfg = load_config()
            focus_chat = cfg.get("focus_chat", "MAGA")
            admin_users = cfg.get("admin_users", ["林明露", "枫"])
            auto_switch_private = cfg.get("auto_switch_private", True)

            img, wins = capture_screen_pil()
            with _screen_cache_lock:
                _latest_screen_pil = img
                _latest_win_box = None

            if check_and_dismiss_logout_modal(img):
                modal_dismiss_streak += 1
                if modal_dismiss_streak >= 3:
                    log_msg(f"⚠️ 弹窗连续触发关闭 {modal_dismiss_streak} 次，执行高级排错自愈...")
                    recover_wechat_ui_state()
                if modal_dismiss_streak >= 6:
                    log_msg("🚨 弹窗连续触发 6 次仍未解除，执行微信客户端深度自愈重启...")
                    restart_wechat_client()
                    modal_dismiss_streak = 0
                time.sleep(0.3)
                img, wins = capture_screen_pil()
                with _screen_cache_lock:
                    _latest_screen_pil = img
            else:
                modal_dismiss_streak = max(0, modal_dismiss_streak - 1)

            if wins:
                no_wechat_win_streak = 0
                w = wins[0]
                pad = 12
                box = (
                    max(0, w["x"] - pad),
                    max(0, w["y"] - pad),
                    min(img.width, w["x"] + w["width"] + pad),
                    min(img.height, w["y"] + w["height"] + pad),
                )
                with _screen_cache_lock:
                    _latest_screen_pil = img
                    _latest_win_box = box

                # 初始启动锚定：若主群聊配置存在，初次启动确保窗口聚焦于关注群聊
                if not initial_focus_done and focus_chat and w["width"] >= 550:
                    initial_focus_done = True
                    log_msg(f"[关注点初始化] 确保初始窗口锚定在主关注群聊【{focus_chat}】...")
                    switch_to_chat(focus_chat, w)
                    time.sleep(0.5)
                    img, wins = capture_screen_pil()
                    w = wins[0]

                if w["width"] >= 550 and cfg.get("auto_reply", True):
                    badges = find_sidebar_red_badges(img, w)

                    # 0. 主群聊未读对齐：若不在私聊状态，且检测到 MAGA 存在未读红点，点击 MAGA 消除红点并强制滚到底部
                    if not is_in_private_chat and badges.get("maga"):
                        maga_pos = badges["maga"]
                        log_msg(f"[主群聊未读对齐] 检测到主群聊【{focus_chat}】存在未读角标 (pos={maga_pos})，点击消除未读并滚至最新底部...")
                        x11_click(maga_pos[0], maga_pos[1])
                        time.sleep(0.3)
                        scroll_chat_to_bottom(w)
                        force_rescan = True
                        prev_crop = None

                    # 1. 自愈已读对齐：若当前活跃会话自身存在未读红点（因停留在历史@处导致新消息积压），点击该会话消除红点并强制滚到底部
                    elif not is_in_private_chat and badges.get("active"):
                        act_pos = badges["active"]
                        log_msg(f"[自愈已读对齐] 检测到当前主群聊存在未读红点 (pos={act_pos})，点击消除未读并滚至最新底部...")
                        x11_click(act_pos[0], act_pos[1])
                        time.sleep(0.3)
                        scroll_chat_to_bottom(w)
                        force_rescan = True
                        prev_crop = None

                    # 2. 关注点机制：主群聊闲置、无待回复队列且主群无未读红点时，若侧边栏检测到私聊未读红点，自动切入私聊
                    if auto_switch_private and not reply_task_queue and not is_in_private_chat and not badges.get("maga") and (time.time() - last_send_ts > 2.5):
                        priv_pos = badges.get("private")
                        if priv_pos:
                            log_msg(f"[关注点调度] 主群聊【{focus_chat}】当前闲置，检测到侧边栏私聊未读红点: {priv_pos}，切换私聊会话...")
                            x11_click(priv_pos[0], priv_pos[1])
                            time.sleep(0.5)
                            img, wins = capture_screen_pil()
                            is_in_private_chat = True
                            private_chat_opened_ts = time.time()
                            force_rescan = True
                            prev_crop = None
                            anim_mask = None

                    # 3. UI 自愈守卫：若处于群聊状态且超过 8 秒未发消息，检查 MAGA 是否处于绿色高亮激活状态
                    if not is_in_private_chat and not reply_task_queue and (time.time() - last_send_ts > 8.0):
                        if time.time() - last_heal_check_ts > 15.0:
                            last_heal_check_ts = time.time()
                            maga_y = find_maga_sidebar_y(img, w)
                            sr, sg, sb = img.getpixel((w["x"] + 170, maga_y))[:3]
                            maga_is_active = (sg > 140 and sr < 60)
                            if not maga_is_active:
                                log_msg(f"[UI自愈守卫] 检测到当前主关注群聊【{focus_chat}】未处于激活高亮状态，点击(x={w['x'] + 170}, y={maga_y})恢复置顶群聊...")
                                x11_click(w["x"] + 170, maga_y)
                                time.sleep(0.3)
                                scroll_chat_to_bottom(w)
                                force_rescan = True
                                prev_crop = None

                    if time.time() - last_cleanup_ts > 3600:
                        last_cleanup_ts = time.time()
                        cleanup_old_images(max_days=7)

                    # 自愈对齐：检测是否有浮动跳转胶囊（如 'xx提到了你' 或 'x条新消息'）
                    if check_and_click_floating_pill(img, w):
                        force_rescan = True
                        prev_crop = None

                    rx1 = w["x"] + int(w["width"] * 0.33)
                    ry1 = w["y"] + int(w["height"] * 0.38)
                    rx2 = w["x"] + int(w["width"] * 0.80)
                    ry2 = w["y"] + w["height"] - 140
                    cur_crop = img.crop((rx1, ry1, rx2, ry2)).convert("L").resize((160, 120))

                    # 阶段一 (Producer)：检测画面新动态或思考期插话，扫描并推入 FIFO 任务队列
                    if force_rescan or (time.time() - last_send_ts > 2.2):
                        if prev_crop is not None:
                            diff = ImageChops.difference(cur_crop, prev_crop)
                            if anim_mask is not None and not force_rescan:
                                diff.paste(0, mask=anim_mask)
                            mean_diff = ImageStat.Stat(diff).mean[0]
                            if force_rescan or (mean_diff > 1.2 and (time.time() - last_check_reply_ts > 1.8)):
                                was_force_rescan = force_rescan
                                log_msg(f"检测到聊天窗口新动态 (diff={mean_diff:.2f}, force={force_rescan})，分析最新消息...")
                                force_rescan = False
                                time.sleep(0.25)
                                img2, _ = capture_screen_pil()
                                chat_box = (
                                    w["x"] + int(w["width"] * 0.29),
                                    w["y"] + 8,
                                    w["x"] + w["width"] - 8,
                                    w["y"] + w["height"] - 125,
                                )
                                chat_img = img2.crop(chat_box)
                                new_crop = img2.crop((rx1, ry1, rx2, ry2)).convert("L").resize((160, 120))
                                last_check_reply_ts = time.time()

                                bot_names = [b for b in cfg.get("bot_names", ["AIbot", "Albot", "aibot", "bot"]) if b.strip() != "@"]
                                trigger_mode = cfg.get("trigger_mode", "mention_only")

                                try:
                                    session_active = (time.time() - last_bot_reply_ts < 30) and bool(last_replied_user)
                                    raw_msgs = parse_recent_messages_with_vision(
                                        chat_img, bot_names, last_replied_user=last_replied_user, session_active=session_active, chat_box=chat_box, is_private_chat=is_in_private_chat
                                    )
                                    if not is_in_private_chat and raw_msgs:
                                        cleaned_raw = []
                                        for m_item in raw_msgs:
                                            m_in = m_item.get("is_incoming", True)
                                            m_s = m_item.get("sender", "")
                                            m_c = (m_item.get("content") or "").strip()
                                            if m_in and is_unknown_placeholder_sender(m_s) and not is_explicit_bot_invocation(m_c):
                                                log_msg(f"【顶边残缺气泡过滤】忽略无昵称残缺气泡 (sender={m_s or '空'}): {m_c[:35]}")
                                                continue
                                            cleaned_raw.append(m_item)
                                        raw_msgs = cleaned_raw

                                    cur_session_key = focus_chat if not is_in_private_chat else (raw_msgs[0].get("sender", "好友") if raw_msgs else focus_chat)
                                    for m_item in raw_msgs:
                                        r_img = m_item.get("referenced_image")
                                        m_sender = m_item.get("sender", "")
                                        if isinstance(r_img, dict) and r_img.get("has_image"):
                                            if r_img.get("_crop_box") and not r_img.get("_img_bytes"):
                                                try:
                                                    cb = tuple(r_img["_crop_box"])
                                                    buf = io.BytesIO()
                                                    chat_img.crop(cb).save(buf, format="PNG")
                                                    r_img["_img_bytes"] = buf.getvalue()
                                                except Exception:
                                                    pass
                                            if is_bot_sent_image(r_img, chat_img) and not is_explicit_bot_invocation(m_item.get("content", "")):
                                                m_item["is_incoming"] = False
                                                m_item["sender"] = "bot"
                                                continue

                                    reply_candidates = []
                                    new_msg_count = 0
                                    batch_ts = time.time()
                                    global last_processed_ts

                                    # 1. 逐条单调递增时间戳水位线与已见索引定位 (floor_ts + seen_indices)：
                                    # 微信窗口自上而下严格按时间由旧到新排列 (t_0 <= t_1 <= ... <= t_n)。
                                    # 即使上方某条消息因 OCR 抖动暂时未命中去重，后续已见气泡或图片仍可推进 floor_ts 与 seen_indices，
                                    # 同时绝不会越过未见新消息吞掉该条消息！
                                    last_bot_idx = -1
                                    for idx, m_item in enumerate(raw_msgs):
                                        m_in = m_item.get("is_incoming", True)
                                        m_c = (m_item.get("content") or "").strip()
                                        if m_c and not is_explicit_bot_invocation(m_c) and not m_in:
                                            last_bot_idx = idx

                                    seen_indices = set()
                                    msg_floor_ts = [0.0] * len(raw_msgs)
                                    floor_ts = 0.0
                                    consumed_counts = {}
                                    for idx, m_item in enumerate(raw_msgs):
                                        msg_floor_ts[idx] = floor_ts
                                        m_in = m_item.get("is_incoming", True)
                                        m_s = m_item.get("sender", "群友")
                                        m_c = (m_item.get("content") or "").strip()
                                        if not m_c:
                                            seen_indices.add(idx)
                                            continue
                                        if is_explicit_bot_invocation(m_c):
                                            m_in = True
                                        if not m_in:
                                            matched_bot_t = match_and_consume_seen_ts("bot", m_c, floor_ts, consumed_counts)
                                            seen_indices.add(idx)
                                            if matched_bot_t is not None:
                                                floor_ts = max(floor_ts, matched_bot_t)
                                            elif idx == last_bot_idx and last_bot_db_ts >= floor_ts - 1.5:
                                                floor_ts = max(floor_ts, last_bot_db_ts)
                                            mark_seen("bot", m_c, ts=floor_ts or last_processed_ts, only_if_missing=True)
                                        else:
                                            matched_t = match_and_consume_seen_ts(m_s, m_c, floor_ts, consumed_counts)
                                            if matched_t is None:
                                                r_img = m_item.get("referenced_image")
                                                if isinstance(r_img, dict) and r_img.get("has_image"):
                                                    matched_t = match_seen_image_ts(m_s, r_img, chat_img, min_ts=floor_ts)
                                            if matched_t is None and idx == 0:
                                                matched_t = match_scrolled_top_fragment_ts(m_c, min_ts=floor_ts)
                                            if matched_t is not None or is_in_task_queue(m_s, m_c):
                                                seen_indices.add(idx)
                                                if matched_t is not None:
                                                    floor_ts = max(floor_ts, matched_t)
                                                mark_seen(m_s, m_c, ts=matched_t or floor_ts or last_processed_ts, only_if_missing=True)

                                    # 1.5 预落盘当前批次内所有新图片，避免同屏“先文后图”乱序时语义找图捞到历史旧图或他人表情包
                                    for idx, msg_item in enumerate(raw_msgs):
                                        if idx in seen_indices:
                                            continue
                                        cur_min_ts = msg_floor_ts[idx]
                                        m_in = msg_item.get("is_incoming", True)
                                        m_s = msg_item.get("sender", "群友")
                                        m_c = msg_item.get("content", "").strip()
                                        if is_explicit_bot_invocation(m_c):
                                            m_in = True
                                        if not m_c or is_recent_duplicate(m_s, m_c, min_ts=cur_min_ts) or is_in_task_queue(m_s, m_c):
                                            continue
                                        r_img = msg_item.get("referenced_image", {})
                                        if m_in and isinstance(r_img, dict) and r_img.get("has_image"):
                                            if match_seen_image_ts(m_s, r_img, chat_img, min_ts=cur_min_ts) is not None:
                                                msg_item["_dup_img_skip"] = True
                                                continue
                                            if m_s not in ["我们自己", "bot", "AIbot", "Albot", "aibot"] and not is_unknown_placeholder_sender(m_s):
                                                pre_saved = save_incoming_image(m_s, r_img, chat_img, msg_ts=batch_ts)
                                                if pre_saved:
                                                    r_img["local_path"] = pre_saved
                                                    msg_item["_pre_saved_img_path"] = pre_saved
                                                r_img["ts"] = batch_ts
                                                r_img["sender"] = m_s
                                                pre_sess = m_s if is_in_private_chat else focus_chat
                                                last_received_images[pre_sess] = r_img

                                    # 2. 仅对未命中历史水位线的增量新消息打上批次时间戳 batch_ts 并按批次处理
                                    for idx, msg_item in enumerate(raw_msgs):
                                        if idx in seen_indices:
                                            continue
                                        cur_min_ts = msg_floor_ts[idx]
                                        is_in = msg_item.get("is_incoming", True)
                                        s = msg_item.get("sender", "群友")
                                        c = msg_item.get("content", "").strip()
                                        is_m = msg_item.get("is_mentioned", False)
                                        is_f = msg_item.get("is_followup", False)
                                        q_info = msg_item.get("quote", {})
                                        img_info = msg_item.get("referenced_image", {})
                                        file_att = msg_item.get("file_attachment", {})

                                        if not c:
                                            continue

                                        # Deduplicate against messages after per-message floor_ts & pending queue
                                        if is_recent_duplicate(s, c, min_ts=cur_min_ts) or is_in_task_queue(s, c):
                                            continue

                                        # 检查是否为最高优先级强行召唤指令 (@AIbot 或 bot 开头)
                                        is_explicit = is_explicit_bot_invocation(c)
                                        if is_explicit:
                                            is_in = True
                                            is_m = True

                                        # Format recorded text with card, quote, image and file tags
                                        card_info = msg_item.get("article_card", {})
                                        has_card = card_info.get("is_card", False) if isinstance(card_info, dict) else False
                                        has_q = q_info.get("has_quote", False) if isinstance(q_info, dict) else False
                                        has_img = img_info.get("has_image", False) if isinstance(img_info, dict) else False
                                        has_file = file_att.get("has_file", False) if isinstance(file_att, dict) else False

                                        if msg_item.get("_dup_img_skip") or (not msg_item.get("_pre_saved_img_path") and has_img and match_seen_image_ts(s, img_info, chat_img, min_ts=cur_min_ts) is not None):
                                            log_msg(f"【图片指纹去重】同一张图片 OCR 描述变化，按 dHash 自动去重跳过 (sender={s})")
                                            mark_seen(s, c, ts=batch_ts, only_if_missing=True)
                                            continue

                                        new_msg_count += 1

                                        file_info = None
                                        session_key = s if is_in_private_chat else focus_chat
                                        if has_file and file_att.get("file_name"):
                                            fn = file_att["file_name"].strip()
                                            log_msg(f"检测到聊天中发送的文件附件: {fn} (大小: {file_att.get('file_size')})")
                                            fp = find_received_file(fn)
                                            if fp:
                                                fc = parse_file_content(fp)
                                                file_info = {
                                                    "has_file": True,
                                                    "file_name": fn,
                                                    "file_size": file_att.get("file_size", ""),
                                                    "file_path": fp,
                                                    "file_content": fc,
                                                    "ts": time.time(),
                                                }
                                                last_received_files[session_key] = file_info
                                                log_msg(f"成功定位并解析文件 [{fn}] -> {fp} (提取正文长度: {len(fc)} 字)")
                                            else:
                                                log_msg(f"未能即时在磁盘定位文件 [{fn}]")

                                        rec_c = c
                                        if has_card and card_info.get("title"):
                                            c_title = card_info.get("title", "").strip()
                                            c_src = card_info.get("source", "").strip()
                                            c_url = card_info.get("url", "").strip()
                                            card_prefix = f"[分享文章卡片: 《{c_title}》" + (f" 来源: {c_src}" if c_src else "") + (f" 链接: {c_url}" if c_url else "") + "]"
                                            clean_tail = re.sub(r'^\[(?:发送文件|分享卡片|分享文章卡片)[:：][^\]]*\]\s*', '', rec_c).strip()
                                            rec_c = card_prefix + (" " + clean_tail if clean_tail and clean_tail != c_title else "")
                                        if has_q and q_info.get("quoted_content"):
                                            rec_c = f"[引用 {q_info.get('quoted_sender')}: {str(q_info.get('quoted_content'))[:35]}] " + rec_c
                                        saved_img_path = msg_item.get("_pre_saved_img_path")
                                        if is_in and has_img and img_info and s not in ["我们自己", "bot", "AIbot", "Albot", "aibot"]:
                                            if not saved_img_path:
                                                # 立即执行本地图片持久化落盘 (原图提取 + 气泡切片双保险)
                                                saved_img_path = save_incoming_image(s, img_info, chat_img, msg_ts=batch_ts)
                                            if saved_img_path:
                                                img_info["local_path"] = saved_img_path
                                            if not is_unknown_placeholder_sender(s):
                                                img_info["ts"] = batch_ts
                                                img_info["sender"] = s
                                                last_received_images[session_key] = img_info
                                            if img_info.get("image_type"):
                                                rec_c = f"[附图: {img_info.get('image_type')}] " + rec_c
                                        if has_file and file_att.get("file_name"):
                                            rec_c = f"[文件: {file_att.get('file_name')}] " + (rec_c if rec_c and not rec_c.startswith("[发送文件") else "")

                                        # 占位未知昵称的背景消息绝不污染历史库；若显式 @bot 则允许正常回复
                                        if (not is_in_private_chat) and is_in and is_unknown_placeholder_sender(s) and not is_explicit:
                                            mark_seen(s, c, ts=batch_ts)
                                            continue

                                        # 写入当前批次时间戳 batch_ts 并立即注册去重时间戳，持久化关联本地图片路径
                                        if not ((not is_in_private_chat) and is_in and is_unknown_placeholder_sender(s)):
                                            save_msg(s, rec_c, is_bot=not is_in, is_mentioned=is_m, msg_ts=batch_ts, image_path=saved_img_path)
                                        mark_seen(s, c, ts=batch_ts)
                                        last_processed_ts = batch_ts

                                        if not is_in:
                                            log_msg(f"提取自身发送消息: {c[:25]}，已记入本地历史")
                                            continue

                                        # 1. Stop command detection (e.g. "bot 别接话", "闭嘴")
                                        if is_stop_command(c):
                                            log_msg(f"检测到停用/闭嘴指令: '{c}'，立即清空连续追问会话")
                                            mark_seen(s, c)
                                            last_replied_user = ""
                                            last_bot_reply_ts = 0.0
                                            continue

                                        # 2. Trivial message / emoji reaction filter (显式呼叫指令和发送文件绝对不拦截)
                                        if is_trivial_or_reaction(c) and not is_explicit and not has_file:
                                            log_msg(f"过滤非实质提问消息 (表情/标点/附和): '{c}'，不触发回复")
                                            mark_seen(s, c)
                                            continue

                                        # 3. Third-person mention correction (显式呼叫指令绝对不降级)
                                        if is_m and not is_explicit and not is_genuine_mention(c, bot_names):
                                            log_msg(f"更正误报呼叫 (第三人称提及而非召唤): '{c}' -> is_m设为False")
                                            is_m = False

                                        # 4. Follow-up intent verification
                                        valid_followup = False
                                        if session_active and (s == last_replied_user or last_replied_user in s or s in last_replied_user) and is_f:
                                            if has_followup_intent(c):
                                                valid_followup = True
                                                log_msg(f"有效连续追问命中 (用户={s}, 30秒窗口内): '{c}'")
                                            else:
                                                log_msg(f"追问窗口内但缺少明确追问疑问/指令意图: '{c}' -> 跳过回复")

                                        # 5. Quote bot verification
                                        valid_quote_reply = False
                                        if has_q:
                                            q_s = str(q_info.get("quoted_sender", "")).lower()
                                            if any(bn in q_s for bn in ["bot", "albot", "aibot", "微信小号"]) or q_s == "":
                                                if has_followup_intent(c) or (len(c) >= 6 and not is_trivial_or_reaction(c)):
                                                    valid_quote_reply = True
                                                    log_msg(f"用户引用 bot 消息并提出实质内容: '{c}' -> 触发回复")
                                                else:
                                                    log_msg(f"用户引用 bot 消息但仅为简短附和/闲聊: '{c}' -> 跳过回复")

                                        if is_in_private_chat:
                                            is_admin = (not admin_users) or any(adm in s or s in adm for adm in admin_users)
                                            if not is_admin:
                                                log_msg(f"[私聊权限拦截] 私聊发送者【{s}】不在管理员白名单 {admin_users}，不予回复")
                                                should_reply = False
                                            else:
                                                should_reply = True
                                        else:
                                            should_reply = is_explicit or (trigger_mode == "all") or is_m or valid_followup or valid_quote_reply

                                        log_msg(f"消息队列提取: sender={s}, content={c[:30]}, is_explicit={is_explicit}, is_m={is_m}, valid_f={valid_followup}, valid_q={valid_quote_reply}, is_priv={is_in_private_chat}, should_reply={should_reply}")

                                        if should_reply:
                                            if isinstance(img_info, dict) and img_info.get("has_image") and img_info.get("_crop_box"):
                                                try:
                                                    cb = tuple(img_info["_crop_box"])
                                                    buf = io.BytesIO()
                                                    chat_img.crop(cb).save(buf, format="PNG")
                                                    img_info["_img_bytes"] = buf.getvalue()
                                                except Exception:
                                                    pass

                                            # 关联当前消息中的文件或该会话最近 10 分钟内上传的文件
                                            target_file_info = file_info
                                            if not target_file_info and session_key in last_received_files:
                                                recent_f = last_received_files[session_key]
                                                if time.time() - recent_f.get("ts", 0) < 600:
                                                    f_kws = ["文件", "文档", "代码", "表格", "pdf", "excel", "word", "论文", "附件", "数据", "总结", "分析", "看下", "讲了什么", "bug", "报错", "算一下", "计算", "研报"]
                                                    if any(kw in c.lower() for kw in f_kws) or is_in_private_chat:
                                                        target_file_info = recent_f
                                                        log_msg(f"为用户提问关联最近上传的文件: {recent_f.get('file_name')}")

                                            # 关联当前消息中的图片或本地持久化历史图片
                                            target_img_info = None

                                            # 1. 微信“引用看图”首要原则：如果消息带引用 (has_q=True)，优先通过引用溯源被引用的真实高清大图！
                                            # 绝不使用本条消息气泡自带的 28x42 微型缩略图
                                            if has_q:
                                                matched_rec = find_image_for_query(c, quote_info=q_info, session_key=session_key, asker=s)
                                                if matched_rec:
                                                    log_msg(f"【引用看图命中】成功溯源被引用的真实高清大图: {matched_rec['image_path']} (来自: {matched_rec.get('sender')})")
                                                    target_img_info = {
                                                        "has_image": True,
                                                        "local_path": matched_rec["image_path"],
                                                        "image_type": matched_rec.get("image_type", "图片"),
                                                        "ocr_and_detail": matched_rec.get("ocr_and_detail", ""),
                                                        "sender": matched_rec.get("sender", ""),
                                                        "_screen_pos": matched_rec.get("_screen_pos"),
                                                        "ts": matched_rec.get("ts", 0.0),
                                                    }

                                            # 2. 若不是引用或者引用未匹配到，且当前消息本身是真实附图（且非微缩缩略图）
                                            if not target_img_info and img_info and img_info.get("has_image") and not img_info.get("is_thumbnail"):
                                                target_img_info = img_info

                                            is_card_context = has_card or (has_q and any(kw in str(q_info.get("quoted_content", "")).lower() for kw in ["🔗", "《", "http", "mp.weixin.qq.com", "分享文章卡片"]))
                                            if is_card_context:
                                                # 如果当前会话处于分享文章/卡片上下文中，绝不错误绑定过去的不相关历史图片
                                                target_img_info = None
                                            elif not target_img_info or not target_img_info.get("has_image"):
                                                matched_rec = find_image_for_query(c, quote_info=q_info, session_key=session_key, asker=s)
                                                if matched_rec:
                                                    target_img_info = {
                                                        "has_image": True,
                                                        "local_path": matched_rec["image_path"],
                                                        "image_type": matched_rec.get("image_type", "图片"),
                                                        "ocr_and_detail": matched_rec.get("ocr_and_detail", ""),
                                                        "sender": matched_rec.get("sender", ""),
                                                        "_screen_pos": matched_rec.get("_screen_pos"),
                                                        "ts": matched_rec.get("ts", 0.0),
                                                    }
                                                elif session_key in last_received_images and not (FinancialChartPlugin and FinancialChartPlugin.is_chart_generation_request(c)):
                                                    recent_img = last_received_images[session_key]
                                                    if time.time() - recent_img.get("ts", 0) < 600:
                                                        img_kws = [
                                                            "看图", "读图", "这张图", "这个图", "上面这个图", "上面这张图", "看下这个图", "看下这张图",
                                                            "我的这个图", "我的这张图", "图里", "图上", "截图中", "截图里", "照片里", "图片里",
                                                            "图中的", "图片内容", "图上的字", "这张走势图", "这个走势图", "这张k线图", "这个k线图",
                                                            "解释", "什么意思", "这是啥", "写的啥",
                                                        ]
                                                        is_quote_img = has_q and any(kw in str(q_info.get("quoted_content", "")).lower() for kw in ["[图片]", "照片", "截图"])
                                                        if is_quote_img or any(kw in c.lower() for kw in img_kws) or is_in_private_chat:
                                                            target_img_info = recent_img
                                                            log_msg(f"为用户提问关联会话最近接收的图片: {recent_img.get('image_type')} (来自: {recent_img.get('sender')})")

                                            reply_candidates.append({
                                                "sender": s,
                                                "content": c,
                                                "quote": q_info,
                                                "image": target_img_info,
                                                "file": target_file_info,
                                                "card": card_info if has_card else None,
                                                "is_explicit": is_explicit or is_in_private_chat or has_file,
                                                "is_direct": bool(is_explicit or is_m or valid_quote_reply or is_in_private_chat or has_file),
                                                "is_private": is_in_private_chat,
                                            })
                                        else:
                                            # 不需要回复的消息，直接标记为已处理
                                            mark_seen(s, c)

                                    # 仅在视觉解析成功后才更新 prev_crop，防止超时/503报错吞掉群友消息
                                    if new_msg_count == 0:
                                        raw_diff = ImageChops.difference(new_crop, prev_crop)
                                        m = raw_diff.point(lambda p: 255 if p > 8 else 0).filter(ImageFilter.MaxFilter(5))
                                        if anim_mask is not None:
                                            m = ImageChops.lighter(anim_mask, m)
                                        if ImageStat.Stat(m).mean[0] < 115:
                                            anim_mask = m
                                            log_msg("检测到画面内原地动图/表情包闪烁 (无新消息)，已自动屏蔽动图区域像素波动")
                                    else:
                                        anim_mask = None
                                    prev_crop = new_crop

                                    if reply_candidates:
                                        if is_in_private_chat:
                                            # 1对1私聊中，同一次读取仅回复最新的一条指令/问题，其余历史气泡仅静默标记已读，绝不并发入队
                                            targets_to_enqueue = [reply_candidates[-1]]
                                        else:
                                            # 群聊中：所有直接提问 (@bot / 引用bot) 全部按时间顺序入队；纯追问取最新一条入队
                                            direct_targets = [t for t in reply_candidates if t.get("is_direct")]
                                            targets_to_enqueue = direct_targets if direct_targets else [reply_candidates[-1]]
                                        for cand in reply_candidates:
                                            if cand not in targets_to_enqueue:
                                                mark_seen(cand["sender"], cand["content"])
                                        for t in targets_to_enqueue:
                                            if not is_in_task_queue(t["sender"], t["content"]):
                                                if len(targets_to_enqueue) > 1 or len(reply_task_queue) > 0:
                                                    t["multi_user"] = True
                                                reply_task_queue.append(t)
                                                log_msg(f"[任务队列] 新提问入队: sender={t['sender']}, content={t['content'][:25]} (当前队列长度: {len(reply_task_queue)})")
                                    elif is_in_private_chat and not reply_task_queue:
                                        # 私聊窗口内无有效新提问（如未授权用户或纯表情/已读旧消息），立即切回主群聊
                                        log_msg(f"[关注点恢复] 当前私聊无待回复消息或已处理完毕，切回主关注群聊【{focus_chat}】...")
                                        switch_to_chat(focus_chat, w)
                                        is_in_private_chat = False
                                        time.sleep(0.4)
                                        img_fresh, _ = capture_screen_pil()
                                        prev_crop = img_fresh.crop((rx1, ry1, rx2, ry2)).convert("L").resize((160, 120))
                                        anim_mask = None
                                        force_rescan = False
                                except Exception as ke:
                                    log_msg(f"消息处理异常 (保留 prev_crop 以便下轮立即重试): {ke}")
                        else:
                            prev_crop = cur_crop

                    # 阶段二 (Consumer)：从 FIFO 任务队列取出队首任务执行回复
                    if reply_task_queue:
                        if len(reply_task_queue) > 1:
                            for item in reply_task_queue:
                                item["multi_user"] = True
                        target = reply_task_queue.popleft()
                        s = target["sender"]
                        c = target["content"]
                        is_priv_task = bool(target.get("is_private"))
                        log_msg(f"[任务队列] 开始处理队首任务 (剩余排队: {len(reply_task_queue)} 条): sender={s}, is_priv={is_priv_task}, content={c[:30]}")

                        # 铁律防御：若当前任务是私聊任务，但窗口却不在私聊状态，绝不可在群聊中发送，先确保切回对应私聊会话
                        if is_priv_task and not is_in_private_chat:
                            log_msg(f"[安全防护] 待发送任务为【{s}】的私聊消息，但当前窗口未处于私聊状态，先切入【{s}】私聊会话...")
                            switch_to_chat(s, w)
                            is_in_private_chat = True
                            time.sleep(0.4)

                        t_img = target.get("image") or {}
                        if isinstance(t_img, dict) and t_img.get("has_image"):
                            try:
                                if t_img.get("local_path") and os.path.exists(t_img["local_path"]):
                                    # 若刚发送 (<25s) 的非表情包截图气泡宽度或高度 <230px（如细长手机看盘截图 100x254），按需从预览窗安全提取高清大图
                                    img_tp_str = str(t_img.get("image_type", "")) + str(t_img.get("ocr_and_detail", ""))
                                    img_age = time.time() - float(t_img.get("ts") or 0.0)
                                    if t_img.get("_screen_pos") and 0 <= img_age <= 25 and "表情" not in img_tp_str:
                                        try:
                                            with Image.open(t_img["local_path"]) as chk_im:
                                                need_hd = min(chk_im.width, chk_im.height) < 230
                                        except Exception:
                                            need_hd = False
                                        if need_hd:
                                            capture_hd_image_from_viewer(t_img["_screen_pos"], t_img["local_path"])
                                    try:
                                        shutil.copyfile(t_img["local_path"], "/tmp/wechat_last_photo.png")
                                    except Exception:
                                        pass
                                    log_msg(f"直接使用本地持久化原图并同步最新参考图: {t_img['local_path']}")
                                elif t_img.get("_img_bytes"):
                                    with open("/tmp/wechat_last_photo.png", "wb") as pf:
                                        pf.write(t_img["_img_bytes"])
                                    log_msg(f"已从队列缓存恢复待回复消息图片至 /tmp/wechat_last_photo.png ({len(t_img['_img_bytes'])} 字节)")
                            except Exception as ie:
                                log_msg(f"按需提取消息图片异常: {ie}")

                        def check_new_msg_during_thinking():
                            if prev_crop is None:
                                return False
                            img_chk, _ = capture_screen_pil()
                            chk_crop = img_chk.crop((rx1, ry1, rx2, ry2)).convert("L").resize((160, 120))
                            d_chk = ImageChops.difference(chk_crop, prev_crop)
                            if anim_mask is not None:
                                d_chk.paste(0, mask=anim_mask)
                            m_chk = ImageStat.Stat(d_chk).mean[0]
                            if m_chk > 1.2:
                                log_msg(f"检测到模型思考期间群聊有新消息插入 (diff={m_chk:.2f})，本条发送后将立即扫描入队！")
                                return True
                            return False

                        recent_history = get_recent(limit=15)
                        need_prefix = bool(target.get("multi_user") or len(reply_task_queue) > 0)
                        if is_priv_task:
                            need_prefix = False
                        success, sent_text, had_concurrent_msg = safe_generate_and_reply(
                            target,
                            cfg,
                            recent_history,
                            prefix_sender=need_prefix,
                            pre_send_check_fn=check_new_msg_during_thinking if not is_priv_task else None,
                        )
                        if success:
                            last_recorded_text = sent_text
                            last_reply_text = sent_text
                            last_bot_reply_ts = time.time()
                            last_replied_user = s
                            log_msg(f"更新追问会话状态: 用户={last_replied_user}, 30秒追问窗口开启中")
                            time.sleep(0.7)

                            # 关注点恢复：若当前任务是私聊任务，且私聊任务队列已全部清空，才切回主关注群聊
                            if is_priv_task or is_in_private_chat:
                                if not reply_task_queue:
                                    log_msg(f"[关注点恢复] 管理员私聊回复完成，私聊队列已清空，立即切回主关注群聊【{focus_chat}】...")
                                    switch_to_chat(focus_chat, w)
                                    is_in_private_chat = False
                                    time.sleep(0.5)
                                    img3, _ = capture_screen_pil()
                                    prev_crop = img3.crop((rx1, ry1, rx2, ry2)).convert("L").resize((160, 120))
                                    anim_mask = None
                                    last_send_ts = time.time()
                                    log_msg(f"[关注点恢复] 已成功从私聊切回主群聊【{focus_chat}】，主群聊监控继续运行！")
                                else:
                                    log_msg(f"[关注点保持] 私聊队列仍有待处理任务 ({len(reply_task_queue)} 条)，保持在私聊窗口继续处理...")
                            elif had_concurrent_msg:
                                # 思考期间有人发了新消息！不覆盖 prev_crop，立即在下一轮触发视觉扫描把新消息排入队列
                                force_rescan = True
                                last_send_ts = 0.0
                                last_check_reply_ts = 0.0
                            else:
                                img3, _ = capture_screen_pil()
                                prev_crop = img3.crop((rx1, ry1, rx2, ry2)).convert("L").resize((160, 120))
                                anim_mask = None
                                last_send_ts = time.time()
                        else:
                            log_msg("本次回复未成功，保持未标记已读状态，重置画面快照触发下轮重试")
                            if (is_priv_task or is_in_private_chat) and not reply_task_queue:
                                log_msg(f"[关注点恢复] 私聊重试结束，切回主关注群聊【{focus_chat}】...")
                                switch_to_chat(focus_chat, w)
                                is_in_private_chat = False
                            prev_crop = None
                else:
                    prev_crop = None
                    anim_mask = None
            else:
                no_wechat_win_streak += 1
                prev_crop = None
                anim_mask = None
                if no_wechat_win_streak == 3:
                    log_msg("⚠️ 连续 3 次未找到微信可见主窗口，执行 UI 排错与窗口唤醒...")
                    recover_wechat_ui_state()
                elif no_wechat_win_streak >= 12:
                    log_msg("🚨 连续超过 15 秒丢失微信窗口，执行微信客户端自动重启拉起！")
                    restart_wechat_client()
                    no_wechat_win_streak = 0
        except Exception as e:
            log_msg(f"Monitor error: {e}")

        time.sleep(0.5 if reply_task_queue or force_rescan else 1.2)


LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>管理员登录 - WeChat Bot 控制台</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif; background: #0b0f19; color: #f1f5f9; display: flex; align-items: center; justify-content: center; min-height: 100vh; padding: 20px; }
  .card { background: rgba(30, 41, 59, 0.75); backdrop-filter: blur(16px); -webkit-backdrop-filter: blur(16px); border: 1px solid rgba(255, 255, 255, 0.12); border-radius: 16px; padding: 36px 32px; width: 100%; max-width: 400px; box-shadow: 0 20px 45px rgba(0, 0, 0, 0.6); }
  .logo { font-size: 42px; text-align: center; margin-bottom: 12px; }
  h1 { font-size: 22px; text-align: center; font-weight: 700; margin-bottom: 6px; background: linear-gradient(135deg, #38bdf8, #818cf8); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
  p.sub { font-size: 13px; color: #94a3b8; text-align: center; margin-bottom: 24px; }
  .form-group { margin-bottom: 18px; }
  label { display: block; font-size: 13px; font-weight: 600; color: #cbd5e1; margin-bottom: 8px; }
  input[type="password"] { width: 100%; padding: 12px 14px; background: #090d16; border: 1px solid #334155; border-radius: 8px; color: #fff; font-size: 15px; outline: none; transition: border 0.2s, box-shadow 0.2s; }
  input[type="password"]:focus { border-color: #38bdf8; box-shadow: 0 0 0 3px rgba(56, 189, 248, 0.2); }
  button { width: 100%; padding: 12px; background: linear-gradient(135deg, #0284c7, #2563eb); border: none; border-radius: 8px; color: #fff; font-size: 15px; font-weight: 600; cursor: pointer; transition: transform 0.1s, opacity 0.2s; }
  button:hover { opacity: 0.92; }
  button:active { transform: scale(0.99); }
  .err { display: none; background: rgba(239, 68, 68, 0.15); border: 1px solid #ef4444; color: #fca5a5; padding: 10px; border-radius: 8px; font-size: 13px; text-align: center; margin-bottom: 16px; }
</style>
</head>
<body>
<div class="card">
  <div class="logo">🤖</div>
  <h1>WeChat Bot 控制台</h1>
  <p class="sub">Oracle Singapore • MAGA 智能助手</p>
  <div id="err" class="err"></div>
  <form onsubmit="handleLogin(event)">
    <div class="form-group">
      <label for="pwd">管理员密码</label>
      <input type="password" id="pwd" placeholder="请输入管理员密码..." autofocus required>
    </div>
    <button type="submit" id="btn">验证并登录</button>
  </form>
</div>
<script>
async function handleLogin(e) {
  e.preventDefault();
  const btn = document.getElementById('btn');
  const err = document.getElementById('err');
  const pwd = document.getElementById('pwd').value;
  btn.disabled = true;
  btn.innerText = '正在验证...';
  err.style.display = 'none';
  try {
    const res = await fetch('/api/login', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({password: pwd})
    });
    const d = await res.json();
    if (d.ok) {
      window.location.href = '/';
    } else {
      err.innerText = d.error || '密码错误';
      err.style.display = 'block';
      btn.disabled = false;
      btn.innerText = '验证并登录';
    }
  } catch (ex) {
    err.innerText = '网络连接异常，请重试';
    err.style.display = 'block';
    btn.disabled = false;
    btn.innerText = '验证并登录';
  }
}
</script>
</body>
</html>
"""


HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>WeChat Bot 运维控制台 (Oracle SG)</title>
<style>
  * { box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", sans-serif; background: #0b0f19; color: #e2e8f0; margin: 0; padding: 16px; }
  .header { max-width: 1300px; margin: 0 auto 16px; display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 10px; padding-bottom: 12px; border-bottom: 1px solid #1e293b; }
  .title-group { display: flex; align-items: center; gap: 10px; }
  h1 { font-size: 20px; font-weight: 700; margin: 0; background: linear-gradient(135deg, #38bdf8, #818cf8); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
  .status-badges { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .badge { display: inline-flex; align-items: center; gap: 4px; padding: 4px 10px; border-radius: 9999px; font-size: 12px; font-weight: 600; }
  .badge-ok { background: rgba(16, 185, 129, 0.2); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.4); }
  .badge-wait { background: rgba(245, 158, 11, 0.2); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.4); }
  .badge-err { background: rgba(239, 68, 68, 0.2); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.4); }
  .badge-info { background: rgba(56, 189, 248, 0.2); color: #38bdf8; border: 1px solid rgba(56, 189, 248, 0.4); }
  .btn-logout { background: transparent; border: 1px solid #475569; color: #94a3b8; padding: 4px 10px; border-radius: 6px; font-size: 12px; cursor: pointer; }
  .btn-logout:hover { color: #f87171; border-color: #ef4444; }

  .wrap { max-width: 1300px; margin: 0 auto; display: grid; grid-template-columns: 1.15fr 0.85fr; gap: 16px; }
  @media (max-width: 980px) { .wrap { grid-template-columns: 1fr; } }

  .card { background: rgba(30, 41, 59, 0.7); backdrop-filter: blur(12px); border-radius: 14px; padding: 16px; border: 1px solid #334155; box-shadow: 0 10px 25px rgba(0, 0, 0, 0.3); }
  .card-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; flex-wrap: wrap; gap: 8px; }
  h2 { margin: 0; font-size: 16px; font-weight: 600; color: #38bdf8; display: flex; align-items: center; gap: 6px; }

  /* Screen area */
  .view-switch { display: flex; gap: 6px; }
  .view-btn { padding: 4px 10px; font-size: 12px; border-radius: 6px; border: 1px solid #475569; background: #0f172a; color: #94a3b8; cursor: pointer; }
  .view-btn.active { background: #0284c7; color: #fff; border-color: #38bdf8; }

  #screen-wrap { position: relative; width: 100%; border: 2px solid #475569; border-radius: 8px; overflow: hidden; background: #000; cursor: crosshair; user-select: none; }
  #screen-img { display: block; width: 100%; height: auto; }
  #coord-hud { position: absolute; bottom: 8px; right: 8px; background: rgba(0, 0, 0, 0.75); padding: 2px 8px; border-radius: 4px; font-size: 11px; font-family: monospace; color: #38bdf8; pointer-events: none; border: 1px solid rgba(56, 189, 248, 0.3); }
  .ripple { position: absolute; border: 2px solid #ef4444; border-radius: 50%; pointer-events: none; animation: rip 0.4s ease-out forwards; }
  @keyframes rip { from { width: 6px; height: 6px; opacity: 1; transform: translate(-50%, -50%); } to { width: 34px; height: 34px; opacity: 0; transform: translate(-50%, -50%); } }

  /* Toolbar */
  .toolbar { display: flex; gap: 6px; margin-top: 10px; flex-wrap: wrap; }
  .tool-btn { flex: 1; min-width: 90px; padding: 8px 10px; border-radius: 6px; font-size: 13px; font-weight: 600; cursor: pointer; border: none; transition: 0.15s; display: inline-flex; align-items: center; justify-content: center; gap: 4px; }
  .btn-danger { background: #dc2626; color: #fff; }
  .btn-danger:hover { background: #b91c1c; }
  .btn-warning { background: #d97706; color: #fff; }
  .btn-warning:hover { background: #b45309; }
  .btn-primary { background: #0284c7; color: #fff; }
  .btn-primary:hover { background: #0369a1; }
  .btn-secondary { background: #334155; color: #e2e8f0; }
  .btn-secondary:hover { background: #475569; }

  /* Tabs */
  .tabs { display: flex; border-bottom: 1px solid #334155; margin-bottom: 14px; gap: 4px; }
  .tab { padding: 8px 12px; font-size: 13px; font-weight: 600; color: #94a3b8; cursor: pointer; border-bottom: 2px solid transparent; }
  .tab.active { color: #38bdf8; border-color: #38bdf8; }
  .tab-content { display: none; }
  .tab-content.active { display: block; }

  /* Form controls */
  label { display: block; font-size: 12px; font-weight: 600; color: #94a3b8; margin-top: 10px; margin-bottom: 4px; }
  input, textarea, select { width: 100%; box-sizing: border-box; padding: 8px 10px; border-radius: 6px; border: 1px solid #475569; background: #090d16; color: #f8fafc; font-size: 13px; outline: none; }
  input:focus, textarea:focus, select:focus { border-color: #38bdf8; }
  .action-btn { width: 100%; margin-top: 12px; padding: 10px; background: #0284c7; color: #fff; border: none; border-radius: 6px; font-weight: 600; cursor: pointer; }
  .action-btn:hover { background: #0369a1; }

  .log-box { background: #050811; font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; font-size: 11.5px; line-height: 1.5; padding: 10px; height: 320px; overflow-y: auto; border-radius: 6px; border: 1px solid #1e293b; color: #cbd5e1; white-space: pre-wrap; word-break: break-all; }
  .toast { position: fixed; bottom: 20px; right: 20px; background: #1e293b; border: 1px solid #38bdf8; color: #fff; padding: 10px 16px; border-radius: 8px; font-size: 13px; box-shadow: 0 10px 20px rgba(0,0,0,0.5); opacity: 0; transform: translateY(10px); transition: all 0.25s; pointer-events: none; z-index: 9999; }
  .toast.show { opacity: 1; transform: translateY(0); }
</style>
</head>
<body>

<div class="header">
  <div class="title-group">
    <h1>🤖 WeChat Bot 实时监控与控制中枢</h1>
  </div>
  <div class="status-badges">
    <span id="badge-wechat" class="badge badge-wait">微信检测中...</span>
    <span id="badge-bot" class="badge badge-ok">Bot 在线</span>
    <span id="badge-autoreply" class="badge badge-ok">自动回复: 开</span>
    <span class="badge badge-info">:99 (1280x800)</span>
    <button class="btn-logout" onclick="logout()">退出登录</button>
  </div>
</div>

<div class="wrap">
  <!-- Left: Live Screen -->
  <div class="card">
    <div class="card-header">
      <h2>🖥️ 微信实时屏幕 (点击画面可直接在云端微信内操作)</h2>
      <div class="view-switch">
        <button id="btn-view-win" class="view-btn active" onclick="switchView('win')">🖼️ 微信窗口</button>
        <button id="btn-view-full" class="view-btn" onclick="switchView('screen')">🖥️ 全桌面</button>
      </div>
    </div>

    <div id="screen-wrap" onmousemove="handleMouseMove(event)" onmouseleave="handleMouseLeave()">
      <img id="screen-img" src="/api/win.png?t=0" onclick="handleScreenClick(event)">
      <div id="coord-hud">X: 0, Y: 0</div>
    </div>

    <!-- Quick action toolbar -->
    <div class="toolbar">
      <button class="tool-btn btn-warning" onclick="dismissModal()" title="关闭退出登录确认模态弹窗与遮挡菜单，解决输入框锁定">🛡️ 一键解除弹窗/菜单</button>
      <button class="tool-btn btn-primary" onclick="forceRefreshScreen()" title="立即抓取最新云端截图">🔄 立即刷新</button>
      <button class="tool-btn btn-secondary" onclick="sendVirtualKey('Clear')" title="清空当前输入框残留字符">🧹 清空输入框</button>
      <button class="tool-btn btn-secondary" onclick="sendVirtualKey('Enter')" title="向当前焦点窗口发送回车键">⏎ 发送回车</button>
      <button class="tool-btn btn-secondary" onclick="recoverUI()" title="执行安全焦点恢复与弹窗排错（禁用Esc防触发退出框）">🩺 焦点自愈</button>
    </div>
  </div>

  <!-- Right: Tabs & Controls -->
  <div class="card">
    <div class="tabs">
      <div class="tab active" onclick="showTab(0)">💬 手动发消息</div>
      <div class="tab" onclick="showTab(1)">🤖 机器人控制</div>
      <div class="tab" onclick="showTab(2)">🔍 搜索 Key 池</div>
      <div class="tab" onclick="showTab(3)">🛠️ 进程管理</div>
      <div class="tab" onclick="showTab(4)">📜 实时日志</div>
    </div>

    <!-- Tab 0: Manual Send -->
    <div class="tab-content active" id="tab-0">
      <label>手动发送文本到当前已打开的聊天窗口：</label>
      <textarea id="manual-text" rows="4" placeholder="在此输入文字，点击下方按钮将直接自动粘贴并回车发送到当前群聊..."></textarea>
      <button class="action-btn" onclick="sendManualText()">🚀 立即发送到当前群聊</button>

      <div style="margin-top:14px; font-size:12px; color:#94a3b8;">
        快捷快捷发送预设测试语：
        <div style="display:flex; gap:6px; margin-top:6px; flex-wrap:wrap;">
          <button class="view-btn" onclick="fillTest('bot 状态汇报')">bot 状态汇报</button>
          <button class="view-btn" onclick="fillTest('bot 评价一下')">bot 评价一下</button>
          <button class="view-btn" onclick="fillTest('bot 今天有什么热点')">bot 今天有什么热点</button>
        </div>
      </div>
    </div>

    <!-- Tab 1: Bot Config -->
    <div class="tab-content" id="tab-1">
      <label>AI 自动回复开关：</label>
      <select id="auto-reply">
        <option value="true">开启自动回复 (根据消息特征自动调用模型)</option>
        <option value="false">暂停自动回复 (仅保留人工手动控制与监控)</option>
      </select>

      <label>群聊触发模式：</label>
      <select id="trigger-mode">
        <option value="mention_only">仅被 @ 或呼叫小号名字时回复 (推荐)</option>
        <option value="all">群内所有新消息均自动回复</option>
      </select>

      <label>小号触发关键词 (英文逗号分隔)：</label>
      <input type="text" id="bot-names" placeholder="@, bot, AIbot, Bot, BOT">

      <label>模型回复发散度 Temperature (0.1 ~ 1.5，日常群聊推荐 0.75)：</label>
      <input type="number" id="temperature" step="0.05" min="0.1" max="1.5" placeholder="0.75">

      <label>高德地图 WebKey (查美食与出行)：</label>
      <input type="text" id="amap-key" placeholder="可选高德 Web 服务 Key">

      <label>机器人人设 System Prompt：</label>
      <textarea id="sys-prompt" rows="3"></textarea>

      <label>修改 Web 控制台管理员密码 (留空则不修改)：</label>
      <input type="password" id="new-pwd" placeholder="输入新的管理员密码...">

      <button class="action-btn" onclick="saveConfig()">💾 保存配置</button>
    </div>

    <!-- Tab 2: Serper Key Pool -->
    <div class="tab-content" id="tab-2">
      <div class="card-header" style="margin-bottom:6px;">
        <h2>🔍 Serper Google 搜索 API Key 池</h2>
        <button class="view-btn" onclick="loadSerperKeys()">🔄 刷新列表</button>
      </div>
      <p style="font-size:12px; color:#94a3b8; margin-bottom:12px; line-height:1.5;">
        系统接入了 Serper.dev Google 全网检索。每个免费 Key 拥有 2,500 次查询额度。当主力 Key 额度耗尽（HTTP 403）时，系统会自动将其废弃并无缝切入下一个后备 Key！
      </p>

      <label style="font-weight:600; margin-bottom:6px; display:block;">当前可用 Key 列表 (按优先调用顺序排列)：</label>
      <div id="serper-keys-list" style="margin-bottom:14px;">正在加载 Key 池...</div>

      <label style="font-weight:600; margin-bottom:6px; display:block;">➕ 添加新的后备 Serper API Key：</label>
      <textarea id="input-new-serper-keys" rows="3" placeholder="在此粘贴新申请的 Serper API Key (支持一次输入一个或多个，换行、空格或逗号分隔即可)..."></textarea>
      <button class="action-btn" onclick="addSerperKeys()">🚀 立即添加到后备池</button>

      <div id="serper-exhausted-list" style="margin-top:14px; display:none;"></div>
    </div>

    <!-- Tab 3: Process & Recovery -->
    <div class="tab-content" id="tab-3">
      <label>微信与系统进程状态：</label>
      <div id="proc-info" style="font-size:12px; background:#050811; padding:8px 10px; border-radius:6px; border:1px solid #1e293b; font-family:monospace; margin-bottom:12px;">加载中...</div>

      <div style="display:flex; flex-direction:column; gap:8px;">
        <button class="tool-btn btn-warning" onclick="recoverUI()">🩺 一键运行 UI 排错与防卡顿自愈</button>
        <button class="tool-btn btn-danger" onclick="restartWechat()">🔄 重启微信主进程 (kill & relaunch)</button>
        <button class="tool-btn btn-secondary" onclick="restartDaemon()">⚡ 重启 wechat-bot 后台服务</button>
      </div>
    </div>

    <!-- Tab 4: Realtime Logs -->
    <div class="tab-content" id="tab-4">
      <div class="card-header" style="margin-bottom:6px;">
        <span style="font-size:12px; color:#94a3b8;">自动更新 (2.5s/次)</span>
        <button class="view-btn" onclick="fetchLogs()">🔄 刷新日志</button>
      </div>
      <div id="logs" class="log-box">正在加载日志...</div>
    </div>
  </div>
</div>

<div id="toast" class="toast">操作成功</div>

<script>
let currentView = 'win';
let windowMeta = {x: 0, y: 0, width: 1280, height: 800};

function toast(msg) {
  const el = document.getElementById('toast');
  el.innerText = msg;
  el.className = 'toast show';
  setTimeout(() => { el.className = 'toast'; }, 2200);
}

function switchView(view) {
  currentView = view;
  document.getElementById('btn-view-win').className = 'view-btn' + (view === 'win' ? ' active' : '');
  document.getElementById('btn-view-full').className = 'view-btn' + (view === 'screen' ? ' active' : '');
  forceRefreshScreen();
}

function forceRefreshScreen() {
  const img = document.getElementById('screen-img');
  const endpoint = currentView === 'win' ? '/api/win.png' : '/api/screen.png';
  img.src = endpoint + '?t=' + Date.now();
}

function showTab(idx) {
  const tabs = document.querySelectorAll('.tab');
  const contents = document.querySelectorAll('.tab-content');
  tabs.forEach((t, i) => t.className = 'tab' + (i === idx ? ' active' : ''));
  contents.forEach((c, i) => c.className = 'tab-content' + (i === idx ? ' active' : ''));
  if (idx === 2) {
    loadSerperKeys();
  }
}

function getActualCoords(ev) {
  const img = document.getElementById('screen-img');
  const rect = img.getBoundingClientRect();
  const clickFractionX = (ev.clientX - rect.left) / rect.width;
  const clickFractionY = (ev.clientY - rect.top) / rect.height;

  if (currentView === 'screen') {
    return {
      x: Math.round(clickFractionX * 1280),
      y: Math.round(clickFractionY * 800)
    };
  } else {
    const pad = 12;
    const cropX = Math.max(0, windowMeta.x - pad);
    const cropY = Math.max(0, windowMeta.y - pad);
    const cropW = windowMeta.width + pad * 2;
    const cropH = windowMeta.height + pad * 2;
    return {
      x: Math.round(cropX + clickFractionX * cropW),
      y: Math.round(cropY + clickFractionY * cropH)
    };
  }
}

function handleMouseMove(ev) {
  const pt = getActualCoords(ev);
  document.getElementById('coord-hud').innerText = `X: ${pt.x}, Y: ${pt.y}`;
}

function handleMouseLeave() {
  document.getElementById('coord-hud').innerText = 'X: 0, Y: 0';
}

async function handleScreenClick(ev) {
  const pt = getActualCoords(ev);
  const wrap = document.getElementById('screen-wrap');
  const rect = wrap.getBoundingClientRect();
  const rip = document.createElement('div');
  rip.className = 'ripple';
  rip.style.left = (ev.clientX - rect.left) + 'px';
  rip.style.top = (ev.clientY - rect.top) + 'px';
  wrap.appendChild(rip);
  setTimeout(() => rip.remove(), 450);

  try {
    await fetch('/api/click', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({x: pt.x, y: pt.y})
    });
    toast(`已点击 (${pt.x}, ${pt.y})`);
    setTimeout(forceRefreshScreen, 350);
  } catch (e) {
    toast('点击指令发送失败');
  }
}

async function dismissModal() {
  try {
    const res = await fetch('/api/dismiss_popup', {method: 'POST'});
    const d = await res.json();
    toast(d.message || '已触发关闭弹窗');
    setTimeout(forceRefreshScreen, 400);
  } catch (e) { toast('关闭弹窗异常'); }
}

async function sendVirtualKey(key) {
  try {
    await fetch('/api/key', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({key})
    });
    toast(`已发送按键: ${key}`);
    setTimeout(forceRefreshScreen, 400);
  } catch (e) { toast('按键发送失败'); }
}

async function sendManualText() {
  const el = document.getElementById('manual-text');
  const text = el.value.trim();
  if (!text) return toast('请输入发送文本');
  try {
    const res = await fetch('/api/send', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text})
    });
    const d = await res.json();
    if (d.ok) {
      toast('文本已成功发送至群聊！');
      el.value = '';
      setTimeout(forceRefreshScreen, 600);
    } else {
      toast('发送失败: ' + (d.message || '未知错误'));
    }
  } catch (e) { toast('网络错误'); }
}

function fillTest(str) {
  document.getElementById('manual-text').value = str;
}

async function recoverUI() {
  toast('正在执行 UI 排错与自愈...');
  try {
    const res = await fetch('/api/recover_ui', {method: 'POST'});
    const d = await res.json();
    toast(d.message || '自愈完成');
    setTimeout(forceRefreshScreen, 500);
  } catch (e) { toast('自愈执行失败'); }
}

async function restartWechat() {
  if (!confirm('确定要重启云端微信主进程吗？')) return;
  toast('正在重启微信...');
  try {
    await fetch('/api/restart_wechat', {method: 'POST'});
    toast('微信正在后台重新启动，请稍候 5 秒...');
    setTimeout(forceRefreshScreen, 5000);
  } catch (e) { toast('重启命令发送失败'); }
}

async function restartDaemon() {
  if (!confirm('确定要重启 wechat-bot 机器人后台服务吗？')) return;
  toast('正在重启服务...');
  try {
    await fetch('/api/restart_daemon', {method: 'POST'});
    toast('服务已重启，页面即将重新连接...');
    setTimeout(() => window.location.reload(), 2500);
  } catch (e) { toast('服务重启异常'); }
}

async function saveConfig() {
  const auto_reply = document.getElementById('auto-reply').value === 'true';
  const trigger_mode = document.getElementById('trigger-mode').value;
  const bot_names = document.getElementById('bot-names').value.split(',').map(s => s.trim()).filter(Boolean);
  const temperature = parseFloat(document.getElementById('temperature').value) || 0.75;
  const amap_api_key = document.getElementById('amap-key').value.trim();
  const system_prompt = document.getElementById('sys-prompt').value.trim();
  const new_password = document.getElementById('new-pwd').value.trim();

  const payload = {auto_reply, trigger_mode, bot_names, temperature, system_prompt};
  if (amap_api_key) payload.amap_api_key = amap_api_key;
  if (new_password) payload.admin_password = new_password;

  try {
    const res = await fetch('/api/config', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    const d = await res.json();
    if (d.ok) {
      toast('配置已成功保存！');
      document.getElementById('new-pwd').value = '';
      document.getElementById('amap-key').value = '';
      loadInitialConfig();
    } else {
      toast('保存失败: ' + (d.error || ''));
    }
  } catch (e) { toast('保存网络异常'); }
}

function fetchLogs() {
  return fetchStatus();
}

async function fetchStatus() {
  try {
    const res = await fetch('/api/status');
    if (res.status === 401) {
      window.location.href = '/login';
      return;
    }
    const d = await res.json();

    const wechatBadge = document.getElementById('badge-wechat');
    if (d.logged_in) {
      wechatBadge.className = 'badge badge-ok';
      wechatBadge.innerText = '✅ 微信在线';
    } else {
      wechatBadge.className = 'badge badge-wait';
      wechatBadge.innerText = '⏳ 等待登录';
    }

    const autoBadge = document.getElementById('badge-autoreply');
    if (d.config && d.config.auto_reply !== false) {
      autoBadge.className = 'badge badge-ok';
      autoBadge.innerText = '自动回复: 开';
    } else {
      autoBadge.className = 'badge badge-wait';
      autoBadge.innerText = '自动回复: 关';
    }

    if (d.windows && d.windows.length > 0) {
      windowMeta = d.windows[0];
    }

    const proc = document.getElementById('proc-info');
    proc.innerText = `WeChat PID: ${d.wechat_pid || '运行中'} | 窗口尺寸: ${windowMeta.width}x${windowMeta.height} (${windowMeta.x}, ${windowMeta.y})\n运行时长: ${d.uptime || '持续在役'} | 监控线程: Active`;

    const logBox = document.getElementById('logs');
    if (d.logs && d.logs.length > 0) {
      logBox.innerText = d.logs.join('\\n');
      logBox.scrollTop = logBox.scrollHeight;
    }
  } catch (e) {}
}

async function loadInitialConfig() {
  try {
    const res = await fetch('/api/status');
    const d = await res.json();
    if (d.config) {
      document.getElementById('auto-reply').value = String(d.config.auto_reply !== false);
      document.getElementById('trigger-mode').value = d.config.trigger_mode || 'mention_only';
      const defaultNames = ['AIbot', 'Albot', 'aibot', 'bot'];
      const activeNames = (Array.isArray(d.config.bot_names) && d.config.bot_names.length > 0) ? d.config.bot_names : defaultNames;
      document.getElementById('bot-names').value = activeNames.join(', ');
      document.getElementById('temperature').value = d.config.temperature !== undefined ? d.config.temperature : 0.75;
      const amapInput = document.getElementById('amap-key');
      amapInput.value = '';
      amapInput.placeholder = d.config.has_amap_key ? '已安全配置高德 Key（留空保持不变，输入新值可覆盖）' : '可选高德 Web 服务 Key';
      document.getElementById('sys-prompt').value = d.config.system_prompt || '';
    }
  } catch (e) {}
}

async function loadSerperKeys() {
  try {
    const res = await fetch('/api/serper_keys');
    const d = await res.json();
    if (d.ok) {
      renderSerperKeys(d);
    }
  } catch (e) {}
}

function escHtml(str) {
  return String(str == null ? '' : str).replace(/[&<>"']/g, function(ch) {
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch];
  });
}

function renderSerperKeys(d) {
  const container = document.getElementById('serper-keys-list');
  if (!d.active_keys || d.active_keys.length === 0) {
    container.innerHTML = '<div style="color:#ef4444; font-size:13px; padding:10px; background:rgba(239,68,68,0.12); border-radius:6px; border:1px solid rgba(239,68,68,0.3);">⚠️ 当前无可用 Key，联网搜索将自动降级使用维基百科与必应搜索</div>';
    return;
  }
  let html = '';
  d.active_keys.forEach((k, idx) => {
    const isPri = idx === 0;
    const tag = isPri ? '<span class="badge badge-ok">当前主力 (优先调用)</span>' : `<span class="badge badge-info">后备 #${idx}</span>`;
    const safeMasked = escHtml(k.masked || '***');
    const safeId = escHtml(k.id || k.masked || '');
    html += `
      <div style="display:flex; align-items:center; justify-content:space-between; background:#050811; border:1px solid #1e293b; padding:8px 12px; border-radius:6px; margin-bottom:6px;">
        <div style="display:flex; align-items:center; gap:8px;">
          <span style="font-family:monospace; font-size:13px; color:#f1f5f9;">${safeMasked}</span>
          ${tag}
        </div>
        <button class="tool-btn btn-danger" style="flex:none; min-width:auto; padding:3px 10px; font-size:11px;" data-key-id="${safeId}" onclick="removeSerperKey(this.dataset.keyId)">🗑️ 废弃/移除</button>
      </div>
    `;
  });
  container.innerHTML = html;

  const exhContainer = document.getElementById('serper-exhausted-list');
  if (d.exhausted_keys && d.exhausted_keys.length > 0) {
    let exhHtml = '<label style="margin-top:14px; color:#94a3b8; font-size:12px; font-weight:600; display:block;">已自动废弃的失效/用尽 Key 记录 (最近20条)：</label>';
    d.exhausted_keys.forEach(e => {
      exhHtml += `
        <div style="font-size:11px; color:#64748b; font-family:monospace; padding:5px 0; border-bottom:1px dashed #1e293b;">
          ❌ ${escHtml(e.masked || '***')} — ${escHtml(e.discarded_at || '')} (${escHtml(e.reason || '额度用完')})
        </div>
      `;
    });
    exhContainer.innerHTML = exhHtml;
    exhContainer.style.display = 'block';
  } else {
    exhContainer.style.display = 'none';
  }
}

async function addSerperKeys() {
  const txt = document.getElementById('input-new-serper-keys').value.trim();
  if (!txt) {
    toast('请输入要添加的 Serper Key');
    return;
  }
  try {
    const res = await fetch('/api/serper_keys/add', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({key: txt})
    });
    const d = await res.json();
    if (d.ok) {
      toast(`成功添加 ${d.added || 1} 个 Key 到后备池！`);
      document.getElementById('input-new-serper-keys').value = '';
      loadSerperKeys();
    } else {
      toast('添加失败: ' + (d.error || ''));
    }
  } catch (e) { toast('添加网络异常'); }
}

async function removeSerperKey(key) {
  if (!confirm('确定要从后备池中移除此 Key 吗？')) return;
  try {
    const res = await fetch('/api/serper_keys/remove', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({key: key})
    });
    const d = await res.json();
    if (d.ok) {
      toast('已成功移除 Key');
      loadSerperKeys();
    }
  } catch (e) { toast('移除网络异常'); }
}

function logout() {
  window.location.href = '/logout';
}

loadInitialConfig();
loadSerperKeys();
fetchStatus();
setInterval(fetchStatus, 2500);
setInterval(forceRefreshScreen, 3000);
</script>
</body>
</html>
"""


def get_configured_admin_password(cfg=None) -> str:
    c = cfg if isinstance(cfg, dict) else load_config()
    return str(c.get("admin_password") or os.environ.get("BOT_ADMIN_PASSWORD") or "").strip()


def get_admin_token(pwd: str) -> str:
    return hmac.new(_SESSION_SECRET, pwd.encode("utf-8"), hashlib.sha256).hexdigest()


def render_cached_png(kind: str = "win") -> bytes:
    """按需从内存最新 PIL 画面编码 PNG（带 0.8s 字节级缓存，彻底消除后台每秒空转写盘）。"""
    now = time.time()
    with _screen_cache_lock:
        cached_ts, cached_bytes = _png_cache.get(kind, (0.0, b""))
        if cached_bytes and (now - cached_ts) < 0.8:
            return cached_bytes
        src_img = _latest_screen_pil
        win_box = _latest_win_box

    if src_img is None:
        src_img, wins = capture_screen_pil()
        if wins:
            w = wins[0]
            pad = 12
            win_box = (
                max(0, w["x"] - pad),
                max(0, w["y"] - pad),
                min(src_img.width, w["x"] + w["width"] + pad),
                min(src_img.height, w["y"] + w["height"] + pad),
            )

    if src_img is None:
        return b""

    target_img = src_img.crop(win_box) if (kind == "win" and win_box) else src_img
    buf = io.BytesIO()
    target_img.save(buf, format="PNG")
    data = buf.getvalue()
    with _screen_cache_lock:
        _png_cache[kind] = (now, data)
    return data


def reap_stale_appex_and_temp_files(min_appex_age_sec: int = 900):
    """安全回收运行过久的 WeChatAppEx 孤儿渲染进程，并清理过期临时图片（绝不触碰微信主进程）。"""
    reaped = 0
    try:
        ps_out = subprocess.check_output(["ps", "-eo", "pid=,etimes=,args="], text=True, timeout=5)
        for line in ps_out.splitlines():
            parts = line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            pid_s, etimes_s, args = parts[0], parts[1], parts[2]
            if "WeChatAppEx" in args and "/usr/bin/wechat" not in args:
                try:
                    pid = int(pid_s)
                    etimes = int(etimes_s)
                    if etimes >= min_appex_age_sec:
                        os.kill(pid, 15)
                        reaped += 1
                except Exception:
                    pass
    except Exception:
        pass
    if reaped > 0:
        log_msg(f"🧹【内存守护】已安全回收 {reaped} 个滞留超过 {min_appex_age_sec // 60} 分钟的 WeChatAppEx 渲染子进程")

    now = time.time()
    # 清理 /tmp 下超过 24 小时的生成/网页临时图片
    try:
        for fn in os.listdir("/tmp"):
            if fn.startswith(("wechat_ai_gen_", "wechat_wp_", "wechat_search_", "wechat_dl_raw_")):
                fp = os.path.join("/tmp", fn)
                if os.path.isfile(fp) and (now - os.path.getmtime(fp) > 86400):
                    os.remove(fp)
    except Exception:
        pass

    # 清理 data/images 下超过 14 天的旧切片缓存，控制根分区磁盘占用
    try:
        if os.path.isdir(IMAGES_DIR):
            for fn in os.listdir(IMAGES_DIR):
                if fn.startswith("img_") and fn.endswith(".png"):
                    fp = os.path.join(IMAGES_DIR, fn)
                    if os.path.isfile(fp) and (now - os.path.getmtime(fp) > 14 * 86400):
                        os.remove(fp)
    except Exception:
        pass


_CF_NETWORKS = tuple(ipaddress.ip_network(cidr) for cidr in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
    "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
    "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32",
    "2405:8100::/32", "2a06:98c0::/29", "2c0f:f248::/32",
))


def _is_cloudflare_ip(ip_str: str) -> bool:
    try:
        ip_obj = ipaddress.ip_address(ip_str.split("%", 1)[0].strip())
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
            ip_obj = ip_obj.ipv4_mapped
        return any(ip_obj in net for net in _CF_NETWORKS)
    except Exception:
        return False


class BotHTTPHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _client_ip(self) -> str:
        peer_ip = self.client_address[0] if self.client_address else "unknown"
        if peer_ip in ("127.0.0.1", "::1"):
            real_ip = (self.headers.get("X-Real-IP") or "").strip()
            cf_ip = (self.headers.get("CF-Connecting-IP") or "").strip()
            if real_ip and cf_ip and _is_cloudflare_ip(real_ip):
                return cf_ip
            if real_ip:
                return real_ip
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if xff:
                return xff
        return peer_ip

    def _is_https(self) -> bool:
        proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
        return "https" in proto

    def _send_json(self, data, code=200, extra_headers=None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _is_authenticated(self):
        admin_pwd = get_configured_admin_password()
        if not admin_pwd:
            return False
        expected_token = get_admin_token(admin_pwd)

        # 1. 检查 Cookie (常量时间比对)
        cookie_header = self.headers.get("Cookie", "")
        for item in cookie_header.split(";"):
            item = item.strip()
            if item.startswith("bot_session="):
                val = item[len("bot_session="):].strip()
                if hmac.compare_digest(val, expected_token):
                    return True

        # 2. 检查 HTTP Basic / Bearer Auth (供运维工具安全调用，禁用不安全的 URL Query 明文传参)
        auth_header = self.headers.get("Authorization", "")
        if auth_header.startswith("Basic "):
            try:
                raw = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                parts = raw.split(":", 1)
                if len(parts) == 2 and hmac.compare_digest(parts[1], admin_pwd):
                    return True
            except Exception:
                pass
        elif auth_header.startswith("Bearer "):
            tok = auth_header[7:].strip()
            if hmac.compare_digest(tok, expected_token):
                return True

        return False

    def do_GET(self):
        parsed = urlparse(self.path)

        if parsed.path == "/logout":
            sec = "; Secure" if self._is_https() else ""
            self.send_response(302)
            self.send_header("Set-Cookie", f"bot_session=deleted; Path=/; Max-Age=0; HttpOnly; SameSite=Lax{sec}")
            self.send_header("Location", "/")
            self.end_headers()
            return

        if parsed.path == "/login":
            body = LOGIN_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        is_auth = self._is_authenticated()

        if parsed.path in ("/", "/index.html"):
            if not is_auth:
                body = LOGIN_HTML.encode("utf-8")
            else:
                body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        # 针对 API 与图片接口的鉴权防护
        if not is_auth:
            self._send_json({"ok": False, "error": "Unauthorized"}, code=401)
            return

        if parsed.path == "/api/screen.png":
            data = render_cached_png("screen")
            if data:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)
        elif parsed.path == "/api/win.png":
            data = render_cached_png("win")
            if data:
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self.send_error(404)
        elif parsed.path == "/api/status":
            _, wins = capture_screen_pil()
            logged_in = bool(wins and wins[0]["width"] >= 550)
            cfg = load_config()
            # 严格字段白名单，杜绝任何单复数 API Key / 密码下发到前端
            safe_cfg = {
                "auto_reply": cfg.get("auto_reply", True),
                "trigger_mode": cfg.get("trigger_mode", "mention_only"),
                "bot_names": cfg.get("bot_names") if cfg.get("bot_names") else ["AIbot", "Albot", "aibot", "bot"],
                "temperature": cfg.get("temperature", 0.75),
                "system_prompt": cfg.get("system_prompt", ""),
                "focus_chat": cfg.get("focus_chat", "MAGA"),
                "has_amap_key": bool(cfg.get("amap_api_key")),
            }
            with state_lock:
                logs_copy = list(recent_logs)

            wechat_pid = ""
            try:
                wechat_pid = subprocess.check_output(["pgrep", "-f", "/usr/bin/wechat"]).decode("utf-8").strip().split("\n")[0]
            except Exception:
                pass

            self._send_json({
                "ok": True,
                "logged_in": logged_in,
                "wechat_pid": wechat_pid,
                "uptime": "Active",
                "windows": [{k: v for k, v in w.items() if k != "win"} for w in wins],
                "config": safe_cfg,
                "logs": logs_copy,
            })
        elif parsed.path == "/api/history":
            qs = parse_qs(parsed.query)
            try:
                lim = max(1, min(100, int(qs.get("limit", ["30"])[0])))
            except Exception:
                lim = 30
            self._send_json({"ok": True, "history": get_recent(lim)})
        elif parsed.path == "/api/serper_keys":
            from plugins.serper_pool import get_serper_pool_status
            self._send_json(get_serper_pool_status())
        else:
            self.send_error(404)

    def do_POST(self):
        origin = (self.headers.get("Origin") or "").strip()
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        if origin and host_hdr and urlparse(origin).netloc.lower() != host_hdr:
            self._send_json({"ok": False, "error": "Origin mismatch"}, code=403)
            return

        parsed = urlparse(self.path)
        length = min(int(self.headers.get("Content-Length", "0")), 262144)
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
        except Exception:
            body = {}

        # 登录接口：无默认密码兜底 + 基于客户端 IP 的防暴力破解限流
        if parsed.path == "/api/login":
            client_ip = self._client_ip()
            now_ts = time.time()
            with _login_lock:
                if len(_login_failures) > 1024:
                    stale_ips = [ip for ip, ts_l in _login_failures.items() if not ts_l or (now_ts - ts_l[-1] >= 600)]
                    for sip in stale_ips:
                        _login_failures.pop(sip, None)
                recent_fails = [t for t in _login_failures.get(client_ip, []) if now_ts - t < 600]
                _login_failures[client_ip] = recent_fails
                if len(recent_fails) >= 8:
                    log_msg(f"🚨 [安全拦截] 登录失败次数过多，临时封禁 IP 10 分钟: {client_ip}")
                    self._send_json({"ok": False, "error": "尝试次数过多，请 10 分钟后再试"}, code=429)
                    return

            pwd = str(body.get("password", ""))
            admin_pwd = get_configured_admin_password()
            if not admin_pwd:
                self._send_json({"ok": False, "error": "服务端尚未在 config.json 中配置 admin_password"}, code=403)
                return

            if pwd and hmac.compare_digest(pwd, admin_pwd):
                with _login_lock:
                    _login_failures.pop(client_ip, None)
                token = get_admin_token(admin_pwd)
                sec = "; Secure" if self._is_https() else ""
                cookie = f"bot_session={token}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax{sec}"
                self._send_json({"ok": True}, extra_headers={"Set-Cookie": cookie})
            else:
                with _login_lock:
                    _login_failures.setdefault(client_ip, []).append(now_ts)
                log_msg(f"⚠️ [安全审计] Web 控制台密码验证失败 (IP={client_ip})")
                self._send_json({"ok": False, "error": "密码错误，请重新输入"}, code=403)
            return

        # 其他所有 POST 接口必须经过认证
        if not self._is_authenticated():
            self._send_json({"ok": False, "error": "Unauthorized"}, code=401)
            return

        if parsed.path == "/api/click":
            x = int(body.get("x", 640))
            y = int(body.get("y", 400))
            x11_click(x, y)
            log_msg(f"控制台指令: 点击坐标 ({x}, {y})")
            self._send_json({"ok": True, "x": x, "y": y})
        elif parsed.path == "/api/send":
            text = body.get("text", "")
            ok, msg = x11_send_text(text)
            self._send_json({"ok": ok, "message": msg})
        elif parsed.path == "/api/dismiss_popup":
            dismissed = check_and_dismiss_logout_modal()
            if not dismissed:
                x11_click(702, 437)
            recover_wechat_ui_state()
            log_msg("控制台指令: 执行解除退出模态与遮挡弹窗")
            self._send_json({"ok": True, "message": "已成功关闭所有遮挡弹窗并恢复聊天窗口"})
        elif parsed.path == "/api/key":
            key_name = body.get("key", "")
            if key_name == "Escape":
                # 严禁向微信 4.x 发送 Escape，改为安全解除弹窗
                recover_wechat_ui_state()
                self._send_json({"ok": True, "key": "SafeRecover"})
                return
            d = display.Display(":99")
            try:
                if key_name == "Enter":
                    kc = d.keysym_to_keycode(XK.XK_Return)
                    xtest.fake_input(d, X.KeyPress, kc)
                    xtest.fake_input(d, X.KeyRelease, kc)
                elif key_name == "Clear":
                    ctrl_kc = d.keysym_to_keycode(XK.XK_Control_L)
                    a_kc = d.keysym_to_keycode(XK.XK_a)
                    bs_kc = d.keysym_to_keycode(XK.XK_BackSpace)
                    xtest.fake_input(d, X.KeyPress, ctrl_kc)
                    xtest.fake_input(d, X.KeyPress, a_kc)
                    xtest.fake_input(d, X.KeyRelease, a_kc)
                    xtest.fake_input(d, X.KeyRelease, ctrl_kc)
                    d.sync()
                    time.sleep(0.03)
                    xtest.fake_input(d, X.KeyPress, bs_kc)
                    xtest.fake_input(d, X.KeyRelease, bs_kc)
                d.sync()
            finally:
                d.close()
            log_msg(f"控制台指令: 发送按键 {key_name}")
            self._send_json({"ok": True, "key": key_name})
        elif parsed.path == "/api/recover_ui":
            recover_wechat_ui_state()
            self._send_json({"ok": True, "message": "UI 排错自愈机制已执行完毕"})
        elif parsed.path == "/api/restart_wechat":
            threading.Thread(target=restart_wechat_client, daemon=True).start()
            log_msg("控制台指令: 触发重启微信客户端")
            self._send_json({"ok": True, "message": "微信正在重启中，请稍候 5 秒..."})
        elif parsed.path == "/api/restart_daemon":
            def _restart_dm():
                time.sleep(0.8)
                subprocess.call(["sudo", "systemctl", "restart", "wechat-bot"])
            threading.Thread(target=_restart_dm, daemon=True).start()
            log_msg("控制台指令: 触发重启 wechat-bot 服务")
            self._send_json({"ok": True, "message": "机器人服务正在重启..."})
        elif parsed.path == "/api/config":
            cfg = load_config()
            for k in ("auto_reply", "trigger_mode", "bot_names", "system_prompt", "temperature"):
                if k in body:
                    if k == "bot_names" and isinstance(body[k], list) and len(body[k]) == 0:
                        continue
                    cfg[k] = body[k]
            if body.get("amap_api_key"):
                cfg["amap_api_key"] = str(body["amap_api_key"]).strip()
            if body.get("admin_password"):
                new_pwd = str(body["admin_password"]).strip()
                if len(new_pwd) < 8:
                    self._send_json({"ok": False, "error": "管理员密码长度至少需要 8 位"}, code=400)
                    return
                cfg["admin_password"] = new_pwd
            save_config(cfg)
            log_msg(f"控制台更新配置: trigger_mode={cfg.get('trigger_mode')}, auto_reply={cfg.get('auto_reply')}, temp={cfg.get('temperature')}")
            extra = {}
            if body.get("admin_password"):
                sec = "; Secure" if self._is_https() else ""
                extra["Set-Cookie"] = f"bot_session={get_admin_token(cfg['admin_password'])}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax{sec}"
            self._send_json({"ok": True}, extra_headers=extra or None)
        elif parsed.path == "/api/serper_keys/add":
            from plugins.serper_pool import add_serper_keys, get_serper_pool_status
            keys_input = body.get("keys") or body.get("key") or ""
            added_cnt, _ = add_serper_keys(keys_input)
            log_msg(f"控制台指令: 新增 {added_cnt} 个 Serper API Key 到后备池")
            self._send_json({"ok": True, "added": added_cnt, "pool": get_serper_pool_status()})
        elif parsed.path == "/api/serper_keys/remove":
            from plugins.serper_pool import remove_serper_key, get_serper_pool_status
            target_key = body.get("key", "").strip()
            removed, _ = remove_serper_key(target_key)
            masked = f"{target_key[:6]}...{target_key[-4:]}" if len(target_key) >= 14 else target_key
            log_msg(f"控制台指令: 手动移除 Serper API Key (标识={masked})")
            self._send_json({"ok": True, "removed": removed, "pool": get_serper_pool_status()})
        else:
            self.send_error(404)


def start_system_watchdog():
    """独立看门狗后台线程：监控主循环心跳与定期回收 WeChatAppEx 孤儿渲染进程。"""
    def _watchdog_runner():
        log_msg("【系统看门狗】守护线程已启动 (主循环停滞超时: 90s, 硬重置超时: 180s, 内存GC周期: 20m)")
        last_gc_ts = 0.0
        while True:
            time.sleep(10)
            try:
                now = time.time()
                if now - last_gc_ts >= 1200.0:
                    last_gc_ts = now
                    reap_stale_appex_and_temp_files(min_appex_age_sec=900)
                elapsed = now - _last_loop_heartbeat
                if elapsed > 90.0:
                    log_msg(f"🚨【系统看门狗报警】主监控循环停滞超过 {int(elapsed)} 秒！触发一级应急自愈恢复...")
                    try:
                        subprocess.run(["pkill", "-9", "-f", "xclip"], timeout=3)
                        subprocess.run(["pkill", "-9", "-f", "xdotool"], timeout=3)
                        recover_wechat_ui_state()
                    except Exception as e:
                        log_msg(f"看门狗应急处置异常: {e}")
                if elapsed > 180.0:
                    log_msg(f"🚨【系统看门狗硬重置】主监控循环停滞超过 {int(elapsed)} 秒，强制重启微信主进程！")
                    try:
                        restart_wechat_client()
                    except Exception as ex:
                        log_msg(f"看门狗硬重置异常: {ex}")
            except Exception:
                pass

    t = threading.Thread(target=_watchdog_runner, daemon=True)
    t.start()


def supervised_monitor_loop():
    """监督者线程：确保 monitor_loop 永不退出，意外崩溃时自动拉起。"""
    while True:
        try:
            monitor_loop()
        except BaseException as e:
            log_msg(f"🚨 监控主线程意外退出: {e}，将在 3 秒后自动重新拉起...")
            time.sleep(3.0)


if __name__ == "__main__":
    init_db()
    start_system_watchdog()
    t = threading.Thread(target=supervised_monitor_loop, daemon=True)
    t.start()
    init_cfg = load_config()
    listen_host = str(init_cfg.get("listen_host") or os.environ.get("BOT_LISTEN_HOST") or "127.0.0.1").strip()
    listen_port = int(init_cfg.get("listen_port") or 18890)
    server = ThreadingHTTPServer((listen_host, listen_port), BotHTTPHandler)
    log_msg(f"HTTP 控制台已安全启动: http://{listen_host}:{listen_port} (仅限本地反代访问)")
    server.serve_forever()
