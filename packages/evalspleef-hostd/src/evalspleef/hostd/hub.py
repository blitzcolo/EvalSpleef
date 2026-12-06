"""Control-plane side of the dial-out tunnels: which hosts are connected, on which loop."""

from __future__ import annotations

import asyncio
import concurrent.futures
from collections.abc import Coroutine
from typing import Any, TypeVar

from .tunnel import TunnelEndpoint, TunnelUnavailable

T = TypeVar("T")


class TunnelHub:
    """The live tunnel of every connected host, on the control plane's gateway loop.

    Callers on other threads or loops (the RemoteProvider) run their calls on that loop through
    ``submit``: a tunnel's queues belong to the loop that serves its stream.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, TunnelEndpoint] = {}
        self._waiters: dict[str, list[asyncio.Future[None]]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def submit(self, coroutine: Coroutine[Any, Any, T]) -> concurrent.futures.Future[T]:
        if self._loop is None or self._loop.is_closed():
            coroutine.close()
            raise TunnelUnavailable("hostd-gateway is not running")
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop)

    def attach(self, host_id: str, endpoint: TunnelEndpoint) -> None:
        """Make ``endpoint`` the host's tunnel; a previous one (a stale connection) is closed."""
        previous = self._sessions.get(host_id)
        self._sessions[host_id] = endpoint
        if previous is not None:
            previous.close(f"host {host_id} reconnected; the previous tunnel was replaced")
        for waiter in self._waiters.pop(host_id, []):
            if not waiter.done():
                waiter.set_result(None)

    def detach(self, host_id: str, endpoint: TunnelEndpoint) -> None:
        if self._sessions.get(host_id) is endpoint:
            del self._sessions[host_id]

    def drop(self, host_id: str, reason: str) -> None:
        """Close the host's tunnel: its calls in flight fail at once and the daemon reconnects."""
        endpoint = self._sessions.pop(host_id, None)
        if endpoint is not None:
            endpoint.close(reason)

    def connected(self, host_id: str) -> bool:
        endpoint = self._sessions.get(host_id)
        return endpoint is not None and not endpoint.closed

    def session(self, host_id: str) -> TunnelEndpoint:
        endpoint = self._sessions.get(host_id)
        if endpoint is None or endpoint.closed:
            raise TunnelUnavailable(f"host {host_id} has no live tunnel to the control plane")
        return endpoint

    async def wait_connected(self, host_id: str) -> None:
        """Return once the host has a live tunnel (now, or when it next connects)."""
        if self.connected(host_id):
            return
        waiter = asyncio.get_running_loop().create_future()
        self._waiters.setdefault(host_id, []).append(waiter)
        await waiter


_PUBLISHED: dict[str, TunnelHub] = {}
DEFAULT_HUB = "default"


def publish_hub(name: str, hub: TunnelHub) -> None:
    """Make a running gateway's hub findable by RemoteProviders built from configuration."""
    _PUBLISHED[name] = hub


def withdraw_hub(name: str, hub: TunnelHub) -> None:
    if _PUBLISHED.get(name) is hub:
        del _PUBLISHED[name]


def published_hub(name: str) -> TunnelHub:
    hub = _PUBLISHED.get(name)
    if hub is None:
        raise TunnelUnavailable(f"no hostd-gateway named {name!r} runs in this process")
    return hub
