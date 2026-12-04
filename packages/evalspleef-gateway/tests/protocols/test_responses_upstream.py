"""Chat Completions <-> OpenAI Responses translation for a Responses upstream."""

from __future__ import annotations

import json
from typing import Any

import pytest

from evalspleef.gateway.perf import carries_generated_text
from evalspleef.gateway.protocols import (
    ResponsesToChatStream,
    chat_request_to_responses,
    responses_response_to_chat,
)

TOOL = {
    "type": "function",
    "function": {"name": "read_file", "parameters": {"type": "object"}, "strict": True},
}


def _chat(**extra: Any) -> dict[str, Any]:
    return {"model": "gpt-6", "messages": [{"role": "user", "content": "hi"}], **extra}


def test_messages_and_tool_history_become_input_items() -> None:
    call = {
        "id": "call_1",
        "type": "function",
        "function": {"name": "read_file", "arguments": '{"p":1}'},
    }
    request = chat_request_to_responses(
        _chat(
            messages=[
                {"role": "system", "content": "be terse"},
                {"role": "user", "content": [{"type": "text", "text": "open a"}]},
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "call_1", "content": "A"},
            ],
            max_tokens=50,
        )
    )
    assert request["input"] == [
        {"type": "message", "role": "system", "content": "be terse"},
        {"type": "message", "role": "user", "content": "open a"},
        {"type": "function_call", "call_id": "call_1", "name": "read_file", "arguments": '{"p":1}'},
        {"type": "function_call_output", "call_id": "call_1", "output": "A"},
    ]
    assert request["max_output_tokens"] == 50
    assert "messages" not in request and "max_tokens" not in request


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        ("auto", "auto"),
        ("none", "none"),
        ("required", "required"),
        (
            {"type": "function", "function": {"name": "read_file"}},
            {"type": "function", "name": "read_file"},
        ),
    ],
)
def test_tools_and_tool_choice_use_the_flat_responses_shape(choice: Any, expected: Any) -> None:
    request = chat_request_to_responses(
        _chat(tools=[TOOL], tool_choice=choice, parallel_tool_calls=False)
    )
    assert request["tools"] == [
        {"type": "function", "name": "read_file", "parameters": {"type": "object"}, "strict": True}
    ]
    assert request["tool_choice"] == expected
    assert request["parallel_tool_calls"] is False


def test_structured_output_reasoning_effort_and_stream() -> None:
    schema = {"type": "object"}
    request = chat_request_to_responses(
        _chat(
            response_format={
                "type": "json_schema",
                "json_schema": {"name": "a", "schema": schema, "strict": True},
            },
            reasoning_effort="low",
            stream=True,
            stream_options={"include_usage": True},
        )
    )
    assert request["text"] == {
        "format": {"type": "json_schema", "name": "a", "schema": schema, "strict": True}
    }
    assert request["reasoning"] == {"effort": "low"}
    assert request["stream"] is True
    assert "stream_options" not in request


@pytest.mark.parametrize(
    "extra",
    [
        {"seed": 1},
        {"stop": "x"},
        {"n": 2},
        {"logprobs": True},
        {"frequency_penalty": 0.1},
        {"tools": [{"type": "web_search"}]},
        {
            "messages": [
                {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "u"}}]}
            ]
        },
    ],
)
def test_fields_without_a_responses_equivalent_are_rejected_by_name(extra: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="not supported for responses upstreams"):
        chat_request_to_responses(_chat(**extra))


USAGE = {
    "input_tokens": 100,
    "input_tokens_details": {"cached_tokens": 60},
    "output_tokens": 40,
    "output_tokens_details": {"reasoning_tokens": 25},
    "total_tokens": 140,
}


def test_answer_with_text_and_function_calls_maps_back_to_chat() -> None:
    chat = responses_response_to_chat(
        {
            "id": "resp_1",
            "model": "gpt-6-2026",
            "status": "completed",
            "output": [
                {"type": "reasoning", "id": "rs_1", "summary": []},
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Opening."}],
                },
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call_1",
                    "name": "read_file",
                    "arguments": '{"p":1}',
                },
            ],
            "usage": USAGE,
        }
    )
    (choice,) = chat["choices"]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] == "Opening."
    assert choice["message"]["tool_calls"] == [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"p":1}'},
        }
    ]
    assert chat["model"] == "gpt-6-2026"
    assert chat["usage"] == {
        "prompt_tokens": 100,
        "completion_tokens": 40,
        "total_tokens": 140,
        "prompt_tokens_details": {"cached_tokens": 60},
        "completion_tokens_details": {"reasoning_tokens": 25},
    }


@pytest.mark.parametrize(
    ("reason", "finish"), [("max_output_tokens", "length"), ("content_filter", "content_filter")]
)
def test_incomplete_answers_map_to_their_finish_reason(reason: str, finish: str) -> None:
    chat = responses_response_to_chat(
        {"status": "incomplete", "incomplete_details": {"reason": reason}, "output": []}
    )
    assert chat["choices"][0]["finish_reason"] == finish


def test_streamed_function_call_becomes_chat_tool_call_deltas() -> None:
    stream = ResponsesToChatStream(include_usage=True)
    events = [
        {"type": "response.created", "response": {"id": "resp_1", "model": "gpt-6-2026"}},
        {"type": "response.output_text.delta", "output_index": 0, "delta": "Opening."},
        {
            "type": "response.output_item.added",
            "output_index": 1,
            "item": {
                "type": "function_call",
                "id": "fc_1",
                "call_id": "call_1",
                "name": "read_file",
                "arguments": "",
            },
        },
        {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": '{"p"'},
        {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": ":1}"},
        {"type": "response.completed", "response": {"status": "completed", "usage": USAGE}},
    ]
    chunks = [chunk for event in events for chunk in stream.feed(event)]
    deltas = [c["choices"][0]["delta"] for c in chunks]
    assert deltas[1] == {"content": "Opening."}
    calls = [call for d in deltas for call in d.get("tool_calls", [])]
    assert calls == [
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "read_file", "arguments": ""},
            "index": 0,
        },
        {"index": 0, "function": {"arguments": '{"p"'}},
        {"index": 0, "function": {"arguments": ":1}"}},
    ]
    assert carries_generated_text(chunks[2])
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert chunks[0]["model"] == "gpt-6-2026"
    (usage_chunk,) = stream.finish()
    assert usage_chunk["usage"]["completion_tokens_details"] == {"reasoning_tokens": 25}
    assert json.loads(json.dumps(usage_chunk))["choices"] == []


@pytest.mark.parametrize(
    "event",
    [
        {"type": "error", "code": "rate_limit_exceeded", "message": "slow down"},
        {
            "type": "response.failed",
            "response": {"error": {"code": "rate_limit_exceeded", "message": "slow down"}},
        },
    ],
)
def test_error_events_are_reported(event: dict[str, Any]) -> None:
    stream = ResponsesToChatStream(include_usage=False)
    assert stream.feed(event) == []
    assert stream.error == ("rate_limit_exceeded", "slow down")
