#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Plugin Manager: Central Registry & Dispatcher
Manages all bot API plugins, exports OpenAI-compatible tool schemas,
and executes Fast-Path zero-latency matches.
"""

import json
import re
from typing import Dict, List, Optional, Tuple, Any

from .base import BasePlugin
from .runtime import current_task, expired
from .weather import WeatherPlugin
from .finance import ExchangeRatePlugin, CryptoPlugin
from .stock import StockQuantPlugin
from .network import NetworkPlugin, ReadWebpagePlugin, WebSearchPlugin
from .calculator import CalculatorPlugin
from .utilities import UtilitiesPlugin
from .map_service import FoodSearchPlugin, LocalPlaceSearchPlugin, TransitRoutePlugin
from .image_tools import GenerateImagePlugin, SearchImagePlugin, SendWebpageImagePlugin, register_image_sender
from .market_chart import FinancialChartPlugin
from .live_intel import LiveIntelPlugin
from .browser_tools import WebpageScreenshotPlugin
from .python_sandbox import PythonSandboxPlugin

__all__ = ["PluginManager", "plugin_manager", "register_image_sender"]


class PluginManager:
    def __init__(self):
        self.plugins: Dict[str, BasePlugin] = {}
        self._register_default_plugins()

    def register(self, plugin: BasePlugin):
        """Register a plugin instance."""
        if not plugin.name:
            raise ValueError("Plugin must have a non-empty name")
        self.plugins[plugin.name] = plugin

    def _register_default_plugins(self):
        self.register(WeatherPlugin())
        self.register(StockQuantPlugin())
        self.register(ExchangeRatePlugin())
        self.register(CryptoPlugin())
        self.register(NetworkPlugin())
        self.register(WebSearchPlugin())
        self.register(ReadWebpagePlugin())
        self.register(CalculatorPlugin())
        self.register(UtilitiesPlugin())
        self.register(LocalPlaceSearchPlugin())
        self.register(FoodSearchPlugin())
        self.register(TransitRoutePlugin())
        self.register(GenerateImagePlugin())
        self.register(SearchImagePlugin())
        self.register(SendWebpageImagePlugin())
        self.register(FinancialChartPlugin())
        self.register(LiveIntelPlugin())
        self.register(WebpageScreenshotPlugin())
        self.register(PythonSandboxPlugin())


    def get_openai_tools(self) -> List[dict]:
        """Export all registered plugins as OpenAI-compatible function tools."""
        return [p.to_openai_tool() for p in self.plugins.values()]

    def execute_tool(self, name: str, arguments: Any) -> dict:
        """Execute a tool by name with arguments (dict or JSON string)."""
        if name not in self.plugins:
            return {"error": f"Tool '{name}' not found in registry"}

        if isinstance(arguments, str):
            try:
                args = json.loads(arguments) if arguments.strip() else {}
            except Exception as e:
                return {"error": f"Failed to parse arguments JSON: {e}"}
        elif isinstance(arguments, dict):
            args = arguments
        else:
            args = {}

        plugin = self.plugins[name]
        if expired():
            return {"error": "任务已超时"}
        task = current_task()
        if name == "generate_ai_image":
            # Fast paths can strip the draw verb. Check both the original turn and the tool prompt.
            turn = task or {}
            question = turn.get("image_query") or (turn.get("target") or {}).get("content", "")
            prompt = str(args.get("prompt") or "") if isinstance(args, dict) else ""
            if ("generate_financial_chart" in turn.get("actions", {})
                    or FinancialChartPlugin.is_chart_generation_request(question)
                    or FinancialChartPlugin.is_chart_generation_request(prompt, image_prompt=True)):
                return {"error": "股价图请使用真实行情工具 generate_financial_chart，取数失败时仅回复文字。"}
        actions = task["actions"] if task and name in (
            "generate_ai_image", "search_image", "send_webpage_image", "generate_financial_chart", "screenshot_webpage"
        ) else None
        if actions is not None:
            if name in actions:
                prior = actions[name]
                if not (name == "generate_ai_image" and prior.get("retryable")
                        and not task.get("image_corrected") and args != task.get("image_args")):
                    return prior
                task["image_corrected"] = True
            if name == "generate_ai_image":
                task["image_args"] = args
            # Record an uncertain result before a sender can raise after pressing Enter.
            actions[name] = {"status": "unconfirmed", "image_sent_to_wechat": False}
        try:
            result = plugin.execute(**args)
        except Exception as e:
            if actions is not None:
                return actions[name]
            return {"error": f"Plugin execution exception: {type(e).__name__}"}
        if actions is not None:
            actions[name] = result
        return result

    def match_fast_path(self, user_content: str) -> Tuple[bool, Optional[str]]:
        """Check if user query matches any plugin's fast path regex.
        Returns (True, formatted_reply) if matched, (False, None) otherwise.
        """
        if not user_content:
            return False, None

        # Clean leading and trailing bot / @bot prefix for cleaner pattern matching
        c = user_content.strip()
        c = re.sub(r'^(?:@\S+\s*|bot\s*|albot\s*|aibot\s*|小号\s*|：|:|,|，)+', '', c, flags=re.IGNORECASE).strip()
        c = re.sub(r'(?:\s*@\s*(?:aibot|albot|bot|微信小号)\S*)+$', '', c, flags=re.IGNORECASE).strip()
        if not c:
            return False, None

        # Never let generic Fast-Path plugins (e.g. AI image generation / web image search)
        # hijack financial or macroeconomic chart requests; defer them to FinancialChartPlugin.
        if FinancialChartPlugin.is_chart_generation_request(c):
            return False, None

        for p_name, plugin in self.plugins.items():
            kwargs = plugin.match_fast_path(c)
            if kwargs is not None:
                try:
                    res = self.execute_tool(p_name, kwargs)
                    if isinstance(res, dict) and res.get("error") and p_name != "generate_ai_image":
                        continue
                    reply = plugin.format_fast_reply(res)
                    if reply:
                        return True, reply
                except Exception:
                    pass

        return False, None


# Global singleton instance
plugin_manager = PluginManager()
