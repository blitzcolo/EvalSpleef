"""Tool calling through an Anthropic Messages upstream: requests, history, answers, streams."""

from __future__ import annotations

import json
from typing import Any

import pytest

from evalspleef.gateway.perf import carries_generated_text
from evalspleef.gateway.protocols import (
    AnthropicToChatStream,
    anthropic_response_to_chat,
    chat_request_to_anthropic,
)

SCHEMA = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}
TOOL = {
    "type": "function",
    "function": {"name": "read_file", "description": "Read a file", "parameters": SCHEMA},
}


def _chat(**extra: Any) -> dict[str, Any]:
    return {
        "model": "claude-sonnet-5-5",
        "messages": [{"role": "user", "content": "open a.txt"}],
        "max_tokens": 64,
        **extra,
    }


def test_function_tools_become_anthropic_tools() -> None:
    request = chat_request_to_anthropic(_chat(tools=[TOOL]))
    assert request["tools"] == [
        {"name": "read_file", "description": "Read a file", "input_schema": SCHEMA}
    ]
    assert "tool_choice" not in request


@pytest.mark.parametrize(
    ("choice", "expected"),
    [
        ("auto", {"type": "auto"}),
        ("none", {"type": "none"}),
        ("required", {"type": "any"}),
        (
            {"type": "function", "function": {"name": "read_file"}},
            {"type": "tool", "name": "read_file"},
        ),
    ],
)
def test_tool_choice_maps_to_the_anthropic_kinds(choice: Any, expected: dict[str, Any]) -> None:
    request = chat_request_to_anthropic(_chat(tools=[TOOL], tool_choice=choice))
    assert request["tool_choice"] == expected


def test_parallel_tool_calls_false_disables_parallel_tool_use() -> None:
    request = chat_request_to_anthropic(_chat(tools=[TOOL], parallel_tool_calls=False))
    assert request["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    required = chat_request_to_anthropic(
        _chat(tools=[TOOL], tool_choice="required", parallel_tool_calls=False)
    )
    assert required["tool_choice"] == {"type": "any", "disable_parallel_tool_use": True}


@pytest.mark.parametrize(
    "extra",
    [
        {"tools": [{"type": "web_search"}]},
        {"tools": [{"type": "function", "function": {"name": "f", "cache": True}}]},
        {"tool_choice": "sometimes"},
    ],
)
def test_untranslatable_tool_fields_are_rejected_by_name(extra: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="not supported"):
        chat_request_to_anthropic(_chat(**extra))


def test_tool_history_becomes_tool_use_and_tool_result_blocks() -> None:
    calls = [
        {
            "id": "call_a",
            "type": "function",
            "function": {"name": "read_file", "arguments": '{"path": "a"}'},
        },
        {"id": "call_b", "type": "function", "function": {"name": "read_file", "arguments": ""}},
    ]
    request = chat_request_to_anthropic(
        _chat(
            messages=[
                {"role": "user", "content": "open a and b"},
                {"role": "assistant", "content": "Reading.", "tool_calls": calls},
                {"role": "tool", "tool_call_id": "call_a", "content": "A"},
                {
                    "role": "tool",
                    "tool_call_id": "call_b",
                    "content": [{"type": "text", "text": "B"}],
                },
                {"role": "user", "content": "now compare"},
            ]
        )
    )
    assert request["messages"] == [
        {"role": "user", "content": "open a and b"},
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": "Reading."},
                {"type": "tool_use", "id": "call_a", "name": "read_file", "input": {"path": "a"}},
                {"type": "tool_use", "id": "call_b", "name": "read_file", "input": {}},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "call_a", "content": "A"},
                {"type": "tool_result", "tool_use_id": "call_b", "content": "B"},
                {"type": "text", "text": "now compare"},
            ],
        },
    ]


