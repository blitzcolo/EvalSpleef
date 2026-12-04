"""Fake Anthropic Messages and OpenAI Responses upstreams on top of ``FakeOpenAIServer``.

``FakeVendorServer`` adds ``POST /v1/messages`` and ``POST /v1/responses`` to the fake OpenAI
server. Each endpoint reads its own wire format, reuses the chat server's deterministic
rules (a tool call when tools are offered and no tool result came back yet, then a text
answer) and answers in its own format, streamed or not. The vendor formats are written out
here independently of the gateway's converters, so gateway runs against this server test
the translation instead of mirroring it. Auth: ``x-api-key`` for Messages, Bearer for
Responses. ``python -m evalspleef.testing.fake_vendor`` serves one on an ephemeral port and
prints its base URL.
"""

from __future__ import annotations

import json
import signal
import threading
from collections.abc import Iterator, Mapping
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .fake_openai import FakeOpenAIServer, RecordedRequest, count_tokens


def _sse(payload: Mapping[str, Any]) -> str:
    return f"event: {payload['type']}\ndata: {json.dumps(payload)}\n\n"


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(part.get("text", "")) for part in content if isinstance(part, Mapping))
    return ""


def _chat_from_messages(body: Mapping[str, Any]) -> dict[str, Any]:
    """The parts of a Messages request the chat rules read."""
    messages: list[dict[str, Any]] = [{"role": "system", "content": _text(body.get("system"))}]
    for message in body.get("messages") or []:
        content = message.get("content")
        blocks = content if isinstance(content, list) else []
        for block in blocks:
            if block.get("type") == "tool_result":
                messages.append({"role": "tool", "content": _text(block.get("content"))})
        messages.append({"role": message.get("role"), "content": _text(content)})
    tools = [
        {"type": "function", "function": {"name": t["name"], "parameters": t.get("input_schema")}}
        for t in body.get("tools") or []
    ]
    choice = body.get("tool_choice") or {}
    kinds = {"any": "required", "none": "none", "auto": "auto"}
    tool_choice: Any = kinds.get(str(choice.get("type")), "auto")
    if choice.get("type") == "tool":
        tool_choice = {"type": "function", "function": {"name": choice.get("name")}}
    return {"messages": messages, "tools": tools, "tool_choice": tool_choice}


def _chat_from_responses(body: Mapping[str, Any]) -> dict[str, Any]:
    """The parts of a Responses request the chat rules read."""
    raw = body.get("input")
    items = [{"type": "message", "role": "user", "content": raw}] if isinstance(raw, str) else raw
    messages: list[dict[str, Any]] = []
    for item in items or []:
        if item.get("type") == "function_call_output":
            messages.append({"role": "tool", "content": str(item.get("output", ""))})
        elif item.get("type", "message") == "message":
            messages.append({"role": item.get("role"), "content": _text(item.get("content"))})
    tools = [
        {"type": "function", "function": {"name": t["name"], "parameters": t.get("parameters")}}
        for t in body.get("tools") or []
        if t.get("type") == "function"
    ]
    choice = body.get("tool_choice", "auto")
    if isinstance(choice, Mapping):
        choice = {"type": "function", "function": {"name": choice.get("name")}}
    return {"messages": messages, "tools": tools, "tool_choice": choice}


