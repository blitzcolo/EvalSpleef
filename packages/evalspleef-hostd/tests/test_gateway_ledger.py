"""hostd-gateway with a persisted registry: restore, ledger writes, loss sweep, drain forward."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio

from evalspleef.hostd.daemon import (
    ControlLink,
    DaemonConfig,
    GatewayUnreachable,
    HostDaemon,
    _register_when_reachable,
)
from evalspleef.hostd.dialout import Backoff
from evalspleef.hostd.embedded import EmbeddedGateway, EmbeddedGatewayConfig
from evalspleef.hostd.gateway import HostGateway, KnownHost
from evalspleef.hostd.hosts import HostMode, HostRegistry
from evalspleef.hostd.loopback import LOOPBACK, TEST_BACKOFF, free_port
from evalspleef.hostd.security import CertificateAuthority, RegistrationTokens
from evalspleef.testing.clock import FakeClock
from evalspleef.testing.mock_sandbox import MockSandboxProvider
from evalspleef.testing.secrets import DictSecretResolver

HOST = "mini-01"
CONNECT_S = 15.0


@dataclass
class RecordingLedger:
    """An in-memory store standing in for the control plane's host table."""

    hosts: dict[str, KnownHost] = field(default_factory=dict)
    modes: list[HostMode] = field(default_factory=list)
    lost_hosts: list[str] = field(default_factory=list)
    wanted: HostMode | None = None
    loops: set[asyncio.AbstractEventLoop] = field(default_factory=set)

    def _seen(self) -> None:
        self.loops.add(asyncio.get_running_loop())

    async def known_hosts(self) -> Sequence[KnownHost]:
        self._seen()
        return list(self.hosts.values())

    async def registered(self, host_id: str, info: Mapping[str, Any], hostd_version: str) -> None:
        self._seen()
        self.hosts[host_id] = KnownHost(host_id, dict(info), hostd_version, lost=False)

    async def heartbeat(self, host_id: str, mode: HostMode) -> HostMode | None:
        self._seen()
        self.modes.append(mode)
        return self.wanted

    async def lost(self, host_id: str) -> None:
        self._seen()
        self.lost_hosts.append(host_id)


@dataclass
class Plane:
    ca: CertificateAuthority
    ledger: RecordingLedger
    clock: FakeClock
    gateways: list[HostGateway] = field(default_factory=list)
    daemons: list[HostDaemon] = field(default_factory=list)

    async def gateway(self, *, registration_port: int = 0, gateway_port: int = 0) -> HostGateway:
        gateway = HostGateway(
            self.ca,
            HostRegistry(self.clock),
            RegistrationTokens(self.clock),
            clock=self.clock,
            ledger=self.ledger,
        )
        await gateway.restore()
        await gateway.start(
            LOOPBACK, registration_port=registration_port, gateway_port=gateway_port
        )
        self.gateways.append(gateway)
        return gateway

    async def dial_in(self, gateway: HostGateway) -> HostDaemon:
        daemon = HostDaemon(HOST)
        daemon.add_provider(
            "mock",
            MockSandboxProvider("mock", {}, DictSecretResolver({}), clock=FakeClock()),
            adapter="mock-sandbox",
        )
        link = ControlLink(
            registration_address=f"{LOOPBACK}:{gateway.registration_port}",
            gateway_address=f"{LOOPBACK}:{gateway.gateway_port}",
            ca_pem=self.ca.cert_pem,
        )
        await daemon.register(link, gateway.tokens.issue(HOST), service_names=())
        daemon.dial_out(TEST_BACKOFF)
        self.daemons.append(daemon)
        assert daemon.tunnel is not None
        # Both ends: the gateway attaches before the daemon reads its acceptance and beats.
        await asyncio.wait_for(
            asyncio.gather(gateway.tunnels.wait_connected(HOST), daemon.tunnel.wait_connected()),
            CONNECT_S,
        )
        return daemon


@pytest_asyncio.fixture
async def plane() -> AsyncIterator[Plane]:
    holder = Plane(CertificateAuthority.create(), RecordingLedger(), FakeClock())
    yield holder
    for daemon in holder.daemons:
        await daemon.close()
    for gateway in holder.gateways:
        await gateway.stop()


async def test_registration_and_heartbeats_reach_the_ledger(plane: Plane) -> None:
    gateway = await plane.gateway()
    await plane.dial_in(gateway)

    known = plane.ledger.hosts[HOST]
    assert [provider["name"] for provider in known.info["providers"]] == ["mock"]
    assert plane.ledger.modes and set(plane.ledger.modes) == {"active"}


async def test_a_new_gateway_restored_from_the_ledger_takes_back_a_registered_host(
    plane: Plane,
) -> None:
    first = await plane.gateway()
    await plane.dial_in(first)
    ports = {"registration_port": first.registration_port, "gateway_port": first.gateway_port}
    await first.stop()
    plane.gateways.remove(first)

    # A fresh process: empty in-memory registry, the same CA, ports and store.
    second = await plane.gateway(**ports)
    await asyncio.wait_for(second.tunnels.wait_connected(HOST), CONNECT_S)
    assert second.registry.state(HOST) == "active"


