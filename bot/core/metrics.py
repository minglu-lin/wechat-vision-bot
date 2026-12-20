"""Thread-safe live counters. Only the provider's actual usage fields are counted."""
from contextlib import contextmanager
from contextvars import ContextVar
import json
import secrets
import threading
import time
import urllib.error
import urllib.request

from .storage import Store
from .policy import allowed, google_key


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


open_model = urllib.request.build_opener(NoRedirect()).open
_frame = ContextVar("window_frame", default=None)
_retry = ContextVar("model_retry", default="")


@contextmanager
def retrying(reason):
    token = _retry.set(reason or _retry.get())
    try:
        yield
    finally:
        _retry.reset(token)


def window_attempt(reason):
    frame = _frame.get()
    if frame is not None:
        frame["review_reason"] = reason


def failure_reason(exc):
    if str(exc) == "no_key":
        return "no_key"
    if isinstance(exc.__cause__, urllib.error.HTTPError):
        return getattr(exc.__cause__, "kind", category(exc.__cause__))
    return category(exc)


_role = ContextVar("api_role", default="model")


_meter = ContextVar("reading_usage", default=None)


@contextmanager
def meter(role):
    totals = {"tokens": None}
    scope = _role.set(role)
    count = _meter.set(totals)
    try:
        yield totals
    finally:
        _meter.reset(count)
        _role.reset(scope)


def category(exc):
    code = getattr(exc, "code", 0)
    if code:
        return {401: "authentication", 403: "permission", 402: "billing", 429: "rate_or_quota"}.get(
            code, "provider" if code >= 500 else "request")
    if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError):
        return "timeout"
    if isinstance(exc, (ValueError, KeyError)):
        return "format"
    return "transport" if isinstance(exc, OSError) else "internal"


