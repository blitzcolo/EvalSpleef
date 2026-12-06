"""Human resume of a trial paused in verifying (PRD appendix B.2 ``paused_manual -> verifying``)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from evalspleef.control.batch.executor import TrialLeases, TrialOutcome
from evalspleef.control.batch.operations import OperationRefused, TrialOperations
from evalspleef.control.environment import sandbox_record
from evalspleef.control.ledger import CostLedger
from evalspleef.control.store.db import Database
from evalspleef.control.store.rows import TrialRow
from evalspleef.control.trial import EvaluationResult, Evaluator, TrialRunner
from evalspleef.control.trial.resume import ManualDecision, PausedVerification
from evalspleef.control.trial.retained import RetainedEvidence
from evalspleef.control.trial.testing import ScriptedEvaluator, make_result
from evalspleef.core.canary import CanaryRegistry
from evalspleef.core.events import EventEnvelope, EventType
from evalspleef.spi.errors import SandboxCreateError

from .conftest import BATCH, TRIAL_ID, assert_legal_transitions, make_lease
from .test_operations import assert_projected, db, finished
from .test_stops import HangingEvaluator

__all__ = ["db"]

DECISION = ManualDecision("alice", "judge panel restored after the outage", ("fake-judge",))


def candidate_tree(root: Path) -> Path:
    """What the evaluator exported and verified: the sanitised candidate tree."""
    tree = root / "export-final"
    (tree / "src").mkdir(parents=True)
    (tree / "solution.txt").write_text("work\n", encoding="utf-8")
    (tree / "src" / "app.py").write_text("print('ok')\n", encoding="utf-8")
    return tree


async def paused_trial(
    harness_factory: Any,
    rnd: Any,
    db: Database,
    tmp_path: Path,
    *,
    minor: str,
    judge_cost_usd: float = 0.0,
) -> tuple[Any, TrialOperations]:
    """A trial whose only round leaves ``minor`` failing and whose final verification
    cannot conclude on one rubric item, so it pauses for a human with retained evidence."""
    observed = make_result(failing=[minor], gates_pass=True)
    final = replace(
        make_result(failing=[minor], gates_pass=True, inconclusive=["judge-item"]),
        export_tree=candidate_tree(tmp_path),
        judge_cost_usd=judge_cost_usd,
    )
    h = await harness_factory(rounds=[rnd()], observations=[observed], final=final)
    h.runner.retain_root = tmp_path / "retained"
    return h, await finished(h, db)


GUEST = {"status": "measured", "os": "linux", "kernel": "resumed-verifier-kernel"}


def resumer(h: Any, final: EvaluationResult | Exception, evaluator: Evaluator | None = None) -> Any:
    """``reverify`` as the CLI wires it: a fresh runner, a fresh verifier, the agent gone.

    Opening the verifier appends its ``sandbox.provisioned`` event as the lease manager does.
    """

    async def reverify(
        row: TrialRow, paused: PausedVerification, evidence: RetainedEvidence
    ) -> TrialOutcome:
        assert evidence.tree.is_dir()
        trial = paused.planned_trial(row.batch_id, row.trial_id, h.pack.requirements)
        provider = h.providers["alpha"]

        async def open_verifier() -> Any:
            if isinstance(final, Exception):
                raise final
            handle = await make_lease(provider, trial, "verifier", "lease-verifier-resume")
            h.verifier_sandboxes.append(handle.sandbox)
            await h.events.append(
                EventEnvelope(
                    event_id="ev_resume_verifier",
                    ts="2026-11-08T10:00:00Z",
                    batch_id=BATCH,
                    type=EventType.SANDBOX_PROVISIONED,
                    actor="lease-manager",
                    trial_id=TRIAL_ID,
                    payload={
                        "lease_id": handle.lease_id,
                        "role": "verifier",
                        "provider": "alpha",
                        "guest": GUEST,
                    },
                )
            )
            return handle

        runner = TrialRunner(
            events=h.events,
            gateway=h.gateway,
            providers=h.runner.providers,
            resolve=h.runner.resolve,
            runner_factory=h.runner.runner_factory,
            evaluator=evaluator
            or ScriptedEvaluator(
                [make_result()], final if isinstance(final, EvaluationResult) else None
            ),
            canary=CanaryRegistry.from_dict(paused.canary_tokens),
            clock=h.clock,
            retain_root=h.runner.retain_root,
        )
        leases = TrialLeases(paused.agent_handle(), open_verifier)
        return await runner.resume_verifying(trial, leases, paused, DECISION)

    return reverify


async def test_a_verifying_pause_retains_the_verified_tree(
    harness_factory: Any, rnd: Any, db: Database, tmp_path: Path, minors: list[str]
) -> None:
    h, _ = await paused_trial(harness_factory, rnd, db, tmp_path, minor=minors[0])

    pause = (await h.of_type("incident.opened"))[-1]
    assert pause.payload["transition"]["event"] == "pause"
    paused = PausedVerification.from_payload(pause.payload["resume"])
    assert paused.evidence is not None
    assert paused.evidence.tree == tmp_path / "retained" / BATCH / TRIAL_ID
    assert (paused.evidence.tree / "src" / "app.py").read_text() == "print('ok')\n"
    assert sorted(paused.evidence.files) == ["solution.txt", "src/app.py"]
    assert paused.evidence.changed() == ()
    # The pre-fold defect state: the round's minor defect, not yet re-observed by the verdicts.
    assert [(d.rubric_item_id, str(d.status)) for d in paused.inputs.defects] == [
        (minors[0], "open")
    ]


async def test_resume_verifies_the_retained_tree_again_and_scores(
    harness_factory: Any, rnd: Any, db: Database, tmp_path: Path, minors: list[str]
) -> None:
    h, ops = await paused_trial(harness_factory, rnd, db, tmp_path, minor=minors[0])
    before = len(await h.log())

    row = await ops.resume_verifying(
        BATCH, TRIAL_ID, DECISION, resumer(h, make_result(gates_pass=True))
    )

    assert (row.state, row.validity) == ("scored", "valid")
    resumed = (await h.log())[before:]
    assert [(e.type.value, (e.payload.get("transition") or {}).get("event")) for e in resumed] == [
        ("incident.opened", "resume_verifying"),
        ("sandbox.provisioned", None),
        ("hardgate.result", None),
        ("hiddentest.result", None),
        ("grade.computed", "score"),
        ("canary.scanned", None),
        ("trial.scored", None),
    ]
    resume = resumed[0]
    assert resume.actor == "operator"
    assert (resume.payload["reviewer"], resume.payload["judges"]) == ("alice", ["fake-judge"])
    # A fresh verifier, never the destroyed agent's lease (I10).
    assert resumed[2].payload["verifier_lease_id"] == "lease-verifier-resume"
    # The new verdicts fold into the defect state recorded at the pause: the minor is fixed.
    inputs = resumed[4].payload["inputs"]
    assert [(d["rubric_item_id"], d["status"]) for d in inputs["defects"]] == [(minors[0], "fixed")]
    (grade,) = await ops.grades.list_by_trial(BATCH, TRIAL_ID)
    assert (grade.version, grade.decided_by) == (1, "auto")
    assert not (tmp_path / "retained" / BATCH / TRIAL_ID).exists()
    assert_legal_transitions((await h.log())[2:])  # after the lease prefix
    await assert_projected(h, db)


async def test_resume_refuses_evidence_changed_since_the_pause(
    harness_factory: Any, rnd: Any, db: Database, tmp_path: Path, minors: list[str]
) -> None:
    h, ops = await paused_trial(harness_factory, rnd, db, tmp_path, minor=minors[0])
    tree = tmp_path / "retained" / BATCH / TRIAL_ID
    (tree / "solution.txt").write_text("edited after the pause\n", encoding="utf-8")
    before = len(await h.log())

    with pytest.raises(OperationRefused, match=r"solution\.txt"):
        await ops.resume_verifying(BATCH, TRIAL_ID, DECISION, resumer(h, make_result()))

    assert len(await h.log()) == before
    row = await ops.trials.get(BATCH, TRIAL_ID)
    assert row is not None and row.state == "paused_manual"


async def test_resume_refuses_a_pause_that_kept_no_evidence(
    harness_factory: Any, rnd: Any, db: Database
) -> None:
    final = make_result(manual_reasons=["the judge returned no usable verdict"])
    h = await harness_factory(rounds=[rnd()], final=final)
    ops = await finished(h, db)

    with pytest.raises(OperationRefused, match="kept no evidence"):
        await ops.resume_verifying(BATCH, TRIAL_ID, DECISION, resumer(h, make_result()))


async def test_a_failed_reverification_pauses_again_on_the_same_evidence(
    harness_factory: Any, rnd: Any, db: Database, tmp_path: Path, minors: list[str]
) -> None:
    h, ops = await paused_trial(harness_factory, rnd, db, tmp_path, minor=minors[0])
    failure = SandboxCreateError("verifier image missing on the host")

    row = await ops.resume_verifying(BATCH, TRIAL_ID, DECISION, resumer(h, failure))

    assert (row.state, row.validity) == ("paused_manual", "manual")
    pause = (await h.of_type("incident.opened"))[-1]
    assert pause.payload["transition"]["event"] == "pause"
    assert "SandboxCreateError" in pause.payload["reasons"][0]
    again = PausedVerification.from_payload(pause.payload["resume"])
    assert again.evidence is not None and again.evidence.changed() == ()
    assert_legal_transitions((await h.log())[2:])  # after the lease prefix
    await assert_projected(h, db)
    # The human can resume once more, now with a verifier that starts.
    row = await ops.resume_verifying(
        BATCH, TRIAL_ID, DECISION, resumer(h, make_result(gates_pass=True))
    )
    assert row.state == "scored"


async def test_a_pause_from_verifying_outlives_the_window_with_its_evidence(
    harness_factory: Any, rnd: Any, db: Database, tmp_path: Path, minors: list[str]
) -> None:
    h, ops = await paused_trial(harness_factory, rnd, db, tmp_path, minor=minors[0])
    before = len(await h.log())
    ops.now = lambda: "2099-01-01T00:00:00Z"

    assert await ops.expire_paused(BATCH) == []

    assert len(await h.log()) == before
    row = await ops.trials.get(BATCH, TRIAL_ID)
    assert row is not None and (row.state, row.validity) == ("paused_manual", "manual")
    paused = PausedVerification.from_log(await h.log())
    assert paused is not None and paused.evidence is not None
    assert paused.evidence.changed() == ()


async def test_cancelling_a_resume_returns_the_trial_to_the_human_queue(
    harness_factory: Any, rnd: Any, db: Database, tmp_path: Path, minors: list[str]
) -> None:
    h, ops = await paused_trial(harness_factory, rnd, db, tmp_path, minor=minors[0])
    hanging = HangingEvaluator()
    task = asyncio.create_task(
        ops.resume_verifying(BATCH, TRIAL_ID, DECISION, resumer(h, make_result(), hanging))
    )
    await asyncio.wait_for(hanging.entered.wait(), timeout=10)  # verifying, mid-evaluation

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=10)

    log = await h.log()
    interrupted, pause = log[-2:]
    assert (interrupted.payload["kind"], interrupted.payload["exception"]) == (
        "resume_interrupted",
        "CancelledError",
    )
    assert pause.payload["transition"] == {
        "event": "pause",
        "from": "verifying",
        "to": "paused_manual",
    }
    again = PausedVerification.from_payload(pause.payload["resume"])
    assert again.evidence is not None and again.evidence.changed() == ()
    assert_legal_transitions(log[2:])  # after the lease prefix
    await assert_projected(h, db)
    row = await ops.resume_verifying(
        BATCH, TRIAL_ID, DECISION, resumer(h, make_result(gates_pass=True))
    )
    assert row.state == "scored"


async def test_a_resume_books_its_judge_spend_in_the_cost_ledger(
    harness_factory: Any, rnd: Any, db: Database, tmp_path: Path, minors: list[str]
) -> None:
    h, ops = await paused_trial(
        harness_factory, rnd, db, tmp_path, minor=minors[0], judge_cost_usd=0.25
    )
    ops.ledger = CostLedger(db)
    final = replace(make_result(gates_pass=True), judge_cost_usd=0.75)

    await ops.resume_verifying(BATCH, TRIAL_ID, DECISION, resumer(h, final))

    (entry,) = await ops.ledger.entries(BATCH)
    assert entry.entry_id == f"{BATCH}:{TRIAL_ID}:tokens:resume-1"
    assert (str(entry.kind), entry.source, entry.amount_usd) == ("tokens", "runner", 0.75)


async def test_a_resume_records_its_verifier_in_the_execution_environment(
    harness_factory: Any, rnd: Any, db: Database, tmp_path: Path, minors: list[str]
) -> None:
    h, ops = await paused_trial(harness_factory, rnd, db, tmp_path, minor=minors[0])

    row = await ops.resume_verifying(
        BATCH, TRIAL_ID, DECISION, resumer(h, make_result(gates_pass=True))
    )

    sandboxes = row.extensions["versions"]["execution_environment"]["sandboxes"]
    assert sandboxes["verifier"] == sandbox_record("alpha", GUEST)
    stored = await ops.trials.get(BATCH, TRIAL_ID)
    assert stored is not None and stored.extensions == row.extensions
