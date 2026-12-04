"""Chat Completions <-> Anthropic Messages translation for an Anthropic *upstream*.

``anthropic.py`` serves Anthropic clients on top of a chat upstream; this module goes the
other way so a route with ``protocol: anthropic_messages`` can be called by any chat
client. Text exchanges (streamed or not), JSON-schema structured output and function
tools are translated: ``tools`` / ``tool_choice`` / ``parallel_tool_calls`` become
Anthropic ``tools`` / ``tool_choice``, assistant ``tool_calls`` and ``tool`` messages
become ``tool_use`` / ``tool_result`` blocks, and ``tool_use`` answers come back as chat
``tool_calls``. A field without a faithful Anthropic equivalent (images, JSON mode, a
seed, ``n``) raises ``ValueError`` naming it instead of being dropped, so a caller never
believes it got something the upstream did not honour.
"""

from __future__ import annotations

import json
from typing import Any, Literal

CacheTtl = Literal["5m", "1h"]

#: Chat keys that map onto Messages fields or are passed through untouched.
_ALLOWED_KEYS = frozenset(
    {
        "model",
        "messages",
        "max_tokens",
        "max_completion_tokens",
        "stop",
        "temperature",
        "top_p",
        # Anthropic-native keys a route's default_params may supply.
        "output_config",
        "thinking",
        "response_format",
        "tools",
        "tool_choice",
        "parallel_tool_calls",
        # Consumed by the gateway: it only decides whether the final usage chunk is sent.
        "stream_options",
    }
)
_PASS_THROUGH_KEYS = ("temperature", "top_p", "output_config", "thinking")


#: The keys each chat message role may carry.
_MESSAGE_KEYS: dict[str, frozenset[str]] = {
    "system": frozenset({"role", "content"}),
    "developer": frozenset({"role", "content"}),
    "user": frozenset({"role", "content"}),
    "assistant": frozenset({"role", "content", "tool_calls"}),
    "tool": frozenset({"role", "content", "tool_call_id"}),
}
_FUNCTION_KEYS = frozenset({"name", "description", "parameters", "strict"})


def _unsupported(field: str) -> ValueError:
    return ValueError(f"{field} is not supported for anthropic_messages upstreams")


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


