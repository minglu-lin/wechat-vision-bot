#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Webpage Visual Screenshot Plugin (`screenshot_webpage`).

Renders a live public webpage via SSRF-guarded Headless Chromium and dispatches
the PNG screenshot directly into the WeChat group chat via X11 clipboard.
"""

import os
import secrets
from PIL import Image

from core.browser_engine import capture_page_screenshot
from .base import BasePlugin
from .image_tools import get_image_sender
from .runtime import private_dir


class WebpageScreenshotPlugin(BasePlugin):
    name = "screenshot_webpage"
    description = (
        "云端真浏览器网页渲染截图工具：使用无头 Chromium 实时打开指定公开网页（支持动态 JS 渲染榜单、"
        "官网价格表、公告页面、数据看板），截取高清网页画面并直接发送到微信群聊中！"
        "当群友要求‘把这个网页截张图发群里’、‘看下这个网站/排行榜长啥样’时调用。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "要打开并截图的 http/https 公开网页链接",
            },
            "full_page": {
                "type": "boolean",
                "description": "是否截取加长页面（默认 false 截取首屏 1280x900，长排行榜可设 true 截取 1280x2400）",
            },
            "selector": {
                "type": "string",
                "description": "可选：CSS 选择器（如 'table' 或 'main'），仅精准截取页面内特定表格或正文区域",
            },
        },
        "required": ["url"],
    }

    def execute(self, url: str = "", full_page: bool = False, selector: str = "", **kwargs) -> dict:
        u = (url or "").strip()
        if not u:
            return {"error": "未提供要截图的网页 URL", "image_sent_to_wechat": False}

        sender_fn = get_image_sender()
        if not sender_fn:
            return {"error": "微信图片发送通道未就绪", "image_sent_to_wechat": False}

        out_dir = private_dir("outgoing")
        out_path = os.path.join(out_dir, f"webshot_{secrets.token_hex(6)}.png")

        shot = capture_page_screenshot(
            u,
            out_path,
            full_page=bool(full_page),
            selector=str(selector or "").strip(),
        )
        if not shot.get("ok") or not os.path.isfile(out_path):
            return {
                "error": shot.get("error") or "网页渲染截图失败",
                "status": "failed",
                "image_sent_to_wechat": False,
            }

        try:
            with Image.open(out_path) as im:
                w, h = im.size
            if w < 64 or h < 64:
                return {"error": "截取到的网页画面尺寸异常", "status": "failed", "image_sent_to_wechat": False}
        except Exception as exc:
            return {"error": f"校验网页截图文件失败: {exc}", "status": "failed", "image_sent_to_wechat": False}

        try:
            res = sender_fn(out_path)
            ok = bool(res[0] if isinstance(res, tuple) else res)
        except Exception:
            ok = False

        if not ok:
            return {
                "status": "unconfirmed",
                "image_sent_to_wechat": False,
                "error": "网页截图未能确认送达微信窗口",
            }
        return {
            "status": "success",
            "image_sent_to_wechat": True,
            "title": shot.get("title", ""),
            "url": shot.get("final_url", u),
        }

    def format_fast_reply(self, result: dict) -> str:
        if result.get("image_sent_to_wechat"):
            t = result.get("title") or result.get("url") or "网页"
            return f"已截取《{t}》实时页面并发送至群聊。"
        return result.get("error") or "网页截图未完成。"
