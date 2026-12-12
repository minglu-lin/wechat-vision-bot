"""Provider payloads and failover. Keep the transport separate from prompt composition."""
import json
import re
import urllib.error
import urllib.request

from plugins.openai_pool import get_active_openai_keys, handle_openai_http_error, mask_openai_key
from plugins.runtime import remaining_timeout
from .metrics import monitor
from .vision import decode_messages


def _check_chat(payload, stage):
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ValueError("Missing choices")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise ValueError("Missing message")
    content = message.get("content")
    if stage == "ocr":
        decode_messages(content)
    elif not (isinstance(content, str) and content.strip()) and not message.get("tool_calls"):
        raise ValueError("Empty chat response")


def _check_output(payload, stage):
    items = payload.get("output")
    if not isinstance(items, list):
        raise ValueError("Missing output")
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("Invalid output")
        if item.get("type") == "function_call" and item.get("name"):
            return
        if item.get("type") == "message" and any(
                isinstance(c, dict) and c.get("type") in ("text", "output_text")
                and isinstance(c.get("text"), str) and c["text"].strip() for c in item.get("content") or []):
            return
    raise ValueError("Empty response")


def request_model(load_config, log_msg, provider: str, model_name: str, messages: list, tools: list = None, timeout: int = 65, temperature: float = None, reasoning_effort: str = None, response_format: dict = None):
    """
    通用多模型分流调用引擎，统一调度 OpenAI, Kimi 与 Gemini 三大服务商，原生支持 temperature, reasoning_effort 与 response_format。
    """
    cfg = load_config()
    if provider == "kimi":
        api_key = cfg.get("kimi_api_key") or cfg.get("api_key", "")
        base_url = cfg.get("kimi_base_url", "https://api.kimi.com/coding/v1/chat/completions")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "KimiCLI/0.77",
        }
    elif provider in ("openai", "gpt"):
        openai_keys = get_active_openai_keys()
        if not openai_keys:
            raise RuntimeError("OpenAI API Key 池当前无可用 Key（全部耗尽或处于冷却期）")
        api_key = openai_keys[0]
        base_url = cfg.get("openai_base_url", "https://api.openai.com/v1/chat/completions")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
    else:  # gemini
        api_key = cfg.get("gemini_api_key") or cfg.get("api_key", "")
        base_url = cfg.get("gemini_base_url") or cfg.get("base_url", "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions")
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }

    payload = {
        "model": model_name,
        "messages": messages,
    }

    if provider == "kimi":
        # Note: Kimi Coding API (kimi-for-coding-highspeed) strictly only supports temperature=1,
        # passing other values returns HTTP 400: 'invalid temperature: only 1 is allowed for this model'.
        # Disable internal thinking/CoT to prevent raw English/Chinese reasoning from leaking into content and cut latency by 50%.
        payload["thinking"] = {"type": "disabled"}
    elif provider in ("openai", "gpt"):
        is_fixed_temp_model = any(model_name.lower().startswith(p) for p in ["gpt-6", "o1", "o3", "o4"])
        # OpenAI gpt-6.1-sol / gpt-6 models do not support function tools with reasoning_effort in /v1/chat/completions;
        # transparently route tool-enabled requests through /v1/responses and normalize back to chat.completions format.
        if tools and is_fixed_temp_model:
            resp_url = re.sub(r'/chat/completions/?$', '/responses', base_url)
            if resp_url == base_url:
                resp_url = "https://api.openai.com/v1/responses"
            resp_tools = []
            for t in tools:
                if t.get("type") == "function" and "function" in t:
                    fn = t["function"]
                    resp_tools.append({
                        "type": "function",
                        "name": fn.get("name"),
                        "description": fn.get("description", ""),
                        "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
                    })
                else:
                    resp_tools.append(t)
            resp_input = []
            for m in messages:
                role = m.get("role", "user")
                m_content = m.get("content", "")
                if isinstance(m_content, list):
                    new_c = []
                    for part in m_content:
                        if part.get("type") == "text":
                            new_c.append({"type": "input_text", "text": part.get("text", "")})
                        elif part.get("type") == "image_url":
                            img_url = part.get("image_url", {}).get("url", "")
                            if img_url:
                                new_c.append({"type": "input_image", "image_url": img_url})
                    resp_input.append({"role": role, "content": new_c})
                else:
                    resp_input.append({"role": role, "content": str(m_content)})
            eff = reasoning_effort if reasoning_effort in ("low", "medium", "high", "xhigh") else "low"
            resp_payload = {
                "model": model_name,
                "input": resp_input,
                "tools": resp_tools,
                "reasoning": {"effort": eff},
            }
            raw_res = None
            last_oai_err = None
            for k_idx, cur_oai_key in enumerate(openai_keys):
                cur_headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {cur_oai_key}",
                }
                req = urllib.request.Request(
                    resp_url,
                    data=json.dumps(resp_payload).encode("utf-8"),
                    headers=cur_headers,
                )
                try:
                    raw_res = monitor.request(req, remaining_timeout(timeout), model_name, validate=_check_output)
                    break
                except urllib.error.HTTPError as he:
                    err_body = ""
                    try:
                        err_body = he.read().decode("utf-8", "ignore")
                    except Exception:
                        pass
                    err_kind = handle_openai_http_error(cur_oai_key, he.code, err_body)
                    last_oai_err = RuntimeError(f"OpenAI HTTP {he.code}: {err_kind}")
                    if err_kind in ("quota_exhausted", "rate_limited", "authentication", "permission", "billing_error") and (k_idx + 1) < len(openai_keys):
                        log_msg(f"【OpenAI Key池切换】{mask_openai_key(cur_oai_key)} 触发 {err_kind}，立即无缝切至下一把 Key ({mask_openai_key(openai_keys[k_idx+1])}) 重试 /v1/responses...")
                        continue
                    raise last_oai_err
            if raw_res is None and last_oai_err is not None:
                raise last_oai_err
            tool_calls = []
            text_parts = []
            for item in raw_res.get("output", []):
                itype = item.get("type")
                if itype == "function_call":
                    tool_calls.append({
                        "id": item.get("call_id") or item.get("id", "call_1"),
                        "type": "function",
                        "function": {
                            "name": item.get("name", ""),
                            "arguments": item.get("arguments", "{}"),
                        }
                    })
                elif itype == "message":
                    for c_item in item.get("content", []):
                        if c_item.get("type") in ("output_text", "text"):
                            text_parts.append(c_item.get("text", ""))
            final_text = "\n".join(t for t in text_parts if t).strip()
            if tool_calls:
                return {
                    "choices": [{
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": final_text or None,
                            "tool_calls": tool_calls,
                        }
                    }]
                }
            return {
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": final_text,
                    }
                }]
            }

        if not is_fixed_temp_model:
            target_temp = temperature if temperature is not None else cfg.get("temperature", 0.75)
            try:
                payload["temperature"] = float(target_temp)
            except (ValueError, TypeError):
                payload["temperature"] = 0.75
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        elif is_fixed_temp_model:
            payload["reasoning_effort"] = "low"
        if response_format:
            payload["response_format"] = response_format
    else:
        target_temp = temperature if temperature is not None else cfg.get("temperature", 0.75)
        try:
            payload["temperature"] = float(target_temp)
        except (ValueError, TypeError):
            payload["temperature"] = 0.75
        if reasoning_effort:
            payload["reasoning_effort"] = reasoning_effort
        if response_format:
            payload["response_format"] = response_format

    if tools:
        payload["tools"] = tools

    if provider in ("openai", "gpt"):
        last_oai_err = None
        for k_idx, cur_oai_key in enumerate(openai_keys):
            cur_headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {cur_oai_key}",
            }
            req = urllib.request.Request(
                base_url,
                data=json.dumps(payload).encode("utf-8"),
                headers=cur_headers,
            )
            try:
                return monitor.request(req, remaining_timeout(timeout), model_name, validate=_check_chat)
            except urllib.error.HTTPError as he:
                err_body = ""
                try:
                    err_body = he.read().decode("utf-8", "ignore")
                except Exception:
                    pass
                err_kind = handle_openai_http_error(cur_oai_key, he.code, err_body)
                last_oai_err = RuntimeError(f"OpenAI HTTP {he.code}: {err_kind}")
                if err_kind in ("quota_exhausted", "rate_limited", "authentication", "permission", "billing_error") and (k_idx + 1) < len(openai_keys):
                    log_msg(f"【OpenAI Key池切换】{mask_openai_key(cur_oai_key)} 触发 {err_kind}，立即无缝切至下一把 Key ({mask_openai_key(openai_keys[k_idx+1])}) 重试...")
                    continue
                raise last_oai_err
        if last_oai_err is not None:
            raise last_oai_err

    req = urllib.request.Request(
        base_url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
    )
    return monitor.request(req, remaining_timeout(timeout), model_name, validate=_check_chat)
