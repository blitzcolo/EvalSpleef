"""Chat Completions <-> OpenAI Responses translation for a Responses *upstream*.

``responses.py`` serves Responses clients on top of a chat upstream; this module goes the
other way so a route with ``protocol: responses`` (``POST {api_base}/responses``) can be
called by any chat client, and by Anthropic and Responses clients through the chat shape.
Translated: text and system/developer messages, assistant ``tool_calls`` and ``tool``
messages (as ``function_call`` / ``function_call_output`` items), function tools,
``tool_choice``, ``parallel_tool_calls``, output limits, ``response_format`` (as
``text.format``), ``reasoning_effort``, streaming and usage. A field without a faithful
Responses equivalent (images, ``seed``, ``stop``, ``n``, penalties, logprobs) raises
``ValueError`` naming it instead of being dropped.
"""

from __future__ import annotations

from typing import Any

_ALLOWED_KEYS = frozenset(
    {
        "model",
        "messages",
        "max_tokens",
        "max_completion_tokens",
        "temperature",
        "top_p",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        "response_format",
        "reasoning_effort",
        "stream",
        # Consumed by the gateway: it only decides whether the final usage chunk is sent.
        "stream_options",
        # Responses-native keys a route's default_params may supply.
        "reasoning",
        "store",
    }
)
_PASS_THROUGH_KEYS = ("temperature", "top_p", "parallel_tool_calls", "reasoning", "store")
_MESSAGE_KEYS: dict[str, frozenset[str]] = {
    "system": frozenset({"role", "content"}),
    "developer": frozenset({"role", "content"}),
    "user": frozenset({"role", "content"}),
    "assistant": frozenset({"role", "content", "tool_calls"}),
    "tool": frozenset({"role", "content", "tool_call_id"}),
}
_FUNCTION_KEYS = frozenset({"name", "description", "parameters", "strict"})


def _unsupported(field: str) -> ValueError:
    return ValueError(f"{field} is not supported for responses upstreams")


def _non_empty_str(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{what} must be a non-empty string")
    return value


def _text_of(content: Any, where: str) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "text":
                kind = part.get("type") if isinstance(part, dict) else type(part).__name__
                raise _unsupported(f"{where} content part of type {kind!r}")
            text = part.get("text")
            if not isinstance(text, str):
                raise ValueError(f"{where} text part has no text")
            parts.append(text)
        return "".join(parts)
    raise ValueError(f"{where} must be a string or a list of text parts")


def _function_call_item(call: Any, where: str) -> dict[str, Any]:
    if not isinstance(call, dict) or call.get("type", "function") != "function":
        raise _unsupported(f"{where} tool call that is not a function call")
    function = call.get("function")
    if not isinstance(function, dict):
        raise ValueError(f"{where} tool call has no function")
    arguments = function.get("arguments")
    return {
        "type": "function_call",
        "call_id": _non_empty_str(call.get("id"), f"{where} tool call id"),
        "name": _non_empty_str(function.get("name"), f"{where} tool call name"),
        "arguments": arguments if isinstance(arguments, str) and arguments else "{}",
    }


def _input_items(message: dict[str, Any], role: str, where: str) -> list[dict[str, Any]]:
    content = message.get("content")
    match role:
        case "system" | "developer" | "user":
            return [{"type": "message", "role": role, "content": _text_of(content, where)}]
        case "assistant":
            tool_calls = message.get("tool_calls") or []
            if not isinstance(tool_calls, list):
                raise ValueError(f"{where}.tool_calls must be a list")
            text = "" if content is None and tool_calls else _text_of(content, where)
            items = [{"type": "message", "role": "assistant", "content": text}] if text else []
            return items + [_function_call_item(call, where) for call in tool_calls]
        case _:
            return [
                {
                    "type": "function_call_output",
                    "call_id": _non_empty_str(message.get("tool_call_id"), f"{where}.tool_call_id"),
                    "output": _text_of(content, where),
                }
            ]


def _responses_tool(tool: Any, where: str) -> dict[str, Any]:
    if not isinstance(tool, dict) or tool.get("type") != "function":
        kind = tool.get("type") if isinstance(tool, dict) else type(tool).__name__
        raise _unsupported(f"{where} of type {kind!r}")
    function = tool.get("function")
    if not isinstance(function, dict):
        raise ValueError(f"{where}.function must be an object")
    for key in function:
        if key not in _FUNCTION_KEYS:
            raise _unsupported(f"{where}.function.{key}")
    out: dict[str, Any] = {
        "type": "function",
        "name": _non_empty_str(function.get("name"), f"{where}.function.name"),
    }
    for key in ("description", "parameters", "strict"):
        if function.get(key) is not None:
            out[key] = function[key]
    return out


def _responses_tool_choice(choice: Any) -> Any:
    match choice:
        case "auto" | "none" | "required":
            return choice
        case {"type": "function", "function": {"name": str(name)}} if name:
            return {"type": "function", "name": name}
        case _:
            raise _unsupported(f"tool_choice {choice!r}")


def _text_format(response_format: Any) -> dict[str, Any]:
    match response_format:
        case {"type": "text"}:
            return {"type": "text"}
        case {"type": "json_object"}:
            return {"type": "json_object"}
        case {"type": "json_schema", "json_schema": {"schema": dict(schema)} as spec}:
            out: dict[str, Any] = {
                "type": "json_schema",
                "name": spec.get("name", "response"),
                "schema": schema,
            }
            if isinstance(spec.get("strict"), bool):
                out["strict"] = spec["strict"]
            return out
        case _:
            raise _unsupported(f"response_format {response_format!r}")


def chat_request_to_responses(body: dict[str, Any]) -> dict[str, Any]:
    """Chat Completions request -> Responses request (``POST /responses``)."""
    if body.get("n") not in (None, 1):
        raise _unsupported("n")
    for key in body:
        if key not in _ALLOWED_KEYS and key != "n":
            raise _unsupported(key)
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list):
        raise ValueError("messages must be a list")
    items: list[dict[str, Any]] = []
    for index, message in enumerate(raw_messages):
        where = f"messages[{index}]"
        if not isinstance(message, dict):
            raise ValueError(f"{where} must be an object")
        role = message.get("role")
        allowed = _MESSAGE_KEYS.get(role) if isinstance(role, str) else None
        if allowed is None:
            raise _unsupported(f"{where} role {role!r}")
        for key in message:
            if key not in allowed:
                raise _unsupported(f"{where}.{key}")
        items.extend(_input_items(message, str(role), where))

    request: dict[str, Any] = {"model": body.get("model"), "input": items}
    max_tokens = body.get("max_completion_tokens", body.get("max_tokens"))
    if max_tokens is not None:
        request["max_output_tokens"] = max_tokens
    for key in _PASS_THROUGH_KEYS:
        if body.get(key) is not None:
            request[key] = body[key]
    tools = body.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise ValueError("tools must be a list")
    if tools:
        request["tools"] = [_responses_tool(tool, f"tools[{i}]") for i, tool in enumerate(tools)]
    if body.get("tool_choice") is not None:
        request["tool_choice"] = _responses_tool_choice(body["tool_choice"])
    if body.get("response_format") is not None:
        request["text"] = {"format": _text_format(body["response_format"])}
    effort = body.get("reasoning_effort")
    if effort is not None:
        if "reasoning" in request:
            raise ValueError("reasoning_effort conflicts with reasoning")
        request["reasoning"] = {"effort": effort}
    if body.get("stream"):
        request["stream"] = True
    return request
