"""Real-Docker topology for the egress tests.

Layout (all objects carry the ``spleef-egresslane`` label and name prefix):

    sandbox --(internal net)--> proxy --(origin net)--> docs.test / blocked.test / tls.test
                                                        pypi-mirror.test / gateway.test

The internal network has no gateway, so the proxy is the sandbox's only route out. The proxy
runs from ``spleef-egresslane-proxy:test`` when it can be built from
``deploy/docker/egress.Dockerfile``; without registry access that build cannot resolve its
base images, so the fixture falls back to the workspace packages bind-mounted read-only into
a ``python:3.12-slim`` container.

Two provider configurations use the same origins: ``provider`` names the hand-built internal
network (operator-provided ``egress_network``), ``managed_provider`` has none and lets the
adapter create the internal network and the proxy per trial scope (``egress``). The objects
the adapter creates carry its own ``spleef.egress.provider=<INSTANCE>`` label.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from evalspleef_sbx_docker.provider import DockerProvider

from evalspleef.control.events import open_event_store
from evalspleef.control.leases import LeaseManager
from evalspleef.control.store import connect, migrate
from evalspleef.control.store.repos import SandboxLeaseRepository
from evalspleef.spi.caps import NetMode
from evalspleef.spi.sandbox import Sandbox, SandboxProvider, SandboxSpec


def _load_support() -> Any:
    """The sibling helpers module; importlib test collection gives no sibling imports."""
    spec = importlib.util.spec_from_file_location(
        "egress_support", Path(__file__).with_name("support.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


S = _load_support()


@pytest.fixture(scope="session")
def topology() -> Iterator[Any]:
    if not S.docker_available():
        pytest.skip("no working local Docker daemon")
    run_id = uuid.uuid4().hex[:8]
    workdir = Path(tempfile.mkdtemp(prefix=f"{S.PREFIX}-"))
    try:
        if subprocess.run(
            ["docker", "image", "inspect", S.BASE_IMAGE], capture_output=True, check=False
        ).returncode:
            S.docker("pull", S.BASE_IMAGE, timeout=600)
        (workdir / "sandbox").mkdir()
        (workdir / "sandbox" / "Dockerfile").write_text(S.SANDBOX_DOCKERFILE, encoding="utf-8")
        S.docker(
            "build",
            "--label",
            S.LABEL,
            "-t",
            S.SANDBOX_IMAGE,
            str(workdir / "sandbox"),
            timeout=600,
        )

        internal_net = f"{S.PREFIX}-internal-{run_id}"
        origin_net = f"{S.PREFIX}-origin-{run_id}"
        S.docker("network", "create", "--internal", "--label", S.LABEL, internal_net)
        S.docker("network", "create", "--label", S.LABEL, origin_net)

        cert, key = S.self_signed(workdir, "tls.test")
        origins: dict[str, str] = {}
        for host, marker, tls_env in (
            ("docs.test", S.DOCS_MARKER, []),
            ("blocked.test", S.BLOCKED_MARKER, []),
            ("tls.test", S.TLS_MARKER, ["-e", f"TLS_CERT={cert}", "-e", f"TLS_KEY={key}"]),
            ("pypi-mirror.test", S.MIRROR_MARKER, []),
            ("gateway.test", S.GATEWAY_MARKER, []),
        ):
            name = f"{S.PREFIX}-{host.split('.')[0]}-{run_id}"
            S.docker(
                "run", "-d", "--name", name, "--label", S.LABEL, "--network", origin_net,
                "--network-alias", host, *tls_env,
                S.BASE_IMAGE, "python", "-u", "-c", S.ORIGIN_SERVER, marker,
            )  # fmt: skip
            origins[host] = name
        # docs.test is also on the default bridge: a direct path that skips the proxy.
        S.docker("network", "connect", "bridge", origins["docs.test"])
        for name in origins.values():
            S.wait_for_log(name, "origin-ready")

        policy_dir = workdir / "policy"
        policy_dir.mkdir()
        (policy_dir / "policy.yaml").write_text(
            yaml.safe_dump({"mode": "docs_whitelist", "allow": ["docs.test"]}), encoding="utf-8"
        )
        proxy_name = f"{S.PREFIX}-proxy-{run_id}"
        proxy_built = S.try_build_proxy_image()
        listen = f"0.0.0.0:{S.PROXY_PORT}"
        if proxy_built:
            run_args = [
                S.PROXY_IMAGE, "--policy", "/policy/policy.yaml", "--listen", listen,
                "--log-dir", "/tmp", "--trial-id", "egress-docker",
            ]  # fmt: skip
            mounts = ["-v", f"{policy_dir}:/policy:ro"]
        else:
            deps = workdir / "deps"
            deps.mkdir()
            shutil.copytree(Path(yaml.__file__).parent, deps / "yaml", ignore=S.skip_native)
            mounts = [
                "-v", f"{policy_dir}:/policy:ro",
                "-v", f"{S.ROOT / 'packages/evalspleef-egress/src'}:/opt/egress-src:ro",
                "-v", f"{S.ROOT / 'packages/evalspleef-spi/src'}:/opt/spi-src:ro",
                "-v", f"{deps}:/opt/deps:ro",
                "-e", "PYTHONPATH=/opt/egress-src:/opt/spi-src:/opt/deps",
            ]  # fmt: skip
            run_args = [
                S.BASE_IMAGE, "python", "-u", "-c",
                "import sys; from evalspleef.egress.cli import main; main(sys.argv[1:])",
                "--policy", "/policy/policy.yaml", "--listen", listen,
                "--log-dir", "/tmp", "--trial-id", "egress-docker",
            ]  # fmt: skip
        S.docker(
            "run", "-d", "--name", proxy_name, "--label", S.LABEL, "--network", origin_net,
            *mounts, *run_args,
        )  # fmt: skip
        S.docker("network", "connect", "--alias", S.PROXY_ALIAS, internal_net, proxy_name)
        S.wait_for_log(proxy_name, "spleef-egress listening")

        yield S.Topology(
            internal_net=internal_net,
            origin_net=origin_net,
            proxy=proxy_name,
            proxy_via=f"{S.PROXY_ALIAS}:{S.PROXY_PORT}",
            origin_ip=S.container_ip(origins["docs.test"], origin_net),
            origin_bridge_ip=S.container_ip(origins["docs.test"], "bridge"),
            proxy_image_built=proxy_built,
            tls_ca=cert,
            egress_log_dir=workdir / "egress-logs",
        )
    finally:
        S.remove_lane_objects()
        shutil.rmtree(workdir, ignore_errors=True)


class _Secrets:
    def resolve(self, ref: str) -> str:
        raise RuntimeError(f"unexpected secret resolution: {ref!r}")


@pytest.fixture
async def provider(topology: Any) -> AsyncIterator[DockerProvider]:
    instance = DockerProvider(
        "egresslane",
        {
            "egress_network": topology.internal_net,
            "max_concurrency": 4,
            "pids_limit": 64,
            "ttl_sweep_interval_s": 3600,
        },
        _Secrets(),
    )
    try:
        yield instance
    finally:
        await instance.close()


@pytest.fixture
async def managed_provider(topology: Any) -> AsyncIterator[DockerProvider]:
    if not topology.proxy_image_built:
        pytest.fail("the managed egress needs the shipped proxy image, which did not build")
    instance = DockerProvider(
        S.INSTANCE,
        {
            "egress": {
                "image": S.PROXY_IMAGE,
                "log_dir": str(topology.egress_log_dir),
                "upstream_network": topology.origin_net,
                "mirrors": {"pip": S.MIRROR_URL},
            },
            "max_concurrency": 4,
            "pids_limit": 64,
            "ttl_sweep_interval_s": 3600,
        },
        _Secrets(),
    )
    try:
        yield instance
    finally:
        await instance.close()


async def _destroy_all(created: list[Sandbox]) -> None:
    for sandbox in created:
        try:
            await sandbox.destroy()
        except Exception:
            continue  # the session teardown removes anything left by label


@pytest.fixture
async def make_sandbox(provider: DockerProvider) -> AsyncIterator[Callable[..., Any]]:
    created: list[Sandbox] = []

    async def make(mode: NetMode, *, via_proxy: str | None = None) -> Sandbox:
        sandbox = await provider.create(S.sandbox_spec(mode, via_proxy=via_proxy))
        created.append(sandbox)
        return sandbox

    try:
        yield make
    finally:
        await _destroy_all(created)


@pytest.fixture
async def make_managed(managed_provider: DockerProvider) -> AsyncIterator[Callable[..., Any]]:
    created: list[Sandbox] = []

    async def make(spec: SandboxSpec) -> Sandbox:
        sandbox = await managed_provider.create(spec)
        created.append(sandbox)
        return sandbox

    try:
        yield make
    finally:
        await _destroy_all(created)


@pytest.fixture
def lane() -> SimpleNamespace:
    """This module's constants and helpers, for test modules (they cannot import conftest)."""
    return SimpleNamespace(
        instance=S.INSTANCE,
        sandbox_image=S.SANDBOX_IMAGE,
        tls_marker=S.TLS_MARKER,
        mirror_marker=S.MIRROR_MARKER,
        gateway_marker=S.GATEWAY_MARKER,
        egress_objects=S.egress_objects,
        managed_url_log=S.managed_url_log,
        sandbox_spec=S.sandbox_spec,
        scope_of=S.scope_of,
    )


@pytest.fixture
def probe() -> Callable[..., Any]:
    async def run(sandbox: Sandbox, name: str, *args: str) -> dict[str, Any]:
        result = await sandbox.exec(["python", "-c", S.PROBES[name], *args], timeout_s=30)
        assert result.exit_code == 0, result.stderr.decode()
        reply: dict[str, Any] = json.loads(result.stdout.decode())
        return reply

    return run


class _Providers:
    def __init__(self, provider: SandboxProvider) -> None:
        self._instances = {provider.instance: provider}

    def sandbox_instance(self, name: str) -> SandboxProvider:
        return self._instances[name]

    def sandbox_instances(self) -> dict[str, SandboxProvider]:
        return self._instances


@pytest.fixture
async def lease_manager(managed_provider: DockerProvider) -> AsyncIterator[LeaseManager]:
    """The control plane's lease manager over the managed provider, told the gateway URL."""
    db = await connect("sqlite:///:memory:")
    await migrate(db)
    events = await open_event_store("sqlite:///:memory:")
    yield LeaseManager(
        _Providers(managed_provider),
        SandboxLeaseRepository(db),
        events,
        gateway_url=S.GATEWAY_URL,
    )
