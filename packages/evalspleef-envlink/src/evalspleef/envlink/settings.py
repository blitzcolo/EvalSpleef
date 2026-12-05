"""Channel configuration and the network policy the relay channel needs (TECH-DESIGN 7.8)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlsplit

from evalspleef.spi.caps import NetMode, OSFamily
from evalspleef.spi.errors import PolicyNotEnforceable
from evalspleef.spi.sandbox import NetworkPolicy, SandboxCapabilities


@dataclass(frozen=True)
class ChannelSettings:
    relays: tuple[str, ...]
    ca_files: tuple[str, ...]
    signing_key_ref: str
    kid: str
    agent_binaries: Path
    grace_s: float = 600.0
    autostart: bool = False
    agent_dir: str = "/var/lib/envlink"
    agent_user: str = "root"
    attach_timeout_s: float = 120.0
    windows_agent_dir: str = "C:\\ProgramData\\envlink"

    @classmethod
    def from_mapping(cls, config: Mapping[str, Any]) -> ChannelSettings:
        ca_files = [str(config["ca_file"])]
        backup = config.get("ca_file_backup")
        if backup:
            ca_files.append(str(backup))
        settings = cls(
            relays=tuple(str(url).rstrip("/") for url in config["relays"]),
            ca_files=tuple(ca_files),
            signing_key_ref=str(config["signing_key_ref"]),
            kid=str(config.get("kid", "k1")),
            agent_binaries=Path(str(config.get("agent_binaries", "."))),
            grace_s=float(config.get("grace_s", 600)),
            autostart=bool(config.get("autostart", False)),
            agent_dir=str(config.get("agent_dir", "/var/lib/envlink")),
            agent_user=str(config.get("agent_user", "root")),
            attach_timeout_s=float(config.get("attach_timeout_s", 120)),
            windows_agent_dir=str(config.get("windows_agent_dir", "C:\\ProgramData\\envlink")),
        )
        if not settings.relays:
            raise ValueError("envlink.relays must list at least one wss URL")
        for url in settings.relays:
            if urlsplit(url).scheme != "wss" or not urlsplit(url).hostname:
                raise ValueError(f"envlink relay must be a wss URL, got {url!r}")
        return settings

    def relay_hosts(self) -> tuple[str, ...]:
        return tuple(host for url in self.relays if (host := urlsplit(url).hostname) is not None)

    def agent_path(self, os: OSFamily, *parts: str) -> PurePath:
        """A path under the env-agent directory of a guest running ``os``."""
        if os == OSFamily.WINDOWS:
            return PureWindowsPath(self.windows_agent_dir, *parts)
        return PurePosixPath(self.agent_dir, *parts)

    def agent_env(self, env_id: str, run_as: str, os: OSFamily = OSFamily.LINUX) -> dict[str, str]:
        """The env-agent's own settings, never a sandbox-wide variable.

        ``run_as`` is the account user commands run as, so the agent under test never runs
        as env-agent's privileged account. A Windows guest switches accounts with a password,
        which env-agent creates and keeps in a file only SYSTEM and Administrators can read.
        """
        env = {
            "ENVLINK_RUN_AS": run_as,
            "ENVLINK_ENV_ID": env_id,
            "ENVLINK_RELAYS": ",".join(self.relays),
            "ENVLINK_CA_FILE": str(self.agent_path(os, "ca.pem")),
            "ENVLINK_TOKEN_FILE": str(self.agent_path(os, "token")),
            "ENVLINK_STATE_DIR": str(self.agent_path(os, "state")),
        }
        if os == OSFamily.WINDOWS:
            env["ENVLINK_RUN_AS_PASSWORD_FILE"] = str(self.agent_path(os, "run-as.password"))
        return env


def relay_policy(
    network: NetworkPolicy, hosts: tuple[str, ...], caps: SandboxCapabilities
) -> NetworkPolicy:
    """Add the relay hosts the way control adds the gateway host (FR-SBX-12, TECH-DESIGN 7.8).

    An OFF sandbox must still reach its relay and nothing else, so it becomes a whitelist of
    the relay hosts alone (break-nat_v4: the outbound whitelist admits only the relay). A
    carrier that cannot enforce a hostname whitelist refuses creation.
    """
    if network.mode == NetMode.FULL:
        return network
    if network.mode == NetMode.OFF:
        if "hostname" not in caps.allowlist_kinds or NetMode.DOCS_WHITELIST not in caps.net_modes:
            raise PolicyNotEnforceable(
                "exec_channel=relay needs the relay reachable from an OFF sandbox; the carrier "
                "cannot enforce a hostname whitelist"
            )
        return replace(network, mode=NetMode.DOCS_WHITELIST, allow_hosts=tuple(hosts))
    allow = tuple(dict.fromkeys([*network.allow_hosts, *hosts]))
    return replace(network, allow_hosts=allow)
