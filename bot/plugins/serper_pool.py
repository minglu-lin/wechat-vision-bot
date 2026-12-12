#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Serper.dev Google Search API Key Pool Manager
Manages multiple backup Serper API keys, automatic failover upon credit exhaustion (HTTP 403),
and persistence to config.json.
"""

import hashlib
import json
import os
import re
import time
from .runtime import config_lock
from datetime import datetime, timezone, timedelta
from .base import atomic_write_json

TZ_BJ = timezone(timedelta(hours=8))
_cooldowns = {}


def _key_id(k: str) -> str:
    return hashlib.sha256(k.encode("utf-8")).hexdigest()[:12]


def _mask_key(k: str) -> str:
    return f"{k[:6]}...{k[-4:]}" if len(k) >= 10 else "***"


def get_config_path() -> str:
    if os.environ.get("CONFIG_PATH"):
        return os.environ["CONFIG_PATH"]
    candidates = [
        "/home/opc/wechat_bot/config.json",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config.json"),
        os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "config.json"),
        os.path.join(os.getcwd(), "config.json"),
    ]
    for p in candidates:
        if p and os.path.exists(p):
            return p
    return "/home/opc/wechat_bot/config.json"


def get_serper_keys() -> list:
    """获取当前所有可用的 Serper API Keys (按优先级排列)"""
    keys = []
    # 1. 优先读取环境变量
    env_keys = os.environ.get("SERPER_API_KEYS", "").strip()
    if env_keys:
        keys.extend([k.strip() for k in re.split(r'[\r\n,;\s]+', env_keys) if len(k.strip()) >= 20])
    single_env = os.environ.get("SERPER_API_KEY", "").strip()
    if single_env and len(single_env) >= 20 and single_env not in keys:
        keys.append(single_env)

    # 2. 读取 config.json
    cfg_path = get_config_path()
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            list_keys = cfg.get("serper_api_keys", [])
            if isinstance(list_keys, list):
                for k in list_keys:
                    k_str = str(k).strip()
                    if len(k_str) >= 20 and k_str not in keys:
                        keys.append(k_str)
            single_cfg = str(cfg.get("serper_api_key", "")).strip()
            if len(single_cfg) >= 20 and single_cfg not in keys:
                keys.append(single_cfg)
        except Exception as e:
            print(f"[SerperPool] 读取配置文件异常: {e}")

    return [k for k in keys if _cooldowns.get(_key_id(k), 0) <= time.monotonic()]


def handle_serper_error(key, code, message=""):
    """Only a confirmed credit exhaustion permanently changes the pool."""
    if isinstance(code, Exception):
        try:
            message = code.read(4096).decode("utf8", errors="replace")
        except Exception:
            message = ""
        code = getattr(code, "code", 0)
    if any(t in str(message).lower() for t in ("not enough credits", "credits exhausted", "out of credits",
                                               "insufficient credits", "insufficient_quota", "no credits left")):
        discard_exhausted_serper_key(key, reason="Credits exhausted")
        return True
    if str(code) in ("401", "402", "403", "429"):
        _cooldowns[_key_id(key)] = time.monotonic() + (60 if str(code) == "429" else 300)
        return True
    return False


def add_serper_keys(new_keys_input) -> tuple:
    """
    添加一个或多个新的 Serper API Key 到后备池。
    new_keys_input 可以是单个 key 字符串、逗号/换行分隔的字符串、或列表。
    返回 (新增数量, 当前所有可用 keys 列表)
    """
    candidates = []
    if isinstance(new_keys_input, str):
        tokens = re.split(r'[\r\n,;\s]+', new_keys_input.strip())
        candidates = [t.strip() for t in tokens if len(t.strip()) >= 20]
    elif isinstance(new_keys_input, (list, tuple)):
        for item in new_keys_input:
            s = str(item).strip()
            if len(s) >= 20:
                candidates.append(s)

    if not candidates:
        return 0, get_serper_keys()

    cfg_path = get_config_path()
    added_count = 0
    with config_lock(cfg_path):
        cfg = {}
        if os.path.exists(cfg_path):
            with open(cfg_path, encoding="utf-8") as f:
                cfg = json.load(f)

        current_keys = list(cfg.get("serper_api_keys", []))
        if not current_keys and cfg.get("serper_api_key"):
            k_orig = str(cfg["serper_api_key"]).strip()
            if len(k_orig) >= 20:
                current_keys = [k_orig]

        for k in candidates:
            if k not in current_keys:
                current_keys.append(k)
                added_count += 1

        cfg["serper_api_keys"] = current_keys
        if current_keys:
            cfg["serper_api_key"] = current_keys[0]

        try:
            atomic_write_json(cfg_path, cfg, mode=0o600)
        except Exception as e:
            print(f"[SerperPool] 保存配置文件异常: {e}")

    return added_count, current_keys


def remove_serper_key(target_key: str) -> tuple:
    """手动从池中移除指定的 Key (支持传入 key_id / 掩码 / 完整 key)"""
    t_clean = (target_key or "").strip()
    if not t_clean:
        return False, get_serper_keys()

    cfg_path = get_config_path()
    removed = False
    with config_lock(cfg_path):
        cfg = {}
        if os.path.exists(cfg_path):
            with open(cfg_path, encoding="utf-8") as f:
                cfg = json.load(f)

        current_keys = list(cfg.get("serper_api_keys", []))
        if not current_keys and cfg.get("serper_api_key"):
            k_orig = str(cfg["serper_api_key"]).strip()
            if len(k_orig) >= 20:
                current_keys = [k_orig]

        matched_key = None
        for k in current_keys:
            if t_clean in (k, _key_id(k), _mask_key(k)):
                matched_key = k
                break
        if matched_key is not None:
            current_keys.remove(matched_key)
            removed = True

        cfg["serper_api_keys"] = current_keys
        cfg["serper_api_key"] = current_keys[0] if current_keys else ""

        try:
            atomic_write_json(cfg_path, cfg, mode=0o600)
        except Exception as e:
            print(f"[SerperPool] 移除 Key 异常: {e}")

    return removed, current_keys


def discard_exhausted_serper_key(exhausted_key: str, reason: str = ""):
    """
    当调用 Serper API 返回 403 (Credits exhausted) 或鉴权失效时调用：
    - 自动从可用池中废弃并移除该 Key
    - 将该 Key 归档至 exhausted_serper_keys
    - 持久化至 config.json，确保后续请求不再使用该失效 Key
    """
    t_clean = (exhausted_key or "").strip()
    if not t_clean:
        return

    cfg_path = get_config_path()
    with config_lock(cfg_path):
        cfg = {}
        if os.path.exists(cfg_path):
            with open(cfg_path, encoding="utf-8") as f:
                cfg = json.load(f)

        current_keys = list(cfg.get("serper_api_keys", []))
        if not current_keys and cfg.get("serper_api_key"):
            k_orig = str(cfg["serper_api_key"]).strip()
            if len(k_orig) >= 20:
                current_keys = [k_orig]

        if t_clean in current_keys:
            current_keys.remove(t_clean)

        cfg["serper_api_keys"] = current_keys
        cfg["serper_api_key"] = current_keys[0] if current_keys else ""

        exhausted_list = list(cfg.get("exhausted_serper_keys", []))
        now_str = datetime.now(TZ_BJ).strftime("%Y-%m-%d %H:%M:%S")
        masked = _mask_key(t_clean)
        kid = _key_id(t_clean)
        # 避免重复记录相同废弃 key (同时不落盘明文 key)
        if not any(e.get("id") == kid or e.get("key") == t_clean or e.get("masked") == masked for e in exhausted_list):
            exhausted_list.append({
                "id": kid,
                "masked": masked,
                "discarded_at": now_str,
                "reason": reason or "Credits exhausted (403)"
            })
        cfg["exhausted_serper_keys"] = exhausted_list[-20:]  # 保留最近20条废弃记录

        try:
            atomic_write_json(cfg_path, cfg, mode=0o600)
            print(f"[SerperPool] ⚠️ Key [{masked}] 额度已耗尽/失效 ({reason})，已自动废弃！剩余后备 Key 数量: {len(current_keys)}")
        except Exception as e:
            print(f"[SerperPool] 保存废弃 Key 异常: {e}")


def get_serper_pool_status() -> dict:
    """返回脱敏后的 Key 池状态 (供 Web 界面和 API 安全读取，严禁暴露完整明文 Key)"""
    cfg_path = get_config_path()
    cfg = {}
    if os.path.exists(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception:
            cfg = {}

    current_keys = list(cfg.get("serper_api_keys", []))
    if not current_keys and cfg.get("serper_api_key"):
        k_orig = str(cfg["serper_api_key"]).strip()
        if len(k_orig) >= 20:
            current_keys = [k_orig]

    active_items = []
    for i, k in enumerate(current_keys):
        active_items.append({
            "index": i,
            "id": _key_id(k),
            "masked": _mask_key(k),
            "is_primary": (i == 0),
        })

    raw_exhausted = cfg.get("exhausted_serper_keys", [])
    exhausted_items = []
    for e in raw_exhausted:
        if isinstance(e, dict):
            raw_k = str(e.get("key", ""))
            exhausted_items.append({
                "masked": e.get("masked") or (_mask_key(raw_k) if raw_k else "***"),
                "discarded_at": e.get("discarded_at", ""),
                "reason": e.get("reason", "额度用完"),
            })
    return {
        "ok": True,
        "total_active": len(active_items),
        "active_keys": active_items,
        "exhausted_keys": exhausted_items,
    }
