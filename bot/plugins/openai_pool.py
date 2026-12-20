#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenAI / GPT API Key Pool Manager with Monthly Auto-Reset
- Maintains an ordered list of OpenAI API keys in config.json (`openai_api_keys`),
  each with its own monthly `reset_day` (1..31, Beijing time UTC+8).
- Hard quota exhaustion pauses a key until its configured reset day.
- Authentication and permission errors get a separate, temporary quarantine.
  and seamlessly fails over to the next active key.
- Separates key authentication, model permissions and shared RPM/TPM limits.
- Automatically re-activates exhausted keys once `now >= exhausted_until`.
"""

import calendar
import hashlib
import json
import os
from .base import atomic_write_json
from .runtime import config_lock
from core.policy import ASTRA, SOL, TERRA, google_key
from core.paths import config_path as get_config_path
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
    return "id:" + _key_id(k)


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


_atomic_write_config = atomic_write_json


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
                if len(k) < 10 or google_key(k) or k in seen:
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
                if len(k) < 10 or google_key(k) or k in seen:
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
    if len(legacy_key) >= 10 and not google_key(legacy_key) and legacy_key not in seen:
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
            revived.append(mask_openai_key(e["key"]))
            changed = True

    active = [e["key"] for e in entries if float(e.get("exhausted_until") or 0) <= now_ts]
    desired_primary = active[0] if active else (entries[0]["key"] if entries else "")
    if desired_primary and cfg.get("openai_api_key") != desired_primary:
        cfg["openai_api_key"] = desired_primary
        changed = True

    if changed:
        cfg["openai_api_keys"] = entries
    return entries, changed, revived


def _sources(entries):
    env = os.environ.get("OPENAI_API_KEY", "").strip()
    if len(env) >= 10 and not google_key(env) and all(e["key"] != env for e in entries):
        return entries + [dict(key=env, reset_day=27, source="env")]
    return entries


def _until(kid, model):
    return max(_temp_cooldowns.get(kid, 0), _temp_cooldowns.get((kid, model), 0),
               _temp_cooldowns.get(("*", model), 0))


def get_active_openai_keys(now_ts: float = None, *, model=None) -> list:
    """Return ordered list of currently usable OpenAI API keys (auto-reviving keys past their reset day)."""
    if now_ts is None:
        now_ts = time.time()
    cfg_path = get_config_path()
    keys = []
    revived_msg = []

    with _lock, config_lock(cfg_path):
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

        for e in _sources(entries):
            if max(float(e.get("exhausted_until") or 0), _until(_key_id(e["key"]), model)) <= now_ts:
                keys.append(e["key"])

    for r in revived_msg:
        print(f"[OpenAIPool] 🔄 Key 已到达月度刷新日，自动恢复可用: {r}", flush=True)
    return keys


def classify_openai_http_error(http_code: int, err_body: str = "") -> str:
    try:
        err = json.loads(err_body).get("error", {})
        code = str(err.get("code") or err.get("type") or "").lower()
    except (ValueError, AttributeError):
        code = ""
    body = str(err_body or "").lower()
    if http_code == 401:
        return "authentication"
    if http_code == 403 or (http_code == 404 and code == "model_not_found"):
        return "permission"
    if http_code not in (402, 429):
        return "other"
    if code in ("rate_limit_exceeded", "rate_limit_error"):
        return "rate_limited"
    if any(tag in body for tag in ("insufficient_quota", "billing_hard_limit", "credit_balance_exhausted",
                                   "exceeded your current quota", "out of credits", "spend_limit_exceeded")):
        return "quota_exhausted"
    return "rate_limited" if http_code == 429 else "billing_error"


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

    with _lock, config_lock(cfg_path):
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


def handle_openai_http_error(api_key, http_code, err_body="", *, model=None, retry_after=None):
    kind = classify_openai_http_error(http_code, err_body)
    if kind == "quota_exhausted":
        if not mark_openai_key_exhausted(api_key, reason=f"HTTP {http_code} quota_exhausted"):
            reset = compute_next_reset_dt(27)
            mark_openai_key_temp_cooldown(api_key, reset.timestamp()-time.time())
    elif kind in ("permission", "rate_limited") and model:
        # A 429 without an explicit key scope can be organization/project wide.
        shared = kind == "rate_limited" and "per api key" not in err_body.lower()
        delay = 300 if kind == "permission" else 60
        if str(retry_after).isdigit():
            delay = min(86400, max(5, int(retry_after)))
        with _lock:
            scope = ("*" if shared else _key_id(api_key), model)
            _temp_cooldowns[scope] = max(_temp_cooldowns.get(scope, 0), time.time()+delay)
        if shared:
            kind = "shared_limit"
    elif kind in ("rate_limited", "authentication", "permission", "billing_error"):
        mark_openai_key_temp_cooldown(api_key, seconds=60 if kind == "rate_limited" else 300)
    print(f"[OpenAIPool] {_key_id(api_key)} HTTP {http_code} {kind}", flush=True)
    return kind


def get_openai_pool_status(now_ts: float = None) -> dict:
    if now_ts is None:
        now_ts = time.time()
    cfg_path = get_config_path()
    with _lock, config_lock(cfg_path):
        cfg = {}
        if os.path.exists(cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        entries, _, _ = _refresh_and_sync_unlocked(cfg, now_ts=now_ts)

        items = []
        active_cnt = 0
        for idx, e in enumerate(_sources(entries)):
            eu = float(e.get("exhausted_until") or 0)
            kid = _key_id(e["key"])
            blocked = {model: _until(kid, model) for model in (TERRA, SOL, ASTRA)
                       if _until(kid, model) > now_ts}
            tc = min(blocked.values()) if len(blocked) == 3 else _temp_cooldowns.get(kid, 0)
            if eu > now_ts:
                st = "exhausted"
            elif tc > now_ts:
                st = "temp_cooldown"
            else:
                st = "active"
                active_cnt += 1
            items.append({
                "index": idx + 1,
                "id": kid, "source": e.get("source", "config"), "blocked": blocked,
                "label": f"Key {idx+1}",
                "resume": max(eu,tc) if st != "active" else None,
                "masked": mask_openai_key(e["key"]),
                "reset_day": e["reset_day"],
                "status": st,
                "is_primary": (e["key"] == cfg.get("openai_api_key")),
                "exhausted_until_str": e.get("exhausted_until_str", ""),
                "exhausted_reason": "quota" if st == "exhausted" else "",
            })
        counts = {model: sum(e["status"] == "active" and model not in e["blocked"] for e in items)
                  for model in (TERRA, SOL, ASTRA)}
        return {"total": len(items), "active_count": active_cnt, "keys": items, "by_model": counts}

def manage_openai_key(action, body):
    path = get_config_path()
    with _lock, config_lock(path):
        with open(path, encoding="utf8") as f:
            cfg = json.load(f)
        entries, _ = _normalize_entries_unlocked(cfg)
        if action == "add":
            key = str(body.get("key") or "").strip()
            day = int(body.get("reset_day", 27))
            if google_key(key) or not 16 <= len(key) <= 512 or any(not 33 <= ord(c) <= 126 for c in key) or not 1 <= day <= 31:
                raise ValueError("请检查密钥格式与重置日")
            if key == os.environ.get("OPENAI_API_KEY", "").strip() or any(e["key"] == key for e in entries):
                raise ValueError("此密钥已在池中")
            entries.append(dict(key=key, reset_day=day, label=f"key{len(entries)+1}"))
        elif action == "select":
            selected = next((e for e in entries if _key_id(e["key"]) == body.get("id")), None)
            if not selected or max(selected["exhausted_until"], _temp_cooldowns.get(body["id"], 0)) > time.time():
                raise ValueError("密钥不可用或仍在冷却")
            entries.remove(selected)
            entries.insert(0, selected)
        else:
            raise ValueError("未知密钥操作")
        cfg["openai_api_keys"] = entries
        _refresh_and_sync_unlocked(cfg)
        _atomic_write_config(path, cfg)