class Monitor:
    def __init__(self):
        self.start = time.monotonic()
        self.lock = threading.RLock()
        self.store = None
        self.stages = {k: {"success": 0, "failed": 0} for k in ("capture", "session", "ocr", "model", "send")}
        self.queue = {"waiting": 0, "busy": False, "oldest": 0, "age": 0, "wait": 0}
        self.failures = 0
        self.route = None

    def bind(self, path):
        self.store = Store(path)

    def event(self, name, ok, duration, error="", detail=""):
        with self.lock:
            entry = self.stages[name]
            entry.pop("started", None)
            entry.update(ts=time.time(), ok=bool(ok), ms=int(duration), error=error, detail=detail)
            entry["success" if ok else "failed"] += 1
            if ok:
                entry.update(last_success=entry["ts"], success_ms=entry["ms"])

    @contextmanager
    def phase(self, name, detail=""):
        with self.lock:
            self.stages[name].update(started=time.monotonic(), detail=detail)
        token = _role.set("ocr" if name == "ocr" else _role.get())
        outcome = {}
        if name == "ocr":
            from plugins.runtime import current_task
            frame = dict(model="", task_id=(current_task() or {}).get("id") or secrets.token_hex(6),
                         reason="", attempts=0)
            frame_token = _frame.set(frame)
        t = time.monotonic()
        try:
            yield outcome
        except Exception as exc:
            outcome["error"] = failure_reason(exc)
            raise
        finally:
            _role.reset(token)
            error = outcome.get("error", "")
            if name == "ocr":
                _frame.reset(frame_token)
                self._audit("frame", model=frame["model"], task_id=frame["task_id"],
                            reason=frame["reason"], attempts=frame["attempts"], error=error,
                            elapsed=int((time.monotonic()-t)*1000))
            with self.lock:
                self.event(name, not error, (time.monotonic()-t)*1000, error, self.stages[name]["detail"])

    def backlog(self, pending, active):
        now = time.monotonic()
        with self.lock:
            self.queue = dict(waiting=len(pending), busy=bool(active),
                              oldest=int(now-pending[0]["queued_at"]) if pending else 0,
                              age=int(now-active["queued_at"]) if active else 0,
                              wait=active.get("wait", 0) if active else self.queue.get("wait", 0))

    def snapshot(self):
        with self.lock:
            out = {}
            for k, v in self.stages.items():
                row = v.copy()
                start = row.pop("started", None)
                age = time.monotonic()-start if start is not None else time.time()-row.get("ts", time.time())
                row["age"] = max(0, int(age))
                if (start is not None and age > {"ocr": 60, "model": 90, "send": 15}.get(k, 20)) or (
                        k in ("capture", "session") and age > 20 and "ts" in row):
                    row["state"] = "stalled"
                elif start is not None:
                    row["state"] = "running"
                elif "ok" not in row:
                    row["state"] = "idle"
                else:
                    row["state"] = "ok" if row["ok"] else "failed"
                out[k] = row
            return dict(uptime=int(time.monotonic()-self.start), queue=self.queue.copy(), stages=out,
                        route=self.route, metrics_errors=self.failures)

    def _audit(self, kind, **data):
        if self.store:
            try:
                self.store.audit(kind, **data)
            except Exception:
                self.failures += 1

    def blocked(self):
        self._audit("blocked")

    def record(self, model, stage, ms, ok, usage, error, **details):
        if self.store:
            try:
                self.store.usage(model, stage, ms, ok, usage, error, **details)
            except Exception:
                self.failures += 1  # A statistics write must never repeat a paid call.

    def request(self, req, timeout, model, stage=None, *, validate=None):
        from plugins.openai_pool import _key_id, get_active_openai_keys
        from plugins.runtime import current_task, remaining_timeout
        stage = stage or _role.get()
        key = (req.get_header("Authorization") or "").removeprefix("Bearer ")
        if (not allowed(model, req.full_url) or not key or google_key(key)
                or json.loads(req.data).get("model") != model):
            self.blocked()
            raise ValueError("Unapproved outbound request")
        frame = _frame.get()
        task = current_task()
        if stage in ("image", "sections", "visual") and len(get_active_openai_keys(model=model)) <= 1:
            until = time.monotonic()+remaining_timeout(timeout)
            while "started" in self.stages["ocr"]:
                if time.monotonic() >= until:
                    raise TimeoutError("Window recognition has priority")
                time.sleep(.1)
            timeout = remaining_timeout(until-time.monotonic())
            if timeout <= 0:
                raise TimeoutError("Window recognition has priority")
        if frame is not None:
            if frame["attempts"] >= 3:
                raise RuntimeError("Window request limit")
            frame["attempts"] += 1
            frame.update(model=model, reason=frame.get("review_reason", ""))
        if task:
            task["model_attempted"] = True
        task_id = (frame or {}).get("task_id") or (task or {}).get("id")
        if stage == "ocr":
            with self.lock:
                self.stages[stage]["detail"] = model
        started = time.monotonic()
        error, usage = "", {}
        try:
            with open_model(req, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf8"))
            if not isinstance(payload, dict):
                raise ValueError("bad provider response")
            usage = payload.get("usage") or payload.get("usageMetadata") or {}
            total = _meter.get()
            if total is not None and isinstance(usage, dict):
                tokens = usage.get("total_tokens")
                if type(tokens) is not int:
                    a = usage.get("input_tokens", usage.get("prompt_tokens"))
                    b = usage.get("output_tokens", usage.get("completion_tokens"))
                    tokens = a+b if type(a) is int and type(b) is int else None
                if type(tokens) is int and 0 <= tokens < 10**12:
                    total["tokens"] = (total["tokens"] or 0)+tokens
            if payload.get("error") or payload.get("status") == "failed":
                error = "provider"
                raise RuntimeError("Provider returned an error")
            if validate:
                validate(payload, stage)
            return payload
        except Exception as exc:
            error = error or category(exc)
            if isinstance(exc, urllib.error.HTTPError):
                from plugins.openai_pool import classify_openai_http_error
                exc.model_body = exc.read(8192).decode("utf8", "ignore")
                kind = classify_openai_http_error(exc.code, exc.model_body)
                if kind != "other":
                    error = kind
                    if kind == "rate_limited" and "per api key" not in exc.model_body.lower():
                        error = "shared_limit"
            raise
        finally:
            self.record(model, stage, (time.monotonic()-started)*1000, not error,
                        usage if isinstance(usage, dict) else {}, error, provider="openai",
                        key_id=_key_id(key), task_id=task_id, retry=_retry.get() or None)


monitor = Monitor()
