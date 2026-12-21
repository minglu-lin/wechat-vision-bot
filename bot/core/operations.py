"""Authenticated management commands. No raw API keys or document bodies in snapshots."""
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import re
import time

from .alerts import targets
from .library import Library
from . import ocr
from .policy import ASTRA, SOL, TERRA, image_model, window_model
from .paths import clipboard, config_path
from plugins.runtime import config_lock, update_settings
from plugins.base import atomic_write_json
from plugins.openai_pool import get_openai_pool_status, manage_openai_key
from plugins.serper_pool import get_serper_keys


# Standard USD per 1M input/output tokens. Historical usage keeps its original model ID.
# https://aistudio.google.com/docs/pricing and https://developers.openai.com/api/docs/models/gpt-6.3-astra
DEFAULT_PRICES = {TERRA: [1, 5], "gemini-4-hydrogen": [1.5, 7.5], "gpt-6.3-astra": [8, 40], "gpt-6.2-sol": [2, 10], "gemini-3.1-flash-lite": [0.25, 1.5],
                  "gemini-4-carbon": [4, 20], "gemini-4-argon": [4, 20]}

READ_OPTIONS = ("reading_hd", "reading_desktop", "reading_figures", "reading_cache", "reading_fallback",
                "reading_original", "reading_ocr", "reading_tiles", "reading_zoom")


def selfcheck():
    root = Path(__file__).resolve().parents[1]
    manifest = root / "release.json"
    checks = {name: importlib.util.find_spec(name) is not None
              for name in ("PIL", "Xlib", "openpyxl", "pypdf", "docx", "xlrd")}
    checks.update(xclip=bool(clipboard()), config=Path(config_path()).is_file(),
                  web=all((root / "web" / (n+".html")).is_file() for n in ("panel", "console", "login")))
    revision = ""
    if manifest.is_file():
        try:
            info = json.loads(manifest.read_text(encoding="utf8"))
            files = info["sha256"]
            revision = info["commit"]
            checks["integrity"] = bool(files) and all(
                (root / name).is_file() and root in (root / name).resolve().parents and
                hashlib.sha256((root / name).read_bytes()).hexdigest() == value for name, value in files.items())
        except (OSError, ValueError, KeyError):
            checks["integrity"] = False
    return dict(checks=checks, release=revision, checked=time.time(), local_ocr=ocr.languages())


def _number(value, low, high):
    try:
        val = float(value)
        if low <= val <= high:
            return val
    except (TypeError, ValueError, OverflowError):
        pass
    raise ValueError("数值超出允许范围")


def _integer(value, low, high):
    n = _number(value, low, high)
    if n != int(n):
        raise ValueError("请填写整数")
    return int(n)


def policy(cfg):
    result = {k: cfg.get(k, val) for k, val in dict(
        adaptive_routing=True, route_slow_ms=30000, reserve_openai_keys=0,
        memory_enabled=True, knowledge_enabled=True, history_retention_days=90,
        auto_reply=False).items()}
    return dict(result, gpt_think_model=ASTRA, image_model=image_model(cfg),
                ocr_model=window_model(cfg), ocr_backup=SOL if window_model(cfg) == TERRA else None)


