"""The registry wraps exec_channel: relay instances with the discovered channel provider.

The channel is discovered through the ``evalspleef.exec_channels`` entry-point group, exactly
like adapters, so the control plane never imports the envlink SDK statically.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, ClassVar

import pytest

from evalspleef.control.config.providers import ProvidersFileConfig
from evalspleef.control.providers import (
    EXEC_CHANNEL_GROUP,
    SANDBOX_PROVIDER_GROUP,
    ProviderNotFoundError,
    ProviderRegistry,
)
from evalspleef.control.telemetry.tracing import TracedSandboxProvider
from evalspleef.spi.caps import Arch, Isolation, NetMode, OSFamily
from evalspleef.spi.isolation import IsolationProfile
from evalspleef.spi.sandbox import Sandbox, SandboxCapabilities, SandboxProvider, SandboxSpec
from evalspleef.testing.secrets import DictSecretResolver

CAPS = SandboxCapabilities(
    os_families=frozenset({OSFamily.LINUX}),
    arches=frozenset({Arch.ARM64}),
    isolation=Isolation.L2,
    net_modes=frozenset({NetMode.FULL}),
    allowlist_kinds=frozenset(),
    dynamic_network_policy=False,
    streaming=True,
    stdin=True,
    snapshot="none",
    snapshot_fanout=False,
    pause_resume=False,
    gui="none",
    gpu=False,
    port_expose=False,
    host_mounts=False,
    enforces_limits=frozenset(),
    max_concurrency=None,
    max_lifetime_s=None,
    max_resources=None,
    typical_start_s=1.0,
    reset_cost_s=1.0,
)

ENVLINK: dict[str, Any] = {
    "relays": ["wss://relay-a.example"],
    "ca_file": "/etc/spleef/root.pem",
    "signing_key_ref": "vault://envlink/signing",
    "kid": "k1",
    "agent_binaries": "/usr/local/lib/envlink",
    "grace_s": 60,
}


class FakeCarrier(SandboxProvider):
    name = "fake-carrier"

    def capabilities(self) -> SandboxCapabilities:
        return CAPS

    def isolation_profile(self) -> IsolationProfile:
        return IsolationProfile(provider=self.name, declared_isolation=Isolation.L2)

    async def preflight(self) -> dict[str, Any]:
        return {}

    async def create(self, spec: SandboxSpec) -> Sandbox:
        raise NotImplementedError

    async def list(self, labels: Mapping[str, str]) -> list[dict[str, Any]]:
        return []

    async def reap(self, labels: Mapping[str, str], older_than_s: int) -> int:
        return 0


class FakeChannel(SandboxProvider):
    """Stands in for RelayChannelProvider: records the carrier and the merged envlink config."""

    name = "fake-channel"
    built: ClassVar[list[FakeChannel]] = []

    def __init__(
        self,
        *,
        instance: str,
        carrier: SandboxProvider,
        config: Mapping[str, Any],
        secrets: Any,
    ) -> None:
        super().__init__(instance, config, secrets)
        self.carrier = carrier
        self.received = dict(config)
        FakeChannel.built.append(self)

    def capabilities(self) -> SandboxCapabilities:
        return self.carrier.capabilities()

    def isolation_profile(self) -> IsolationProfile:
        return self.carrier.isolation_profile()

    async def preflight(self) -> dict[str, Any]:
        return await self.carrier.preflight()

    async def create(self, spec: SandboxSpec) -> Sandbox:
        return await self.carrier.create(spec)

    async def list(self, labels: Mapping[str, str]) -> list[dict[str, Any]]:
        return await self.carrier.list(labels)

    async def reap(self, labels: Mapping[str, str], older_than_s: int) -> int:
        return await self.carrier.reap(labels, older_than_s)


class FakeEntryPoint:
    def __init__(self, name: str, cls: type[Any]) -> None:
        self.name = name
        self._cls = cls

    def load(self) -> type[Any]:
        return self._cls


def source(channels: dict[str, type[Any]]):
    def entry_points(group: str) -> Iterable[FakeEntryPoint]:
        if group == SANDBOX_PROVIDER_GROUP:
            return [FakeEntryPoint("fake-carrier", FakeCarrier)]
        if group == EXEC_CHANNEL_GROUP:
            return [FakeEntryPoint(name, cls) for name, cls in channels.items()]
        return []

    return entry_points


def config() -> ProvidersFileConfig:
    return ProvidersFileConfig.model_validate(
        {
            "envlink": ENVLINK,
            "sandbox_instances": {
                "vm": {"adapter": "fake-carrier", "exec_channel": "relay"},
                "vm-autostart": {
                    "adapter": "fake-carrier",
                    "exec_channel": "relay",
                    "agent_autostart": True,
                },
                "docker": {"adapter": "fake-carrier"},
            },
        }
    )


def test_relay_instances_are_wrapped_and_native_ones_are_not() -> None:
    FakeChannel.built.clear()
    registry = ProviderRegistry(
        config(), DictSecretResolver(), entry_point_source=source({"relay": FakeChannel})
    )
    assert len(FakeChannel.built) == 2
    vm, autostart = FakeChannel.built
    assert isinstance(registry.sandbox_instance("vm"), TracedSandboxProvider)
    assert isinstance(vm.carrier, FakeCarrier)
    assert vm.received["relays"] == ["wss://relay-a.example"]
    assert vm.received["grace_s"] == 60
    assert vm.received["signing_key_ref"] == "vault://envlink/signing"
    assert vm.received["autostart"] is False
    assert autostart.received["autostart"] is True  # the per-instance template override
    assert registry.instance_config("docker").exec_channel == "native"
    assert registry.sandbox_instance("docker") is not None


def test_a_missing_channel_entry_point_is_a_clear_error() -> None:
    with pytest.raises(ProviderNotFoundError, match=EXEC_CHANNEL_GROUP):
        ProviderRegistry(config(), DictSecretResolver(), entry_point_source=source({}))