async def test_the_sweep_records_a_silent_host_lost_once_and_closes_its_tunnel(
    plane: Plane,
) -> None:
    gateway = await plane.gateway()
    await plane.dial_in(gateway)
    endpoint = gateway.tunnels.session(HOST)

    plane.clock.advance(61)
    assert await gateway.sweep_once() == [HOST]
    assert await gateway.sweep_once() == []

    assert plane.ledger.lost_hosts == [HOST]
    assert endpoint.closed


async def test_an_operator_drain_is_forwarded_to_the_daemon(
    plane: Plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = await plane.gateway()
    daemon = await plane.dial_in(gateway)
    drained = asyncio.Event()
    set_drain = daemon.set_drain

    def recording_set_drain(enabled: bool) -> HostMode:
        mode = set_drain(enabled)
        drained.set()
        return mode

    monkeypatch.setattr(daemon, "set_drain", recording_set_drain)
    plane.ledger.wanted = "draining"
    await daemon.heartbeat_once()
    await asyncio.wait_for(drained.wait(), CONNECT_S)
    await daemon.heartbeat_once()

    assert daemon.mode == "draining"
    assert plane.ledger.modes[-1] == "draining"


async def test_a_daemon_registers_once_a_gateway_listens(
    plane: Plane, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registration_port, gateway_port = free_port(), free_port()
    tokens = RegistrationTokens(plane.clock)
    token = tokens.issue(HOST)
    gateway = HostGateway(plane.ca, HostRegistry(plane.clock), tokens, ledger=plane.ledger)
    link = ControlLink(
        registration_address=f"{LOOPBACK}:{registration_port}",
        gateway_address=f"{LOOPBACK}:{gateway_port}",
        ca_pem=plane.ca.cert_pem,
    )
    config = DaemonConfig(
        host_id=HOST,
        transport="dial-out",
        listen=None,
        advertise=None,
        service_names=(),
        link=link,
        credentials_dir=tmp_path,
        registration_token_env="UNUSED",
        heartbeat_interval_s=15.0,
        ttl_guard_interval_s=5.0,
        allowed_clients=(),
        providers=(),
    )
    daemon = HostDaemon(HOST)
    refused = asyncio.Event()
    register = daemon.register

    async def recording_register(*args: Any, **kwargs: Any) -> Any:
        try:
            return await register(*args, **kwargs)
        except GatewayUnreachable:
            refused.set()
            raise

    monkeypatch.setattr(daemon, "register", recording_register)
    attempt = asyncio.create_task(
        _register_when_reachable(daemon, config, token, Backoff(initial_s=0.01, max_s=0.05))
    )
    await asyncio.wait_for(refused.wait(), CONNECT_S)
    await gateway.start(LOOPBACK, registration_port=registration_port, gateway_port=gateway_port)
    plane.gateways.append(gateway)

    credentials = await asyncio.wait_for(attempt, CONNECT_S)
    assert credentials.cert_pem
    assert HOST in plane.ledger.hosts


async def test_the_embedded_gateway_serves_from_its_thread_and_persists_on_the_callers_loop(
    tmp_path: Path,
) -> None:
    ca = CertificateAuthority.create()
    ca_file = tmp_path / "ca.pem"
    ca_file.write_bytes(ca.cert_pem)
    registration_port, gateway_port = free_port(), free_port()
    secrets = DictSecretResolver({"env://CA_KEY": ca.key_pem.decode(), "env://TOKEN": "t0k3n"})
    config = EmbeddedGatewayConfig.parse(
        {
            "registration_port": registration_port,
            "gateway_port": gateway_port,
            "ca_cert_file": str(ca_file),
            "ca_key_ref": "env://CA_KEY",
            "enrollment": {HOST: "env://TOKEN"},
        },
        secrets,
    )
    ledger = RecordingLedger()
    embedded = EmbeddedGateway(config, ledger)
    await embedded.start()
    daemon = HostDaemon(HOST)
    try:
        link = ControlLink(
            registration_address=f"{LOOPBACK}:{registration_port}",
            gateway_address=f"{LOOPBACK}:{gateway_port}",
            ca_pem=ca.cert_pem,
        )
        await daemon.register(link, "t0k3n", service_names=())
        daemon.dial_out(TEST_BACKOFF)

        assert await embedded.wait_connected([HOST], CONNECT_S) == []
        assert await embedded.wait_connected(["ghost"], 0.05) == ["ghost"]
        assert HOST in ledger.hosts
        assert ledger.loops == {asyncio.get_running_loop()}
    finally:
        await daemon.close()
        await embedded.stop()
