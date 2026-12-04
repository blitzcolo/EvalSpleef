"""``spleef templates build|check``: registry writes, exit codes and the mismatch report."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, ClassVar

import pytest
from typer.testing import CliRunner

from evalspleef.control.cli import templates as templates_cli
from evalspleef.control.templates import TemplateCatalog
from evalspleef.spi.caps import Arch, Isolation, NetMode, OSFamily
from evalspleef.spi.sandbox import (
    ExecResult,
    Resources,
    Sandbox,
    SandboxCapabilities,
    SandboxProvider,
    SandboxSpec,
    TemplateRef,
)

BASELINE = {"packages_hash": "abc", "toolchains": {"python": "Python 3.12.16"}}
DRIFTED = {"packages_hash": "abc", "toolchains": {"python": "Python 3.11.9"}}


class _Secrets:
    def resolve(self, ref: str) -> str:
        raise AssertionError(ref)


class _Sandbox(Sandbox):
    def __init__(self, spec: SandboxSpec, fingerprint: dict[str, Any]) -> None:
        self.id = "cli-fake"
        self.spec = spec
        self.fingerprint = fingerprint
        self.destroyed = False

    async def exec(self, cmd: Any, **kwargs: Any) -> ExecResult:
        return ExecResult(
            exit_code=0,
            stdout=json.dumps(self.fingerprint).encode(),
            stderr=b"",
            timed_out=False,
            duration_s=0.0,
        )

    async def upload(self, local: Path, remote: str, *, read_only: bool = False) -> None:
        raise NotImplementedError

    async def download(self, remote: str, local: Path, *, max_bytes: int | None = None) -> None:
        raise NotImplementedError

    async def destroy(self) -> None:
        self.destroyed = True


class _Carrier(SandboxProvider):
    name = "fake-carrier"
    fingerprint: dict[str, Any] = BASELINE
    built: ClassVar[list[str]] = []

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(
            os_families=frozenset({OSFamily.LINUX}),
            arches=frozenset({Arch.ARM64}),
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
            max_resources=Resources(cpus=1, memory_mb=1024, disk_mb=1024),
            typical_start_s=1.0,
            reset_cost_s=1.0,
        )

    async def create(self, spec: SandboxSpec) -> Sandbox:
        return _Sandbox(spec, self.fingerprint)

    def isolation_profile(self) -> Any:
        raise NotImplementedError

    async def preflight(self) -> dict[str, Any]:
        raise NotImplementedError

    async def list(self, labels: Any) -> list[dict[str, Any]]:
        return []

    async def reap(self, labels: Any, older_than_s: int) -> int:
        return 0


class BuildingCarrier(_Carrier):
    async def build_template(self, context: Path, tag: str, *, no_cache: bool) -> TemplateRef:
        type(self).built.append(tag)
        return TemplateRef(kind="oci", ref=tag, digest="sha256:" + "a" * 64)


class DriftedCarrier(BuildingCarrier):
    fingerprint = DRIFTED


class VMCarrier(_Carrier):
    builds = False


@pytest.fixture
def adapters(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    BuildingCarrier.built = []
    registry = type(
        "Registry",
        (),
        {
            "__init__": lambda self, config, secrets: None,
            "sandbox_adapters": lambda self: {
                "carrier-a": BuildingCarrier,
                "carrier-b": DriftedCarrier,
                "vm-carrier": VMCarrier,
            },
        },
    )
    monkeypatch.setattr(templates_cli, "ProviderRegistry", registry)
    (tmp_path / "templates" / "logic-001").mkdir(parents=True)
    (tmp_path / "templates" / "logic-001" / "env.yaml").write_text(
        "tag: llm-eval/logic-001:local\n", encoding="utf-8"
    )
    providers = tmp_path / "providers.yaml"
    providers.write_text(
        "model_accounts: {}\nroutes: []\nsandbox_instances:\n"
        "  local-a:\n    adapter: carrier-a\n    config: {}\n",
        encoding="utf-8",
    )
    return providers


def invoke(tmp_path: Path, providers: Path, *args: str) -> Any:
    options = ["--templates-dir", str(tmp_path / "templates")]
    if "build" in args:
        options += ["--providers", str(providers)]
    return CliRunner().invoke(templates_cli.templates_app, [*args, *options])


def test_build_records_the_adapter_key_and_check_passes(tmp_path: Path, adapters: Path) -> None:
    result = invoke(tmp_path, adapters, "build", "--env", "logic-001", "--carrier", "local-a")
    assert result.exit_code == 0, result.output
    environment = TemplateCatalog.load(tmp_path / "templates" / "registry.json").environments[
        "logic-001"
    ]
    assert environment.baseline == "carrier-a"
    assert environment.builds["carrier-a"].fingerprint == BASELINE
    assert environment.builds["carrier-a"].ref == "llm-eval/logic-001:local"
    assert BuildingCarrier.built == ["llm-eval/logic-001:local"]
    checked = invoke(tmp_path, adapters, "check", "--env", "logic-001")
    assert checked.exit_code == 0, checked.output
    assert "baseline" in checked.output


def test_check_exits_nonzero_naming_the_differing_field(tmp_path: Path, adapters: Path) -> None:
    for carrier in ("carrier-a", "carrier-b"):
        assert (
            invoke(
                tmp_path, adapters, "build", "--env", "logic-001", "--carrier", carrier
            ).exit_code
            == 0
        )
    result = invoke(tmp_path, adapters, "check", "--env", "logic-001")
    assert result.exit_code == 1, result.output
    assert "toolchains.python" in result.output
    assert "carrier-b differs from carrier-a in toolchains.python" in result.output


def test_a_carrier_that_builds_on_its_own_host_is_refused(tmp_path: Path, adapters: Path) -> None:
    result = invoke(tmp_path, adapters, "build", "--env", "logic-001", "--carrier", "vm-carrier")
    assert result.exit_code == 1, result.output
    assert "own host" in result.output
    assert not (tmp_path / "templates" / "registry.json").exists()


def test_an_unknown_carrier_is_a_usage_error(tmp_path: Path, adapters: Path) -> None:
    result = invoke(tmp_path, adapters, "build", "--env", "logic-001", "--carrier", "nope")
    assert result.exit_code == 2, result.output
    assert "neither a sandbox instance" in result.output