def test_an_assistant_turn_with_only_tool_calls_has_no_text_block() -> None:
    call = {"id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    request = chat_request_to_anthropic(
        _chat(messages=[{"role": "assistant", "content": None, "tool_calls": [call]}])
    )
    assert request["messages"][0]["content"] == [
        {"type": "tool_use", "id": "c", "name": "f", "input": {}}
    ]


@pytest.mark.parametrize("arguments", ["{not json", "[1, 2]"])
def test_tool_call_arguments_must_be_a_json_object(arguments: str) -> None:
    call = {"id": "c", "type": "function", "function": {"name": "f", "arguments": arguments}}
    with pytest.raises(ValueError, match="arguments"):
        chat_request_to_anthropic(
            _chat(messages=[{"role": "assistant", "content": None, "tool_calls": [call]}])
        )


def test_tool_use_answer_maps_to_chat_tool_calls() -> None:
    chat = anthropic_response_to_chat(
        {
            "id": "msg_1",
            "model": "claude-sonnet-5-5",
            "content": [
                {"type": "text", "text": "Let me look."},
                {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a"}},
                {"type": "tool_use", "id": "toolu_2", "name": "list_dir", "input": {}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 5, "output_tokens": 9},
        }
    )
    (choice,) = chat["choices"]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] == "Let me look."
    calls = choice["message"]["tool_calls"]
    assert [(c["id"], c["function"]["name"]) for c in calls] == [
        ("toolu_1", "read_file"),
        ("toolu_2", "list_dir"),
    ]
    assert json.loads(calls[0]["function"]["arguments"]) == {"path": "a"}
    assert json.loads(calls[1]["function"]["arguments"]) == {}


def test_tool_only_answer_has_null_content() -> None:
    chat = anthropic_response_to_chat(
        {
            "content": [{"type": "tool_use", "id": "t", "name": "f", "input": {"x": 1}}],
            "stop_reason": "tool_use",
        }
    )
    assert chat["choices"][0]["message"]["content"] is None


def _block_start(index: int, block: dict[str, Any]) -> dict[str, Any]:
    return {"type": "content_block_start", "index": index, "content_block": block}


def _json_delta(index: int, fragment: str) -> dict[str, Any]:
    return {
        "type": "content_block_delta",
        "index": index,
        "delta": {"type": "input_json_delta", "partial_json": fragment},
    }


def test_streamed_tool_use_becomes_chat_tool_call_deltas() -> None:
    stream = AnthropicToChatStream(include_usage=True)
    events = [
        {
            "type": "message_start",
            "message": {"id": "msg_1", "model": "m", "usage": {"input_tokens": 3}},
        },
        _block_start(0, {"type": "text", "text": ""}),
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        _block_start(1, {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {}}),
        _json_delta(1, '{"pa'),
        _json_delta(1, 'th": "a"}'),
        _block_start(2, {"type": "tool_use", "id": "toolu_2", "name": "list_dir", "input": {}}),
        _json_delta(2, "{}"),
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 7},
        },
    ]
    chunks = [chunk for event in events for chunk in stream.feed(event)]
    tool_deltas = [
        call for chunk in chunks for call in chunk["choices"][0]["delta"].get("tool_calls", [])
    ]
    assert tool_deltas == [
        {
            "index": 0,
            "id": "toolu_1",
            "type": "function",
            "function": {"name": "read_file", "arguments": ""},
        },
        {"index": 0, "function": {"arguments": '{"pa'}},
        {"index": 0, "function": {"arguments": 'th": "a"}'}},
        {
            "index": 1,
            "id": "toolu_2",
            "type": "function",
            "function": {"name": "list_dir", "arguments": ""},
        },
        {"index": 1, "function": {"arguments": "{}"}},
    ]
    assert chunks[-1]["choices"][0]["finish_reason"] == "tool_calls"
    first_tool_chunk = next(c for c in chunks if c["choices"][0]["delta"].get("tool_calls"))
    assert carries_generated_text(first_tool_chunk)
    assert stream.usage is not None and stream.usage["completion_tokens"] == 7
