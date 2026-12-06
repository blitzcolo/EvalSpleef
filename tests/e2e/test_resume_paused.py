"""A trial paused in verifying, resumed by a human, on real local Docker (PRD appendix B.2).

``batch run`` without a judge panel leaves logic-001's llm_judge items inconclusive, so the
trial pauses for a human (B.6: judge unavailable goes to the manual queue, never a silent 0).
``trials resume`` from a second process, with the judge panel configured, verifies the
retained evidence again in a fresh verifier container and scores the trial.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

BATCH_ID = "2026-11-b1"


def _events(events_dir: Path, trial_id: str) -> list[dict[str, Any]]:
    lines = (events_dir / f"{BATCH_ID}.jsonl").read_text(encoding="utf-8").splitlines()
    return [e for e in map(json.loads, lines) if e.get("trial_id") == trial_id]


def _step(event: dict[str, Any]) -> str:
    payload = event.get("payload") or {}
    transition = (payload.get("transition") or {}).get("event")
    role = payload.get("role")
    return event["type"] + (f" @{transition}" if transition else "") + (f" {role}" if role else "")


def _containers(events: list[dict[str, Any]]) -> list[str]:
    """Containers still present for the leases this run's events provisioned."""
    leases = [e["payload"]["lease_id"] for e in events if e["type"] == "sandbox.provisioned"]
    found: list[str] = []
    for lease_id in leases:
        result = subprocess.run(
            ["docker", "ps", "-a", "--filter", f"label=lease={lease_id}", "-q"],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        found += result.stdout.split()
    return found


@pytest.mark.e2e
def test_a_trial_paused_on_its_judges_resumes_and_scores(
    tmp_path: Path, gateway: Any, fake_server: Any, harness_factory: Any
) -> None:
    reports = Path(__file__).resolve().parents[2] / ".reports" / "e2e-resume"
    shutil.rmtree(reports, ignore_errors=True)  # the JSONL event log appends across runs
    harness = harness_factory(tmp_path, gateway, fake_server, reports)
    batch = harness.config_dir / "batch.yaml"
    text = batch.read_text(encoding="utf-8")
    text = text.replace("models: [fake-ref-agent, fake-empty-agent]", "models: [fake-ref-agent]")
    text = text.replace("include: [logic-001, data-001, debug-001]", "include: [logic-001]")
    text = text.replace("epochs: 2", "epochs: 1")
    batch.write_text(text.replace("judges: [fake-judge]", "judges: []"), encoding="utf-8")
    with_judges = harness.config_dir / "batch-judges.yaml"
    with_judges.write_text(text, encoding="utf-8")

    for name, *argv in (
        ("models-register", "models", "register"),
        ("models-probe", "models", "probe"),
    ):
        result = harness.run_cli(name, *argv, *harness.options(with_batch=False))
        assert result.returncode == 0, result.stderr[-2000:]

    result = harness.run_cli("batch-run", "batch", "run", *harness.options())
    assert result.returncode == 0, result.stderr[-2000:]

    result = harness.run_cli("trials-list", "trials", "list", "--batch-id", BATCH_ID)
    assert result.returncode == 0, result.stderr[-2000:]
    (row,) = [line.split("\t") for line in result.stdout.splitlines() if line.strip()]
    trial_id, state, validity = row[0], row[1], row[2]
    assert (state, validity) == ("paused_manual", "manual")
    pause = [e for e in _events(harness.events_dir, trial_id) if _step(e).endswith("@pause")][-1]
    assert any("inconclusive" in reason for reason in pause["payload"]["reasons"])
    tree = Path(pause["payload"]["resume"]["evidence"]["tree"])
    assert (tree / "answer.json").is_file()
    before = _events(harness.events_dir, trial_id)
    assert len([e for e in before if e["type"] == "sandbox.provisioned"]) == 2
    assert _containers(before) == []  # both sandboxes went with the pause
    paused_at = len(_events(harness.events_dir, trial_id))

    options = [o if o != str(batch) else str(with_judges) for o in harness.options()]
    result = harness.run_cli(
        "trials-resume",
        "trials",
        "resume",
        "--batch-id",
        BATCH_ID,
        "--trial-id",
        trial_id,
        "--reviewer",
        "e2e-reviewer",
        "--reason",
        "judge panel configured after the pause",
        *options,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert f"{trial_id}  -> scored" in result.stdout

    resumed = _events(harness.events_dir, trial_id)[paused_at:]
    steps = [_step(event) for event in resumed]
    (reports / "resumed-events.txt").write_text("\n".join(steps) + "\n", encoding="utf-8")
    assert steps[0] == "incident.opened @resume_verifying"
    assert resumed[0]["actor"] == "operator"
    assert resumed[0]["payload"]["judges"] == ["fake-judge"]
    assert "sandbox.provisioned verifier" in steps
    assert "judge.verdict" in steps
    assert steps.index("grade.computed @score") < steps.index("trial.scored")
    assert steps[-1] == "trial.scored"
    verifier = next(e for e in resumed if _step(e) == "sandbox.provisioned verifier")
    gates = next(e for e in resumed if e["type"] == "hardgate.result")
    assert gates["payload"]["verifier_lease_id"] == verifier["payload"]["lease_id"]
    assert gates["payload"]["passed"] is True
    assert not tree.exists()  # settled: the retained evidence is gone
    assert _containers(resumed) == []

    result = harness.run_cli("trials-list-after", "trials", "list", "--batch-id", BATCH_ID)
    (row,) = [line.split("\t") for line in result.stdout.splitlines() if line.strip()]
    assert (row[1], row[2]) == ("scored", "valid")
    assert row[3].startswith("v1 ") and row[3].endswith("(auto)")

    connection = sqlite3.connect(harness.store_path)
    try:
        booked = connection.execute(
            "SELECT entry_id, kind, source FROM cost_ledger WHERE batch_id = ? ORDER BY entry_id",
            (BATCH_ID,),
        ).fetchall()
        (extensions,) = connection.execute(
            "SELECT extensions FROM trial WHERE trial_id = ?", (trial_id,)
        ).fetchone()
    finally:
        connection.close()
    assert (f"{BATCH_ID}:{trial_id}:tokens:resume-1", "tokens", "runner") in booked
    sandbox = json.loads(extensions)["versions"]["execution_environment"]["sandboxes"]
    guest = verifier["payload"]["guest"]
    assert sandbox["verifier"] == {"provider_instance": verifier["payload"]["provider"], **guest}
