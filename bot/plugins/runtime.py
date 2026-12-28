"""Task-local conversation state and shared, locked configuration updates."""
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import json
import os
import secrets
import threading
import time

from .base import atomic_write_json

if os.name == "posix":
    import fcntl


def allowed_peer(cfg, name):
    users = cfg.get("admin_users")
    return (cfg.get("auto_switch_private") is True and isinstance(users, list)
            and isinstance(name, str) and bool(name.strip()) and name == name.strip()
            and name != cfg.get("focus_chat") and users.count(name) == 1)


@dataclass
class Conversation:
    recent_image_records: deque = field(default_factory=lambda: deque(maxlen=60))
    seen_image_hashes: deque = field(default_factory=lambda: deque(maxlen=80))
    duplicate_image_ids: set = field(default_factory=set)
    seen_msg_timestamps: dict = field(default_factory=dict)
    seen_content_timestamps: dict = field(default_factory=dict)
    audit: list = field(default_factory=list)
    charts: dict = field(default_factory=dict)
    webpage: dict = field(default_factory=dict)
    cards: deque = field(default_factory=lambda: deque(maxlen=12))
    files: deque = field(default_factory=lambda: deque(maxlen=24))
    raw_replies: deque = field(default_factory=lambda: deque(maxlen=30))
    swallowed_box_cache: dict = field(default_factory=dict)
    last_bot_db_ts: float = 0
    last_processed_ts: float = 0
    last_bot_reply_ts: float = 0
    last_replied_user: str = ""
    last_recorded_text: str = ""
    last_reply_text: str = ""


_sessions = {}
_scope = ContextVar("chat", default="")
_task = ContextVar("reply", default=None)


def current_chat():
    return _scope.get()


def session(key=None):
    key = current_chat() if key is None else key
    if key not in _sessions:
        _sessions.setdefault(key, Conversation())
    return _sessions[key]


def select_chat(key):
    _scope.set(key)


@contextmanager
def chat(key):
    token = _scope.set(key)
    try:
        yield session()
    finally:
        _scope.reset(token)


@contextmanager
def reply_task(key, target, budget=165):
    token = _task.set({"id": secrets.token_hex(6), "target": target, "actions": {}, "deadline": target.get("queued_at", time.monotonic()) + budget})
    try:
        with chat(key):
            yield
    finally:
        _task.reset(token)


def current_task():
    return _task.get()


def expired():
    task = current_task()
    return bool(task and time.monotonic() >= task["deadline"])


def remaining_timeout(seconds):
    task = current_task()
    if task:
        seconds = min(seconds, task["deadline"] - time.monotonic())
        if seconds <= 0:
            raise TimeoutError("Reply deadline exceeded")
    return seconds


def reference_photo():
    task = current_task()
    return ((task or {}).get("target", {}).get("image") or {}).get("local_path")


def private_dir(kind="outgoing"):
    from core.paths import base_dir
    base = base_dir()
    folder = base / "data" / kind
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        folder.chmod(0o700)
    return str(folder)


_config_guard = threading.RLock()


@contextmanager
def config_lock(path):
    """All writers (including CLI on the VPS) lock the same stable sidecar inode."""
    with _config_guard:
        with open(str(path) + ".lock", "a+b") as lock:
            if os.name == "posix":
                fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if os.name == "posix":
                    fcntl.flock(lock, fcntl.LOCK_UN)


def update_settings(path, changes):
    editable = {"auto_reply", "auto_switch_private", "box_sync_sensitive", "box_allowed_groups",
                "trigger_mode", "system_prompt", "temperature",
                "bot_names", "amap_api_key", "admin_password", "reading_desktop", "reading_hd",
                "reading_figures", "reading_cache", "reading_fallback", "reading_original",
                "reading_ocr", "reading_tiles", "reading_zoom"}
    with config_lock(path):
        with open(path, encoding="utf8") as f:
            latest = json.load(f)
        latest.update({k: v for k, v in changes.items() if k in editable})
        atomic_write_json(path, latest)
        return latest
