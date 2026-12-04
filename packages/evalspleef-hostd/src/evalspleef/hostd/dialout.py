"""The daemon's side of the dial-out transport (TECH-DESIGN 7.5, PRD FR-SBX-10).

The daemon opens one mTLS stream to hostd-gateway and keeps it: control-plane calls arrive on it
and heartbeats leave on it, so the host opens no listening socket. When the stream breaks, the
daemon reconnects with capped exponential backoff and heartbeats as soon as the gateway accepts it.
The gateway is authenticated by the TLS handshake (our CA, the configured server name), exactly as
the heartbeat channel always was; calls arriving on the stream are therefore authorised as a whole.
"""

# mypy: disable-error-code="import-untyped"
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import grpc

from ._pb import hostd_pb2 as pb
from .stubs import gateway_stub
from .tunnel import TunnelContext, TunnelDispatcher, TunnelEndpoint, TunnelUnavailable, pump
from .wire import HOSTD_METHODS

if TYPE_CHECKING:
    from .daemon import HostDaemon

logger = logging.getLogger(__name__)

GATEWAY_IDENTITY = "hostd-gateway"
"""The peer a daemon's tunnel calls come from: the gateway its TLS handshake verified."""


@dataclass(frozen=True)
class Backoff:
    """Reconnect delays in wall-clock seconds, as gRPC's own channel backoff; never the daemon's
    injected clock, which governs TTLs and heartbeats and may be frozen in tests."""

    initial_s: float = 0.5
    max_s: float = 30.0

    def next(self, delay_s: float) -> float:
        return min(delay_s * 2, self.max_s)


class TunnelClient:
    """Keeps the daemon's tunnel to hostd-gateway up until cancelled."""

    def __init__(self, daemon: HostDaemon, service: Any, backoff: Backoff) -> None:
        self._daemon = daemon
        self._service = service
        self._backoff = backoff
        self._endpoint: TunnelEndpoint | None = None
        self._up = asyncio.Event()
        self.sessions = 0
        """Streams the gateway accepted so far."""

    async def wait_connected(self) -> None:
        """Return once a stream is up and its first heartbeat reached the registry."""
        await self._up.wait()

    def session(self) -> TunnelEndpoint:
        endpoint = self._endpoint
        if endpoint is None or endpoint.closed:
            raise TunnelUnavailable("no live tunnel to hostd-gateway")
        return endpoint

    async def run(self) -> None:
        delay = self._backoff.initial_s
        while True:
            accepted_before = self.sessions
            try:
                await self._connect_once()
            except (grpc.aio.AioRpcError, TunnelUnavailable) as exc:
                reason = exc.code().name if isinstance(exc, grpc.aio.AioRpcError) else str(exc)
                logger.warning("tunnel to hostd-gateway failed: %s", reason)
            else:
                logger.warning("tunnel to hostd-gateway closed")
            if self.sessions > accepted_before:
                delay = self._backoff.initial_s
            await asyncio.sleep(delay)
            delay = self._backoff.next(delay)

    async def _connect_once(self) -> None:
        address, credentials, options = self._daemon.dial_target()
        endpoint = TunnelEndpoint(self._daemon.host_id)
        endpoint.send(pb.TunnelFrame(hello=pb.TunnelHello(host_id=self._daemon.host_id)))
        dispatcher = TunnelDispatcher(
            self._service, endpoint, TunnelContext(GATEWAY_IDENTITY), HOSTD_METHODS
        )
        channel = grpc.aio.secure_channel(address, credentials, options=options)
        try:
            call = gateway_stub(channel).Tunnel(endpoint.outgoing())
            frames = call.__aiter__()
            try:
                accepted = await asyncio.wait_for(anext(frames), self._daemon.control_timeout_s)
            except (StopAsyncIteration, TimeoutError):
                raise TunnelUnavailable("hostd-gateway did not accept the tunnel") from None
            if accepted.hello.host_id != self._daemon.host_id:
                raise TunnelUnavailable("hostd-gateway answered the hello for another host")
            self._endpoint = endpoint
            self.sessions += 1
            logger.info("tunnel to hostd-gateway at %s is up", address)
            reader = asyncio.create_task(pump(frames, dispatcher))
            try:
                # Report state (and reclaimed sandboxes) at once rather than at the next beat.
                await self._daemon.heartbeat_once()
                self._up.set()
                await reader
            finally:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
        finally:
            if self._endpoint is endpoint:
                self._endpoint = None
                self._up.clear()
            await dispatcher.close()
            await channel.close()
