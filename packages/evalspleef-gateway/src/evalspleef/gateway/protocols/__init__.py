"""Pure protocol translators for the model gateway.

The gateway exposes OpenAI Chat Completions, OpenAI Responses and Anthropic Messages to
clients, and forwards to upstreams that speak Chat Completions, Anthropic Messages or
OpenAI Responses (TECH-DESIGN section 6.3, FR-MOD-07); the chat shape sits in between. These modules hold the translation layer only: no I/O, no FastAPI or other
web-framework imports, so every converter can be unit-tested and reused by the HTTP
application.

Public function table
---------------------

``anthropic.py``
    ``anthropic_request_to_chat(body)``
        Anthropic Messages request -> OpenAI Chat Completions request.
    ``chat_response_to_anthropic(resp, *, model)``
        Non-streaming Chat Completions response -> Anthropic message.
    ``ChatToAnthropicStream(model=...)``
        Streaming converter; ``feed(chunk)`` returns Anthropic SSE event strings and
        ``finish()`` closes the message.

``responses.py``
    ``responses_request_to_chat(body)``
        OpenAI Responses request -> OpenAI Chat Completions request.
    ``chat_response_to_responses(resp, *, model)``
        Non-streaming Chat Completions response -> Responses object.
    ``ChatToResponsesStream(model=...)``
        Streaming converter; ``feed(chunk)`` returns Responses SSE event strings and
        ``finish()`` emits ``response.completed``.

``anthropic_upstream.py`` / ``anthropic_upstream_answer.py``
    ``chat_request_to_anthropic(body, *, cache_ttl)``
        Chat Completions request (tools included) -> Anthropic Messages request.
    ``anthropic_response_to_chat(resp)`` / ``AnthropicToChatStream(include_usage=...)``
        Anthropic answer or SSE events (``tool_use`` included) -> chat response or chunks.

``responses_upstream.py`` / ``responses_upstream_answer.py``
    ``chat_request_to_responses(body)``
        Chat Completions request (tools included) -> Responses request.
    ``responses_response_to_chat(resp)`` / ``ResponsesToChatStream(include_usage=...)``
        Responses object or SSE events (function calls included) -> chat response or chunks.

``upstream.py``
    ``chat_to_upstream`` / ``upstream_to_chat`` / ``upstream_stream``
        The translator for a route's upstream protocol.

``errors.py``
    ``anthropic_error_envelope(status, code, message)``
        Upstream error -> Anthropic error envelope.
    ``openai_error_envelope(status, code, message)``
        Upstream error -> OpenAI error envelope, preserving ``cost_cap`` / ``token_cap``.
    ``anthropic_error_type(status, code)`` / ``openai_error_type(status, code)``
        The error type selected for a status and code.
"""

from __future__ import annotations

from .anthropic import ChatToAnthropicStream, anthropic_request_to_chat, chat_response_to_anthropic
from .anthropic_upstream import chat_request_to_anthropic
from .anthropic_upstream_answer import AnthropicToChatStream, anthropic_response_to_chat
from .errors import (
    BUDGET_CODES,
    anthropic_error_envelope,
    anthropic_error_type,
    openai_error_envelope,
    openai_error_type,
)
from .responses import ChatToResponsesStream, chat_response_to_responses, responses_request_to_chat
from .responses_upstream import chat_request_to_responses
from .responses_upstream_answer import ResponsesToChatStream, responses_response_to_chat

PUBLIC_FUNCTION_TABLE: dict[str, str] = {
    "anthropic_request_to_chat": "Anthropic Messages request -> Chat Completions request",
    "chat_response_to_anthropic": "Chat Completions response -> Anthropic message",
    "ChatToAnthropicStream": "Chat Completions chunks -> Anthropic SSE events",
    "responses_request_to_chat": "Responses request -> Chat Completions request",
    "chat_response_to_responses": "Chat Completions response -> Responses object",
    "ChatToResponsesStream": "Chat Completions chunks -> Responses SSE events",
    "chat_request_to_anthropic": "Chat Completions request -> Anthropic Messages request",
    "anthropic_response_to_chat": "Anthropic message -> Chat Completions response",
    "AnthropicToChatStream": "Anthropic SSE events -> Chat Completions chunks",
    "chat_request_to_responses": "Chat Completions request -> Responses request",
    "responses_response_to_chat": "Responses object -> Chat Completions response",
    "ResponsesToChatStream": "Responses SSE events -> Chat Completions chunks",
    "anthropic_error_envelope": "Upstream error -> Anthropic error envelope",
    "openai_error_envelope": "Upstream error -> OpenAI error envelope",
    "anthropic_error_type": "Upstream status/code -> Anthropic error type",
    "openai_error_type": "Upstream status/code -> OpenAI error type",
}

__all__ = [
    "BUDGET_CODES",
    "PUBLIC_FUNCTION_TABLE",
    "AnthropicToChatStream",
    "ChatToAnthropicStream",
    "ChatToResponsesStream",
    "ResponsesToChatStream",
    "anthropic_error_envelope",
    "anthropic_error_type",
    "anthropic_request_to_chat",
    "anthropic_response_to_chat",
    "chat_request_to_anthropic",
    "chat_request_to_responses",
    "chat_response_to_anthropic",
    "chat_response_to_responses",
    "openai_error_envelope",
    "openai_error_type",
    "responses_request_to_chat",
    "responses_response_to_chat",
]
