"""A batch whose sandboxes live behind a dial-out hostd (TECH-DESIGN 7.5, PRD FR-SBX-10).

A real ``spleef-hostd`` process in front of the local Docker adapter dials out to the
hostd-gateway that ``spleef batch run`` serves; every sandbox of the logic-001 trial is created
through the tunnel, and the host registry the run persisted is read by ``spleef hosts list``
from another process. The second case kills the daemon mid-trial: the trial ends
``failed_infra`` with its events. Needs Docker and ``llm-eval/logic-001:local``.
"""

from __future__ import annotations

import dataclasses
import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml

from evalspleef.hostd.loopback import free_port
from evalspleef.hostd.security import CertificateAuthority

from .conftest import REPO, AgentScript

pytestmark = pytest.mark.e2e

HOST_ID = "e2e-mini"
INSTANCE = "remote-docker"
HOSTD_BIN = Path(sys.executable).with_name("spleef-hostd")
EVENT_WAIT_S = 600.0
RUN_TIMEOUT_S = 1200


@dataclass(frozen=True)
class DialOut:
    root: Path
    hostd_config: Path
    token: str
    registration_port: int
    gateway_port: int


@pytest.fixture
def dial_out(tmp_path: Path) -> DialOut:
    """CA, enrollment token and the daemon's configuration, all under ``tmp_path``."""
    ca = CertificateAuthority.create()
    pki = tmp_path / "pki"
    pki.mkdir()
    (pki / "ca.pem").write_bytes(ca.cert_pem)
    key = pki / "ca-key.pem"
    key.write_bytes(ca.key_pem)
    key.chmod(0o600)
    registration_port, gateway_port = free_port(), free_port()
    hostd_dir = tmp_path / "hostd"
    hostd_dir.mkdir()
    config = {
        "host_id": HOST_ID,
        "control": {
            "registration_address": f"127.0.0.1:{registration_port}",
            "gateway_address": f"127.0.0.1:{gateway_port}",
            "ca_file": str(pki / "ca.pem"),
        },
        "credentials_dir": str(hostd_dir / "credentials"),
        "providers": [
            {"name": "docker", "adapter": "docker", "max_concurrency": 4, "config": {}},
        ],
    }
    hostd_config = hostd_dir / "hostd.yaml"
    hostd_config.write_text(yaml.safe_dump(config), encoding="utf-8")
    return DialOut(
        tmp_path, hostd_config, secrets.token_urlsafe(24), registration_port, gateway_port
    )


def _configure(harness: Any, dial: DialOut) -> None:
    path = harness.config_dir / "providers.yaml"
    config = yaml.safe_load(path.read_text(encoding="utf-8"))
    config["sandbox_instances"][INSTANCE] = {
        "adapter": "remote",
        "config": {"host_id": HOST_ID, "provider": "docker"},
        "limits": {"max_concurrency": 4},
    }
    config["routes"] = [
        {"when": {"role": "verifier"}, "prefer": [INSTANCE]},
        {"when": {"os": "linux"}, "prefer": [INSTANCE]},
    ]
    config["hostd_gateway"] = {
        "listen": "127.0.0.1",
        "registration_port": dial.registration_port,
        "gateway_port": dial.gateway_port,
        "ca_cert_file": str(dial.root / "pki" / "ca.pem"),
        "ca_key_ref": f"file://{dial.root / 'pki' / 'ca-key.pem'}",
        "enrollment": {HOST_ID: "env://SPLEEF_E2E_HOSTD_TOKEN"},
        "connect_timeout_s": 120,
    }
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    batch = harness.config_dir / "batch.yaml"
    plan = yaml.safe_load(batch.read_text(encoding="utf-8"))
    plan.update(models=["fake-ref-agent"], tasks={"include": ["logic-001"]}, epochs=1)
    batch.write_text(yaml.safe_dump(plan, sort_keys=False), encoding="utf-8")
    harness.env["SPLEEF_E2E_HOSTD_TOKEN"] = dial.token


@dataclass
class Hostd:
    process: subprocess.Popen[str]

    def kill(self) -> None:
        self.process.send_signal(signal.SIGKILL)
        self.process.wait(timeout=30)