def _non_empty_str(value: Any, what: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{what} must be a non-empty string")
    return value


def _tool_use_block(call: Any, where: str) -> dict[str, Any]:
    """One chat ``tool_calls`` entry -> an Anthropic ``tool_use`` block."""
    if not isinstance(call, dict) or call.get("type", "function") != "function":
        raise _unsupported(f"{where} tool call that is not a function call")
    function = call.get("function")
    if not isinstance(function, dict):
        raise ValueError(f"{where} tool call has no function")
    call_id = _non_empty_str(call.get("id"), f"{where} tool call id")
    arguments = function.get("arguments")
    try:
        tool_input = json.loads(arguments) if arguments else {}
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{where} tool call {call_id} arguments are not JSON") from exc
    if not isinstance(tool_input, dict):
        raise ValueError(f"{where} tool call {call_id} arguments must be a JSON object")
    return {
        "type": "tool_use",
        "id": call_id,
        "name": _non_empty_str(function.get("name"), f"{where} tool call name"),
        "input": tool_input,
    }


def _assistant_content(message: dict[str, Any], where: str) -> str | list[dict[str, Any]]:
    tool_calls = message.get("tool_calls")
    content = message.get("content")
    if not tool_calls:
        return _text_of(content, where)
    if not isinstance(tool_calls, list):
        raise ValueError(f"{where}.tool_calls must be a list")
    text = "" if content is None else _text_of(content, where)
    blocks = [{"type": "text", "text": text}] if text else []
    return blocks + [_tool_use_block(call, where) for call in tool_calls]


def _tool_result_block(message: dict[str, Any], where: str) -> dict[str, Any]:
    return {
        "type": "tool_result",
        "tool_use_id": _non_empty_str(message.get("tool_call_id"), f"{where}.tool_call_id"),
        "content": _text_of(message.get("content"), where),
    }


def _blocks(content: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": "text", "text": content}] if isinstance(content, str) else content


def _append(messages: list[dict[str, Any]], role: str, content: str | list[dict[str, Any]]) -> None:
    """Append a turn; a turn with the same role as the last one is merged into it.

    Several ``tool`` messages answering one assistant turn (and a user message after them)
    must arrive as a single Anthropic user turn whose ``tool_result`` blocks come first.
    """
    if messages and messages[-1]["role"] == role:
        messages[-1]["content"] = _blocks(messages[-1]["content"]) + _blocks(content)
    else:
        messages.append({"role": role, "content": content})


def _anthropic_tool(tool: Any, where: str) -> dict[str, Any]:
    if not isinstance(tool, dict) or tool.get("type") != "function":
        kind = tool.get("type") if isinstance(tool, dict) else type(tool).__name__
        raise _unsupported(f"{where} of type {kind!r}")
    function = tool.get("function")
    if not isinstance(function, dict):
        raise ValueError(f"{where}.function must be an object")
    for key in function:
        if key not in _FUNCTION_KEYS:
            raise _unsupported(f"{where}.function.{key}")
    parameters = function.get("parameters")
    out: dict[str, Any] = {
        "name": _non_empty_str(function.get("name"), f"{where}.function.name"),
        "input_schema": parameters
        if isinstance(parameters, dict)
        else {"type": "object", "properties": {}},
    }
    if isinstance(function.get("description"), str):
        out["description"] = function["description"]
    if isinstance(function.get("strict"), bool):
        out["strict"] = function["strict"]
    return out


def _anthropic_tool_choice(choice: Any, parallel_tool_calls: Any) -> dict[str, Any] | None:
    """Chat ``tool_choice`` -> Anthropic: auto/none, required -> any, a function -> tool."""
    out: dict[str, Any] | None
    match choice:
        case None:
            out = None
        case "auto" | "none":
            out = {"type": choice}
        case "required":
            out = {"type": "any"}
        case {"type": "function", "function": {"name": str(name)}} if name:
            out = {"type": "tool", "name": name}
        case _:
            raise _unsupported(f"tool_choice {choice!r}")
    if parallel_tool_calls is False:
        out = out or {"type": "auto"}
        if out["type"] != "none":
            out["disable_parallel_tool_use"] = True
    return out


def chat_request_to_anthropic(
    body: dict[str, Any], *, cache_ttl: CacheTtl | None = "5m"
) -> dict[str, Any]:
    """Chat Completions request -> Anthropic Messages request.

    ``cache_ttl`` ``None`` leaves prompt caching off; otherwise the top-level
    ``cache_control`` breakpoint caches the whole prompt (``"1h"`` asks for the 1-hour TTL).
    """
    if body.get("n") not in (None, 1):
        raise _unsupported("n")
    for key in body:
        if key not in _ALLOWED_KEYS and key not in ("stream", "n"):
            raise _unsupported(key)
    max_tokens = body.get("max_tokens")
    if max_tokens is None:
        max_tokens = body.get("max_completion_tokens")
    if max_tokens is None:
        raise ValueError("max_tokens is required for anthropic_messages upstreams")

    system: list[str] = []
    messages: list[dict[str, Any]] = []
    raw_messages = body.get("messages")
    if not isinstance(raw_messages, list):
        raise ValueError("messages must be a list")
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
        match role:
            case "system" | "developer":
                system.append(_text_of(message.get("content"), where))
            case "user":
                _append(messages, "user", _text_of(message.get("content"), where))
            case "assistant":
                _append(messages, "assistant", _assistant_content(message, where))
            case "tool":
                _append(messages, "user", [_tool_result_block(message, where)])

    request: dict[str, Any] = {
        "model": body.get("model"),
        "max_tokens": max_tokens,
        "messages": messages,
    }
    if system:
        request["system"] = "\n\n".join(system)
    stop = body.get("stop")
    if stop is not None:
        request["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)
    for key in _PASS_THROUGH_KEYS:
        if key in body and body[key] is not None:
            request[key] = body[key]
    tools = body.get("tools")
    if tools is not None and not isinstance(tools, list):
        raise ValueError("tools must be a list")
    if tools:
        request["tools"] = [_anthropic_tool(tool, f"tools[{i}]") for i, tool in enumerate(tools)]
    tool_choice = _anthropic_tool_choice(body.get("tool_choice"), body.get("parallel_tool_calls"))
    if tool_choice is not None:
        request["tool_choice"] = tool_choice
    schema = _json_schema_of(body.get("response_format"))
    if schema is not None:
        # Merge into output_config so route defaults such as ``effort`` survive. The OpenAI
        # ``name`` and ``strict`` have no Anthropic equivalent (constrained decoding is always
        # strict) and are dropped.
        output_config = dict(request.get("output_config") or {})
        if "format" in output_config:
            raise ValueError("response_format conflicts with output_config.format")
        output_config["format"] = {"type": "json_schema", "schema": schema}
        request["output_config"] = output_config
    if body.get("stream"):
        request["stream"] = True
    if cache_ttl is not None:
        request["cache_control"] = (
            {"type": "ephemeral", "ttl": "1h"} if cache_ttl == "1h" else {"type": "ephemeral"}
        )
    return request


def _json_schema_of(response_format: Any) -> Any:
    """The JSON schema of a ``json_schema`` response format; ``None`` when none was asked."""
    if response_format is None:
        return None
    if not isinstance(response_format, dict):
        raise ValueError("response_format must be an object")
    kind = response_format.get("type")
    if kind != "json_schema":
        raise ValueError(
            f"response_format type {kind!r} is not supported for anthropic_messages upstreams"
            " (a json_schema is required)"
        )
    spec = response_format.get("json_schema")
    schema = spec.get("schema") if isinstance(spec, dict) else None
    if not isinstance(schema, dict):
        raise ValueError("response_format.json_schema.schema is required")
    return schema
