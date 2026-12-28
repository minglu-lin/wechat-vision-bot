#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Video & Media Context Extractor (`Bilibili` & `YouTube`).

Extracts structured metadata, stats, descriptions, chapters, subtitle transcripts,
and top community context from Bilibili and YouTube links without downloading
heavy video streams, with full SSRF protection.
"""

from datetime import datetime, timedelta, timezone
import html as html_lib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Dict, List, Optional
import urllib.parse

from plugins.base import UnsafeURLError, safe_http_get_bytes, validate_public_url

TZ_BJ = timezone(timedelta(hours=8))

BILIBILI_HOST_RE = re.compile(r"(?:^|\.)(?:bilibili\.com|b23\.tv)$", re.I)
YOUTUBE_HOST_RE = re.compile(r"(?:^|\.)(?:youtube\.com|youtu\.be|m\.youtube\.com)$", re.I)
BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
AV_RE = re.compile(r"(?:^|/)(?:av)(\d{4,14})(?:$|[/?#])", re.I)


def is_video_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse((url or "").strip()).hostname or "").lower()
    except Exception:
        return False
    if BILIBILI_HOST_RE.search(host):
        return bool(host == "b23.tv" or "/video/" in url.lower() or BV_RE.search(url) or AV_RE.search(url))
    if YOUTUBE_HOST_RE.search(host):
        low = url.lower()
        return bool("youtu.be/" in low or "/watch" in low or "/shorts/" in low or "/live/" in low)
    return False


def _fmt_duration(seconds) -> str:
    try:
        sec = max(0, int(seconds or 0))
    except (TypeError, ValueError):
        return ""
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _clean_vtt_or_srt(raw_sub: str, max_chars: int = 24000) -> str:
    lines: List[str] = []
    prev = ""
    for ln in (raw_sub or "").splitlines():
        s = ln.strip()
        if not s or s.startswith(("WEBVTT", "Kind:", "Language:", "NOTE")):
            continue
        if re.fullmatch(r"\d+", s) or "-->" in s:
            continue
        s = html_lib.unescape(re.sub(r"<[^>]+>", "", s)).strip()
        if s and s != prev:
            lines.append(s)
            prev = s
    return " ".join(lines)[:max_chars]


def _find_ytdlp_binary() -> Optional[str]:
    for cand in (os.environ.get("BOT_YTDLP_BIN") or "", shutil.which("yt-dlp") or "", "/usr/local/bin/yt-dlp"):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _extract_bilibili_via_api(clean_url: str) -> dict:
    final_url = clean_url
    host = (urllib.parse.urlparse(clean_url).hostname or "").lower()
    if host == "b23.tv":
        _, _, final_url = safe_http_get_bytes(clean_url, timeout=6, max_bytes=256_000)
        validate_public_url(final_url)

    bvid_m = BV_RE.search(final_url)
    avid_m = AV_RE.search(final_url)
    if bvid_m:
        query_param = f"bvid={bvid_m.group(1)}"
    elif avid_m:
        query_param = f"aid={avid_m.group(1)}"
    else:
        return {"ok": False, "error": "未能从 B 站链接中识别 BV/AV 视频编号"}

    hdrs = {"Referer": "https://www.bilibili.com/", "Accept": "application/json"}
    raw, _, _ = safe_http_get_bytes(
        f"https://api.bilibili.com/x/web-interface/view?{query_param}",
        headers=hdrs,
        timeout=7,
        max_bytes=1_000_000,
    )
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
        return {"ok": False, "error": f"B站视频接口返回: {payload.get('message') or payload.get('code')}"}

    v = payload["data"]
    aid = v.get("aid")
    cid = v.get("cid")
    bvid = v.get("bvid") or (bvid_m.group(1) if bvid_m else "")
    title = str(v.get("title") or "").strip()
    owner = str((v.get("owner") or {}).get("name") or "").strip()
    desc = str(v.get("desc") or "").strip()
    pub_ts = int(v.get("pubdate") or 0)
    pub_str = datetime.fromtimestamp(pub_ts, TZ_BJ).strftime("%Y-%m-%d %H:%M") if pub_ts > 0 else ""
    stat = v.get("stat") or {}
    dur_str = _fmt_duration(v.get("duration"))

    sections: List[str] = [
        f"【B站视频】《{title}》",
        f"UP主: {owner} | 发布时间: {pub_str} | 时长: {dur_str} | BV号: {bvid}",
        f"数据: 播放 {stat.get('view', 0)} · 点赞 {stat.get('like', 0)} · 投币 {stat.get('coin', 0)} · 收藏 {stat.get('favorite', 0)} · 弹幕 {stat.get('danmaku', 0)} · 评论 {stat.get('reply', 0)}",
    ]
    if desc and desc != "-":
        sections.append(f"【视频简介】:\n{desc[:1800]}")

    pages = v.get("pages") or []
    if isinstance(pages, list) and len(pages) > 1:
        part_names = [f"P{p.get('page')}: {p.get('part')} ({_fmt_duration(p.get('duration'))})"
                      for p in pages[:15] if isinstance(p, dict) and p.get("part")]
        if part_names:
            sections.append("【分P目录】:\n" + "\n".join(part_names))

    # Attempt public player CC subtitles if available without cookies
    sub_text = ""
    if aid and cid:
        try:
            p_raw, _, _ = safe_http_get_bytes(
                f"https://api.bilibili.com/x/player/v2?aid={aid}&cid={cid}",
                headers=hdrs,
                timeout=5,
                max_bytes=512_000,
            )
            p_data = json.loads(p_raw.decode("utf-8", errors="replace"))
            subs = (((p_data.get("data") or {}).get("subtitle") or {}).get("subtitles")) or []
            for sub_item in subs[:2]:
                sub_url = str(sub_item.get("subtitle_url") or "").strip()
                if sub_url.startswith("//"):
                    sub_url = "https:" + sub_url
                if sub_url.startswith("http"):
                    s_raw, _, _ = safe_http_get_bytes(sub_url, headers=hdrs, timeout=5, max_bytes=1_500_000)
                    s_json = json.loads(s_raw.decode("utf-8", errors="replace"))
                    body_lines = [str(b.get("content") or "").strip() for b in (s_json.get("body") or []) if isinstance(b, dict)]
                    sub_text = " ".join(x for x in body_lines if x)[:20000]
                    if sub_text:
                        break
        except Exception:
            pass

    if sub_text:
        sections.append(f"【视频CC字幕全文提取】:\n{sub_text}")

    # Public hot/top comments provide rich summary cues when CC subtitles require login
    if aid:
        try:
            r_raw, _, _ = safe_http_get_bytes(
                f"https://api.bilibili.com/x/v2/reply/main?type=1&oid={aid}&mode=3&ps=10",
                headers=hdrs,
                timeout=5,
                max_bytes=600_000,
            )
            r_data = json.loads(r_raw.decode("utf-8", errors="replace"))
            r_box = r_data.get("data") or {}
            top_list = []
            top_upper = ((r_box.get("top") or {}).get("upper"))
            if isinstance(top_upper, dict):
                top_list.append(top_upper)
            for rp in (r_box.get("replies") or [])[:8]:
                if isinstance(rp, dict):
                    top_list.append(rp)
            c_lines = []
            for rp in top_list[:8]:
                uname = str(((rp.get("member") or {}).get("uname")) or "网友")
                msg = str(((rp.get("content") or {}).get("message")) or "").strip()
                likes = rp.get("like", 0)
                if msg:
                    c_lines.append(f"- [{uname} · {likes}赞]: {msg[:260]}")
            if c_lines:
                sections.append("【置顶与高赞热评摘要】:\n" + "\n".join(c_lines))
        except Exception:
            pass

    return {
        "ok": True,
        "title": title,
        "author": owner,
        "date": pub_str[:10],
        "url": f"https://www.bilibili.com/video/{bvid}" if bvid else final_url,
        "text": "\n\n".join(sections),
        "has_transcript": bool(sub_text),
    }


def _extract_via_ytdlp(clean_url: str) -> dict:
    validate_public_url(clean_url)
    ytdlp = _find_ytdlp_binary()
    if not ytdlp:
        return {"ok": False, "error": "未检测到 yt-dlp 组件"}

    keep_env = ("SystemRoot", "SYSTEMROOT", "PATH", "LANG", "LC_ALL", "HOME", "TEMP", "TMP")
    env = {k: os.environ[k] for k in keep_env if k in os.environ}

    with tempfile.TemporaryDirectory(prefix="vid_sub_") as tmpdir:
        out_tpl = str(Path(tmpdir) / "item")
        cmd = [
            ytdlp,
            "--no-playlist",
            "--skip-download",
            "--no-warnings",
            "--socket-timeout", "8",
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs", "zh.*,en.*",
            "--sub-format", "vtt/srt/best",
            "--dump-single-json",
            "-o", out_tpl,
            clean_url,
        ]
        proc = subprocess.run(cmd, capture_output=True, env=env, timeout=16, stdin=subprocess.DEVNULL)
        stdout_str = proc.stdout.decode("utf-8", errors="replace").strip()
        if not stdout_str:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            return {"ok": False, "error": f"视频元数据提取失败: {err[:180]}"}
        # Last JSON line is the --dump-single-json object
        json_line = next((ln for ln in reversed(stdout_str.splitlines()) if ln.lstrip().startswith("{")), "")
        if not json_line:
            return {"ok": False, "error": "视频元数据 JSON 解析为空"}
        meta = json.loads(json_line)

        transcript = ""
        for sub_file in sorted(Path(tmpdir).glob("item*.vtt")) + sorted(Path(tmpdir).glob("item*.srt")):
            try:
                transcript = _clean_vtt_or_srt(sub_file.read_text(encoding="utf-8", errors="replace"))
                if len(transcript) >= 40:
                    break
            except OSError:
                continue

    title = str(meta.get("title") or "").strip()
    uploader = str(meta.get("uploader") or meta.get("channel") or "").strip()
    raw_date = str(meta.get("upload_date") or "")
    date_str = f"{raw_date[:4]}-{raw_date[4:6]}-{raw_date[6:8]}" if len(raw_date) == 8 and raw_date.isdigit() else ""
    dur_str = _fmt_duration(meta.get("duration"))
    desc = str(meta.get("description") or "").strip()
    chapters = meta.get("chapters") or []

    parts = [
        f"【视频信息】《{title}》",
        f"频道/作者: {uploader} | 发布日期: {date_str} | 时长: {dur_str} | 播放: {meta.get('view_count', '未知')}",
    ]
    if desc:
        parts.append(f"【视频简介】:\n{desc[:2200]}")
    if isinstance(chapters, list) and chapters:
        ch_lines = [
            f"- [{_fmt_duration(ch.get('start_time'))}] {ch.get('title')}"
            for ch in chapters[:25] if isinstance(ch, dict) and ch.get("title")
        ]
        if ch_lines:
            parts.append("【章节时间轴】:\n" + "\n".join(ch_lines))
    if transcript:
        parts.append(f"【视频字幕全文提取】:\n{transcript}")

    return {
        "ok": True,
        "title": title,
        "author": uploader,
        "date": date_str,
        "url": str(meta.get("webpage_url") or clean_url),
        "text": "\n\n".join(parts),
        "has_transcript": bool(transcript),
    }


def extract_video_context(url: str) -> dict:
    """SSRF-safe entry point returning `{ok, title, author, date, url, text, has_transcript}`."""
    u = (url or "").strip()
    parsed = urllib.parse.urlparse(u)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host or host in ("localhost", "127.0.0.1", "::1"):
        return {"ok": False, "error": "安全策略拦截该 URL: 非公开 HTTP/HTTPS 视频链接"}

    try:
        if BILIBILI_HOST_RE.search(host):
            res = _extract_bilibili_via_api(u)
            if res.get("ok") and res.get("has_transcript"):
                return res
            yt_res = _extract_via_ytdlp(u) if _find_ytdlp_binary() else {"ok": False}
            if yt_res.get("ok") and yt_res.get("has_transcript"):
                return yt_res
            return res

        if _find_ytdlp_binary():
            res = _extract_via_ytdlp(u)
            if res.get("ok"):
                return res

        # Lightweight YouTube oEmbed fallback when yt-dlp is absent
        if YOUTUBE_HOST_RE.search(host):
            oe_url = f"https://www.youtube.com/oembed?url={urllib.parse.quote(u, safe='')}&format=json"
            raw, _, _ = safe_http_get_bytes(oe_url, timeout=6, max_bytes=256_000)
            oe = json.loads(raw.decode("utf-8", errors="replace"))
            title = str(oe.get("title") or "").strip()
            author = str(oe.get("author_name") or "").strip()
            if title:
                return {
                    "ok": True,
                    "title": title,
                    "author": author,
                    "date": "",
                    "url": u,
                    "text": f"【YouTube 视频】《{title}》\n频道: {author}（当前仅获取到公开标题信息，无公开字幕轨）",
                    "has_transcript": False,
                }
    except UnsafeURLError as exc:
        return {"ok": False, "error": f"安全策略拦截该 URL: {exc}"}
    except Exception as exc:
        return {"ok": False, "error": f"视频内容解析失败: {exc}"}

    return {"ok": False, "error": "未能提取该视频的字幕或详情"}
