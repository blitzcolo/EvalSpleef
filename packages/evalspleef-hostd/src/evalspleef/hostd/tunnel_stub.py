"""A stub with the generated Hostd/HostGateway stubs' call shapes, routed through a tunnel.

RemoteProvider and the daemon call it exactly as they call a gRPC stub: unary methods are awaited,
``Exec`` and ``Download`` are iterated, ``Upload`` takes an async iterator of messages.
"""

# mypy: disable-error-code="import-untyped"
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import grpc

from evalspleef.spi.errors import SpleefError

from . import tracing
from .rpcerrors import status_for
from .tunnel import TunnelCall, TunnelEndpoint, TunnelUnavailable
from .wire import RPC_RESPONSES, SERVER_STREAMING, UPLOAD_METHOD, UPLOAD_PART


def _deadline(budget_s: float | None) -> float | None:
    return None if budget_s is None else asyncio.get_running_loop().time() + budget_s


def _status(error: BaseException | None) -> grpc.StatusCode:
    if error is None:
        return grpc.StatusCode.OK
    if isinstance(error, GeneratorExit | asyncio.CancelledError):
        return grpc.StatusCode.CANCELLED
    if isinstance(error, SpleefError):
        return status_for(error)
    return grpc.StatusCode.UNAVAILABLE


class TunnelStub:
    def __init__(self, session: Callable[[], TunnelEndpoint]) -> None:
        self._session = session

    def __getattr__(self, method: str) -> Any:
        if method not in RPC_RESPONSES:
            raise AttributeError(method)
        if method in SERVER_STREAMING:

            def stream(request: Any, *, timeout: float | None = None) -> AsyncIterator[Any]:
                return self._stream(method, request, timeout)

            return stream
        if method == UPLOAD_METHOD:

            def upload(
                requests: AsyncIterator[Any], *, timeout: float | None = None
            ) -> Awaitable[Any]:
                return self._upload(requests, timeout)

            return upload

        def unary(
            request: Any, *, timeout: float | None = None, wait_for_ready: bool | None = None
        ) -> Awaitable[Any]:
            del wait_for_ready  # a tunnel call never waits for a reconnect: it fails fast
            return self._unary(method, request, timeout)

        return unary

    def _open(self, method: str, payload: bytes, *, end: bool) -> tuple[TunnelCall, Any]:
        span, carrier = tracing.tunnel_client_span(method)
        try:
            return self._session().open(method, payload, end=end, metadata=carrier), span
        except BaseException as exc:
            tracing.finish_span(span, _status(exc))
            raise

    async def _unary(self, method: str, request: Any, budget_s: float | None) -> Any:
        call, span = self._open(method, request.SerializeToString(), end=True)
        error: BaseException | None = None
        try:
            frame = await call.next(_deadline(budget_s))
            if not frame.end:
                raise TunnelUnavailable(f"unary {method} was answered with a stream")
            return RPC_RESPONSES[method].FromString(frame.payload)
        except BaseException as exc:
            error = exc
            raise
        finally:
            call.close()
            tracing.finish_span(span, _status(error))

    async def _stream(
        self, method: str, request: Any, budget_s: float | None
    ) -> AsyncIterator[Any]:
        call, span = self._open(method, request.SerializeToString(), end=True)
        deadline = _deadline(budget_s)
        error: BaseException | None = None
        try:
            while not (frame := await call.next(deadline)).end:
                yield RPC_RESPONSES[method].FromString(frame.payload)
        except BaseException as exc:
            error = exc
            raise
        finally:
            call.close()
            tracing.finish_span(span, _status(error))

    async def _upload(self, requests: AsyncIterator[Any], budget_s: float | None) -> Any:
        call, span = self._open(UPLOAD_METHOD, b"", end=False)
        error: BaseException | None = None
        try:
            async with asyncio.timeout(budget_s):
                async for message in requests:
                    if call.answered:
                        break  # the peer already failed the upload; its error is next
                    await call.send(UPLOAD_PART, message.SerializeToString())
                else:
                    await call.send(UPLOAD_PART, b"", end=True)
                frame = await call.next(None)
            if not frame.end:
                raise TunnelUnavailable("upload was answered with a stream")
            return RPC_RESPONSES[UPLOAD_METHOD].FromString(frame.payload)
        except TimeoutError:
            error = TunnelUnavailable("tunnel upload deadline exceeded")
            raise error from None
        except BaseException as exc:
            error = exc
            raise
        finally:
            call.close()
            tracing.finish_span(span, _status(error))
