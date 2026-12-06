"""A live `batch run` paused and resumed by a human, on real local Docker (PRD B.2, P5).

The scripted agent writes logic-001's answer and then waits for ``/workspace/resume-signal``
inside its container, so its turn is really in flight when ``trials pause`` lands. The first
run resumes and scores on the same lease and endpoint, with the container's name carrying the
extended expiry (labels are immutable). The second run never resumes: the short window ends
the trial invalid (P5) and its container is destroyed.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from .conftest import SPLEEF_BIN, _build_ref_scripts, _make_server

REPO = Path(__file__).resolve().parents[2]
BATCH_ID = "2026-11-b1"
TRIAL_ID = "logic-001.fake-ref-agent.terminus.e1.t01"
REPORTS = REPO / ".reports" / "e2e-interrupt"


def _until(check: Callable[[], Any], timeout_s: float, what: str) -> Any:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def _events(harness: Any, trial_id: str) -> list[dict[str, Any]]:
    path = harness.events_dir / f"{BATCH_ID}.jsonl"
    if not path.is_file():
        return []
    return [
        event
        for event in (json.loads(line) for line in path.read_text().splitlines() if line.strip())
        if event.get("trial_id") == trial_id
    ]


def _containers(trial_id: str) -> list[str]:
    result = subprocess.run(
        ["docker", "ps", "-aq", "--filter", f"label=trial={trial_id}"],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return result.stdout.split()


def _exec(container: str, *argv: str) -> None:
    subprocess.run(
        ["docker", "exec", container, *argv], capture_output=True, timeout=30, check=True
    )


@pytest.fixture
def waiting_server() -> Iterator[Any]:
    scripts = dict(_build_ref_scripts())
    logic = scripts["logic-001"]
    scripts["logic-001"] = replace(
        logic,
        command=logic.command
        + "\nfor i in $(seq 1 240); do [ -f /workspace/resume-signal ] && break; sleep 1; done",
    )
    server = _make_server(scripts)
    server.start()
    yield server
    server.stop()


def _prepare(harness: Any) -> None:
    batch = harness.config_dir / "batch.yaml"
    text = batch.read_text(encoding="utf-8")
    text = text.replace("models: [fake-ref-agent, fake-empty-agent]", "models: [fake-ref-agent]")
    text = text.replace("include: [logic-001, data-001, debug-001]", "include: [logic-001]")
    text = text.replace("epochs: 2", "epochs: 1")
    batch.write_text(text, encoding="utf-8")
    for name, *argv in (
        ("models-register", "models", "register"),
        ("models-probe", "models", "probe"),
    ):
        result = harness.run_cli(name, *argv, *harness.options(with_batch=False))
        assert result.returncode == 0, result.stderr[-2000:]


def _start_batch(
    harness: Any, name: str, extra_env: dict[str, str] | None = None
) -> subprocess.Popen[str]:
    log = harness.reports / f"{name}.log"
    handle = log.open("w", encoding="utf-8")
    process = subprocess.Popen(
        [str(SPLEEF_BIN), "batch", "run", *harness.options()],
        env=os.environ | harness.env | (extra_env or {}),
        cwd=REPO,
        stdout=handle,
        stderr=subprocess.STDOUT,
        text=True,
    )
    process._log_handle = handle  # type: ignore[attr-defined]
    return process


def _running_trial(harness: Any) -> tuple[str, str]:
    def ready() -> tuple[str, str] | None:
        for event in _events(harness, TRIAL_ID):
            if event["type"] == "sandbox.provisioned" and event["payload"]["role"] == "agent":
                containers = _containers(TRIAL_ID)
                if containers:
                    return containers[0], event["payload"]["lease_id"]
        return None

    container, lease_id = _until(ready, 120, "the trial's agent container")
    _until(
        lambda: (
            subprocess.run(
                ["docker", "exec", container, "test", "-f", "/workspace/answer.json"],
                capture_output=True,
            ).returncode
            == 0
        ),
        60,
        "the agent's turn to be waiting in the sandbox",
    )
    return container, lease_id


def _inspect(container: str) -> dict[str, Any]:
    result = subprocess.run(
        ["docker", "inspect", container], capture_output=True, text=True, timeout=30, check=True
    )
    return json.loads(result.stdout)[0]


@pytest.mark.e2e
def test_pause_and_resume_a_live_trial_on_the_same_sandbox(
    tmp_path: Path, gateway: Any, waiting_server: Any, harness_factory: Any
) -> None:
    harness = harness_factory(tmp_path, gateway, waiting_server, REPORTS / "resume")
    _prepare(harness)
    process = _start_batch(harness, "batch-run")
    try:
        container, lease_id = _running_trial(harness)
        before = _inspect(container)
        first_expiry = int(before["Config"]["Labels"]["spleef.expires_at"])

        result = harness.run_cli(
            "trials-pause",
            "trials",
            "pause",
            "--batch-id",
            BATCH_ID,
            "--trial-id",
            TRIAL_ID,
            "--reviewer",
            "e2e-reviewer",
            "--reason",
            "watching the agent work",
        )
        assert result.returncode == 0, result.stderr[-2000:]
        assert "-> paused_manual" in result.stdout

        held = _inspect(container)
        assert held["State"]["Running"] is True
        assert held["Name"].endswith(
            tuple(f".expires-{n}" for n in [int(held["Name"].rsplit("-", 1)[-1])])
        )
        extended = int(held["Name"].rsplit(".expires-", 1)[-1])
        assert extended > first_expiry
        (REPORTS / "resume" / "held-container.json").write_text(json.dumps(held, indent=2))

        result = harness.run_cli(
            "trials-resume",
            "trials",
            "resume",
            "--batch-id",
            BATCH_ID,
            "--trial-id",
            TRIAL_ID,
            "--to",
            "running",
            "--reviewer",
            "e2e-reviewer",
            "--reason",
            "seen enough, let it finish",
        )
        assert result.returncode == 0, result.stderr[-2000:]
        assert "-> running" in result.stdout

        _exec(container, "touch", "/workspace/resume-signal")
        assert process.wait(timeout=180) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30)
        process._log_handle.close()  # type: ignore[attr-defined]

    events = _events(harness, TRIAL_ID)
    agents = [
        e for e in events if e["type"] == "sandbox.provisioned" and e["payload"]["role"] == "agent"
    ]
    assert len(agents) == 1 and agents[0]["payload"]["lease_id"] == lease_id
    kinds = [e["payload"].get("kind") for e in events if e["type"] == "incident.opened"]
    assert "manual_interrupt" in kinds and "manual_resume" in kinds
    assert events[-1]["type"] == "trial.scored"
    assert _containers(TRIAL_ID) == []


@pytest.mark.e2e
def test_an_interrupt_left_past_its_window_is_invalid_and_loses_its_sandbox(
    tmp_path: Path, gateway: Any, waiting_server: Any, harness_factory: Any
) -> None:
    harness = harness_factory(tmp_path, gateway, waiting_server, REPORTS / "expire")
    _prepare(harness)
    process = _start_batch(harness, "batch-run-expire", {"SPLEEF_MANUAL_WINDOW_S": "5"})
    try:
        _running_trial(harness)
        result = harness.run_cli(
            "trials-pause",
            "trials",
            "pause",
            "--batch-id",
            BATCH_ID,
            "--trial-id",
            TRIAL_ID,
            "--reviewer",
            "e2e-reviewer",
            "--reason",
            "no resume is coming",
        )
        assert result.returncode == 0, result.stderr[-2000:]
        assert process.wait(timeout=180) != 0  # the cell ends Pending without a scored trial
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=30)
        process._log_handle.close()  # type: ignore[attr-defined]

    events = _events(harness, TRIAL_ID)
    expired = [e for e in events if e["payload"].get("kind") == "manual_timeout"]
    assert expired and expired[-1]["payload"]["code"] == "P5"
    assert expired[-1]["payload"]["transition"]["to"] == "invalid"
    assert _containers(TRIAL_ID) == []
    connection = sqlite3.connect(harness.store_path)
    try:
        (state, validity) = connection.execute(
            "SELECT state, validity FROM trial WHERE trial_id = ?", (TRIAL_ID,)
        ).fetchone()
    finally:
        connection.close()
    assert (state, validity) == ("invalid", "invalid")