class Operations:
    def __init__(self, monitor, config, alerts, preview):
        self.monitor, self.config, self.alerts = monitor, config, alerts
        self.preview = preview
        self.checks = selfcheck()

    def snapshot(self, hours):
        cfg = self.config()
        store = self.monitor.store
        hours = hours if hours in (1, 24, 168, 720) else 24
        overrides = cfg.get("model_prices") or {}
        prices = {**DEFAULT_PRICES, **overrides}
        keys = get_openai_pool_status()
        # Keep one exclusive upper bound even when the clock is coarser than a DB write.
        now = math.nextafter(time.time(), math.inf)
        return dict(ok=True, now=now, hours=hours, live=self.monitor.snapshot(),
                    system=self.checks, policy=policy(cfg), keys=keys, search=len(get_serper_keys()),
                    routing=store.routing(hours, prices, now),
                    generation=store.generations(hours, now), price_overrides=list(overrides),
                    prices=prices, usage=store.stats(hours, prices, now), inventory=store.inventory(),
                    reading=Library(store).snapshot(now, hours),
                    reading_policy={k: cfg.get(k, True) for k in READ_OPTIONS},
                    charting=store.chart_stats(hours, now),
                    finance_policy=dict(finance_charts=cfg.get("finance_charts", True),
                                        finance_context_minutes=cfg.get("finance_context_minutes", 15)),
                    alerts=self.alerts.list(), targets=targets(cfg), markets=store.markets())

    def command(self, body):
        if not isinstance(body, dict):
            raise ValueError("请求格式错误")
        action = body.get("action")
        if action == "check":
            ocr.languages.cache_clear()
            self.checks = selfcheck()
        elif action in ("reading_delete", "reading_clear", "reading_reload"):
            Library(self.monitor.store).manage(action, _integer(body.get("id"), 1, 2**53), body.get("ts"))
        elif action == "reading_policy":
            if not all(type(body.get(k)) is bool for k in READ_OPTIONS):
                raise ValueError("缺少参数")
            update_settings(config_path(), {k: body[k] for k in READ_OPTIONS})
        elif action == "reply":
            value = body.get("enabled")
            if type(value) is not bool:
                raise ValueError("请指定开关")
            update_settings(config_path(), {"auto_reply": value})
        elif action in ("select", "add"):
            manage_openai_key(action, body)
        elif action == "cancel":
            self.alerts.cancel(_integer(body.get("id"), 1, 2**53))
        elif action == "remind":
            self.alerts.add(body)
        elif action == "forget":
            ident = _integer(body.get("id"), 1, 2**53)
            with self.monitor.store.db() as db:
                if not db.execute("DELETE FROM notes WHERE id=? AND ts=?", (ident, body.get("ts"))).rowcount:
                    raise ValueError("记录已变更，请刷新")
        elif action == "preview":
            return dict(ok=True, count=self.preview(_integer(body.get("days"), 0, 3650)))
        elif action in ("policy", "price", "finance_policy"):
            path = config_path()
            with config_lock(path):
                cfg = json.loads(Path(path).read_text(encoding="utf8"))
                if action == "finance_policy":
                    if type(body.get("finance_charts")) is not bool:
                        raise ValueError("请指定行情图发送开关")
                    cfg["finance_charts"] = body["finance_charts"]
                    cfg["finance_context_minutes"] = _integer(body.get("finance_context_minutes"), 1, 60)
                elif action == "policy":
                    for name in ("memory_enabled", "knowledge_enabled", "adaptive_routing"):
                        if type(body.get(name)) is not bool:
                            raise ValueError("开关参数不完整")
                        cfg[name] = body[name]
                    model = body.get("ocr_model", window_model(cfg))
                    if model not in (TERRA, SOL):
                        raise ValueError("不支持的窗口识别模型")
                    cfg.update(ocr_provider="openai", ocr_model=model)
                    cfg["route_slow_ms"] = _integer(body.get("route_slow_ms"), 3000, 90000)
                    cfg["reserve_openai_keys"] = _integer(body.get("reserve_openai_keys"), 0, 20)
                    cfg["history_retention_days"] = _integer(body.get("history_retention_days"), 0, 3650)
                else:
                    name = str(body.get("model") or "").strip()
                    if not re.fullmatch(r"[A-Za-z0-9][\w./-]{1,99}", name):
                        raise ValueError("模型名不合法")
                    cfg.setdefault("model_prices", {})[name] = [_number(body.get(k),0,100000) for k in ("input","output")]
                atomic_write_json(path, cfg)
        else:
            raise ValueError("未知操作")
        return {"ok": True}
