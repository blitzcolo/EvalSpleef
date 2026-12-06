"""Real-Docker stack for the envlink fault-injection suite (break-nat_v4.md P1 matrix).

Run it with::

    SPLEEF_E2E_ENVLINK=1 .venv/bin/pytest -m e2e tests/envlink_docker -q

It needs Docker, Go and network access for ``debian:bookworm-slim`` plus apt. The session
builds env-agent for the host architecture (or takes ``SPLEEF_ENVLINK_AGENT_BIN``), dev
credentials, the relay image and a debian env image with iproute2/iptables. The relay runs in
a container on a fixed host port; each test gets fresh env containers (``--cap-add NET_ADMIN``)
in which env-agent runs as root and commands as uid 10001. The env-agent reaches the relay at
``wss://host.docker.internal:<port>``, the SDK at ``wss://127.0.0.1:<port>``. Every Docker
object carries ``spleef.qa=envlink-faults`` and is removed at the end of the session.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from evalspleef.envlink import EnvlinkClient


def _load_support() -> Any:
    spec = importlib.util.spec_from_file_location(
        "envlink_faults_support", Path(__file__).with_name("support.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


S = _load_support()
GOARCH = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64", "amd64": "amd64"}


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "e2e: end-to-end tests on real local Docker")


def _go(argv: list[str], cwd: Path, **env: str) -> None:
    environment = {**os.environ, "CGO_ENABLED": "0", **env}
    result = subprocess.run(
        argv, cwd=cwd, env=environment, capture_output=True, text=True, timeout=900, check=False
    )
    assert result.returncode == 0, f"{argv}: {result.stderr[-2000:]}"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="session")
def stack() -> Iterator[Any]:
    if subprocess.run(["docker", "info"], capture_output=True, check=False).returncode:
        pytest.fail("the envlink fault suite needs a reachable Docker daemon")
    work = Path(tempfile.mkdtemp(prefix=f"{S.PREFIX}-"))
    envlink = S.ROOT / "envlink"
    try:
        agent_bin = S.agent_binary_override()
        if agent_bin is None:
            agent_bin = work / "env-agent"
            goarch = GOARCH[platform.machine().lower()]
            _go(["go", "build", "-o", str(agent_bin), "./cmd/env-agent"], envlink,
                GOOS="linux", GOARCH=goarch)  # fmt: skip
        pki = S.Pki(work / "pki")
        _go(["go", "run", "./cmd/envlink-dev", "-dir", str(pki.dir),
             "-sans", "host.docker.internal,127.0.0.1,localhost", "-env-id", "env-faults"],
            envlink)  # fmt: skip
        for path in pki.dir.iterdir():
            path.chmod(0o644)
        S.docker("build", "-q", "--label", S.LABEL, "--target", "relay",
                 "-t", S.RELAY_IMAGE, str(envlink), timeout=900)  # fmt: skip
        (work / "image").mkdir()
        (work / "image" / "Dockerfile").write_text(S.ENV_DOCKERFILE, encoding="utf-8")
        S.docker("build", "-q", "--label", S.LABEL, "-t", S.ENV_IMAGE,
                 str(work / "image"), timeout=900)  # fmt: skip
        relay = S.Relay(port=_free_port(), pki=pki)
        relay.start()
        yield type("Stack", (), {"work": work, "pki": pki, "relay": relay, "agent_bin": agent_bin})
    finally:
        S.remove_lane_objects()
        for image in (S.ENV_IMAGE, S.RELAY_IMAGE):
            S.docker("image", "rm", "-f", image, check=False)
        shutil.rmtree(work, ignore_errors=True)


@pytest.fixture
def relay(stack: Any) -> Iterator[Any]:
    """The shared relay; a test that killed it and failed leaves it running again."""
    yield stack.relay
    if not stack.relay.running():
        S.docker("rm", "-f", stack.relay.name, check=False)
        stack.relay.start()


@pytest.fixture
def make_env(stack: Any) -> Iterator[Callable[..., Any]]:
    boxes: list[Any] = []

    def make(env_id: str | None = None, *, agent: bool = True) -> Any:
        suffix = uuid.uuid4().hex[:8]
        box = S.EnvBox(
            name=f"{S.PREFIX}-env-{suffix}",
            env_id=env_id or f"env-faults-{suffix}",
            relay_port=stack.relay.port,
            agent_bin=stack.agent_bin,
            token_dir=stack.work / "tokens" / suffix,
            pki=stack.pki,
        )
        boxes.append(box)
        box.create()
        if agent:
            box.start_agent()
        return box

    yield make
    for box in boxes:
        box.remove()


@pytest.fixture
async def open_client(stack: Any) -> AsyncIterator[Callable[..., Awaitable[EnvlinkClient]]]:
    clients: list[EnvlinkClient] = []

    async def open_(box: Any, session_id: str, **overrides: Any) -> EnvlinkClient:
        """``overrides`` replace ``ClientConfig`` fields, for example a short ``grace_s``."""
        config = S.client_config(stack.pki, stack.relay.port, box.env_id, session_id)
        client = EnvlinkClient(dataclasses.replace(config, **overrides))
        clients.append(client)
        await client.attach()
        return client

    yield open_
    for client in clients:
        await client.close()


@pytest.fixture
def lane() -> Any:
    """The support module, for test modules (they cannot import conftest)."""
    return S
