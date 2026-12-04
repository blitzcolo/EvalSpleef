"""The dial-out tunnel: framing, request routing and dispatch on both ends (TECH-DESIGN 7.5).

A daemon keeps one bidirectional ``HostGateway.Tunnel`` stream open to hostd-gateway, and both
peers multiplex calls over it. Every frame names a request id. A frame with a method opens a call
on the receiving side (or, for ``UploadPart`` and ``Cancel``, continues one); a frame without a
method answers a call the receiving side opened. Ids carry the opener's prefix, so both peers can
open calls on one stream without colliding.

When the stream ends, every call still waiting on it fails at once with ``TunnelUnavailable``;
callers turn that into the same typed error a broken gRPC connection gives (``SandboxLost`` for
calls on a live sandbox).
"""

# mypy: disable-error-code="import-untyped,no-untyped-call"
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import AsyncIterator, Mapping
from typing import Any, NoReturn

import grpc
from google.protobuf.message import DecodeError

from evalspleef.spi.errors import SpleefError

from . import tracing
from ._pb import hostd_pb2 as pb
from .rpcerrors import ERROR_METADATA_KEY, error_from_wire, error_name, status_for
from .wire import RPC_REQUESTS, SERVER_STREAMING, UPLOAD_METHOD, UPLOAD_PART

logger = logging.getLogger(__name__)

CANCEL_METHOD = "Cancel"
HIGH_WATER_FRAMES = 8
"""Frames queued on one stream before paced senders wait: about 32 MiB of transfer chunks."""


class TunnelUnavailable(Exception):
    """The tunnel is absent, disconnected, timed out, or violated its routing contract."""


class _TunnelAbort(Exception):
    def __init__(self, name: str, message: str) -> None:
        super().__init__(message)
        self.name = name
        self.message = message


class TunnelContext:
    """The servicer context handlers see on a tunnel: the stream's peer and in-band aborts."""

    def __init__(self, peer_identity: str) -> None:
        self._peer_identity = peer_identity

    def auth_context(self) -> dict[str, list[bytes]]:
        return {"x509_common_name": [self._peer_identity.encode()]}

    async def abort(
        self, status: Any, details: str, metadata: tuple[tuple[str, str], ...]
    ) -> NoReturn:
        del status
        raise _TunnelAbort(dict(metadata).get(ERROR_METADATA_KEY, ""), details)


class TunnelCall:
    """One call this side opened: its answer frames arrive here in order."""

    def __init__(self, endpoint: TunnelEndpoint, request_id: str) -> None:
        self.request_id = request_id
        self._endpoint = endpoint
        self._answers: asyncio.Queue[pb.TunnelFrame | TunnelUnavailable] = asyncio.Queue()
        self._finished = False

    @property
    def answered(self) -> bool:
        """An answer (possibly an error) is waiting; an upload stops sending parts then."""
        return not self._answers.empty()

    def deliver(self, item: pb.TunnelFrame | TunnelUnavailable) -> None:
        self._answers.put_nowait(item)

    async def next(self, deadline: float | None) -> pb.TunnelFrame:
        """The next answer frame; a typed SPI error from the peer is raised as that error."""
        timeout = None
        if deadline is not None:
            timeout = max(0.0, deadline - asyncio.get_running_loop().time())
        try:
            item = await asyncio.wait_for(self._answers.get(), timeout)
        except TimeoutError:
            raise TunnelUnavailable("tunnel call deadline exceeded") from None
        if isinstance(item, TunnelUnavailable):
            self._finished = True
            raise item
        if item.HasField("error"):
            self._finished = True
            error = error_from_wire(item.error.name, item.error.message)
            if error is not None:
                raise error
            raise TunnelUnavailable(item.error.message or "tunnel call failed")
        if item.end:
            self._finished = True
        return item

    async def send(self, method: str, payload: bytes, *, end: bool = False) -> None:
        await self._endpoint.send_paced(
            pb.TunnelFrame(request_id=self.request_id, method=method, payload=payload, end=end)
        )

    def close(self) -> None:
        """Release the route; a call left unfinished is cancelled on the peer."""
        self._endpoint.release(self, cancel=not self._finished)


class TunnelEndpoint:
    """One stream's outbound queue and the routes of the calls opened on it."""

    def __init__(self, id_prefix: str) -> None:
        self._id_prefix = id_prefix
        self._outgoing: asyncio.Queue[pb.TunnelFrame | None] = asyncio.Queue()
        self._room = asyncio.Event()
        self._room.set()
        self._calls: dict[str, TunnelCall] = {}
        self.closed = False

    async def outgoing(self) -> AsyncIterator[pb.TunnelFrame]:
        """The frames to write on the stream, until the endpoint closes."""
        while (frame := await self._outgoing.get()) is not None:
            if self._outgoing.qsize() < HIGH_WATER_FRAMES:
                self._room.set()
            yield frame

    def send(self, frame: pb.TunnelFrame) -> None:
        if self.closed:
            raise TunnelUnavailable("host tunnel is disconnected")
        self._outgoing.put_nowait(frame)
        if self._outgoing.qsize() >= HIGH_WATER_FRAMES:
            self._room.clear()

    async def send_paced(self, frame: pb.TunnelFrame) -> None:
        """Send once the stream has room, so bulk transfers never buffer whole files."""
        while not self._room.is_set():
            await self._room.wait()
        self.send(frame)

    def open(
        self, method: str, payload: bytes, *, end: bool, metadata: Mapping[str, str]
    ) -> TunnelCall:
        call = TunnelCall(self, f"{self._id_prefix}:{uuid.uuid4().hex}")
        self.send(
            pb.TunnelFrame(
                request_id=call.request_id,
                method=method,
                payload=payload,
                end=end,
                metadata=dict(metadata),
            )
        )
        self._calls[call.request_id] = call
        return call

    def route(self, frame: pb.TunnelFrame) -> None:
        """Hand an answer frame to the call that opened its request id."""
        call = self._calls.get(frame.request_id)
        if call is None:
            # The caller gave up (deadline, cancellation) before the answer arrived.
            logger.debug("dropping an answer for finished request %s", frame.request_id)
            return
        call.deliver(frame)

    def release(self, call: TunnelCall, *, cancel: bool) -> None:
        if self._calls.pop(call.request_id, None) is not None and cancel and not self.closed:
            self.send(pb.TunnelFrame(request_id=call.request_id, method=CANCEL_METHOD, cancel=True))

    async def respond(self, request_id: str, payload: bytes, *, end: bool) -> None:
        await self.send_paced(pb.TunnelFrame(request_id=request_id, payload=payload, end=end))

    def fail(self, request_id: str, name: str, message: str) -> None:
        if self.closed:
            return  # nobody is left to tell
        self.send(
            pb.TunnelFrame(
                request_id=request_id, error=pb.TunnelError(name=name, message=message), end=True
            )
        )

    def close(self, reason: str = "host tunnel disconnected") -> None:
        """Fail every open call at once and end the outbound stream."""
        if self.closed:
            return
        self.closed = True
        calls = tuple(self._calls.values())
        self._calls.clear()
        for call in calls:
            call.deliver(TunnelUnavailable(reason))
        self._room.set()
        self._outgoing.put_nowait(None)


