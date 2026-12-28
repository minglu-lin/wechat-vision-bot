#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SSRF-Safe Headless Chromium Engine (Playwright subprocess worker).

Security & Stability Invariants:
1. Runs each browser job in a short-lived, serialized child process with scrubbed
   environment variables (no API keys) and hard wall-clock timeout, guaranteeing
   zero zombie Chromium memory leaks in the 7x24 daemon.
2. Every main-frame navigation AND every sub-resource request (XHR/fetch/img/script)
   is intercepted via `context.route("**/*", ...)` and validated against
   `validate_public_url()` so malicious JS cannot probe 127.0.0.1, LAN, or cloud
   instance metadata (169.254.169.254).
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Dict, Optional
import urllib.parse

_BROWSER_LOCK = threading.Semaphore(1)

CLEAN_DOM_JS = """
() => {
    const dismissSelectors = [
        '[id*="cookie" i] button', '[class*="cookie" i] button',
        '[aria-label*="accept" i]', '[aria-label*="close" i]'
    ];
    for (const sel of dismissSelectors) {
        try {
            const btn = document.querySelector(sel);
            if (btn && btn.offsetParent !== null) btn.click();
        } catch (e) {}
    }
    const clone = document.body ? document.body.cloneNode(true) : null;
    if (!clone) return { title: document.title || "", text: "" };
    for (const el of clone.querySelectorAll('script, style, noscript, svg, nav, footer, iframe')) {
        el.remove();
    }
    for (const cell of clone.querySelectorAll('td, th')) {
        cell.append(' | ');
    }
    for (const row of clone.querySelectorAll('tr, br, hr, p, div, li, h1, h2, h3, h4, section, article')) {
        row.append('\\n');
    }
    const raw = clone.innerText || clone.textContent || "";
    const lines = raw.split(/\\r?\\n/).map(s => s.replace(/[ \\t\\u00a0]+/g, ' ').replace(/^[ |]+|[ |]+$/g, '')).filter(s => s.length >= 2);
    return { title: (document.title || "").trim(), text: lines.join('\\n') };
}
"""


def playwright_available() -> bool:
    import importlib.util
    return importlib.util.find_spec("playwright") is not None


def _scrubbed_env() -> Dict[str, str]:
    keep = ("SystemRoot", "SYSTEMROOT", "PATH", "LANG", "LC_ALL", "HOME", "TEMP", "TMP",
            "USERPROFILE", "VIRTUAL_ENV", "PLAYWRIGHT_BROWSERS_PATH", "FONTCONFIG_FILE")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env["PYTHONNOUSERSITE"] = "0"
    return env


def render_page_text(url: str, timeout: int = 16, wait_ms: int = 1200) -> dict:
    """Render a JS-driven public webpage in Headless Chromium and return `{ok, title, text, final_url}`."""
    from plugins.base import UnsafeURLError, validate_public_url
    try:
        clean_url = validate_public_url(url)
    except UnsafeURLError as exc:
        return {"ok": False, "error": f"安全策略拦截该 URL: {exc}"}

    if not playwright_available():
        return {"ok": False, "error": "当前环境未安装 Playwright 无头浏览器"}

    req_payload = json.dumps({
        "mode": "text",
        "url": clean_url,
        "wait_ms": max(200, min(4000, int(wait_ms))),
    })
    return _invoke_worker(req_payload, timeout=max(8, min(25, int(timeout))))


def capture_page_screenshot(
    url: str,
    output_png: str,
    *,
    full_page: bool = False,
    selector: str = "",
    timeout: int = 20,
    wait_ms: int = 1500,
) -> dict:
    """Render a public webpage in Headless Chromium and save a PNG screenshot to `output_png`."""
    from plugins.base import UnsafeURLError, validate_public_url
    try:
        clean_url = validate_public_url(url)
    except UnsafeURLError as exc:
        return {"ok": False, "error": f"安全策略拦截该 URL: {exc}"}

    if not playwright_available():
        return {"ok": False, "error": "当前环境未安装 Playwright 无头浏览器"}

    req_payload = json.dumps({
        "mode": "screenshot",
        "url": clean_url,
        "output_png": str(output_png),
        "full_page": bool(full_page),
        "selector": str(selector or "").strip()[:120],
        "wait_ms": max(300, min(5000, int(wait_ms))),
    })
    return _invoke_worker(req_payload, timeout=max(10, min(28, int(timeout))))