def _start_hostd(dial: DialOut, log: Path) -> Hostd:
    if not HOSTD_BIN.is_file():
        pytest.fail(f"the spleef-hostd executable is missing: {HOSTD_BIN}")
    handle = log.open("w", encoding="utf-8")
    process = subprocess.Popen(
        [str(HOSTD_BIN), str(dial.hostd_config)],
        env=os.environ | {"HOSTD_REGISTRATION_TOKEN": dial.token},
        cwd=REPO,
        stdout=handle,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return Hostd(process)


def _stop(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=30)


def _events(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _await_event(
    path: Path, matches: Callable[[dict[str, Any]], bool], run: subprocess.Popen[str]
) -> dict[str, Any]:
    """The first event of the JSONL log that ``matches``, within ``EVENT_WAIT_S``."""
    deadline = time.monotonic() + EVENT_WAIT_S
    while time.monotonic() < deadline:
        for event in _events(path):
            if matches(event):
                return event
        if run.poll() is not None:
            break
        time.sleep(0.2)
    pytest.fail(f"no matching event in {path} (process exit {run.poll()})")


@pytest.fixture
def scenario(
    dial_out: DialOut,
    gateway_factory: Any,
    harness_factory: Any,
    server_factory: Callable[[Mapping[str, AgentScript]], Any],
    ref_scripts: Mapping[str, AgentScript],
    request: pytest.FixtureRequest,
) -> Iterator[tuple[Any, list[subprocess.Popen[str]]]]:
    """A gateway, a scripted model (slow when the case asks), a configured harness."""
    scripts = dict(ref_scripts)
    if request.node.get_closest_marker("slow_agent") is not None:
        # The agent's one command sleeps first, so the daemon can be killed while it runs.
        logic = scripts["logic-001"]
        scripts["logic-001"] = dataclasses.replace(logic, command=f"sleep 120\n{logic.command}")
    server = server_factory(scripts)
    server.start()
    reports = REPO / ".reports" / f"e2e-hostd-{request.node.name}"
    shutil.rmtree(reports, ignore_errors=True)
    reports.mkdir(parents=True)
    processes: list[subprocess.Popen[str]] = []
    try:
        with gateway_factory(dial_out.root, reports / "gateway.log") as gateway:
            work = dial_out.root / "work"
            work.mkdir()
            harness = harness_factory(work, gateway, server, reports)
            _configure(harness, dial_out)
            for name, argv in (
                ("register", ["models", "register"]),
                ("probe", ["models", "probe"]),
            ):
                result = harness.run_cli(name, *argv, *harness.options(with_batch=False))
                assert result.returncode == 0, f"{name}: {result.stderr[-3000:]}"
            yield harness, processes
    finally:
        for process in processes:
            _stop(process)
        server.stop()
        _remove_orphans()


def _remove_orphans() -> None:
    """A daemon killed mid-trial never destroys its sandboxes; remove what it left."""
    listed = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"label=provider={INSTANCE}"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    ids = listed.stdout.split()
    if ids:
        subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, timeout=120, check=True)


def _batch_run(harness: Any, log: Path) -> subprocess.Popen[str]:
    handle = log.open("w", encoding="utf-8")
    return subprocess.Popen(
        [str(Path(sys.executable).with_name("spleef")), "batch", "run", *harness.options()],
        env=harness.env,
        cwd=REPO,
        stdout=handle,
        stderr=subprocess.STDOUT,
        text=True,
    )


def _batch_id(harness: Any) -> str:
    return str(yaml.safe_load((harness.config_dir / "batch.yaml").read_text())["batch"])


def test_a_batch_runs_its_trial_on_a_dial_out_host(
    scenario: tuple[Any, list[subprocess.Popen[str]]], dial_out: DialOut
) -> None:
    harness, processes = scenario
    # The daemon starts first: with no gateway listening it retries its registration.
    hostd = _start_hostd(dial_out, harness.reports / "hostd.log")
    processes.append(hostd.process)
    run = _batch_run(harness, harness.reports / "batch-run.log")
    processes.append(run)
    assert run.wait(timeout=RUN_TIMEOUT_S) == 0, (harness.reports / "batch-run.log").read_text()

    events = _events(harness.events_dir / f"{_batch_id(harness)}.jsonl")
    provisioned = {
        e["payload"]["role"]: e["payload"]["provider"]
        for e in events
        if e["type"] == "sandbox.provisioned"
    }
    assert provisioned == {"agent": INSTANCE, "verifier": INSTANCE}, provisioned
    assert [e["type"] for e in events if e["type"] == "trial.scored"] == ["trial.scored"]
    registered = [e for e in _events(harness.events_dir / "hosts.jsonl")]
    assert [e["type"] for e in registered][:1] == ["host.registered"]
    assert registered[0]["payload"]["providers"] == ["docker"]

    listed = harness.run_cli(
        "hosts-list", "hosts", "list", "--json", *harness.options(with_batch=False)
    )
    assert listed.returncode == 0, listed.stderr
    [host] = json.loads(listed.stdout)
    assert (host["host_id"], host["instance"], host["state"]) == (HOST_ID, INSTANCE, "active")
    assert [provider["name"] for provider in host["providers"]] == ["docker"]


@pytest.mark.slow_agent
def test_a_daemon_killed_mid_trial_fails_the_trial_as_infrastructure(
    scenario: tuple[Any, list[subprocess.Popen[str]]], dial_out: DialOut
) -> None:
    harness, processes = scenario
    hostd = _start_hostd(dial_out, harness.reports / "hostd.log")
    processes.append(hostd.process)
    run = _batch_run(harness, harness.reports / "batch-run.log")
    processes.append(run)
    log = harness.events_dir / f"{_batch_id(harness)}.jsonl"

    started = _await_event(log, lambda e: e["type"] == "round.started", run)
    hostd.kill()
    failed = _await_event(
        log,
        lambda e: (
            e.get("trial_id") == started["trial_id"]
            and (e["payload"].get("transition") or {}).get("to") == "failed_infra"
        ),
        run,
    )
    assert failed["type"] == "incident.opened"
    assert failed["payload"]["transition"]["from"] == "running"
    # Every retry fails on the missing host, so the cell ends Pending (exit 1).
    assert run.wait(timeout=RUN_TIMEOUT_S) == 1

    # The resident service, another process, finds the silent host in the store.
    service_log = (harness.reports / "service.log").open("w", encoding="utf-8")
    service = subprocess.Popen(
        [
            str(Path(sys.executable).with_name("spleef")),
            *("service", "serve", "--tick-s", "1"),
            *harness.options(with_batch=False)[:4],  # --models and --providers
        ],
        env=harness.env,
        cwd=REPO,
        stdout=service_log,
        stderr=subprocess.STDOUT,
        text=True,
    )
    processes.append(service)
    lost = _await_event(
        harness.events_dir / "hosts.jsonl", lambda e: e["type"] == "host.lost", service
    )
    assert lost["actor"] == "control-service"
    assert lost["payload"]["host_id"] == HOST_ID
    listed = harness.run_cli(
        "hosts-list", "hosts", "list", "--json", *harness.options(with_batch=False)
    )
    assert [host["state"] for host in json.loads(listed.stdout)] == ["lost"]
