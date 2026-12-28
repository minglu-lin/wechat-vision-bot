"""Provider payloads and failover. Keep the transport separate from prompt composition."""
import json
import urllib.error
import urllib.request

from plugins.openai_pool import get_active_openai_keys, handle_openai_http_error, mask_openai_key
from plugins.runtime import remaining_timeout
from .metrics import monitor, retrying
from .policy import CHAT, RESPONSES, allowed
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


def _send(url, payload, timeout, validate, log):
    model = payload["model"]
    keys = get_active_openai_keys(model=model)
    reason = ""
    for i, key in enumerate(keys):
        request = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                         headers={"Content-Type": "application/json",
                                                  "Authorization": "Bearer "+key})
        try:
            with retrying(reason):
                return monitor.request(request, remaining_timeout(timeout), model, validate=validate)
        except urllib.error.HTTPError as exc:
            body = getattr(exc, "model_body", "")
            reason = handle_openai_http_error(key, exc.code, body, model=model,
                                              retry_after=(exc.headers or {}).get("Retry-After"))
            exc.kind = reason
            if reason in ("other", "shared_limit") or i+1 >= len(keys):
                raise RuntimeError("OpenAI HTTP %s %s" % (exc.code, reason)) from exc
            log(f"OpenAI {mask_openai_key(key)} {reason}，切换可用密钥")
    raise RuntimeError("no_key")


def request_model(load_config, log_msg, provider: str, model_name: str, messages: list, tools: list = None, timeout: int = 65, temperature: float = None, reasoning_effort: str = None, response_format: dict = None, tool_choice: str = None):
    if provider not in ("openai", "gpt") or not allowed(model_name, CHAT) or load_config().get("openai_base_url", CHAT) != CHAT:
        monitor.blocked()
        raise ValueError("Unapproved model route")
    if not tools:
        clean_msgs = []
        for m in messages:
            if m.get("role") == "tool":
                clean_msgs.append({"role": "user", "content": f"[工具返回 {m.get('name') or m.get('tool_call_id', '')}]: {m.get('content', '')}"})
            elif m.get("role") == "assistant" and m.get("tool_calls") and not m.get("content"):
                continue
            else:
                clean_msgs.append({"role": m.get("role", "user"), "content": m.get("content", "")})
        payload = dict(model=model_name, messages=clean_msgs, reasoning_effort=reasoning_effort or "low")
        if response_format:
            payload["response_format"] = response_format
        return _send(CHAT, payload, timeout, _check_chat, log_msg)

    # Tool-enabled turns use Responses. Keep the existing Chat Completions return contract.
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
        if role == "tool":
            resp_input.append({
                "type": "function_call_output",
                "call_id": str(m.get("tool_call_id") or "call_1"),
                "output": str(m.get("content") or ""),
            })
            continue
        m_content = m.get("content", "")
        t_calls = m.get("tool_calls") if role == "assistant" else None
        if isinstance(m_content, list):
            new_c = []
            for part in m_content:
                if part.get("type") == "text":
                    new_c.append({"type": "input_text", "text": part.get("text", "")})
                elif part.get("type") == "image_url":
                    img_url = part.get("image_url", {}).get("url", "")
                    if img_url:
                        new_c.append({"type": "input_image", "image_url": img_url})
            if new_c or not t_calls:
                resp_input.append({"role": role, "content": new_c})
        elif str(m_content or "").strip() or not t_calls:
            resp_input.append({"role": role, "content": str(m_content or "")})
        if t_calls:
            for idx, tc in enumerate(t_calls, 1):
                fn_obj = tc.get("function") or {}
                raw_args = fn_obj.get("arguments", "{}")
                arg_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
                resp_input.append({
                    "type": "function_call",
                    "call_id": str(tc.get("id") or f"call_{idx}"),
                    "name": str(fn_obj.get("name") or ""),
                    "arguments": arg_str,
                })
    eff = reasoning_effort if reasoning_effort in ("low", "medium", "high", "xhigh") else "low"
    resp_payload = {
        "model": model_name,
        "input": resp_input,
        "tools": resp_tools,
        "reasoning": {"effort": eff},
    }
    if tool_choice:
        resp_payload["tool_choice"] = tool_choice
    raw_res = _send(RESPONSES, resp_payload, timeout, _check_output, log_msg)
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
