"""hostd-gateway embedded in the control-plane process that runs trials (TECH-DESIGN 7.5).

``spleef batch run`` hosts the gateway its dial-out hosts connect to and stops it at the end; a
host that dials while no such process runs finds nothing and retries with its backoff. The
gateway runs on a private event-loop thread: a RemoteProvider answers the SPI's synchronous
``capabilities()`` by blocking its caller for one tunnel round trip, which would deadlock a
gateway that shared the caller's loop. The registry is persisted through the caller's
``HostLedger``, whose coroutines run on the caller's loop (where its database lives).
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Collection, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from evalspleef.spi.secrets import SecretResolver

from .gateway import HostGateway, HostLedger, KnownHost
from .hosts import HostMode, HostRegistry
from .hub import DEFAULT_HUB
from .security import CertificateAuthority, RegistrationTokens

T = TypeVar("T")

logger = logging.getLogger(__name__)

LEDGER_TIMEOUT_S = 30.0
"""Bound on one ledger write (a store round trip) made from the gateway thread."""
STOP_GRACE_S = 2.0
SWEEP_INTERVAL_S = 5.0


@dataclass(frozen=True)
class EmbeddedGatewayConfig:
    """The ``hostd_gateway`` section of providers.yaml, with its secrets resolved."""

    listen: str
    registration_port: int
    gateway_port: int
    server_names: tuple[str, ...]
    ca_cert_pem: bytes
    ca_key_pem: bytes
    enrollment: Mapping[str, str]
    """host id -> one-time registration token, honoured only for hosts not registered yet."""
    name: str

    @classmethod
    def parse(cls, config: Mapping[str, Any], secrets: SecretResolver) -> EmbeddedGatewayConfig:
        enrollment: Mapping[str, Any] = config.get("enrollment") or {}
        return cls(
            listen=str(config.get("listen", "127.0.0.1")),
            registration_port=int(config["registration_port"]),
            gateway_port=int(config["gateway_port"]),
            server_names=tuple(
                str(name) for name in config.get("server_names", ("localhost", "127.0.0.1"))
            ),
            ca_cert_pem=Path(str(config["ca_cert_file"])).read_bytes(),
            ca_key_pem=secrets.resolve(str(config["ca_key_ref"])).encode(),
            enrollment={str(host): secrets.resolve(str(ref)) for host, ref in enrollment.items()},
            name=str(config.get("name", DEFAULT_HUB)),
        )


class _CallerLoopLedger:
    """The caller's ledger seen from the gateway thread: each call runs on the caller's loop."""

    def __init__(self, ledger: HostLedger, loop: asyncio.AbstractEventLoop) -> None:
        self._ledger = ledger
        self._loop = loop

    async def _call(self, coroutine: Coroutine[Any, Any, T]) -> T:
        future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        return await asyncio.wait_for(asyncio.wrap_future(future), LEDGER_TIMEOUT_S)

    async def known_hosts(self) -> Sequence[KnownHost]:
        return await self._call(self._ledger.known_hosts())

    async def registered(self, host_id: str, info: Mapping[str, Any], hostd_version: str) -> None:
        await self._call(self._ledger.registered(host_id, info, hostd_version))

    async def heartbeat(self, host_id: str, mode: HostMode) -> HostMode | None:
        return await self._call(self._ledger.heartbeat(host_id, mode))

    async def lost(self, host_id: str) -> None:
        await self._call(self._ledger.lost(host_id))


class EmbeddedGateway:
    """A hostd-gateway on its own thread, persisted through the caller's ledger."""

    def __init__(
        self,
        config: EmbeddedGatewayConfig,
        ledger: HostLedger,
        *,
        sweep_interval_s: float = SWEEP_INTERVAL_S,
    ) -> None:
        self._config = config
        self._ledger = ledger
        self._sweep_interval_s = sweep_interval_s
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._loop.run_forever, name="hostd-gateway", daemon=True
        )
        self._gateway: HostGateway | None = None
        self._monitor: asyncio.Task[None] | None = None

    @property
    def gateway(self) -> HostGateway:
        if self._gateway is None:
            raise RuntimeError("the embedded hostd-gateway is not running")
        return self._gateway

    async def _run(self, coroutine: Coroutine[Any, Any, T]) -> T:
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coroutine, self._loop))

    async def start(self) -> None:
        """Listen once the registry holds every host registered before."""
        self._thread.start()
        ledger = _CallerLoopLedger(self._ledger, asyncio.get_running_loop())
        await self._run(self._start(ledger))

    async def _start(self, ledger: HostLedger) -> None:
        config = self._config
        registry = HostRegistry()
        tokens = RegistrationTokens()
        gateway = HostGateway(
            CertificateAuthority.load(config.ca_cert_pem, config.ca_key_pem),
            registry,
            tokens,
            server_names=config.server_names,
            name=config.name,
            ledger=ledger,
        )
        await gateway.restore()
        for host_id, token in config.enrollment.items():
            if not registry.knows(host_id):
                tokens.admit(token, host_id)
        await gateway.start(
            config.listen,
            registration_port=config.registration_port,
            gateway_port=config.gateway_port,
        )
        self._gateway = gateway
        self._monitor = asyncio.create_task(gateway.monitor(self._sweep_interval_s))
        self._monitor.add_done_callback(_report_monitor_failure)

    async def wait_connected(self, host_ids: Collection[str], timeout_s: float) -> list[str]:
        """Wait up to ``timeout_s`` for every host's tunnel; the hosts still missing then."""
        return await self._run(self._wait_connected(host_ids, timeout_s))

    async def _wait_connected(self, host_ids: Collection[str], timeout_s: float) -> list[str]:
        hub = self.gateway.tunnels
        waits = {
            host_id: asyncio.ensure_future(hub.wait_connected(host_id)) for host_id in host_ids
        }
        if waits:
            await asyncio.wait(waits.values(), timeout=timeout_s)
        for waiter in waits.values():
            waiter.cancel()
        return sorted(host_id for host_id in host_ids if not hub.connected(host_id))

    async def stop(self) -> None:
        """Stop listening and the loss sweep; a sweep that failed raises its error here."""
        try:
            if self._gateway is not None:
                await self._run(self._stop())
        finally:
            if self._thread.is_alive():
                self._loop.call_soon_threadsafe(self._loop.stop)
                await asyncio.to_thread(self._thread.join, 10)
            self._loop.close()

    async def _stop(self) -> None:
        monitor, self._monitor = self._monitor, None
        gateway, self._gateway = self._gateway, None
        if monitor is not None:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        if gateway is not None:
            await gateway.stop(STOP_GRACE_S)
        error = monitor.exception() if monitor is not None and not monitor.cancelled() else None
        if error is not None:
            raise error


def _report_monitor_failure(task: asyncio.Task[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.error(
            "the hostd-gateway loss sweep stopped; lost hosts go unnoticed until restart",
            exc_info=task.exception(),
        )
