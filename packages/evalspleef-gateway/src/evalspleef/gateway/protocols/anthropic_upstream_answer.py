"""Anthropic Messages answers -> Chat Completions, whole (``anthropic_response_to_chat``) or
streamed (``AnthropicToChatStream``), for a route whose upstream speaks Anthropic Messages."""

from __future__ import annotations

import json
from typing import Any

_FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "refusal": "content_filter",
    "tool_use": "tool_calls",
}


def _finish_reason(stop_reason: Any) -> str:
    return _FINISH_REASONS.get(stop_reason, "stop") if isinstance(stop_reason, str) else "stop"


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def anthropic_usage_to_chat(raw_usage: Any) -> dict[str, Any]:
    """Anthropic usage -> chat usage.

    ``prompt_tokens`` counts every input token including cache writes and reads, because
    Anthropic's ``input_tokens`` is only the uncached remainder. Reads are reported in
    ``prompt_tokens_details.cached_tokens``; writes in the non-standard
    ``cache_creation_input_tokens`` so the gateway can price them.
    """
    usage_in: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    cache_write = _count(usage_in.get("cache_creation_input_tokens"))
    cache_read = _count(usage_in.get("cache_read_input_tokens"))
    prompt = _count(usage_in.get("input_tokens")) + cache_write + cache_read
    completion = _count(usage_in.get("output_tokens"))
    usage: dict[str, Any] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "prompt_tokens_details": {"cached_tokens": cache_read},
        "cache_creation_input_tokens": cache_write,
    }
    details = usage_in.get("output_tokens_details")
    if isinstance(details, dict) and isinstance(details.get("thinking_tokens"), int):
        usage["completion_tokens_details"] = {"reasoning_tokens": details["thinking_tokens"]}
    return usage


def anthropic_response_to_chat(resp: dict[str, Any]) -> dict[str, Any]:
    """Anthropic Messages response -> Chat Completions response (thinking blocks dropped)."""
    raw_blocks = resp.get("content")
    blocks = [
        b for b in (raw_blocks if isinstance(raw_blocks, list) else []) if isinstance(b, dict)
    ]
    text = "".join(
        block["text"]
        for block in blocks
        if block.get("type") == "text" and isinstance(block.get("text"), str)
    )
    tool_calls = [
        _chat_tool_call(block.get("id"), block.get("name"), json.dumps(block.get("input") or {}))
        for block in blocks
        if block.get("type") == "tool_use"
    ]
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    if tool_calls:
        message["tool_calls"] = tool_calls
    else:
        message["content"] = text
    usage = anthropic_usage_to_chat(resp.get("usage"))
    stop_reason = resp.get("stop_reason")
    return {
        "id": resp.get("id", ""),
        "object": "chat.completion",
        "created": 0,
        "model": resp.get("model", ""),
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": _finish_reason(stop_reason),
            }
        ],
        "usage": usage,
    }


def _chat_tool_call(call_id: Any, name: Any, arguments: str) -> dict[str, Any]:
    return {
        "id": str(call_id),
        "type": "function",
        "function": {"name": str(name), "arguments": arguments},
    }


class AnthropicToChatStream:
    """Anthropic Messages SSE events -> Chat Completions chunks.

    ``feed(event)`` takes one decoded ``data:`` payload and returns the chat chunks it
    yields; ``finish()`` returns the closing usage-only chunk. Text deltas become
    ``delta.content``, thinking deltas ``delta.reasoning_content``, and a ``tool_use``
    block becomes chat ``tool_calls`` deltas: its start carries the index, id and name, each
    ``input_json_delta`` an arguments fragment. ``usage`` holds the
    cumulative usage in chat shape (``message_start`` merged with the later
    ``message_delta``), and ``error`` is set when the upstream sent an ``error`` event.
    """

    def __init__(self, *, include_usage: bool) -> None:
        self.include_usage = include_usage
        self.usage: dict[str, Any] | None = None
        self.error: tuple[str, str] | None = None
        self._id = ""
        self._model = ""
        self._start_usage: dict[str, Any] = {}
        self._delta_usage: dict[str, Any] = {}
        self._tool_index: dict[Any, int] = {}
        """Anthropic content block index -> chat tool call index."""

    def _chunk(
        self, choices: list[dict[str, Any]], usage: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        chunk: dict[str, Any] = {
            "id": self._id,
            "object": "chat.completion.chunk",
            "created": 0,
            "model": self._model,
            "choices": choices,
        }
        if usage is not None:
            chunk["usage"] = usage
        return chunk

    def _delta(self, delta: dict[str, Any], _finish_reason: str | None = None) -> dict[str, Any]:
        return self._chunk([{"index": 0, "delta": delta, "finish_reason": _finish_reason}])

    def _refresh_usage(self) -> None:
        merged = {
            **self._start_usage,
            **{k: v for k, v in self._delta_usage.items() if v is not None},
        }
        self.usage = anthropic_usage_to_chat(merged)

    def feed(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message")
            message = message if isinstance(message, dict) else {}
            self._id = str(message.get("id", ""))
            self._model = str(message.get("model", ""))
            usage = message.get("usage")
            self._start_usage = usage if isinstance(usage, dict) else {}
            self._refresh_usage()
            return [self._delta({"role": "assistant", "content": ""})]
        if kind == "content_block_start":
            block = event.get("content_block")
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                return []
            index = self._tool_index.setdefault(event.get("index"), len(self._tool_index))
            call = _chat_tool_call(block.get("id"), block.get("name"), "")
            return [self._delta({"tool_calls": [{"index": index, **call}]})]
        if kind == "content_block_delta":
            delta = event.get("delta")
            if not isinstance(delta, dict):
                return []
            if delta.get("type") == "text_delta" and delta.get("text"):
                return [self._delta({"content": delta["text"]})]
            if delta.get("type") == "thinking_delta" and delta.get("thinking"):
                return [self._delta({"reasoning_content": delta["thinking"]})]
            tool = self._tool_index.get(event.get("index"))
            fragment = delta.get("partial_json")
            if delta.get("type") == "input_json_delta" and tool is not None and fragment:
                call = {"index": tool, "function": {"arguments": fragment}}
                return [self._delta({"tool_calls": [call]})]
            return []
        if kind == "message_delta":
            usage = event.get("usage")
            if isinstance(usage, dict):
                self._delta_usage = usage
                self._refresh_usage()
            delta = event.get("delta")
            stop_reason = delta.get("stop_reason") if isinstance(delta, dict) else None
            return [self._delta({}, _finish_reason(stop_reason))]
        if kind == "error":
            error = event.get("error")
            error = error if isinstance(error, dict) else {}
            self.error = (
                str(error.get("type", "api_error")),
                str(error.get("message", "upstream error")),
            )
        return []

    def finish(self) -> list[dict[str, Any]]:
        if self.include_usage and self.usage is not None:
            return [self._chunk([], usage=self.usage)]
        return []
