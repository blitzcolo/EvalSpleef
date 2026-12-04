"""OpenAI Responses answers -> Chat Completions, whole (``responses_response_to_chat``) or
streamed (``ResponsesToChatStream``), for a route whose upstream speaks OpenAI Responses."""

from __future__ import annotations

from typing import Any


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def responses_usage_to_chat(raw_usage: Any) -> dict[str, Any]:
    """Responses usage -> chat usage; ``output_tokens`` already includes reasoning tokens."""
    usage: dict[str, Any] = raw_usage if isinstance(raw_usage, dict) else {}
    prompt = _count(usage.get("input_tokens"))
    completion = _count(usage.get("output_tokens"))
    input_details = usage.get("input_tokens_details")
    output_details = usage.get("output_tokens_details")
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": _count(usage.get("total_tokens")) or prompt + completion,
        "prompt_tokens_details": {
            "cached_tokens": _count(input_details.get("cached_tokens"))
            if isinstance(input_details, dict)
            else 0
        },
        "completion_tokens_details": {
            "reasoning_tokens": _count(output_details.get("reasoning_tokens"))
            if isinstance(output_details, dict)
            else 0
        },
    }


def _finish_reason(response: dict[str, Any], has_tool_calls: bool) -> str:
    details = response.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else None
    if response.get("status") == "incomplete":
        return "content_filter" if reason == "content_filter" else "length"
    return "tool_calls" if has_tool_calls else "stop"


def _chat_tool_call(item: dict[str, Any]) -> dict[str, Any]:
    arguments = item.get("arguments")
    return {
        "id": str(item.get("call_id", "")),
        "type": "function",
        "function": {
            "name": str(item.get("name", "")),
            "arguments": arguments if isinstance(arguments, str) else "",
        },
    }


def responses_response_to_chat(resp: dict[str, Any]) -> dict[str, Any]:
    """Responses object -> Chat Completions response (reasoning items dropped)."""
    output = resp.get("output")
    items = [i for i in (output if isinstance(output, list) else []) if isinstance(i, dict)]
    texts: list[str] = []
    refusals: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for item in items:
        if item.get("type") == "function_call":
            tool_calls.append(_chat_tool_call(item))
        elif item.get("type") == "message" and isinstance(item.get("content"), list):
            for part in item["content"]:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                    texts.append(part["text"])
                elif part.get("type") == "refusal" and isinstance(part.get("refusal"), str):
                    refusals.append(part["refusal"])
    text = "".join(texts)
    message: dict[str, Any] = {"role": "assistant", "content": text or None}
    if refusals:
        message["refusal"] = "".join(refusals)
    if tool_calls:
        message["tool_calls"] = tool_calls
    elif not refusals:
        message["content"] = text
    return {
        "id": resp.get("id", ""),
        "object": "chat.completion",
        "created": _count(resp.get("created_at")),
        "model": resp.get("model", ""),
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": _finish_reason(resp, bool(tool_calls)),
            }
        ],
        "usage": responses_usage_to_chat(resp.get("usage")),
    }


class ResponsesToChatStream:
    """Responses SSE events -> Chat Completions chunks.

    Same contract as ``AnthropicToChatStream``: ``feed(event)`` takes one decoded ``data:``
    payload and returns chat chunks, ``finish()`` the closing usage-only chunk, ``usage``
    the chat-shaped usage from ``response.completed`` / ``response.incomplete``, and
    ``error`` is set by ``error`` and ``response.failed`` events. A ``function_call``
    output item becomes chat ``tool_calls`` deltas: its ``output_item.added`` carries the
    index, call id and name, each ``function_call_arguments.delta`` an arguments fragment.
    """

    def __init__(self, *, include_usage: bool) -> None:
        self.include_usage = include_usage
        self.usage: dict[str, Any] | None = None
        self.error: tuple[str, str] | None = None
        self._id = ""
        self._model = ""
        self._tool_index: dict[Any, int] = {}
        """Responses ``output_index`` -> chat tool call index."""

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

    def feed(self, event: dict[str, Any]) -> list[dict[str, Any]]:
        kind = event.get("type")
        response = event.get("response")
        response = response if isinstance(response, dict) else {}
        match kind:
            case "response.created":
                self._id = str(response.get("id", ""))
                self._model = str(response.get("model", ""))
                return [self._delta({"role": "assistant", "content": ""})]
            case "response.output_text.delta" if event.get("delta"):
                return [self._delta({"content": event["delta"]})]
            case "response.refusal.delta" if event.get("delta"):
                return [self._delta({"refusal": event["delta"]})]
            case "response.reasoning_summary_text.delta" | "response.reasoning_text.delta" if (
                event.get("delta")
            ):
                return [self._delta({"reasoning_content": event["delta"]})]
            case "response.output_item.added":
                item = event.get("item")
                if not isinstance(item, dict) or item.get("type") != "function_call":
                    return []
                index = self._tool_index.setdefault(
                    event.get("output_index"), len(self._tool_index)
                )
                call = _chat_tool_call(item) | {"index": index}
                return [self._delta({"tool_calls": [call]})]
            case "response.function_call_arguments.delta" if event.get("delta"):
                tool = self._tool_index.get(event.get("output_index"))
                if tool is None:
                    return []
                call = {"index": tool, "function": {"arguments": event["delta"]}}
                return [self._delta({"tool_calls": [call]})]
            case "response.completed" | "response.incomplete":
                self.usage = responses_usage_to_chat(response.get("usage"))
                return [self._delta({}, _finish_reason(response, bool(self._tool_index)))]
            case "response.failed":
                error = response.get("error")
                error = error if isinstance(error, dict) else {}
                self.error = (
                    str(error.get("code", "server_error")),
                    str(error.get("message", "upstream error")),
                )
            case "error":
                self.error = (
                    str(event.get("code") or "server_error"),
                    str(event.get("message", "upstream error")),
                )
        return []

    def finish(self) -> list[dict[str, Any]]:
        if self.include_usage and self.usage is not None:
            return [self._chunk([], usage=self.usage)]
        return []
