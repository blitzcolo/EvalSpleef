"""hostd-gateway in the process that runs trials (TECH-DESIGN 7.5, PRD FR-SBX-10).

``spleef batch run`` serves it while the run lasts when providers.yaml has a ``hostd_gateway``
section, and waits (bounded) for the dial-out hosts its ``remote`` instances name before it
builds the provider registry, which asks every instance for its isolation profile. The gateway
comes from the ``remote`` adapter's entry point, so the control plane never imports hostd; its
registry is persisted through ``HostInventory``. A host that dials while no run serves the
gateway finds nothing and retries with its own backoff.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from importlib.metadata import entry_points
from typing import Any, Protocol

from evalspleef.control.providers.registry import SANDBOX_PROVIDER_GROUP, ProviderNotFoundError
from evalspleef.control.store.hosts import HostInventory

from .context import AppContext

__all__ = ["serve_hostd_gateway"]


class _EmbeddedGateway(Protocol):
    async def start(self) -> None: ...

    async def wait_connected(self, host_ids: Collection[str], timeout_s: float) -> list[str]: ...

    async def stop(self) -> None: ...


def _gateway_factory() -> Callable[..., _EmbeddedGateway]:
    for entry in entry_points(group=SANDBOX_PROVIDER_GROUP, name="remote"):
        factory: Callable[..., _EmbeddedGateway] | None = getattr(
            entry.load(), "embedded_gateway", None
        )
        if factory is not None:
            return factory
    raise ProviderNotFoundError(
        "providers.yaml has a hostd_gateway section, but no installed 'remote' sandbox adapter "
        "(evalspleef-hostd) can serve one"
    )


@asynccontextmanager
async def serve_hostd_gateway(ctx: AppContext) -> AsyncIterator[list[str]]:
    """Serve hostd-gateway for the run; yields the dial-out hosts that did not connect in time."""
    config = ctx.providers_config()
    section = config.hostd_gateway
    if section is None:
        yield []
        return
    hosts = config.dial_out_hosts()
    inventory = HostInventory(
        ctx.hosts, ctx.events, now=time.time, actor="hostd-gateway", instances=hosts
    )
    config_for_gateway: dict[str, Any] = section.model_dump(exclude={"connect_timeout_s"})
    gateway = _gateway_factory()(config_for_gateway, ctx.secrets, inventory)
    await gateway.start()
    try:
        yield await gateway.wait_connected(sorted(hosts), section.connect_timeout_s)
    finally:
        await gateway.stop()
