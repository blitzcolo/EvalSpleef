"""``providers.yaml``: provider instances, routes, egress proxies (TECH-DESIGN 14.2)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from evalspleef.spi.caps import OSFamily
from evalspleef.spi.sandbox import SandboxRole

from ._yaml import load_yaml_mapping
from .errors import ConfigError

__all__ = [
    "EgressProxyConfig",
    "EnvlinkConfig",
    "GatewayConfig",
    "HostdGatewayConfig",
    "ModelAccountConfig",
    "ProvidersFileConfig",
    "RouteEntry",
    "SandboxInstanceConfig",
    "load_providers",
]


def _secret_ref(value: str, what: str) -> str:
    if not value.startswith(("vault://", "env://", "file://")):
        raise ValueError(f"{what} must be a SecretRef string, got {value!r}")
    return value


class ModelAccountConfig(BaseModel):
    """A named account on a model adapter; several accounts may share one adapter."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter: str
    base_url: str | None = None
    api_key_ref: str | None = None
    params: dict[str, object] = Field(default_factory=dict)

    @field_validator("api_key_ref")
    @classmethod
    def _ref_scheme(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith(("vault://", "env://", "file://")):
            raise ValueError(f"api_key_ref must be a SecretRef string, got {value!r}")
        return value


class EnvlinkConfig(BaseModel):
    """The ``envlink`` section: relays, pinned roots and the token signing key (FR-SBX-12).

    ``signing_key_ref`` is a SecretRef the control plane resolves to a PKCS#8 PEM Ed25519 key;
    the key itself never appears in this file.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    relays: list[str] = Field(min_length=1)
    ca_file: str
    ca_file_backup: str | None = None
    signing_key_ref: str
    kid: str = "k1"
    agent_binaries: str
    grace_s: float = Field(default=600, gt=0)
    autostart: bool = False
    agent_dir: str = "/var/lib/envlink"
    windows_agent_dir: str = "C:\\ProgramData\\envlink"
    agent_user: str = "root"
    attach_timeout_s: float = Field(default=120, gt=0)

    @field_validator("relays")
    @classmethod
    def _relay_urls(cls, value: list[str]) -> list[str]:
        for url in value:
            if urlsplit(url).scheme != "wss" or not urlsplit(url).hostname:
                raise ValueError(f"envlink relay must be a wss URL with a host: {url!r}")
        return value

    @field_validator("signing_key_ref")
    @classmethod
    def _signing_ref_scheme(cls, value: str) -> str:
        if not value.startswith(("vault://", "env://", "file://")):
            raise ValueError(f"signing_key_ref must be a SecretRef string, got {value!r}")
        return value


class HostdGatewayConfig(BaseModel):
    """The ``hostd_gateway`` section: where dial-out hosts connect (TECH-DESIGN 7.5).

    ``spleef batch run`` serves it for the length of the run. ``ca_key_ref`` and the
    ``enrollment`` tokens (one-time, per host id, honoured until the host registered) are
    SecretRefs; ``server_names`` must contain the name each host's config dials.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    listen: str = "127.0.0.1"
    registration_port: int = Field(gt=0, lt=65536)
    gateway_port: int = Field(gt=0, lt=65536)
    server_names: list[str] = Field(default_factory=lambda: ["localhost", "127.0.0.1"])
    ca_cert_file: str
    ca_key_ref: str
    enrollment: dict[str, str] = Field(default_factory=dict)
    connect_timeout_s: float = Field(default=60.0, gt=0)
    """How long a run waits for its hosts to dial in before it plans without them."""

    @field_validator("ca_key_ref")
    @classmethod
    def _key_ref(cls, value: str) -> str:
        return _secret_ref(value, "ca_key_ref")

    @field_validator("enrollment")
    @classmethod
    def _token_refs(cls, value: dict[str, str]) -> dict[str, str]:
        for host_id, ref in value.items():
            _secret_ref(ref, f"enrollment.{host_id}")
        return value


class SandboxInstanceConfig(BaseModel):
    """One configured instance of a sandbox adapter (FR-ABS-02: multiple instances per adapter)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter: str
    config: dict[str, object] = Field(default_factory=dict)
    limits: dict[str, object] = Field(default_factory=dict)
    egress_proxy: str | None = None
    exec_channel: Literal["native", "relay"] = "native"
    """``relay`` routes exec/upload/download through envlink; the carrier keeps lifecycle."""
    agent_autostart: bool | None = None
    """Whether this instance's template already starts env-agent; default: the envlink section."""


class RouteWhen(BaseModel):
    """Route match condition; at least one key must be present."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    os: OSFamily | None = None
    role: SandboxRole | None = None

    @model_validator(mode="after")
    def _some_condition(self) -> RouteWhen:
        if self.os is None and self.role is None:
            raise ValueError("route 'when' must set os and/or role")
        return self

    def matches(self, *, os: OSFamily | None, role: SandboxRole | None) -> bool:
        """True when every condition the entry states equals the request."""
        if self.os is not None and self.os != os:
            return False
        return not (self.role is not None and self.role != role)


class RouteEntry(BaseModel):
    """An ordered route: the first entry whose ``when`` matches wins."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    when: RouteWhen
    prefer: list[str] = Field(min_length=1)

    @field_validator("prefer")
    @classmethod
    def _prefer_entries(cls, value: list[str]) -> list[str]:
        for entry in value:
            if not entry or entry.startswith("/") or entry.endswith("/"):
                raise ValueError(
                    f"route preference must be 'instance' or 'instance/adapter': {entry!r}"
                )
        return value


class EgressProxyConfig(BaseModel):
    """An egress allowlist proxy a sandbox may route through."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    public_ip: str | None = None


class GatewayConfig(BaseModel):
    """Gateway addresses; the public URL is required for in-sandbox shells."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    internal_url: str
    public_url: str | None = None


class ProvidersFileConfig(BaseModel):
    """Top level of ``providers.yaml``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_accounts: dict[str, ModelAccountConfig] = Field(default_factory=dict)
    sandbox_instances: dict[str, SandboxInstanceConfig] = Field(default_factory=dict)
    routes: list[RouteEntry] = Field(default_factory=list)
    egress_proxies: dict[str, EgressProxyConfig] = Field(default_factory=dict)
    gateway: GatewayConfig | None = None
    envlink: EnvlinkConfig | None = None
    hostd_gateway: HostdGatewayConfig | None = None

    def dial_out_hosts(self) -> dict[str, list[str]]:
        """Host id -> the ``remote`` instances that reach it through hostd-gateway."""
        hosts: dict[str, list[str]] = {}
        for name, instance in self.sandbox_instances.items():
            host_id = instance.config.get("host_id")
            if instance.adapter == "remote" and "address" not in instance.config and host_id:
                hosts.setdefault(str(host_id), []).append(name)
        return hosts

    @model_validator(mode="after")
    def _dial_out_needs_a_gateway(self) -> ProvidersFileConfig:
        hosts = self.dial_out_hosts()
        if hosts and self.hostd_gateway is None:
            names = sorted(name for names in hosts.values() for name in names)
            raise ValueError(
                f"remote instances {names} dial out to hostd-gateway (host_id) but the file "
                "has no top-level hostd_gateway section"
            )
        return self

    @model_validator(mode="after")
    def _relay_channel_is_configured(self) -> ProvidersFileConfig:
        relayed = [
            name
            for name, instance in self.sandbox_instances.items()
            if instance.exec_channel == "relay"
        ]
        if relayed and self.envlink is None:
            raise ValueError(
                f"sandbox instances {relayed} set exec_channel: relay but the file has no "
                "top-level envlink section"
            )
        return self


def load_providers(path: str | Path) -> ProvidersFileConfig:
    """Parse ``providers.yaml``; raises :class:`ConfigError` naming file and path."""
    file = str(path)
    document = load_yaml_mapping(path)
    try:
        return ProvidersFileConfig.model_validate(document)
    except Exception as exc:
        raise ConfigError.from_validation(file, exc) from exc
