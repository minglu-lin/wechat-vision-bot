#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenAI / GPT API Key Pool Manager with Monthly Auto-Reset
- Maintains an ordered list of OpenAI API keys in config.json (`openai_api_keys`),
  each with its own monthly `reset_day` (1..31, Beijing time UTC+8).
- When a key hits quota exhaustion / billing limit / auth failure, marks it
  exhausted until the next occurrence of its `reset_day` at 00:00:00+08:00
  and seamlessly fails over to the next active key.
- Distinguishes hard quota exhaustion from transient RPM/TPM rate limits
  (which only trigger a short 60s in-memory cooldown and immediate failover).
- Automatically re-activates exhausted keys once `now >= exhausted_until`.
"""

import calendar
import hashlib
import json
import os
import stat
import threading
import time
from datetime import datetime, timezone, timedelta

TZ_BJ = timezone(timedelta(hours=8))
_lock = threading.Lock()
_temp_cooldowns = {}  # key_id -> epoch_ts


def _key_id(k: str) -> str:
    return hashlib.sha256(k.encode("utf-8")).hexdigest()[:12]


def mask_openai_key(k: str) -> str:
    k = str(k or "").strip()
    if len(k) <= 12:
        return "***"
    return f"{k[:10]}...{k[-5:]}"


def get_config_path() -> str:
    candidates = [
        os.environ.get("CONFIG_PATH", ""),
        "/home/opc/wechat_bot/config.json",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json"),
        os.path.join(os.getcwd(), "config.json"),
    ]
    for p in candidates:
        if p and os.path.exists(p):
            return p
    return "/home/opc/wechat_bot/config.json"


def compute_next_reset_dt(reset_day: int, now_dt: datetime = None) -> datetime:
    """Compute the next monthly reset datetime (00:00:00 UTC+8) strictly after now_dt."""
    if now_dt is None:
        now_dt = datetime.now(TZ_BJ)
    elif now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=TZ_BJ)
    else:
        now_dt = now_dt.astimezone(TZ_BJ)

    rday = max(1, min(31, int(reset_day or 27)))
    last_day_cur = calendar.monthrange(now_dt.year, now_dt.month)[1]
    cand = datetime(now_dt.year, now_dt.month, min(rday, last_day_cur), 0, 0, 0, tzinfo=TZ_BJ)
    if cand > now_dt:
        return cand

    if now_dt.month == 12:
        ny, nm = now_dt.year + 1, 1
    else:
        ny, nm = now_dt.year, now_dt.month + 1
    last_day_next = calendar.monthrange(ny, nm)[1]
    return datetime(ny, nm, min(rday, last_day_next), 0, 0, 0, tzinfo=TZ_BJ)


def _atomic_write_config(cfg_path: str, cfg: dict):
    tmp_path = cfg_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        pass
    os.replace(tmp_path, cfg_path)


def _normalize_entries_unlocked(cfg: dict) -> tuple:
    """Normalize config.json openai_api_keys into structured dicts. Returns (entries, changed)."""
    raw_list = cfg.get("openai_api_keys")
    entries = []
    seen = set()
    changed = False

    if isinstance(raw_list, list):
        for idx, item in enumerate(raw_list):
            if isinstance(item, str):
                k = item.strip()
                if len(k) < 10 or k in seen:
                    changed = True
                    continue
                seen.add(k)
                entries.append({
                    "key": k,
                    "label": f"key{idx+1}",
                    "reset_day": 27,
                    "exhausted_until": 0,
                    "exhausted_until_str": "",
                    "exhausted_at": "",
                    "exhausted_reason": "",
                })
                changed = True
            elif isinstance(item, dict):
                k = str(item.get("key") or "").strip()
                if len(k) < 10 or k in seen:
                    changed = True
                    continue
                seen.add(k)
                entries.append({
                    "key": k,
                    "label": str(item.get("label") or f"key{len(entries)+1}"),
                    "reset_day": max(1, min(31, int(item.get("reset_day") or 27))),
                    "exhausted_until": float(item.get("exhausted_until") or 0),
                    "exhausted_until_str": str(item.get("exhausted_until_str") or ""),
                    "exhausted_at": str(item.get("exhausted_at") or ""),
                    "exhausted_reason": str(item.get("exhausted_reason") or ""),
                })

    legacy_key = str(cfg.get("openai_api_key") or cfg.get("gpt_api_key") or "").strip()
    if len(legacy_key) >= 10 and legacy_key not in seen:
        entries.insert(0, {
            "key": legacy_key,
            "label": "key1-reset30",
            "reset_day": 30,
            "exhausted_until": 0,
            "exhausted_until_str": "",
            "exhausted_at": "",
            "exhausted_reason": "",
        })
        seen.add(legacy_key)
        changed = True

    return entries, changed


def _refresh_and_sync_unlocked(cfg: dict, now_ts: float = None) -> tuple:
    """Auto-revive keys past their monthly reset time and sync primary openai_api_key."""
    if now_ts is None:
        now_ts = time.time()
    entries, changed = _normalize_entries_unlocked(cfg)
    revived = []
    for e in entries:
        eu = float(e.get("exhausted_until") or 0)
        if eu > 0 and now_ts >= eu:
            e["exhausted_until"] = 0
            e["exhausted_until_str"] = ""
            e["exhausted_at"] = ""
            e["exhausted_reason"] = ""
            revived.append(f"{e['label']}({mask_openai_key(e['key'])})")
            changed = True

    active = [e["key"] for e in entries if float(e.get("exhausted_until") or 0) <= now_ts]
    desired_primary = active[0] if active else (entries[0]["key"] if entries else "")
    if desired_primary and cfg.get("openai_api_key") != desired_primary:
        cfg["openai_api_key"] = desired_primary
        changed = True

    if changed:
        cfg["openai_api_keys"] = entries
    return entries, changed, revived


def get_active_openai_keys(now_ts: float = None) -> list:
    """Return ordered list of currently usable OpenAI API keys (auto-reviving keys past their reset day)."""
    if now_ts is None:
        now_ts = time.time()
    cfg_path = get_config_path()
    keys = []
    revived_msg = []

    with _lock:
        cfg = {}
        if os.path.exists(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
            except Exception as e:
                print(f"[OpenAIPool] 读取配置异常: {e}", flush=True)
                cfg = {}
        entries, changed, revived = _refresh_and_sync_unlocked(cfg, now_ts=now_ts)
        revived_msg = revived
        if changed and os.path.exists(cfg_path):
            try:
                _atomic_write_config(cfg_path, cfg)
            except Exception as e:
                print(f"[OpenAIPool] 写回配置异常: {e}", flush=True)

        for kid in list(_temp_cooldowns.keys()):
            if _temp_cooldowns[kid] <= now_ts:
                del _temp_cooldowns[kid]

        for e in entries:
            eu = float(e.get("exhausted_until") or 0)
            if eu > now_ts:
                continue
            kid = _key_id(e["key"])
            if _temp_cooldowns.get(kid, 0) > now_ts:
                continue
            keys.append(e["key"])

        env_k = os.environ.get("OPENAI_API_KEY", "").strip()
        if len(env_k) >= 10 and env_k not in keys and env_k not in {e["key"] for e in entries}:
            keys.append(env_k)

    for r in revived_msg:
        print(f"[OpenAIPool] 🔄 Key 已到达月度刷新日，自动恢复可用: {r}", flush=True)
    return keys


def classify_openai_http_error(http_code: int, err_body: str = "") -> str:
    body_l = str(err_body or "").lower()
    if http_code in (401, 402, 403):
        return "quota_exhausted"
    if http_code == 429:
        quota_markers = (
            "insufficient_quota",
            "billing_hard_limit",
            "exceeded your current quota",
            "check your plan and billing",
            "out of credits",
            "credit",
            "balance",
            "budget",
            "spending limit",
            "usage limit",
            "usage_limit",
            "quota",
        )
        if any(m in body_l for m in quota_markers):
            return "quota_exhausted"
        return "rate_limited"
    return "other"


def mark_openai_key_exhausted(api_key: str, reason: str = "", now_dt: datetime = None) -> dict:
    """Mark a specific key as exhausted until its next monthly reset_day (00:00 UTC+8)."""
    api_key = str(api_key or "").strip()
    if not api_key:
        return {}
    if now_dt is None:
        now_dt = datetime.now(TZ_BJ)
    now_ts = now_dt.timestamp()
    cfg_path = get_config_path()
    info = {}

    with _lock:
        if not os.path.exists(cfg_path):
            return {}
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        entries, _ = _normalize_entries_unlocked(cfg)
        for e in entries:
            if e["key"] == api_key:
                reset_dt = compute_next_reset_dt(e.get("reset_day", 27), now_dt=now_dt)
                e["exhausted_until"] = reset_dt.timestamp()
                e["exhausted_until_str"] = reset_dt.strftime("%Y-%m-%d %H:%M:%S+08:00")
                e["exhausted_at"] = now_dt.strftime("%Y-%m-%d %H:%M:%S+08:00")
                e["exhausted_reason"] = str(reason or "quota_exhausted")[:200]
                info = {
                    "label": e["label"],
                    "masked": mask_openai_key(api_key),
                    "reset_day": e["reset_day"],
                    "exhausted_until_str": e["exhausted_until_str"],
                }
                break
        cfg["openai_api_keys"] = entries
        _refresh_and_sync_unlocked(cfg, now_ts=now_ts)
        _atomic_write_config(cfg_path, cfg)

    return info


def mark_openai_key_temp_cooldown(api_key: str, seconds: int = 60):
    api_key = str(api_key or "").strip()
    if not api_key:
        return
    with _lock:
        _temp_cooldowns[_key_id(api_key)] = time.time() + max(5, int(seconds))


def handle_openai_http_error(api_key: str, http_code: int, err_body: str = "") -> str:
    kind = classify_openai_http_error(http_code, err_body)
    short_reason = f"HTTP {http_code}: {str(err_body or '').strip()[:140]}"
    if kind == "quota_exhausted":
        info = mark_openai_key_exhausted(api_key, reason=short_reason)
        print(
            f"[OpenAIPool] ⚠️ Key [{info.get('label', '?')} {mask_openai_key(api_key)}] 额度耗尽/失效 ({short_reason}) "
            f"-> 暂停使用至下次刷新日 {info.get('exhausted_until_str', '?')} (每月{info.get('reset_day', '?')}日刷新)，自动切下一把 Key！",
            flush=True,
        )
    elif kind == "rate_limited":
        mark_openai_key_temp_cooldown(api_key, seconds=60)
        print(
            f"[OpenAIPool] ⏳ Key [{mask_openai_key(api_key)}] 触发短时并发限流 (HTTP 429)，冷却 60s 并尝试下一把 Key...",
            flush=True,
        )
    return kind


def get_openai_pool_status(now_ts: float = None) -> dict:
    if now_ts is None:
        now_ts = time.time()
    cfg_path = get_config_path()
    with _lock:
        cfg = {}
        if os.path.exists(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        entries, changed, _ = _refresh_and_sync_unlocked(cfg, now_ts=now_ts)
        if changed and os.path.exists(cfg_path):
            _atomic_write_config(cfg_path, cfg)

        items = []
        active_cnt = 0
        for idx, e in enumerate(entries):
            eu = float(e.get("exhausted_until") or 0)
            kid = _key_id(e["key"])
            tc = _temp_cooldowns.get(kid, 0)
            if eu > now_ts:
                st = "exhausted"
            elif tc > now_ts:
                st = "temp_cooldown"
            else:
                st = "active"
                active_cnt += 1
            items.append({
                "index": idx + 1,
                "label": e["label"],
                "masked": mask_openai_key(e["key"]),
                "reset_day": e["reset_day"],
                "status": st,
                "is_primary": (e["key"] == cfg.get("openai_api_key")),
                "exhausted_until_str": e.get("exhausted_until_str", ""),
                "exhausted_reason": e.get("exhausted_reason", ""),
            })
        return {"total": len(items), "active_count": active_cnt, "keys": items}
