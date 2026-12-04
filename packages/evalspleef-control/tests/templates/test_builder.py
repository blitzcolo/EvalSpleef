"""The carrier-neutral Template Builder: build through the adapter, fingerprint the sandbox."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evalspleef.control.templates import BuildTarget, build_on_carrier
from evalspleef.control.templates.builder import FINGERPRINT_SCRIPT
from evalspleef.control.templates.registry import TemplateError
from evalspleef.spi.caps import Arch, Isolation, NetMode, OSFamily
from evalspleef.spi.errors import CapabilityNotSupported
from evalspleef.spi.sandbox import (
    ExecResult,
    NetworkPolicy,
    Sandbox,
    SandboxCapabilities,
    SandboxProvider,
    SandboxSpec,
    TemplateRef,
)

FINGERPRINT = {"packages_hash": "abc", "toolchains": {"python": "Python 3.12.16"}}


def _capabilities() -> SandboxCapabilities:
    return SandboxCapabilities(
        os_families=frozenset({OSFamily.LINUX}),
        arches=frozenset({Arch.ARM64, Arch.X86_64}),
        isolation=Isolation.L1,
        net_modes=frozenset({NetMode.OFF}),
        allowlist_kinds=frozenset(),
        dynamic_network_policy=False,
        streaming=False,
        stdin=True,
        snapshot="none",
        snapshot_fanout=False,
        pause_resume=False,
        gui="none",
        gpu=False,
        port_expose=False,
        host_mounts=False,
        enforces_limits=frozenset(),
        max_concurrency=1,
        max_lifetime_s=3600,
        max_resources=None,
        typical_start_s=1.0,
        reset_cost_s=1.0,
    )


class _Secrets:
    def resolve(self, ref: str) -> str:
        raise AssertionError(f"no secret is resolved in a template build: {ref}")


class FakeSandbox(Sandbox):
    def __init__(self, spec: SandboxSpec, exit_code: int = 0) -> None:
        self.id = "fake-sandbox"
        self.spec = spec
        self.exit_code = exit_code
        self.commands: list[Any] = []
        self.destroyed = False

    async def exec(self, cmd: Any, **kwargs: Any) -> ExecResult:
        self.commands.append(cmd)
        return ExecResult(
            exit_code=self.exit_code,
            stdout=json.dumps(FINGERPRINT).encode(),
            stderr=b"boom",
            timed_out=False,
            duration_s=0.1,
        )

    async def upload(self, local: Path, remote: str, *, read_only: bool = False) -> None:
        raise NotImplementedError

    async def download(self, remote: str, local: Path, *, max_bytes: int | None = None) -> None:
        raise NotImplementedError

    async def destroy(self) -> None:
        self.destroyed = True


class FakeProvider(SandboxProvider):
    """A carrier with no build operation, like a VM carrier on this host."""

    def __init__(self, exit_code: int = 0) -> None:
        super().__init__("local", {}, _Secrets())  # type: ignore[arg-type]
        self.name = "fake-carrier"
        self.exit_code = exit_code
        self.created: list[FakeSandbox] = []

    def capabilities(self) -> SandboxCapabilities:
        return _capabilities()

    def isolation_profile(self) -> Any:
        raise NotImplementedError

    async def preflight(self) -> dict[str, Any]:
        raise NotImplementedError

    async def list(self, labels: Any) -> list[dict[str, Any]]:
        return []

    async def reap(self, labels: Any, older_than_s: int) -> int:
        return 0

    async def create(self, spec: SandboxSpec) -> Sandbox:
        sandbox = FakeSandbox(spec, self.exit_code)
        self.created.append(sandbox)
        return sandbox


class BuildingProvider(FakeProvider):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[Path, str, bool]] = []

    async def build_template(self, context: Path, tag: str, *, no_cache: bool) -> TemplateRef:
        self.calls.append((context, tag, no_cache))
        return TemplateRef(kind="oci", ref=tag, digest="sha256:" + "a" * 64)


def target(tmp_path: Path, no_cache: bool = False) -> BuildTarget:
    return BuildTarget(
        env_id="logic-001", context=tmp_path, tag="llm-eval/logic-001:local", no_cache=no_cache
    )


async def test_builds_through_the_adapter_and_fingerprints_its_sandbox(tmp_path: Path) -> None:
    provider = BuildingProvider()
    build = await build_on_carrier(
        provider, target(tmp_path, no_cache=True), built_at="2026-12-04T10:00:00+00:00"
    )
    assert provider.calls == [(tmp_path, "llm-eval/logic-001:local", True)]
    assert build.fingerprint == FINGERPRINT
    assert build.digest == "sha256:" + "a" * 64
    assert build.built_at == "2026-12-04T10:00:00+00:00"
    (sandbox,) = provider.created
    assert sandbox.spec.template == build.template
    assert sandbox.spec.network == NetworkPolicy(mode=NetMode.OFF)
    assert sandbox.commands == [["python3", "-c", FINGERPRINT_SCRIPT]]
    assert sandbox.destroyed


async def test_a_carrier_without_a_build_operation_is_refused_naming_its_kinds(
    tmp_path: Path,
) -> None:
    with pytest.raises(CapabilityNotSupported, match="own host") as refused:
        await build_on_carrier(FakeProvider(), target(tmp_path), built_at="now")
    assert "fake-carrier" in str(refused.value)
    assert "boots oci" in str(refused.value)


async def test_a_failed_fingerprint_probe_is_an_error_and_the_sandbox_is_destroyed(
    tmp_path: Path,
) -> None:
    provider = BuildingProvider()
    provider.exit_code = 1
    with pytest.raises(TemplateError, match="env-fingerprint failed"):
        await build_on_carrier(provider, target(tmp_path), built_at="now")
    assert provider.created[0].destroyed
