"""``RelayChannelProvider``: a carrier plus the envlink exec channel.

The carrier keeps create/destroy/snapshots; this wrapper mints the per-environment token,
injects it for the env-agent's eyes only, bootstraps the agent when the template does not
autostart it, and returns a :class:`RelaySandbox`.

Isolation (I8, TECH-DESIGN 7.8): no ``ENVLINK_*`` value ever enters ``SandboxSpec.env``,
because carrier env reaches every process in the sandbox, including the agent under test.
Credentials are uploaded as files (token mode 0600) into the agent directory; the bootstrap
start passes them in the environment of that single carrier exec, and env-agent builds command
environments from scratch. With an autostarting template the same files are the carrier's
injection channel and nothing is started here.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import tempfile
import time
import uuid
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from evalspleef.spi.caps import NetMode, OSFamily
from evalspleef.spi.environment import ExecutionEnvironment
from evalspleef.spi.errors import CapabilityNotSupported, PolicyNotEnforceable, SandboxCreateError
from evalspleef.spi.isolation import IsolationProfile
from evalspleef.spi.sandbox import (
    Sandbox,
    SandboxCapabilities,
    SandboxProvider,
    SandboxSpec,
    WritablePath,
)
from evalspleef.spi.secrets import SecretResolver

from . import tokens
from .client import ClientConfig, EnvlinkClient
from .errors import SessionLost
from .sandbox import RelaySandbox
from .settings import ChannelSettings, relay_policy

TOKEN_MARGIN_S = 300
SUPPORTED_OS = frozenset({OSFamily.LINUX, OSFamily.WINDOWS})
# The metadata reserve (16 MiB), the log budget (240 MiB) and the env-agent binary.
AGENT_DIR_MB = 320
AGENT_BINARY = "env-agent"
WINDOWS_SERVICE = "envlink-agent"


class RelayChannelProvider(SandboxProvider):
    """Wraps a carrier so its instances execute over envlink (``exec_channel: relay``)."""

    def __init__(
        self,
        *,
        instance: str,
        carrier: SandboxProvider,
        config: Mapping[str, Any],
        secrets: SecretResolver,
    ) -> None:
        super().__init__(instance, config, secrets)
        self._carrier = carrier
        self._settings = ChannelSettings.from_mapping(config)
        self.name = carrier.name

    @property
    def carrier(self) -> SandboxProvider:
        return self._carrier

    @property
    def settings(self) -> ChannelSettings:
        return self._settings

    def capabilities(self) -> SandboxCapabilities:
        caps = self._carrier.capabilities()
        net_modes = set(caps.net_modes)
        if "hostname" not in caps.allowlist_kinds or NetMode.DOCS_WHITELIST not in net_modes:
            net_modes.discard(NetMode.OFF)
        return replace(
            caps,
            streaming=False,
            stdin=False,
            read_only_upload=False,
            net_modes=frozenset(net_modes),
        )

    def isolation_profile(self) -> IsolationProfile:
        return self._carrier.isolation_profile()

    async def environment(self) -> ExecutionEnvironment:
        return await self._carrier.environment()

    async def preflight(self) -> dict[str, Any]:
        report = await self._carrier.preflight()
        await asyncio.to_thread(self._check_local_files)
        self.secrets.resolve(self._settings.signing_key_ref)
        return {
            **report,
            "exec_channel": "relay",
            "envlink_relays": list(self._settings.relays),
            "envlink_autostart": self._settings.autostart,
        }

    def _check_local_files(self) -> None:
        for ca_file in self._settings.ca_files:
            if not Path(ca_file).is_file():
                raise SandboxCreateError(f"envlink pinned CA file not found: {ca_file}")
        if not self._settings.autostart and not self._settings.agent_binaries.is_dir():
            raise SandboxCreateError(
                f"envlink agent_binaries directory not found: {self._settings.agent_binaries}"
            )

    async def create(self, spec: SandboxSpec) -> Sandbox:
        _check_os(spec)
        carrier = await self._carrier.create(self._carrier_spec(spec))
        try:
            return await self._open_channel(carrier)
        except BaseException:
            await carrier.destroy()
            raise

    def _carrier_spec(self, spec: SandboxSpec) -> SandboxSpec:
        """The carrier's spec: the relay reachable, and room for env-agent when it is uploaded."""
        settings = self._settings
        caps = self._carrier.capabilities()
        writable = spec.writable_paths
        # A read-only root filesystem leaves no place for the agent's binary, credentials and
        # state directory unless the carrier mounts agent_dir for it.
        uploaded = not settings.autostart and caps.writable_paths and spec.os == OSFamily.LINUX
        if uploaded and all(declared.path != settings.agent_dir for declared in writable):
            writable = (*writable, WritablePath(settings.agent_dir, AGENT_DIR_MB))
        return replace(
            spec,
            network=relay_policy(spec.network, settings.relay_hosts(), caps),
            writable_paths=writable,
        )

    async def _open_channel(self, carrier: Sandbox) -> Sandbox:
        settings = self._settings
        spec = carrier.spec
        env_id = f"env-{uuid.uuid4().hex}"
        lifetime = min(spec.max_lifetime_s + TOKEN_MARGIN_S, tokens.MAX_LIFETIME_S)
        key = tokens.load_private_key(self.secrets.resolve(settings.signing_key_ref))
        now = int(time.time())
        env_token = tokens.sign(
            tokens.env_claims(kid=settings.kid, env_id=env_id, iat=now, lifetime_s=lifetime), key
        )
        client_token = tokens.sign(
            tokens.client_claims(kid=settings.kid, env_ids=[env_id], iat=now, lifetime_s=lifetime),
            key,
        )
        await self._install(carrier, env_id, env_token)
        client = EnvlinkClient(
            ClientConfig(
                env_id=env_id,
                session_id=f"s-{uuid.uuid4().hex}",
                token=client_token,
                relays=settings.relays,
                ca_files=settings.ca_files,
                grace_s=settings.grace_s,
                attach_timeout_s=settings.attach_timeout_s,
            )
        )
        try:
            await client.attach()
        except SessionLost as exc:
            await client.close()
            raise SandboxCreateError(
                f"envlink could not attach to {env_id}: {exc.message}"
            ) from exc
        return RelaySandbox(carrier, client)

    async def _install(self, carrier: Sandbox, env_id: str, token: str) -> None:
        """Upload the credentials and, unless the template autostarts, the agent binary."""
        settings = self._settings
        spec = carrier.spec
        windows = spec.os == OSFamily.WINDOWS
        # A root-owned read-only tree keeps the 0600 token readable by env-agent (root) and out of
        # reach of the agent under test, also on carriers that drop CAP_DAC_OVERRIDE. On Windows
        # `service install` puts a SYSTEM/Administrators-only DACL on the files before the run-as
        # account exists, so no untrusted process can read them in between.
        if (
            not settings.autostart
            and not windows
            and not self._carrier.capabilities().read_only_upload
        ):
            raise PolicyNotEnforceable(
                "exec_channel=relay bootstraps env-agent only on carriers with read_only_upload; "
                "otherwise the agent under test could read the envlink token"
            )
        with tempfile.TemporaryDirectory(prefix="evalspleef-envlink-") as staging:
            root = Path(staging)
            binary = await asyncio.to_thread(self._stage, root, spec, env_id, token)
            await carrier.upload(
                root,
                str(settings.agent_path(spec.os)),
                read_only=not settings.autostart and not windows,
            )
        if settings.autostart:
            return
        env = settings.agent_env(env_id, spec.run_as_user, spec.os)
        if windows:
            await _run(
                carrier,
                [
                    binary,
                    "account",
                    "ensure",
                    "--name",
                    env["ENVLINK_RUN_AS"],
                    "--password-file",
                    env["ENVLINK_RUN_AS_PASSWORD_FILE"],
                ],
                what="creating the run-as account",
            )
            await _run(
                carrier,
                [binary, "service", "install", *_service_flags(env)],
                what="installing the env-agent service",
            )
            return
        await _run(
            carrier,
            [
                "sh",
                "-c",
                f"nohup {shlex.quote(binary)} "
                f">> {shlex.quote(settings.agent_dir + '/env-agent.log')} 2>&1 < /dev/null &",
            ],
            what="starting env-agent",
            env=env,
            user=settings.agent_user,
        )

    def _stage(self, root: Path, spec: SandboxSpec, env_id: str, token: str) -> str:
        """Write the agent's credential directory locally, off the event loop."""
        settings = self._settings
        _write_secret(root / "token", token)
        _write_secret(
            root / "ca.pem",
            "".join(Path(ca).read_text(encoding="utf-8") for ca in settings.ca_files),
        )
        env = settings.agent_env(env_id, spec.run_as_user, spec.os)
        lines = [f"{key}={value}" for key, value in env.items()]
        (root / "envlink.env").write_text("\n".join(lines) + "\n", encoding="utf-8")
        name = AGENT_BINARY + (".exe" if spec.os == OSFamily.WINDOWS else "")
        if not settings.autostart:
            source = settings.agent_binaries / f"{spec.os}-{spec.arch}" / name
            if not source.is_file():
                raise CapabilityNotSupported(
                    f"no env-agent binary for {spec.os}/{spec.arch}: {source}"
                )
            (root / name).write_bytes(source.read_bytes())
            (root / name).chmod(0o755)
        return str(settings.agent_path(spec.os, name))

    async def create_from_snapshot(self, snapshot_id: str, spec: SandboxSpec) -> Sandbox:
        # A snapshot only speeds up a template: the channel is established on a fresh instance.
        _check_os(spec)
        carrier = await self._carrier.create_from_snapshot(snapshot_id, self._carrier_spec(spec))
        try:
            return await self._open_channel(carrier)
        except BaseException:
            await carrier.destroy()
            raise

    async def list(self, labels: Mapping[str, str]) -> list[dict[str, Any]]:
        return await self._carrier.list(labels)

    async def reap(self, labels: Mapping[str, str], older_than_s: int) -> int:
        return await self._carrier.reap(labels, older_than_s)


