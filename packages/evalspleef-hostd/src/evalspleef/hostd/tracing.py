"""OpenTelemetry spans for the Hostd gRPC service and its RemoteProvider client.

The daemon's server interceptor starts one server span per RPC, names it with the
full method path, records the gRPC status and extracts the W3C trace context the
RemoteProvider client interceptor injected, so a control-plane call and the hostd
handling it share one trace. The service decorators add the sandbox id when the
request carries one.

Calls over the dial-out tunnel get the same pair of spans: the tunnel stub starts the client
span and carries its context in the opening frame's metadata, the dispatcher starts the server
span under it, with the same method path and ``rpc.grpc.status_code`` attribute.

Runners are not involved here: hostd never sees model traffic, only sandbox RPCs.
"""

# mypy: disable-error-code="import-untyped,no-untyped-call"
from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping
from typing import Any

import grpc
from opentelemetry import propagate, trace
from opentelemetry.instrumentation.grpc import (
    aio_client_interceptors,
    aio_server_interceptor,
)
from opentelemetry.trace import Span, SpanKind, Status, StatusCode

from .wire import GATEWAY_METHODS

SERVICE_NAME = "spleef-hostd"
STATUS_ATTRIBUTE = "rpc.grpc.status_code"


def server_interceptor() -> grpc.aio.ServerInterceptor:
    """One server span per Hostd RPC (method, gRPC status); extracts trace context."""
    return aio_server_interceptor()


def channel_interceptors() -> list[grpc.aio.ClientInterceptor]:
    """Client spans for a RemoteProvider channel; injects traceparent into RPC metadata."""
    interceptors: list[grpc.aio.ClientInterceptor] = aio_client_interceptors()
    return interceptors


def _rpc_path(method: str) -> str:
    service = "HostGateway" if method in GATEWAY_METHODS else "Hostd"
    return f"/evalspleef.hostd.v1.{service}/{method}"


def _tracer() -> trace.Tracer:
    # Looked up per span: a module-level proxy would pin the first provider ever installed.
    return trace.get_tracer(__name__)


def finish_span(span: Span, status: grpc.StatusCode) -> None:
    span.set_attribute(STATUS_ATTRIBUTE, status.value[0])
    if status is not grpc.StatusCode.OK:
        span.set_status(Status(StatusCode.ERROR, status.name))
    span.end()


def tunnel_client_span(method: str) -> tuple[Span, dict[str, str]]:
    """A client span for one tunnel call and the trace context to send with it.

    Not made current: a streaming call spans many awaits of its consumer. End it with
    ``finish_span``.
    """
    span = _tracer().start_span(_rpc_path(method), kind=SpanKind.CLIENT)
    carrier: dict[str, str] = {}
    propagate.inject(carrier, context=trace.set_span_in_context(span))
    return span, carrier


@contextlib.contextmanager
def tunnel_server_span(method: str, carrier: Mapping[str, str]) -> Iterator[Span]:
    """The current server span for one tunnel call, a child of the caller's span."""
    with _tracer().start_as_current_span(
        _rpc_path(method),
        context=propagate.extract(dict(carrier)),
        kind=SpanKind.SERVER,
        end_on_exit=False,
    ) as span:
        yield span


def request_attributes(request: Any) -> dict[str, str]:
    """Span attributes for an RPC request: the sandbox id, when it names one."""
    sandbox_id = getattr(request, "sandbox_id", "")
    return {"sandbox_id": sandbox_id} if isinstance(sandbox_id, str) and sandbox_id else {}