class TunnelDispatcher:
    """Run the calls the peer opens and frame their unary, streaming or upload answers."""

    def __init__(
        self,
        service: Any,
        endpoint: TunnelEndpoint,
        context: TunnelContext,
        methods: frozenset[str],
    ) -> None:
        self._service = service
        self._endpoint = endpoint
        self._context = context
        self._methods = methods
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._uploads: dict[str, asyncio.Queue[pb.UploadMessage | None]] = {}

    def accept(self, frame: pb.TunnelFrame) -> None:
        if not frame.method:
            self._endpoint.route(frame)
        elif frame.method == CANCEL_METHOD:
            task = self._tasks.pop(frame.request_id, None)
            if task is not None:
                task.cancel()
        elif frame.method == UPLOAD_PART:
            parts = self._uploads.get(frame.request_id)
            if parts is not None:  # parts of an upload that already failed are dropped
                parts.put_nowait(None if frame.end else pb.UploadMessage.FromString(frame.payload))
        elif frame.request_id in self._tasks:
            raise TunnelUnavailable(f"peer reused request id {frame.request_id!r}")
        elif frame.method not in self._methods:
            self._endpoint.fail(frame.request_id, "", f"unknown tunnel method {frame.method!r}")
        else:
            self._start(frame)

    def _start(self, frame: pb.TunnelFrame) -> None:
        request: Any
        if frame.method == UPLOAD_METHOD:
            parts: asyncio.Queue[pb.UploadMessage | None] = asyncio.Queue()
            self._uploads[frame.request_id] = parts
            request = _drain(parts)
        else:
            try:
                request = RPC_REQUESTS[frame.method].FromString(frame.payload)
            except DecodeError as exc:
                self._endpoint.fail(frame.request_id, "", f"malformed {frame.method}: {exc}")
                return
        handler = getattr(self._service, frame.method)
        self._tasks[frame.request_id] = asyncio.create_task(self._run(frame, handler, request))

    async def _run(self, frame: pb.TunnelFrame, handler: Any, request: Any) -> None:
        request_id, method = frame.request_id, frame.method
        with tracing.tunnel_server_span(method, frame.metadata) as span:
            status = grpc.StatusCode.UNKNOWN
            try:
                await self._answer(request_id, method, handler(request, self._context))
                status = grpc.StatusCode.OK
            except TunnelUnavailable:
                status = grpc.StatusCode.UNAVAILABLE  # the stream is gone; nobody to answer
            except asyncio.CancelledError:
                status = grpc.StatusCode.CANCELLED
                raise
            except _TunnelAbort as exc:
                typed = error_from_wire(exc.name, exc.message)
                if typed is not None:
                    status = status_for(typed)
                self._endpoint.fail(request_id, exc.name, exc.message)
            except SpleefError as exc:
                status = status_for(exc)
                self._endpoint.fail(request_id, error_name(exc), exc.message)
            except Exception as exc:  # the RPC boundary: answered like gRPC's own UNKNOWN status
                logger.exception("unhandled %s failure on the hostd tunnel", method)
                self._endpoint.fail(request_id, "", f"{type(exc).__name__}: {exc}")
            finally:
                tracing.finish_span(span, status)
                self._tasks.pop(request_id, None)
                self._uploads.pop(request_id, None)

    async def _answer(self, request_id: str, method: str, handled: Any) -> None:
        if method in SERVER_STREAMING:
            async for response in handled:
                await self._endpoint.respond(request_id, response.SerializeToString(), end=False)
            await self._endpoint.respond(request_id, b"", end=True)
        else:
            response = await handled
            await self._endpoint.respond(request_id, response.SerializeToString(), end=True)

    async def close(self) -> None:
        """Cancel the calls the peer opened and fail the calls this side opened."""
        self._endpoint.close()
        tasks = tuple(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _drain(parts: asyncio.Queue[pb.UploadMessage | None]) -> AsyncIterator[pb.UploadMessage]:
    while (part := await parts.get()) is not None:
        yield part


async def pump(frames: AsyncIterator[pb.TunnelFrame], dispatcher: TunnelDispatcher) -> None:
    """Feed every received frame to the dispatcher; the stream ending closes the tunnel."""
    try:
        async for frame in frames:
            dispatcher.accept(frame)
    finally:
        await dispatcher.close()