class FakeVendorServer(FakeOpenAIServer):
    """``FakeOpenAIServer`` that also speaks Anthropic Messages and OpenAI Responses."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._app.add_api_route("/v1/messages", self._messages, methods=["POST"])
        self._app.add_api_route("/v1/responses", self._responses, methods=["POST"])

    def _turn(self, chat: dict[str, Any]) -> tuple[dict[str, Any], str, int, int]:
        message, finish_reason, completion = self._generate(chat)
        prompt = sum(count_tokens(_text(m.get("content"))) for m in chat["messages"])
        return message, finish_reason, prompt, completion

    def _cached(self, prompt_tokens: int) -> int:
        return min(self.cached_prompt_tokens, prompt_tokens)

    # -- Anthropic Messages -----------------------------------------------------------

    async def _messages(self, request: Request) -> Response:
        body = await request.json()
        self.requests.append(RecordedRequest(path=request.url.path, body=body))
        if self.api_key is not None and request.headers.get("x-api-key") != self.api_key:
            error = {"type": "authentication_error", "message": "invalid x-api-key"}
            return JSONResponse({"type": "error", "error": error}, status_code=401)
        message, finish_reason, prompt, completion = self._turn(_chat_from_messages(body))
        cached = self._cached(prompt)
        usage = {
            "input_tokens": prompt - cached,
            "cache_read_input_tokens": cached,
            "cache_creation_input_tokens": 0,
            "output_tokens": completion,
        }
        stop = {"tool_calls": "tool_use", "length": "max_tokens"}.get(finish_reason, "end_turn")
        blocks: list[dict[str, Any]] = []
        if message.get("content"):
            blocks.append({"type": "text", "text": message["content"]})
        for index, call in enumerate(message.get("tool_calls") or []):
            function = call["function"]
            blocks.append(
                {
                    "type": "tool_use",
                    "id": f"toolu_{index}",
                    "name": function["name"],
                    "input": json.loads(function["arguments"]),
                }
            )
        self._response_counter += 1
        reply = {
            "id": f"msg_{self._response_counter}",
            "type": "message",
            "role": "assistant",
            "model": self.reported_model,
            "content": blocks,
            "stop_reason": stop,
            "stop_sequence": None,
            "usage": usage,
        }
        if not body.get("stream"):
            return JSONResponse(reply)
        return StreamingResponse(self._message_events(reply), media_type="text/event-stream")

    def _message_events(self, reply: dict[str, Any]) -> Iterator[str]:
        usage = reply["usage"]
        start = reply | {"content": [], "stop_reason": None, "usage": usage | {"output_tokens": 1}}
        yield _sse({"type": "message_start", "message": start})
        for index, block in enumerate(reply["content"]):
            if block["type"] == "text":
                opened = {"type": "text", "text": ""}
                deltas = [{"type": "text_delta", "text": w} for w in block["text"].split(" ")]
            else:
                opened = block | {"input": {}}
                arguments = json.dumps(block["input"])
                middle = len(arguments) // 2
                deltas = [
                    {"type": "input_json_delta", "partial_json": part}
                    for part in (arguments[:middle], arguments[middle:])
                ]
            yield _sse({"type": "content_block_start", "index": index, "content_block": opened})
            for delta in deltas:
                yield _sse({"type": "content_block_delta", "index": index, "delta": delta})
            yield _sse({"type": "content_block_stop", "index": index})
        stop = {"stop_reason": reply["stop_reason"], "stop_sequence": None}
        yield _sse({"type": "message_delta", "delta": stop, "usage": usage})
        yield _sse({"type": "message_stop"})

    # -- OpenAI Responses -------------------------------------------------------------

    async def _responses(self, request: Request) -> Response:
        body = await request.json()
        self.requests.append(RecordedRequest(path=request.url.path, body=body))
        auth_error = self._check_auth(request)
        if auth_error is not None:
            return auth_error
        message, finish_reason, prompt, completion = self._turn(_chat_from_responses(body))
        self._response_counter += 1
        response_id = f"resp_{self._response_counter}"
        output: list[dict[str, Any]] = []
        if message.get("content"):
            part = {"type": "output_text", "text": message["content"], "annotations": []}
            output.append(
                {
                    "type": "message",
                    "id": f"msg_{response_id}",
                    "role": "assistant",
                    "status": "completed",
                    "content": [part],
                }
            )
        for index, call in enumerate(message.get("tool_calls") or []):
            output.append(
                {
                    "type": "function_call",
                    "id": f"fc_{index}",
                    "call_id": f"call_{index}",
                    "name": call["function"]["name"],
                    "arguments": call["function"]["arguments"],
                    "status": "completed",
                }
            )
        reasoning = self.thinking_tokens
        reply = {
            "id": response_id,
            "object": "response",
            "created_at": 0,
            "model": self.reported_model,
            "status": "incomplete" if finish_reason == "length" else "completed",
            "incomplete_details": {"reason": "max_output_tokens"}
            if finish_reason == "length"
            else None,
            "output": output,
            "usage": {
                "input_tokens": prompt,
                "input_tokens_details": {"cached_tokens": self._cached(prompt)},
                "output_tokens": completion + reasoning,
                "output_tokens_details": {"reasoning_tokens": reasoning},
                "total_tokens": prompt + completion + reasoning,
            },
        }
        if not body.get("stream"):
            return JSONResponse(reply)
        return StreamingResponse(self._response_events(reply), media_type="text/event-stream")

    def _response_events(self, reply: dict[str, Any]) -> Iterator[str]:
        sequence = iter(range(1_000_000))

        def event(payload: dict[str, Any]) -> str:
            return _sse(payload | {"sequence_number": next(sequence)})

        created = reply | {"status": "in_progress", "output": [], "usage": None}
        yield event({"type": "response.created", "response": created})
        for index, item in enumerate(reply["output"]):
            if item["type"] == "message":
                added = item | {"content": [], "status": "in_progress"}
                yield event(
                    {"type": "response.output_item.added", "output_index": index, "item": added}
                )
                for word_index, word in enumerate(item["content"][0]["text"].split(" ")):
                    piece = word if word_index == 0 else f" {word}"
                    yield event(
                        {
                            "type": "response.output_text.delta",
                            "item_id": item["id"],
                            "output_index": index,
                            "content_index": 0,
                            "delta": piece,
                        }
                    )
            else:
                added = item | {"arguments": "", "status": "in_progress"}
                yield event(
                    {"type": "response.output_item.added", "output_index": index, "item": added}
                )
                middle = len(item["arguments"]) // 2
                for part in (item["arguments"][:middle], item["arguments"][middle:]):
                    yield event(
                        {
                            "type": "response.function_call_arguments.delta",
                            "item_id": item["id"],
                            "output_index": index,
                            "delta": part,
                        }
                    )
            yield event({"type": "response.output_item.done", "output_index": index, "item": item})
        kind = "response.completed" if reply["status"] == "completed" else "response.incomplete"
        yield event({"type": kind, "response": reply})


def main() -> None:
    """Serve a ``FakeVendorServer`` until SIGINT/SIGTERM; print its base URL first."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-key")
    parser.add_argument("--model", default="fake-model")
    parser.add_argument("--cached-prompt-tokens", type=int, default=0)
    parser.add_argument("--thinking-tokens", type=int, default=0)
    args = parser.parse_args()
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    server = FakeVendorServer(
        model=args.model,
        api_key=args.api_key,
        cached_prompt_tokens=args.cached_prompt_tokens,
        thinking_tokens=args.thinking_tokens,
    )
    with server:
        print(server.base_url, flush=True)
        stop.wait()


if __name__ == "__main__":
    main()