def _write_secret(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o600)


def _check_os(spec: SandboxSpec) -> None:
    if spec.os not in SUPPORTED_OS:
        raise CapabilityNotSupported(f"envlink has no env-agent for {spec.os} guests")


def _service_flags(env: Mapping[str, str]) -> list[str]:
    """The Windows service's configuration, the same values a POSIX agent reads from its env."""
    flags = [
        "-name",
        WINDOWS_SERVICE,
        "-relays",
        env["ENVLINK_RELAYS"],
        "-ca",
        env["ENVLINK_CA_FILE"],
        "-env-id",
        env["ENVLINK_ENV_ID"],
        "-state",
        env["ENVLINK_STATE_DIR"],
        "-token-file",
        env["ENVLINK_TOKEN_FILE"],
    ]
    if env.get("ENVLINK_RUN_AS"):
        flags += [
            "-run-as",
            env["ENVLINK_RUN_AS"],
            "-run-as-password-file",
            env["ENVLINK_RUN_AS_PASSWORD_FILE"],
        ]
    return flags


async def _run(
    carrier: Sandbox,
    argv: list[str],
    *,
    what: str,
    env: Mapping[str, str] | None = None,
    user: str | None = None,
) -> None:
    result = await carrier.exec(argv, env=env, user=user, timeout_s=120)
    if result.exit_code != 0:
        raise SandboxCreateError(
            f"{what} failed with exit code {result.exit_code}: "
            f"{result.stderr.decode(errors='replace')[:2000]}"
        )
