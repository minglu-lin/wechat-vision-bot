#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Video & Media Context Extractor (`Bilibili` & `YouTube`).

Extracts structured metadata, stats, descriptions, tags, chapters, subtitle
transcripts, timestamped danmaku timelines, and top community comments from
Bilibili and YouTube links without downloading heavy video streams, with full
SSRF protection and datacenter HTTP-412 `buvid` cookie recovery.
"""

from collections import Counter
from datetime import datetime, timedelta, timezone
import gzip
import html as html_lib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Dict, List, Optional, Tuple
import urllib.error
import urllib.parse
import zlib

from plugins.base import UnsafeURLError, safe_http_get_bytes, validate_public_url

TZ_BJ = timezone(timedelta(hours=8))

BILIBILI_HOST_RE = re.compile(r"(?:^|\.)(?:bilibili\.com|b23\.tv)$", re.I)
YOUTUBE_HOST_RE = re.compile(r"(?:^|\.)(?:youtube\.com|youtu\.be|m\.youtube\.com)$", re.I)
BV_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
AV_RE = re.compile(r"(?:^|/|[?&])(?:av|aid=)(\d{4,16})(?:$|[/?&#])", re.I)
DANMAKU_ITEM_RE = re.compile(r'<d\s+p="([^"]+)">([^<]+)</d>')
PURE_LAUGH_RE = re.compile(r"^[哈呵嘿啊哦噢嗯唔呜6?？!！.。,~～…\s]+$")
_BILI_COOKIE_TTL = 6 * 3600
_BILI_COOKIE_CACHE: Dict[str, object] = {
    "cookie": "",
    "b3": "",
    "b4": "",
    "b_nut": "",
    "ts": 0.0,
}


def reset_bilibili_cookie_cache() -> None:
    _BILI_COOKIE_CACHE.update(cookie="", b3="", b4="", b_nut="", ts=0.0)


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


def _cached_bili_cookie() -> str:
    cookie = str(_BILI_COOKIE_CACHE.get("cookie") or "")
    ts = float(_BILI_COOKIE_CACHE.get("ts") or 0.0)
    if cookie and (time.time() - ts) < _BILI_COOKIE_TTL:
        return cookie
    return ""


def _refresh_bilibili_cookie() -> str:
    """Seed public anonymous browser `buvid3`/`buvid4` cookies to satisfy Bilibili overseas WAF (HTTP 412)."""
    raw, _, _ = safe_http_get_bytes(
        "https://api.bilibili.com/x/frontend/finger/spi",
        headers={
            "Referer": "https://www.bilibili.com/",
            "Origin": "https://www.bilibili.com",
            "Accept": "application/json",
        },
        timeout=5,
        max_bytes=128_000,
    )
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or not data.get("b_3"):
        return ""
    b3 = str(data.get("b_3") or "").strip()
    b4 = str(data.get("b_4") or "").strip()
    b_nut = str(int(time.time()))
    parts = [f"buvid3={b3}"]
    if b4:
        parts.append(f"buvid4={b4}")
    parts.append(f"b_nut={b_nut}")
    cookie = "; ".join(parts)
    _BILI_COOKIE_CACHE.update(cookie=cookie, b3=b3, b4=b4, b_nut=b_nut, ts=time.time())
    return cookie


def _bili_headers(referer: str = "https://www.bilibili.com/", accept: str = "application/json") -> Dict[str, str]:
    hdrs = {
        "Referer": referer,
        "Origin": "https://www.bilibili.com",
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    cookie = _cached_bili_cookie()
    if cookie:
        hdrs["Cookie"] = cookie
    return hdrs


def _bili_get_bytes(
    url: str,
    *,
    referer: str = "https://www.bilibili.com/",
    accept: str = "application/json",
    timeout: int = 7,
    max_bytes: int = 1_000_000,
) -> Tuple[bytes, str, str]:
    """Fetch Bilibili resource with automatic one-shot `finger/spi` recovery on WAF HTTP 412/403."""
    try:
        return safe_http_get_bytes(
            url,
            headers=_bili_headers(referer=referer, accept=accept),
            timeout=timeout,
            max_bytes=max_bytes,
        )
    except urllib.error.HTTPError as exc:
        if exc.code not in (412, 403):
            raise
        if not _refresh_bilibili_cookie():
            raise
        return safe_http_get_bytes(
            url,
            headers=_bili_headers(referer=referer, accept=accept),
            timeout=timeout,
            max_bytes=max_bytes,
        )


def _bili_get_json(
    url: str,
    *,
    referer: str = "https://www.bilibili.com/",
    timeout: int = 7,
    max_bytes: int = 1_000_000,
) -> dict:
    raw, _, _ = _bili_get_bytes(url, referer=referer, timeout=timeout, max_bytes=max_bytes)
    payload = json.loads(raw.decode("utf-8", errors="replace"))
    if isinstance(payload, dict) and payload.get("code") in (-412, -352):
        if _refresh_bilibili_cookie():
            raw, _, _ = safe_http_get_bytes(
                url,
                headers=_bili_headers(referer=referer),
                timeout=timeout,
                max_bytes=max_bytes,
            )
            payload = json.loads(raw.decode("utf-8", errors="replace"))
    return payload if isinstance(payload, dict) else {}


def _resolve_b23_url(clean_url: str) -> str:
    """Resolve `b23.tv` short links even if the redirected `www.bilibili.com` HTML triggers HTTP 412."""
    try:
        _, _, final_url = _bili_get_bytes(
            clean_url,
            accept="text/html,application/xhtml+xml,*/*;q=0.8",
            timeout=6,
            max_bytes=1_500_000,
        )
        validate_public_url(final_url)
        return final_url
    except urllib.error.HTTPError as exc:
        cand = str(getattr(exc, "url", "") or "").strip()
        if cand and cand != clean_url:
            validate_public_url(cand)
            return cand
        raise


def _decode_danmaku_xml(raw: bytes) -> str:
    if not raw:
        return ""
    if raw.lstrip().startswith(b"<"):
        return raw.decode("utf-8", errors="replace")
    for decomp in (
        lambda b: zlib.decompress(b, -zlib.MAX_WBITS),
        zlib.decompress,
        gzip.decompress,
    ):
        try:
            return decomp(raw).decode("utf-8", errors="replace")
        except Exception:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_bilibili_danmaku_digest(cid: int, duration: int, referer: str, max_chars: int = 2400) -> str:
    """Extract high-frequency consensus danmaku and a chronological timeline sample from `{cid}.xml`."""
    raw_dm, _, _ = _bili_get_bytes(
        f"https://comment.bilibili.com/{cid}.xml",
        referer=referer,
        accept="application/xml,text/xml,*/*;q=0.8",
        timeout=5,
        max_bytes=2_000_000,
    )
    xml_text = _decode_danmaku_xml(raw_dm)
    if "<d " not in xml_text:
        return ""

    entries: List[Tuple[float, str]] = []
    counts: Counter = Counter()
    canonical_display: Dict[str, str] = {}

    for p_attr, raw_msg in DANMAKU_ITEM_RE.findall(xml_text):
        msg = " ".join(html_lib.unescape(raw_msg).split()).strip()
        if len(msg) < 2 or len(msg) > 100:
            continue
        try:
            sec = max(0.0, float(p_attr.split(",", 1)[0]))
        except (ValueError, IndexError):
            sec = 0.0
        entries.append((sec, msg))
        norm = re.sub(r"[!！?？。.,，~～\s]+", "", msg.lower())
        if len(norm) >= 2 and not PURE_LAUGH_RE.match(msg):
            counts[norm] += 1
            canonical_display.setdefault(norm, msg)

    if not entries:
        return ""

    entries.sort(key=lambda x: x[0])
    out_lines: List[str] = [f"（共捕获实时弹幕 {len(entries)} 条）"]

    hot_items = [
        f"{canonical_display[k]}(×{cnt})"
        for k, cnt in counts.most_common(10)
        if cnt >= 2
    ]
    if hot_items:
        out_lines.append("高频共鸣弹幕: " + " | ".join(hot_items))

    max_sec = max(float(duration or 0), entries[-1][0], 1.0)
    bucket_count = min(28, max(8, len(entries) // 4))
    bucket_span = max(max_sec / bucket_count, 1.0)
    buckets: Dict[int, List[Tuple[float, str]]] = {}
    for sec, msg in entries:
        b_idx = min(bucket_count - 1, int(sec // bucket_span))
        buckets.setdefault(b_idx, []).append((sec, msg))

    def _dm_score(item: Tuple[float, str]) -> Tuple[int, int]:
        txt = item[1]
        informative = 0 if PURE_LAUGH_RE.match(txt) else 1
        # Prefer moderate, information-dense clauses (5..42 chars)
        length_fit = -abs(len(txt) - 18)
        return (informative, length_fit)

    timeline_lines: List[str] = []
    seen_norm = set()
    for b_idx in sorted(buckets.keys()):
        cands = sorted(buckets[b_idx], key=_dm_score, reverse=True)
        for sec, msg in cands:
            norm = re.sub(r"\W+", "", msg.lower())
            if norm and norm in seen_norm:
                continue
            if norm:
                seen_norm.add(norm)
            timeline_lines.append(f"[{_fmt_duration(int(sec))}] {msg}")
            break

    if timeline_lines:
        out_lines.append("按时间轴弹幕脉络:\n" + "\n".join(timeline_lines))

    return "\n".join(out_lines)[:max_chars]


def _extract_bilibili_via_api(clean_url: str) -> dict:
    try:
        final_url = clean_url
        host = (urllib.parse.urlparse(clean_url).hostname or "").lower()
        if host == "b23.tv":
            final_url = _resolve_b23_url(clean_url)

        bvid_m = BV_RE.search(final_url)
        avid_m = AV_RE.search(final_url)
        if bvid_m:
            query_param = f"bvid={bvid_m.group(1)}"
        elif avid_m:
            query_param = f"aid={avid_m.group(1)}"
        else:
            return {"ok": False, "error": "未能从 B 站链接中识别 BV/AV 视频编号"}

        parsed_final = urllib.parse.urlparse(final_url)
        qs = urllib.parse.parse_qs(parsed_final.query)
        try:
            req_page_num = max(1, int((qs.get("p") or ["1"])[0]))
        except (TypeError, ValueError):
            req_page_num = 1

        referer = f"https://www.bilibili.com/video/{bvid_m.group(1)}" if bvid_m else "https://www.bilibili.com/"
        payload = _bili_get_json(
            f"https://api.bilibili.com/x/web-interface/view?{query_param}",
            referer=referer,
            timeout=7,
            max_bytes=1_000_000,
        )
        if payload.get("code") != 0 or not isinstance(payload.get("data"), dict):
            return {"ok": False, "error": f"B站视频接口返回: {payload.get('message') or payload.get('code')}"}

        v = payload["data"]
        aid = v.get("aid")
        cid = v.get("cid")
        bvid = v.get("bvid") or (bvid_m.group(1) if bvid_m else "")
        title = str(v.get("title") or "").strip()
        owner = str((v.get("owner") or {}).get("name") or "").strip()
        desc = str(v.get("desc") or "").strip()
        dynamic_note = str(v.get("dynamic") or "").strip()
        tname = str(v.get("tname_v2") or v.get("tname") or "").strip()
        pub_ts = int(v.get("pubdate") or 0)
        pub_str = datetime.fromtimestamp(pub_ts, TZ_BJ).strftime("%Y-%m-%d %H:%M") if pub_ts > 0 else ""
        stat = v.get("stat") or {}
        duration_sec = int(v.get("duration") or 0)
        dur_str = _fmt_duration(duration_sec)

        pages = v.get("pages") or []
        active_part_label = ""
        if isinstance(pages, list) and pages:
            for p in pages:
                if isinstance(p, dict) and int(p.get("page") or 0) == req_page_num:
                    if p.get("cid"):
                        cid = p["cid"]
                    if p.get("duration"):
                        duration_sec = int(p["duration"])
                    if len(pages) > 1 and p.get("part"):
                        active_part_label = f"P{req_page_num}《{p.get('part')}》"
                    break

        meta_line = f"UP主: {owner} | 发布时间: {pub_str} | 时长: {dur_str} | BV号: {bvid}"
        if tname:
            meta_line += f" | 分区: {tname}"
        if active_part_label:
            meta_line += f" | 当前分P: {active_part_label}"

        sections: List[str] = [
            f"【B站视频】《{title}》",
            meta_line,
            (
                f"数据: 播放 {stat.get('view', 0)} · 点赞 {stat.get('like', 0)} · "
                f"投币 {stat.get('coin', 0)} · 收藏 {stat.get('favorite', 0)} · "
                f"转发 {stat.get('share', 0)} · 弹幕 {stat.get('danmaku', 0)} · 评论 {stat.get('reply', 0)}"
            ),
        ]

        # Video Tags (crucial topic/entity grounding when title/desc are abstract memes)
        try:
            t_payload = _bili_get_json(
                f"https://api.bilibili.com/x/tag/archive/tags?{query_param}",
                referer=referer,
                timeout=4,
                max_bytes=256_000,
            )
            if t_payload.get("code") == 0 and isinstance(t_payload.get("data"), list):
                tag_names = [
                    str(t.get("tag_name") or "").strip()
                    for t in t_payload["data"][:15]
                    if isinstance(t, dict) and str(t.get("tag_name") or "").strip()
                ]
                if tag_names:
                    sections.append("【视频标签】: " + " · ".join(tag_names))
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
            pass

        if desc and desc != "-":
            sections.append(f"【视频简介】:\n{desc[:1800]}")
        if dynamic_note and dynamic_note != desc and dynamic_note != "-":
            sections.append(f"【UP主动态附言】:\n{dynamic_note[:600]}")

        if isinstance(pages, list) and len(pages) > 1:
            part_names = [
                f"P{p.get('page')}: {p.get('part')} ({_fmt_duration(p.get('duration'))})"
                for p in pages[:15]
                if isinstance(p, dict) and p.get("part")
            ]
            if part_names:
                sections.append("【分P目录】:\n" + "\n".join(part_names))

        # Attempt public player CC subtitles
        sub_text = ""
        player_checked = False
        if aid and cid:
            try:
                p_data = _bili_get_json(
                    f"https://api.bilibili.com/x/player/v2?aid={aid}&cid={cid}",
                    referer=referer,
                    timeout=5,
                    max_bytes=512_000,
                )
                if p_data.get("code") == 0:
                    player_checked = True
                subs = (((p_data.get("data") or {}).get("subtitle") or {}).get("subtitles")) or []
                for sub_item in subs[:2]:
                    sub_url = str(sub_item.get("subtitle_url") or "").strip()
                    if sub_url.startswith("//"):
                        sub_url = "https:" + sub_url
                    if sub_url.startswith("http"):
                        s_raw, _, _ = _bili_get_bytes(sub_url, referer=referer, timeout=5, max_bytes=1_500_000)
                        s_json = json.loads(s_raw.decode("utf-8", errors="replace"))
                        body_lines = [
                            str(b.get("content") or "").strip()
                            for b in (s_json.get("body") or [])
                            if isinstance(b, dict)
                        ]
                        sub_text = " ".join(x for x in body_lines if x)[:20000]
                        if sub_text:
                            break
            except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
                pass

        if sub_text:
            sections.append(f"【视频CC字幕全文提取】:\n{sub_text}")

        # Public hot/top comments (including UP主置顶 and nested hot sub-replies)
        if aid:
            try:
                r_data = _bili_get_json(
                    f"https://api.bilibili.com/x/v2/reply/main?type=1&oid={aid}&mode=3&ps=10",
                    referer=referer,
                    timeout=5,
                    max_bytes=600_000,
                )
                r_box = r_data.get("data") or {}
                top_list = []
                top_upper = (r_box.get("top") or {}).get("upper")
                if isinstance(top_upper, dict):
                    top_list.append((True, top_upper))
                for rp in (r_box.get("replies") or [])[:8]:
                    if isinstance(rp, dict):
                        top_list.append((False, rp))
                c_lines: List[str] = []
                for is_pinned, rp in top_list[:8]:
                    uname = str(((rp.get("member") or {}).get("uname")) or "网友")
                    msg = str(((rp.get("content") or {}).get("message")) or "").strip()
                    likes = rp.get("like", 0)
                    pin_tag = "置顶 · " if is_pinned else ""
                    if msg:
                        c_lines.append(f"- [{pin_tag}{uname} · {likes}赞]: {msg[:260]}")
                    for sub_rp in (rp.get("replies") or [])[:2]:
                        if isinstance(sub_rp, dict):
                            s_name = str(((sub_rp.get("member") or {}).get("uname")) or "网友")
                            s_msg = str(((sub_rp.get("content") or {}).get("message")) or "").strip()
                            s_likes = sub_rp.get("like", 0)
                            if s_msg:
                                c_lines.append(f"  ↳ [{s_name} · {s_likes}赞]: {s_msg[:180]}")
                if c_lines:
                    sections.append("【置顶与高赞热评摘要】:\n" + "\n".join(c_lines))
            except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
                pass

        # When CC transcript is absent, pull real-time timestamped danmaku timeline from comment.bilibili.com/{cid}.xml
        has_danmaku = False
        if not sub_text and cid:
            try:
                dm_digest = _extract_bilibili_danmaku_digest(int(cid), duration_sec, referer=referer)
                if dm_digest:
                    has_danmaku = True
                    sections.append(f"【弹幕时间轴与高频实况】:\n{dm_digest}")
            except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
                pass

        return {
            "ok": True,
            "title": title,
            "author": owner,
            "date": pub_str[:10],
            "url": f"https://www.bilibili.com/video/{bvid}" if bvid else final_url,
            "text": "\n\n".join(sections),
            "has_transcript": bool(sub_text),
            "has_danmaku": has_danmaku,
            "player_checked": player_checked,
        }
    except UnsafeURLError:
        raise
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "error": f"B站接口提取异常: {exc}"}


def _write_bili_netscape_cookies(cookie_path: Path) -> bool:
    if not _cached_bili_cookie():
        try:
            _refresh_bilibili_cookie()
        except Exception:
            return False
    b3 = str(_BILI_COOKIE_CACHE.get("b3") or "")
    b4 = str(_BILI_COOKIE_CACHE.get("b4") or "")
    b_nut = str(_BILI_COOKIE_CACHE.get("b_nut") or "")
    if not b3:
        return False
    exp = int(time.time()) + 86400
    lines = [
        "# Netscape HTTP Cookie File",
        f".bilibili.com\tTRUE\t/\tFALSE\t{exp}\tbuvid3\t{b3}",
    ]
    if b4:
        lines.append(f".bilibili.com\tTRUE\t/\tFALSE\t{exp}\tbuvid4\t{b4}")
    if b_nut:
        lines.append(f".bilibili.com\tTRUE\t/\tFALSE\t{exp}\tb_nut\t{b_nut}")
    cookie_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def _extract_via_ytdlp(clean_url: str) -> dict:
    validate_public_url(clean_url)
    ytdlp = _find_ytdlp_binary()
    if not ytdlp:
        return {"ok": False, "error": "未检测到 yt-dlp 组件"}

    keep_env = ("SystemRoot", "SYSTEMROOT", "PATH", "LANG", "LC_ALL", "HOME", "TEMP", "TMP")
    env = {k: os.environ[k] for k in keep_env if k in os.environ}
    host = (urllib.parse.urlparse(clean_url).hostname or "").lower()

    try:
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
            ]
            if BILIBILI_HOST_RE.search(host):
                cookie_file = Path(tmpdir) / "bili_cookies.txt"
                if _write_bili_netscape_cookies(cookie_file):
                    cmd.extend(["--cookies", str(cookie_file)])
            cmd.append(clean_url)

            proc = subprocess.run(cmd, capture_output=True, env=env, timeout=16, stdin=subprocess.DEVNULL)
            stdout_str = proc.stdout.decode("utf-8", errors="replace").strip()
            if not stdout_str:
                err = proc.stderr.decode("utf-8", errors="replace").strip()
                return {"ok": False, "error": f"视频元数据提取失败: {err[:180]}"}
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
    except UnsafeURLError:
        raise
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        return {"ok": False, "error": f"视频组件解析异常: {exc}"}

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
            if res.get("ok") and (res.get("has_transcript") or res.get("player_checked")):
                return res
            yt_res = _extract_via_ytdlp(u) if _find_ytdlp_binary() else {"ok": False}
            if yt_res.get("ok") and (yt_res.get("has_transcript") or not res.get("ok")):
                return yt_res
            if res.get("ok"):
                return res
            return yt_res if yt_res.get("error") else res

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