def _invoke_worker(payload_json: str, timeout: int = 18) -> dict:
    acquired = _BROWSER_LOCK.acquire(timeout=timeout)
    if not acquired:
        return {"ok": False, "error": "云端浏览器正忙，请稍后重试"}
    try:
        proc = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).resolve())],
            input=payload_json.encode("utf-8"),
            capture_output=True,
            env=_scrubbed_env(),
            timeout=timeout,
        )
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            return {"ok": False, "error": (out or err or f"浏览器子进程退出码 {proc.returncode}")[:220]}
        return json.loads(out)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"浏览器渲染超时（>{timeout}s）"}
    except Exception as exc:
        return {"ok": False, "error": f"浏览器调用异常: {exc}"}
    finally:
        _BROWSER_LOCK.release()


def _worker_main() -> int:
    bot_root = str(Path(__file__).resolve().parents[1])
    if bot_root not in sys.path:
        sys.path.insert(0, bot_root)
    from plugins.base import UnsafeURLError, validate_public_url
    from playwright.sync_api import sync_playwright

    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    mode = job.get("mode", "text")
    target_url = validate_public_url(job["url"])
    wait_ms = int(job.get("wait_ms", 1200))

    host_verdict: Dict[str, bool] = {}

    def _url_allowed(u: str) -> bool:
        parsed = urllib.parse.urlparse(u)
        if parsed.scheme == "data":
            return True
        if parsed.scheme not in ("http", "https"):
            return False
        host_key = f"{(parsed.hostname or '').lower()}:{parsed.port or (443 if parsed.scheme == 'https' else 80)}"
        if host_key in host_verdict:
            return host_verdict[host_key]
        try:
            validate_public_url(u)
            host_verdict[host_key] = True
            return True
        except UnsafeURLError:
            host_verdict[host_key] = False
            return False

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=[
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-gpu",
                "--disable-extensions",
                "--js-flags=--max-old-space-size=256",
            ],
        )
        try:
            context = browser.new_context(
                viewport={"width": 1280, "height": 900},
                device_scale_factor=1.5 if mode == "screenshot" else 1.0,
                locale="zh-CN",
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
                ),
            )

            def _route_guard(route):
                req = route.request
                if not _url_allowed(req.url):
                    route.abort("blockedbyclient")
                    return
                if mode == "text" and req.resource_type in ("image", "media", "font"):
                    route.abort()
                    return
                if mode == "screenshot" and req.resource_type == "media":
                    route.abort()
                    return
                route.continue_()

            context.route("**/*", _route_guard)
            page = context.new_page()
            page.goto(target_url, wait_until="domcontentloaded", timeout=11000)
            try:
                page.wait_for_load_state("networkidle", timeout=3500)
            except Exception:
                pass
            if wait_ms > 0:
                page.wait_for_timeout(wait_ms)

            final_url = page.url
            validate_public_url(final_url)

            if mode == "screenshot":
                out_path = Path(job["output_png"])
                out_path.parent.mkdir(parents=True, exist_ok=True)
                sel = job.get("selector") or ""
                if sel:
                    loc = page.locator(sel).first
                    loc.screenshot(path=str(out_path), type="png", timeout=4000)
                elif job.get("full_page"):
                    # Cap page height to avoid giant 30,000px unreadable strips in WeChat
                    page.set_viewport_size({"width": 1280, "height": 2400})
                    page.wait_for_timeout(200)
                    page.screenshot(path=str(out_path), type="png", full_page=False)
                else:
                    page.screenshot(path=str(out_path), type="png", full_page=False)
                title = (page.title() or "").strip()[:180]
                sys.stdout.write(json.dumps({
                    "ok": True,
                    "title": title,
                    "final_url": final_url,
                    "output_png": str(out_path),
                }, ensure_ascii=False))
                return 0

            extracted = page.evaluate(CLEAN_DOM_JS) or {}
            title = str(extracted.get("title") or "").strip()[:180]
            text = str(extracted.get("text") or "").strip()[:60000]
            sys.stdout.write(json.dumps({
                "ok": bool(text),
                "title": title,
                "text": text,
                "final_url": final_url,
                "error": "" if text else "无头浏览器渲染后正文仍为空",
            }, ensure_ascii=False))
            return 0
        finally:
            browser.close()


if __name__ == "__main__":
    raise SystemExit(_worker_main())
