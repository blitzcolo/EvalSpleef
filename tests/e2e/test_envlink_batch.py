"""A batch trial whose agent sandbox runs its commands over envlink (FR-SBX-12).

The real spleef CLI drives a real gateway, the Go relay in a container, and a Docker agent
sandbox with ``exec_channel: relay``: env-agent is uploaded and started through the carrier,
the sandbox has network off (so only the relay is reachable, through the managed egress
proxy), and every exec, upload and download of the trial goes over the relay. Verifiers stay
on the native Docker instance.

Opt-in: ``-m e2e`` and ``SPLEEF_E2E_ENVLINK=1``; needs Docker, Go and ``llm-eval/logic-001:local``.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import socket
import ssl
import subprocess
import time
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("SPLEEF_E2E_ENVLINK") != "1",
        reason="opt-in: SPLEEF_E2E_ENVLINK=1 with Docker, Go and llm-eval/logic-001:local",
    ),
]

REPO = Path(__file__).resolve().parents[2]
QA_LABEL = "spleef.qa=envlink-e2e"
GOARCH = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64", "amd64": "amd64"}
SPEC_ARCH = {"arm64": "arm64", "amd64": "x86_64"}


def _run(argv: list[str], cwd: Path = REPO, timeout: int = 900) -> str:
    env = {**os.environ, "CGO_ENABLED": "0"}
    env.pop("SSL_CERT_FILE", None)
    result = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    assert result.returncode == 0, f"{argv}: {result.stderr[-2000:]}"
    return result.stdout


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_healthy(url: str, ca_file: Path) -> None:
    context = ssl.create_default_context(cafile=str(ca_file))
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, context=context, timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            time.sleep(0.2)
    pytest.fail(f"the relay never answered {url}")


@pytest.fixture(scope="module")
def envlink_stack(
    tmp_path_factory: pytest.TempPathFactory, docker_ready: None
) -> Iterator[dict[str, Any]]:
    del docker_ready
    root = tmp_path_factory.mktemp("envlink")
    goarch = GOARCH[platform.machine().lower()]
    binaries = root / "agentbin"
    binary = binaries / f"linux-{SPEC_ARCH[goarch]}" / "env-agent"
    binary.parent.mkdir(parents=True)
    envlink = REPO / "envlink"
    subprocess.run(
        ["go", "build", "-o", str(binary), "./cmd/env-agent"],
        cwd=envlink,
        env={**os.environ, "CGO_ENABLED": "0", "GOOS": "linux", "GOARCH": goarch},
        check=True,
        timeout=600,
    )
    pki = root / "pki"
    _run(
        [
            "go",
            "run",
            "./cmd/envlink-dev",
            "-dir",
            str(pki),
            "-sans",
            "host.docker.internal,127.0.0.1,localhost",
            "-env-id",
            "env-e2e",
        ],
        cwd=envlink,
    )
    for path in pki.iterdir():
        path.chmod(0o644)
    _run(["docker", "build", "-q", "--target", "relay", "-t", "envlink/relay:e2e", str(envlink)])
    _run(
        [
            "docker",
            "build",
            "-q",
            "-t",
            "spleef-e2e/egress:envlink",
            "-f",
            "deploy/docker/egress.Dockerfile",
            ".",
        ]
    )
    port = _free_port()
    name = f"envlink-e2e-relay-{port}"
    _run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--label",
            QA_LABEL,
            "-p",
            f"{port}:8443",
            "-v",
            f"{pki}:/pki:ro",
            "envlink/relay:e2e",
            "-listen",
            ":8443",
            "-cert",
            "/pki/relay.pem",
            "-key",
            "/pki/relay-key.pem",
            "-verify-keys",
            "k1=/pki/token-k1.pub",
        ]
    )
    try:
        _wait_healthy(f"https://127.0.0.1:{port}/healthz", pki / "ca.pem")
        yield {"port": port, "pki": pki, "binaries": binaries, "egress_logs": root / "egress"}
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=60)


def _relay_config(harness: Any, stack: dict[str, Any]) -> None:
    path = harness.config_dir / "providers.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    native = config["sandbox_instances"]["local-docker"]
    config["sandbox_instances"]["relay-docker"] = {
        "adapter": "docker",
        "config": {
            "runtime": "runc",
            "cap_add": ["SETUID", "SETGID", "CHOWN", "DAC_OVERRIDE"],
            "egress": {"image": "spleef-e2e/egress:envlink", "log_dir": str(stack["egress_logs"])},
        },
        "limits": native.get("limits", {}),
        "exec_channel": "relay",
    }
    port = stack["port"]
    config["envlink"] = {
        "relays": [f"wss://host.docker.internal:{port}", f"wss://127.0.0.1:{port}"],
        "ca_file": str(stack["pki"] / "ca.pem"),
        "signing_key_ref": f"file://{stack['pki'] / 'token-k1.key'}",
        "agent_binaries": str(stack["binaries"]),
        "attach_timeout_s": 90,
    }
    config["routes"] = [
        {"when": {"role": "verifier"}, "prefer": ["local-docker"]},
        {"when": {"os": "linux"}, "prefer": ["relay-docker"]},
    ]
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    batch = harness.config_dir / "batch.yaml"
    plan = yaml.safe_load(batch.read_text(encoding="utf-8"))
    plan.update(models=["fake-ref-agent"], tasks={"include": ["logic-001"]}, epochs=1)
    batch.write_text(yaml.safe_dump(plan, sort_keys=False), encoding="utf-8")


def test_a_trial_runs_its_agent_sandbox_over_envlink(
    envlink_stack: dict[str, Any],
    gateway_factory: Any,
    harness_factory: Any,
    fake_server: object,
    tmp_path: Path,
) -> None:
    reports = REPO / ".reports" / "e2e-envlink"
    shutil.rmtree(reports, ignore_errors=True)
    with gateway_factory(tmp_path, reports / "gateway.log") as gateway:
        work = tmp_path / "work"
        work.mkdir()
        harness = harness_factory(work, gateway, fake_server, reports)
        _relay_config(harness, envlink_stack)
        for name, argv, with_batch in (
            ("register", ["models", "register"], False),
            ("probe", ["models", "probe"], False),
            ("plan", ["batch", "plan"], True),
            ("freeze", ["batch", "freeze"], True),
            ("run", ["batch", "run"], True),
        ):
            result = harness.run_cli(name, *argv, *harness.options(with_batch=with_batch))
            assert result.returncode == 0, f"{name}: {result.stderr[-3000:]}"

    batch_id = yaml.safe_load((harness.config_dir / "batch.yaml").read_text())["batch"]
    log = harness.events_dir / f"{batch_id}.jsonl"
    events = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    provisioned = [e for e in events if e.get("type") == "sandbox.provisioned"]
    roles = {e["payload"]["role"]: e["payload"]["provider"] for e in provisioned}
    assert roles == {"agent": "relay-docker", "verifier": "local-docker"}, roles

    connects = [
        json.loads(line)
        for log in envlink_stack["egress_logs"].rglob("url.jsonl")
        for line in log.read_text(encoding="utf-8").splitlines()
    ]
    relay_hosts = {c["host"] for c in connects if c["method"] == "CONNECT" and c["status"] == 200}
    assert relay_hosts == {"host.docker.internal"}, connects
    leftover = _run(
        ["docker", "network", "ls", "-q", "--filter", "label=spleef.egress.provider=relay-docker"]
    )
    assert leftover.strip() == ""
