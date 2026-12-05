"""RelaySandbox and RelayChannelProvider through the SPI, with the mock carrier.

The carrier is real (temp directory plus subprocesses); only the bootstrap exec is hooked so
the uploaded env-agent is replaced by the in-process fake, which then executes commands through
that same carrier sandbox. Everything the provider does — policy, credential staging, binary
upload, detached start, attach — runs for real.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from envlink_fakes_agent import FakeEnvAgent, Job

from evalspleef.envlink import RelayChannelProvider, RelaySandbox, relay_policy
from evalspleef.envlink.channel import _service_flags
from evalspleef.envlink.settings import ChannelSettings
from evalspleef.spi.caps import Arch, NetMode, OSFamily
from evalspleef.spi.errors import CapabilityNotSupported, PolicyNotEnforceable
from evalspleef.spi.sandbox import (
    ExecResult,
    NetworkPolicy,
    Resources,
    Sandbox,
    SandboxSpec,
    TemplateRef,
)
from evalspleef.testing.mock_sandbox import MockSandbox, MockSandboxProvider, default_capabilities
from evalspleef.testing.secrets import DictSecretResolver

TIMEOUT = 20.0
AGENT_DIR = "/var/lib/envlink"


class HookedCarrier(Sandbox):
    """Delegates to the mock sandbox; the detached env-agent start becomes the in-process fake."""

    def __init__(self, inner: MockSandbox, harness: Any) -> None:
        self._inner = inner
        self.harness = harness
        self.bootstrap_env: Mapping[str, str] | None = None
        self.id = inner.id
        self.spec = inner.spec

    async def exec(self, cmd: str | list[str], **kwargs: Any) -> ExecResult:
        if (
            isinstance(cmd, list)
            and len(cmd) == 3
            and cmd[0] == "sh"
            and "nohup" in cmd[2]
            and "env-agent" in cmd[2]
        ):
            self.bootstrap_env = dict(kwargs.get("env") or {})
            await self._start_agent()
            return ExecResult(exit_code=0, stdout=b"", stderr=b"", timed_out=False, duration_s=0.0)
        return await self._inner.exec(cmd, **kwargs)

    async def _start_agent(self) -> None:
        env = self.bootstrap_env or {}
        token = (self._inner.root / AGENT_DIR.lstrip("/") / "token").read_text()
        ca_file = self._inner.root / str(env["ENVLINK_CA_FILE"]).lstrip("/")
        inner = self._inner

        def map_guest_paths(command: Any) -> Any:
            # The mock carrier executes host subprocesses: only cwd is virtualised, so the
            # guest-absolute paths our channel puts in commands are mapped onto its root.
            if isinstance(command, list):
                return [map_guest_paths(part) for part in command]
            return re.sub(
                r"(?<![\w/])/(?:workspace|tmp|var)/[\w./-]*",
                lambda found: str(inner.root) + found.group(0),
                str(command),
            )

        async def run(job: Job) -> None:
            request = job.request
            result = await inner.exec(
                map_guest_paths(request.get("argv") or request.get("shell")),
                cwd=request.get("cwd"),
                env=request.get("env"),
                timeout_s=request.get("timeout_s"),
            )
            job.exit_code = result.exit_code
            job.out = result.stdout
            job.err = result.stderr
            job.duration_s = result.duration_s
            job.timed_out = result.timed_out

        agent = FakeEnvAgent(
            relay_url=str(env["ENVLINK_RELAYS"]).split(",")[0],
            ca_file=str(ca_file),
            token=token,
            env_id=str(env["ENVLINK_ENV_ID"]),
            root=inner.root,
            runner=run,
        )
        agent.start()
        self.harness.agents.append(agent)

    async def upload(self, local: Path, remote: str, *, read_only: bool = False) -> None:
        await self._inner.upload(local, remote, read_only=read_only)

    async def download(self, remote: str, local: Path, *, max_bytes: int | None = None) -> None:
        await self._inner.download(remote, local, max_bytes=max_bytes)

    async def destroy(self) -> None:
        await self._inner.destroy()


class HookedProvider(MockSandboxProvider):
    def __init__(self, *args: Any, harness: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.harness = harness
        self.carriers: list[HookedCarrier] = []

    async def create(self, spec: SandboxSpec) -> Sandbox:
        sandbox = await super().create(spec)
        assert isinstance(sandbox, MockSandbox)
        hooked = HookedCarrier(sandbox, self.harness)
        self.carriers.append(hooked)
        return hooked


def make_spec(network: NetworkPolicy) -> SandboxSpec:
    return SandboxSpec(
        trial_id="t-1",
        lease_id="l-1",
        role="agent",
        os=OSFamily.LINUX,
        arch=Arch.ARM64,
        template=TemplateRef(kind="oci", ref="img", digest="sha256:" + "0" * 64),
        resources=Resources(cpus=1, memory_mb=512, disk_mb=1024),
        network=network,
        run_as_user="agent",
        env={"LANG": "C.UTF-8"},
        max_lifetime_s=3600,
    )


def channel_config(harness: Any, binaries: Path) -> dict[str, Any]:
    return {
        "relays": [harness.relay.url],
        "ca_file": harness.tls.ca_file,
        "signing_key_ref": "vault://envlink/signing",
        "kid": "k1",
        "agent_binaries": str(binaries),
        "grace_s": 600,
        "agent_dir": AGENT_DIR,
    }


@pytest.fixture
def agent_binaries(tmp_path: Path) -> Path:
    directory = tmp_path / "binaries" / "linux-arm64"
    directory.mkdir(parents=True)
    (directory / "env-agent").write_bytes(b"#!/bin/sh\n")
    return tmp_path / "binaries"


@pytest.fixture
def provider(harness: Any, agent_binaries: Path, signing_key: Any) -> HookedProvider:
    from envlink_fakes_support import pem_of

    harness.carrier = HookedProvider(
        instance="mock-relay",
        config={},
        secrets=DictSecretResolver(),
        harness=harness,
    )
    harness.channel = RelayChannelProvider(
        instance="mock-relay",
        carrier=harness.carrier,
        config=channel_config(harness, agent_binaries),
        secrets=DictSecretResolver({"vault://envlink/signing": pem_of(signing_key)}),
    )
    return harness.carrier


async def test_bootstrap_exec_upload_download(
    provider: HookedProvider, harness: Any, tmp_path: Path
) -> None:
    channel: RelayChannelProvider = harness.channel
    sandbox = await asyncio.wait_for(
        channel.create(make_spec(NetworkPolicy(mode=NetMode.OFF))), TIMEOUT
    )
    assert isinstance(sandbox, RelaySandbox)
    carrier = provider.carriers[0]

    # I8: nothing envlink-related is in the sandbox-wide environment of the created instance.
    assert not [key for key in carrier.spec.env if key.startswith("ENVLINK_")]
    assert carrier.spec.env == {"LANG": "C.UTF-8"}
    # The relay host joined the allowlist, like the gateway host does.
    assert carrier.spec.network.mode == NetMode.DOCS_WHITELIST  # off: the relay and nothing else
    assert carrier.spec.network.allow_hosts == ("127.0.0.1",)
    assert "/var/lib/envlink" in [declared.path for declared in carrier.spec.writable_paths]
    # The credentials reached only the agent directory, the token readable by its account alone.
    token_file = carrier._inner.root / AGENT_DIR.lstrip("/") / "token"
    assert token_file.stat().st_mode & 0o077 == 0  # owner only
    assert carrier.bootstrap_env is not None
    assert "ENVLINK_TOKEN_FILE" in carrier.bootstrap_env
    # Everything the Go env-agent refuses to start without (envlink/internal/agent).
    required = {
        "ENVLINK_ENV_ID",
        "ENVLINK_RELAYS",
        "ENVLINK_CA_FILE",
        "ENVLINK_STATE_DIR",
        "ENVLINK_RUN_AS",
    }
    assert required <= set(carrier.bootstrap_env)
    assert carrier.bootstrap_env["ENVLINK_RUN_AS"] == carrier.spec.run_as_user
    assert "ENVLINK_TOKEN" not in carrier.bootstrap_env
    assert (carrier._inner.root / AGENT_DIR.lstrip("/") / "env-agent").exists()

    result = await asyncio.wait_for(
        sandbox.exec(["sh", "-c", "echo hi; echo oops >&2"], user="agent"), TIMEOUT
    )
    assert (result.exit_code, result.stdout, result.stderr) == (0, b"hi\n", b"oops\n")

    source = tmp_path / "local.bin"
    source.write_bytes(b"payload" * 1000)
    await asyncio.wait_for(sandbox.upload(source, "/workspace/data.bin"), TIMEOUT)
    target = tmp_path / "back.bin"
    await asyncio.wait_for(sandbox.download("/workspace/data.bin", target), TIMEOUT)
    assert target.read_bytes() == source.read_bytes()

    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "x.txt").write_text("x")
    (tree / "run.sh").write_text("#!/bin/sh\ntrue\n")
    (tree / "run.sh").chmod(0o755)
    await asyncio.wait_for(sandbox.upload(tree, "/workspace/tree"), TIMEOUT)
    modes = await asyncio.wait_for(
        sandbox.exec(
            ["sh", "-c", "cat /workspace/tree/sub/x.txt; stat -f %p /workspace/tree/run.sh"]
        ),
        TIMEOUT,
    )
    assert modes.stdout.startswith(b"x")
    back_tree = tmp_path / "tree-back"
    await asyncio.wait_for(sandbox.download("/workspace/tree", back_tree), TIMEOUT)
    assert (back_tree / "sub" / "x.txt").read_text() == "x"
    assert os.access(back_tree / "run.sh", os.X_OK)

    await asyncio.wait_for(sandbox.destroy(), TIMEOUT)
    assert provider.carriers[0]._inner.destroyed


async def test_missing_allowlist_capability_refuses_creation(
    harness: Any, agent_binaries: Path, signing_key: Any
) -> None:
    from envlink_fakes_support import pem_of

    carrier = HookedProvider(
        instance="no-allowlist",
        config={},
        secrets=DictSecretResolver(),
        harness=harness,
        capabilities=replace(default_capabilities(), allowlist_kinds=frozenset()),
    )
    channel = RelayChannelProvider(
        instance="no-allowlist",
        carrier=carrier,
        config=channel_config(harness, agent_binaries),
        secrets=DictSecretResolver({"vault://envlink/signing": pem_of(signing_key)}),
    )
    with pytest.raises(PolicyNotEnforceable):
        await channel.create(make_spec(NetworkPolicy(mode=NetMode.OFF)))
    # The carrier's other policies still work, and the relay host is added for a proxied mode.
    policy = relay_policy(
        NetworkPolicy(mode=NetMode.DOCS_WHITELIST, allow_hosts=("example.com",)),
        ("relay.example",),
        default_capabilities(),
    )
    assert policy.allow_hosts == ("example.com", "relay.example")
    assert (
        relay_policy(
            NetworkPolicy(mode=NetMode.FULL), ("relay.example",), default_capabilities()
        ).allow_hosts
        == ()
    )
    assert NetMode.OFF not in channel.capabilities().net_modes


async def test_channel_capabilities_and_unsupported_arguments(
    provider: HookedProvider, harness: Any
) -> None:
    channel: RelayChannelProvider = harness.channel
    caps = channel.capabilities()
    assert caps.streaming is False
    assert caps.stdin is False
    assert caps.read_only_upload is False
    sandbox = await asyncio.wait_for(
        channel.create(make_spec(NetworkPolicy(mode=NetMode.FULL))), TIMEOUT
    )
    with pytest.raises(CapabilityNotSupported):
        await sandbox.exec(["true"], stdin=b"data")
    with pytest.raises(CapabilityNotSupported):
        await sandbox.exec(["true"], user="nobody")
    with pytest.raises(CapabilityNotSupported):
        await sandbox.exec(["true"], on_output=lambda stream, data: None)
    with pytest.raises(CapabilityNotSupported):
        await sandbox.upload(Path(__file__), "/workspace/x", read_only=True)
    described = await sandbox.describe()
    assert described["exec_channel"] == "relay"
    await sandbox.destroy()


def test_channel_settings_reject_non_wss_relays(harness: Any) -> None:
    with pytest.raises(ValueError, match="wss"):
        ChannelSettings.from_mapping(
            {
                "relays": ["https://relay.example"],
                "ca_file": "/tmp/ca.pem",
                "signing_key_ref": "vault://k",
                "agent_binaries": ".",
            }
        )


def test_windows_guests_get_windows_paths_and_service_flags() -> None:
    settings = ChannelSettings.from_mapping(
        {
            "relays": ["wss://relay.example:443"],
            "ca_file": "/tmp/ca.pem",
            "signing_key_ref": "vault://k",
            "agent_binaries": ".",
        }
    )
    env = settings.agent_env("env-w", "envlink-run", OSFamily.WINDOWS)
    assert env["ENVLINK_TOKEN_FILE"] == "C:\\ProgramData\\envlink\\token"
    assert env["ENVLINK_RUN_AS_PASSWORD_FILE"] == "C:\\ProgramData\\envlink\\run-as.password"
    flags = _service_flags(env)
    pairs = dict(zip(flags[::2], flags[1::2], strict=True))
    assert pairs == {
        "-name": "envlink-agent",
        "-relays": "wss://relay.example:443",
        "-ca": "C:\\ProgramData\\envlink\\ca.pem",
        "-env-id": "env-w",
        "-state": "C:\\ProgramData\\envlink\\state",
        "-token-file": "C:\\ProgramData\\envlink\\token",
        "-run-as": "envlink-run",
        "-run-as-password-file": "C:\\ProgramData\\envlink\\run-as.password",
    }
    assert "ENVLINK_RUN_AS_PASSWORD_FILE" not in settings.agent_env("env-l", "agent")


async def test_guests_without_an_env_agent_are_refused(
    provider: HookedProvider, harness: Any
) -> None:
    channel: RelayChannelProvider = harness.channel
    spec = replace(make_spec(NetworkPolicy(mode=NetMode.FULL)), os=OSFamily.MACOS)
    with pytest.raises(CapabilityNotSupported, match="macos"):
        await channel.create(spec)
