"""Data-plane tests for a route whose upstream speaks OpenAI Responses."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from evalspleef.gateway.state import GatewayState
from evalspleef.spi.gateway import COST_HEADER, PriceSpec

from .conftest import UPSTREAM_KEY, auth
from .test_anthropic_upstream import recording
from .test_data_app import add_route, client_for, issue

PRICE = PriceSpec(input_per_mtok=2.0, output_per_mtok=8.0, cached_per_mtok=0.5)
ROUTE = {"protocol": "responses", "model": "gpt-6"}
TOOL = {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}
CHAT = {
    "model": "ep_ep1",
    "messages": [{"role": "user", "content": "open a"}],
    "max_tokens": 64,
    "tools": [TOOL],
}
USAGE = {
    "input_tokens": 1000,
    "input_tokens_details": {"cached_tokens": 600},
    "output_tokens": 200,
    "output_tokens_details": {"reasoning_tokens": 150},
    "total_tokens": 1200,
}
FUNCTION_CALL = {
    "type": "function_call",
    "id": "fc_1",
    "call_id": "call_1",
    "name": "read_file",
    "arguments": '{"path": "a"}',
    "status": "completed",
}


def responses_reply(*output: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "resp_1",
        "object": "response",
        "model": "gpt-6-2026-01-01",
        "status": "completed",
        "output": list(output or [FUNCTION_CALL]),
        "usage": USAGE,
    }


def sse(*events: dict[str, Any]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


STREAM = sse(
    {"type": "response.created", "response": {"id": "resp_1", "model": "gpt-6-2026-01-01"}},
    {
        "type": "response.output_item.added",
        "output_index": 0,
        "item": FUNCTION_CALL | {"arguments": ""},
    },
    {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": '{"path":'},
    {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": ' "a"}'},
    {
        "type": "response.function_call_arguments.done",
        "output_index": 0,
        "arguments": '{"path": "a"}',
    },
    {"type": "response.output_item.done", "output_index": 0, "item": FUNCTION_CALL},
    {"type": "response.completed", "response": responses_reply()},
)


async def post(
    state: GatewayState, handler: Any, body: dict[str, Any], path: str = "/v1/chat/completions"
) -> httpx.Response:
    secret = await issue(state)
    async with client_for(state, handler) as client:
        return await client.post(path, json=body, headers=auth(secret))


async def test_chat_with_tools_is_answered_by_a_responses_upstream(state: GatewayState) -> None:
    add_route(state, overrides=ROUTE)
    state.set_price("ep_ep1", PRICE)
    seen: list[httpx.Request] = []
    response = await post(
        state, recording(seen, lambda _: httpx.Response(200, json=responses_reply())), CHAT
    )

    assert response.status_code == 200
    (request,) = seen
    assert str(request.url) == "http://upstream.test/v1/responses"
    assert request.headers["authorization"] == f"Bearer {UPSTREAM_KEY}"
    sent = json.loads(request.content)
    assert sent["model"] == "gpt-6"
    assert sent["input"] == [{"type": "message", "role": "user", "content": "open a"}]
    assert sent["tools"] == [
        {"type": "function", "name": "read_file", "parameters": {"type": "object"}}
    ]
    (choice,) = response.json()["choices"]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["tool_calls"][0]["function"]["arguments"] == '{"path": "a"}'

    (record,) = await state.usage_for("trial-ep1")
    assert (record.input_tokens, record.cached_tokens, record.output_tokens) == (1000, 600, 200)
    assert record.reasoning_tokens == 150
    assert record.upstream_model == "gpt-6-2026-01-01"
    # (400 * 2.00 + 600 * 0.50 + 200 * 8.00) / 1e6: reasoning is inside output_tokens once.
    assert record.cost_usd == pytest.approx(0.0027)
    assert float(response.headers[COST_HEADER]) == pytest.approx(0.0027)


async def test_streamed_function_call_reaches_the_client_as_tool_call_deltas(
    state: GatewayState,
) -> None:
    add_route(state, overrides=ROUTE)
    seen: list[httpx.Request] = []
    body = CHAT | {"stream": True, "stream_options": {"include_usage": True}}
    response = await post(
        state, recording(seen, lambda _: httpx.Response(200, content=STREAM)), body
    )

    assert json.loads(seen[0].content)["stream"] is True
    chunks = [
        json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: {")
    ]
    calls = [
        call
        for c in chunks
        if c["choices"]
        for call in c["choices"][0]["delta"].get("tool_calls", [])
    ]
    assert calls[0]["id"] == "call_1" and calls[0]["function"]["name"] == "read_file"
    assert "".join(c["function"]["arguments"] for c in calls) == '{"path": "a"}'
    finals = [c["choices"][0]["finish_reason"] for c in chunks if c["choices"]]
    assert finals[-1] == "tool_calls"
    assert chunks[-1]["usage"]["completion_tokens_details"] == {"reasoning_tokens": 150}
    assert response.text.rstrip().endswith("data: [DONE]")
    (record,) = await state.usage_for("trial-ep1")
    assert (record.input_tokens, record.cached_tokens, record.output_tokens) == (1000, 600, 200)
    assert record.ttft_ms is not None


async def test_responses_client_through_a_responses_upstream(state: GatewayState) -> None:
    add_route(state, overrides=ROUTE)
    seen: list[httpx.Request] = []
    text = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "A"}],
    }
    body = {
        "model": "ep_ep1",
        "input": [
            {"type": "message", "role": "user", "content": "open a"},
            FUNCTION_CALL,
            {"type": "function_call_output", "call_id": "call_1", "output": "A"},
        ],
        "tools": [{"type": "function", "name": "read_file", "parameters": {"type": "object"}}],
    }
    handler = recording(seen, lambda _: httpx.Response(200, json=responses_reply(text)))
    response = await post(state, handler, body, path="/v1/responses")

    assert response.status_code == 200
    assert json.loads(seen[0].content)["input"][1:] == [
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "read_file",
            "arguments": '{"path": "a"}',
        },
        {"type": "function_call_output", "call_id": "call_1", "output": "A"},
    ]
    assert response.json()["output"][0]["content"][0]["text"] == "A"
    assert response.json()["usage"]["output_tokens_details"] == {"reasoning_tokens": 150}


async def test_upstream_errors_keep_status_and_code(state: GatewayState) -> None:
    add_route(state, overrides=ROUTE)
    error = {
        "error": {"message": "bad tool", "type": "invalid_request_error", "code": "invalid_value"}
    }
    response = await post(state, recording([], lambda _: httpx.Response(400, json=error)), CHAT)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_value"
    (record,) = await state.usage_for("trial-ep1")
    assert (record.status_code, record.cost_usd) == (400, 0.0)


async def test_untranslatable_fields_are_a_400_and_never_reach_the_upstream(
    state: GatewayState,
) -> None:
    add_route(state, overrides=ROUTE)
    seen: list[httpx.Request] = []
    handler = recording(seen, lambda _: httpx.Response(200, json=responses_reply()))
    response = await post(state, handler, CHAT | {"seed": 7})
    assert response.status_code == 400
    assert "seed" in response.json()["error"]["message"]
    assert seen == []
