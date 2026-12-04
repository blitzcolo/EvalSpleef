"""The translator for each upstream wire protocol, around the gateway's chat-shaped core.

Every client request is first turned into a Chat Completions body; these three functions
turn it into the route's upstream protocol and the answer back into chat, so the data
plane meters, prices and converts to the client's protocol in one shape.
"""

from __future__ import annotations

from typing import Any, assert_never

from evalspleef.spi.model import WireProtocol

from .anthropic_upstream import CacheTtl, chat_request_to_anthropic
from .anthropic_upstream_answer import AnthropicToChatStream, anthropic_response_to_chat
from .responses_upstream import chat_request_to_responses
from .responses_upstream_answer import ResponsesToChatStream, responses_response_to_chat

UpstreamStream = AnthropicToChatStream | ResponsesToChatStream


def chat_to_upstream(
    protocol: WireProtocol, body: dict[str, Any], *, cache_ttl: CacheTtl | None
) -> dict[str, Any]:
    """Chat request -> the upstream's request; ``ValueError`` names an untranslatable field."""
    match protocol:
        case "chat_completions":
            return body
        case "anthropic_messages":
            return chat_request_to_anthropic(body, cache_ttl=cache_ttl)
        case "responses":
            return chat_request_to_responses(body)
        case _:
            assert_never(protocol)


def upstream_to_chat(protocol: WireProtocol, payload: dict[str, Any]) -> dict[str, Any]:
    """A successful upstream answer -> a Chat Completions response."""
    match protocol:
        case "chat_completions":
            return payload
        case "anthropic_messages":
            return anthropic_response_to_chat(payload)
        case "responses":
            return responses_response_to_chat(payload)
        case _:
            assert_never(protocol)


def upstream_stream(protocol: WireProtocol, *, include_usage: bool) -> UpstreamStream | None:
    """The upstream SSE -> chat chunk converter; ``None`` when the upstream already streams chat."""
    match protocol:
        case "chat_completions":
            return None
        case "anthropic_messages":
            return AnthropicToChatStream(include_usage=include_usage)
        case "responses":
            return ResponsesToChatStream(include_usage=include_usage)
        case _:
            assert_never(protocol)
