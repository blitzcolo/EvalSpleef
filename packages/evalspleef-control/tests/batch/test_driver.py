"""Batch driver: concurrency under the capacity ceiling, retries, lost hosts and teardown."""

from __future__ import annotations

import asyncio
import os

import pytest

from evalspleef.control.events import verify_projection
from evalspleef.control.ledger import CostEntry, CostKind, CostLedger
from evalspleef.control.scheduling import CapacitySpec, HostSpec, next_trial_id
from evalspleef.core.batch import BatchState, IllegalBatchTransition
from evalspleef.core.events import EventType
from evalspleef.core.models import CellStatus, Validity
from evalspleef.spi.errors import (
    CapabilityNotSupported,
    EndpointUnavailable,
    SandboxCreateError,
    SandboxLost,
)
from evalspleef.spi.model import EndpointState

BATCH = "2026-11-b1"
TRIAL = "web-001.alpha.terminus.e1.t01"


def attempt_ids(count: int) -> list[str]:
    return [f"web-001.alpha.terminus.e1.t{n:02d}" for n in range(1, count + 1)]


async def test_thirty_trials_run_concurrently_within_the_capacity_ceiling(build) -> None:
    # The ceiling counts sandboxes, not trials: each admitted trial reserves its agent and
    # its verifier slot, so a ceiling of 4 admits 2 trials and the 4 sandboxes they hold
    # stay within the provider quota of 8 behind the ceiling.
    h = await build(
        n_models=3,
        n_tasks=10,
        capacity=[
            CapacitySpec(
                "docker-a", declared_max_concurrency=8, preflight_quota=6, configured_limit=4
            )
        ],
        provider_quota=8,
    )
    assert len(h.plan.trials) == 30
    h.executor.gate = asyncio.Event()  # hold the first trials inside the executor
    h.driver.freeze(lint_passed=True, budget_approved=True)
    run = asyncio.create_task(h.driver.run())
    async with asyncio.timeout(10):
        for _ in range(2):
            await h.executor.arrived.get()
    # Two trials are in flight, holding four sandbox slots, and the other 28 wait.
    assert h.executor.running == 2
    assert h.scheduler.capacity("docker-a").in_use == 4
    assert h.scheduler.pending == 28
    h.executor.gate.set()

    result = await asyncio.wait_for(run, timeout=30)

    assert h.executor.peak == 2
    rows = await h.trials.list_by_batch(BATCH)
    assert len(rows) == 30
    assert {row.state for row in rows} == {"scored"}
    assert result.state is BatchState.GRADED
    assert h.scheduler.capacity("docker-a").in_use == 0
    sandboxes = h.providers["docker-a"].created_sandboxes()
    assert len(sandboxes) == 60  # one agent and one verifier sandbox per trial
    assert all(sandbox.destroyed for sandbox in sandboxes)
    for row in rows:
        leases = await h.lease_rows.list_by_trial(row.trial_id)
        assert sorted(lease.role for lease in leases) == ["agent", "verifier"]
        assert all(lease.destroyed_at is not None for lease in leases)
    assert all(agent != verifier for agent, verifier in h.executor.leases_seen.values())
    for event_type, expected in [
        (EventType.TRIAL_CREATED, 30),
        (EventType.TRIAL_LEASED, 30),
        (EventType.TRIAL_SCORED, 30),
        (EventType.TEARDOWN_COMPLETED, 60),
    ]:
        assert len(await h.events_of(event_type)) == expected


async def test_results_reach_the_report_the_grade_table_and_the_freeze_hash(build) -> None:
    h = await build(n_models=2, n_tasks=2, epochs=3)  # core needs two counted epochs per cell

    result = await h.freeze_and_run()

    cells = result.report.build_cells()
    assert len(cells) == 4
    assert {cell.status for cell in cells} == {CellStatus.SCORED}
    assert {str(cell.tier) for cell in cells} == {"A"}
    assert {cell.trial_count for cell in cells} == {3}
    grades = await h.grades.list_by_trial(BATCH, TRIAL)
    assert [(g.version, g.tier, g.status) for g in grades] == [(1, "A", "final")]
    assert result.version_matrix_hash == h.freeze.version_matrix_hash
    rows = await h.trials.list_by_batch(BATCH)
    assert {row.extensions["freeze_hash"] for row in rows} == {result.version_matrix_hash}


async def test_the_grade_row_records_the_deciding_rule(build) -> None:
    h = await build(n_models=2, n_tasks=2, epochs=3)

    await h.freeze_and_run()

    grades = await h.grades.list_by_trial(BATCH, TRIAL)
    assert [g.rule_id for g in grades] == ["G-FIXTURE"]


async def test_skipped_cells_appear_in_the_report_with_their_reason(build, task_factory) -> None:
    h = await build(tasks=[task_factory("web-001"), task_factory("web-002", gpu=True)], epochs=3)

    result = await h.freeze_and_run()

    cells = {cell.cell_id: cell for cell in result.report.build_cells()}
    assert cells["web-001.alpha.terminus"].status is CellStatus.SCORED
    assert cells["web-002.alpha.terminus"].status is CellStatus.SKIP
    assert cells["web-002.alpha.terminus"].skip_reason == "capability:gpu"
    assert sorted(h.executor.calls) == [f"web-001.alpha.terminus.e{n}.t01" for n in (1, 2, 3)]


async def test_running_before_freeze_is_an_illegal_transition(build) -> None:
    h = await build()

    with pytest.raises(IllegalBatchTransition):
        await h.driver.run()

    assert h.executor.calls == []


async def test_infra_failure_is_retried_as_a_new_record_with_the_next_index(build) -> None:
    h = await build()
    ids = attempt_ids(3)
    h.executor.raises[ids[0]] = SandboxLost("host went away")
    h.executor.raises[ids[1]] = SandboxLost("host went away again")

    result = await h.freeze_and_run()

    assert h.executor.calls == ids
    rows = {row.trial_id: row for row in await h.trials.list_by_batch(BATCH)}
    assert [(rows[i].state, rows[i].validity) for i in ids] == [
        ("invalid", "invalid"),
        ("invalid", "invalid"),
        ("scored", "valid"),
    ]
    assert [rows[i].extensions["retry_of"] for i in ids] == [None, ids[0], ids[1]]
    assert [rows[i].extensions["attempt"] for i in ids] == [0, 1, 2]
    assert [(rows[i].epoch, rows[i].idx) for i in ids] == [(1, 1), (1, 2), (1, 3)]
    invalidated = await h.events_of(EventType.TRIAL_INVALIDATED)
    assert [(e.trial_id, e.payload["retry"], e.payload["next_trial_id"]) for e in invalidated] == [
        (ids[0], True, ids[1]),
        (ids[1], True, ids[2]),
    ]
    assert [t.validity for t in result.report.trials] == [
        Validity.INVALID,
        Validity.INVALID,
        Validity.VALID,
    ]


async def test_retries_stop_after_three_and_the_chain_ends_invalid(build) -> None:
    h = await build()
    ids = attempt_ids(5)
    for trial_id in ids:
        h.executor.raises[trial_id] = SandboxLost("still broken")

    await h.freeze_and_run()

    assert h.executor.calls == ids[:4]  # the original attempt plus three retries
    rows = {row.trial_id: row for row in await h.trials.list_by_batch(BATCH)}
    assert sorted(rows) == ids[:4]
    assert {row.state for row in rows.values()} == {"invalid"}
    invalidated = await h.events_of(EventType.TRIAL_INVALIDATED)
    assert [e.payload["retry"] for e in invalidated] == [True, True, True, False]
    assert invalidated[-1].payload["next_trial_id"] is None
    assert next_trial_id(ids[3]) == ids[4]  # the numbering would continue, the budget does not


async def test_provider_create_failure_counts_as_infra_failure(build) -> None:
    h = await build()
    h.providers["docker-a"].fail_next_creates(1, SandboxCreateError("image pull failed"))

    await h.freeze_and_run()

    ids = attempt_ids(2)
    assert h.executor.calls == [ids[1]]  # the first attempt never reached the executor
    rows = {row.trial_id: row for row in await h.trials.list_by_batch(BATCH)}
    assert (rows[ids[0]].state, rows[ids[1]].state) == ("invalid", "scored")
    assert h.scheduler.capacity("docker-a").in_use == 0
    # The never-leased attempt goes pending -> invalid in the log as well.
    assert (await verify_projection(h.events, h.db, batch_id=BATCH)).ok


async def test_trial_rows_are_projections_of_the_event_log(build) -> None:
    """Scored, retried and refused trials all replay to their stored row state."""
    h = await build(n_tasks=3)
    h.executor.raises["web-001.alpha.terminus.e1.t01"] = SandboxLost("host went away")
    h.executor.raises["web-002.alpha.terminus.e1.t01"] = CapabilityNotSupported("gpu")

    await h.freeze_and_run()

    rows = {row.trial_id: row.state for row in await h.trials.list_by_batch(BATCH)}
    assert rows == {
        "web-001.alpha.terminus.e1.t01": "invalid",
        "web-001.alpha.terminus.e1.t02": "scored",
        "web-002.alpha.terminus.e1.t01": "invalid",
        "web-003.alpha.terminus.e1.t01": "scored",
    }
    report = await verify_projection(h.events, h.db, batch_id=BATCH)
    assert report.checked == 4
    assert report.ok, report.mismatches


async def test_each_trial_books_its_model_spend_in_the_cost_ledger(build) -> None:
    h = await build(n_tasks=2)
    h.executor.raises["web-002.alpha.terminus.e1.t01"] = CapabilityNotSupported("gpu")

    await h.freeze_and_run()

    entries = await CostLedger(h.db).entries(BATCH, kind=CostKind.TOKENS)
    # The scored trial carries agent 1.5 + judge 0.25 + simulated user 0.05 USD; the trial
    # refused before its agent started spent nothing and has no record to book.
    assert [(e.entry_id, e.source, e.quantity) for e in entries] == [
        ("2026-11-b1:web-001.alpha.terminus.e1.t01:tokens", "runner", 4000.0)
    ]
    assert entries[0].amount_usd == pytest.approx(1.8)


async def test_trial_rows_carry_the_versions_recorded_at_start(build) -> None:
    h = await build(n_tasks=2)
    h.executor.raises["web-002.alpha.terminus.e1.t01"] = CapabilityNotSupported("gpu")

    await h.freeze_and_run()

    rows = {row.trial_id: row for row in await h.trials.list_by_batch(BATCH)}
    scored = rows["web-001.alpha.terminus.e1.t01"]
    assert scored.extensions["versions"] == {
        "task_version": "1.0.0",
        "model_version": "alpha@1",
        "shell_version": "t@1",
    }
    # A trial that failed before its agent started has no versions to copy.
    assert "versions" not in rows["web-002.alpha.terminus.e1.t01"].extensions


async def test_the_verifier_guest_measured_at_lease_joins_the_trial_row(build) -> None:
    h = await build()
    agent_entry = {"provider_instance": "docker-a", "status": "measured", "guest": {}}
    h.executor.extra_versions = {
        "execution_environment": {"provider": {}, "sandboxes": {"agent": agent_entry}}
    }

    await h.freeze_and_run()

    (row,) = await h.trials.list_by_batch(BATCH)
    sandboxes = row.extensions["versions"]["execution_environment"]["sandboxes"]
    (verifier_event,) = [
        e
        for e in await h.events_of(EventType.SANDBOX_PROVISIONED)
        if e.payload["role"] == "verifier"
    ]
    assert sandboxes["agent"] == agent_entry
    assert sandboxes["verifier"] == {
        "provider_instance": "docker-a",
        **verifier_event.payload["guest"],
    }
    assert sandboxes["verifier"]["status"] == "measured"
    assert sandboxes["verifier"]["guest"]["kernel"] == os.uname().release


async def test_non_infrastructure_errors_are_not_retried(build) -> None:
    h = await build()
    h.executor.raises[TRIAL] = CapabilityNotSupported("gpu")

    await h.freeze_and_run()

    assert h.executor.calls == [TRIAL]
    rows = await h.trials.list_by_batch(BATCH)
    assert [(row.trial_id, row.state) for row in rows] == [(TRIAL, "invalid")]
    invalidated = (await h.events_of(EventType.TRIAL_INVALIDATED))[0]
    assert invalidated.payload["outcome"] == "invalid"
    assert invalidated.payload["retry"] is False


async def test_lost_host_requeues_its_trials_as_new_records_on_the_surviving_host(build) -> None:
    hosts = CapacitySpec("docker-a", hosts=(HostSpec("h1", slots=2), HostSpec("h2", slots=2)))
    h = await build(n_models=2, n_tasks=2, capacity=[hosts])
    h.executor.gate = asyncio.Event()
    h.driver.freeze(lint_passed=True, budget_approved=True)
    run = asyncio.create_task(h.driver.run())
    async with asyncio.timeout(5):
        await h.executor.arrived.get()
        await h.executor.arrived.get()  # one trial on each host, holding both its slots

    loss = await h.driver.host_lost("docker-a", "h1")
    h.executor.gate.set()
    result = await asyncio.wait_for(run, timeout=10)

    assert len(loss.trial_ids) == 1
    lost_id = loss.trial_ids[0]
    retried_id = next_trial_id(lost_id)
    rows = {row.trial_id: row for row in await h.trials.list_by_batch(BATCH)}
    assert rows[lost_id].state == "invalid"
    assert rows[retried_id].state == "scored"
    assert rows[retried_id].extensions["retry_of"] == lost_id
    invalidated = [
        e for e in await h.events_of(EventType.TRIAL_INVALIDATED) if e.trial_id == lost_id
    ]
    assert len(invalidated) == 1
    assert invalidated[0].payload["reason"].startswith("host lost")
    assert invalidated[0].payload["next_trial_id"] == retried_id
    drained = await h.events_of(EventType.HOST_DRAINED)
    assert [e.payload["trial_ids"] for e in drained] == [[lost_id]]
    assert result.host_losses == (loss,)
    retry_leases = await h.lease_rows.list_by_trial(retried_id)
    assert {lease.host_id for lease in retry_leases if lease.role == "agent"} == {"h2"}
    assert len([row for row in rows.values() if row.state == "scored"]) == 4
    assert all(s.destroyed for s in h.providers["docker-a"].created_sandboxes())
    assert h.executor.calls.count(lost_id) == 1


async def test_stale_hosts_are_drained_with_an_event(build) -> None:
    hosts = CapacitySpec("docker-a", hosts=(HostSpec("h1", slots=1), HostSpec("h2", slots=1)))
    h = await build(capacity=[hosts])

    h.clock.advance(61)
    losses = await h.driver.sweep_hosts()

    assert sorted(loss.host_id for loss in losses) == ["h1", "h2"]
    drained = await h.events_of(EventType.HOST_DRAINED)
    assert sorted(e.payload["host_id"] for e in drained) == ["h1", "h2"]


async def test_trial_without_any_remaining_capacity_is_invalid_not_retried(build) -> None:
    hosts = CapacitySpec("docker-a", hosts=(HostSpec("h1", slots=2),))
    h = await build(n_tasks=2, capacity=[hosts])
    h.executor.gate = asyncio.Event()
    h.driver.freeze(lint_passed=True, budget_approved=True)
    run = asyncio.create_task(h.driver.run())
    async with asyncio.timeout(5):
        running = await h.executor.arrived.get()

    await h.driver.host_lost("docker-a", "h1")
    result = await asyncio.wait_for(run, timeout=10)

    rows = {row.trial_id: row for row in await h.trials.list_by_batch(BATCH)}
    assert rows[running].state == "invalid"
    # The retry and the second task can never be hosted: invalid with a capacity reason.
    assert {row.state for row in rows.values()} == {"invalid"}
    reasons = [e.payload["reason"] for e in await h.events_of(EventType.TRIAL_INVALIDATED)]
    assert any(reason.startswith("CapacityUnavailable") for reason in reasons)
    assert result.state is BatchState.GRADED


async def test_sandboxes_are_destroyed_and_the_slot_freed_when_the_executor_crashes(
    build,
) -> None:
    h = await build()
    h.executor.raises[TRIAL] = RuntimeError("executor bug")

    with pytest.raises(ExceptionGroup) as crashed:
        await h.freeze_and_run()

    assert crashed.group_contains(RuntimeError, match="executor bug")
    assert h.scheduler.capacity("docker-a").in_use == 0
    sandboxes = h.providers["docker-a"].created_sandboxes()
    assert sandboxes
    assert all(sandbox.destroyed for sandbox in sandboxes)
    leases = await h.lease_rows.list_by_trial(TRIAL)
    assert leases
    assert all(lease.destroyed_at is not None for lease in leases)


async def _book(h, amount_usd: float) -> None:
    await CostLedger(h.db).record(
        CostEntry(
            entry_id="earlier:tokens",
            batch_id=BATCH,
            kind=CostKind.TOKENS,
            source="runner",
            amount_usd=amount_usd,
            quantity=0.0,
            unit="tokens",
            period="2026-11",
        )
    )


async def test_a_trial_that_would_overrun_the_booked_batch_budget_is_not_dispatched(build) -> None:
    h = await build(budget_cap=30.0)  # one trial, 15 USD cap: fits the cap at freeze
    await _book(h, 20.0)

    await h.freeze_and_run()

    assert h.executor.calls == []
    rows = {row.trial_id: (row.state, row.validity) for row in await h.trials.list_by_batch(BATCH)}
    assert rows == {TRIAL: ("invalid", "invalid")}
    [stop] = await h.events_of(EventType.BUDGET_THRESHOLD)
    assert (stop.trial_id, stop.payload["used"], stop.payload["limit"]) == (TRIAL, 20.0, 30.0)
    invalidated = await h.events_of(EventType.TRIAL_INVALIDATED)
    assert [e.payload["retry"] for e in invalidated] == [False]


async def test_trials_in_flight_count_against_the_batch_budget_at_dispatch(build) -> None:
    h = await build(n_tasks=2, budget_cap=30.0)  # two 15 USD trials fit exactly at freeze
    await _book(h, 10.0)  # leaves room for one worst case, not two

    await h.freeze_and_run()

    assert len(h.executor.calls) == 1
    states = sorted(row.state for row in await h.trials.list_by_batch(BATCH))
    assert states == ["invalid", "scored"]
    # The admitted trial commits 25 of 30 USD, past the 80 % quota-near notice.
    [near, stop] = await h.events_of(EventType.BUDGET_THRESHOLD)
    assert (near.payload["threshold"], near.payload["used"]) == (0.8, 25.0)
    assert (stop.payload["action"], stop.payload["used"]) == ("stop_dispatch", 25.0)


class ScriptedStates:
    """Endpoint states in call order; the last one repeats."""

    def __init__(self, *states: EndpointState) -> None:
        self._states = list(states)

    async def state(self, endpoint_id: str) -> EndpointState:
        return self._states.pop(0) if len(self._states) > 1 else self._states[0]


async def test_dispatch_waits_while_a_self_deployed_endpoint_sleeps(build, model_factory) -> None:
    states = ScriptedStates(
        EndpointState.WARM,  # the Running guard
        EndpointState.SLEEPING,
        EndpointState.SLEEPING,
        EndpointState.WARM,
    )
    model = model_factory("alpha", self_deployed=True, revision="a" * 40)
    h = await build(models=[model], endpoint_states=states)

    await h.freeze_and_run()

    assert h.sleeps == [30.0, 30.0]
    assert len(h.executor.calls) == 1
    notices = [
        e.payload
        for e in await h.events_of(EventType.INCIDENT_OPENED)
        if str(e.payload.get("kind", "")).startswith("dispatch_")
    ]
    assert [(n["kind"], n["state"]) for n in notices] == [
        ("dispatch_paused", "sleeping"),
        ("dispatch_resumed", "warm"),
    ]


async def test_provider_failures_back_off_exponentially_up_to_five_retries(build) -> None:
    h = await build()
    ids = attempt_ids(4)
    for trial_id in ids[:3]:
        h.executor.raises[trial_id] = EndpointUnavailable("upstream 503")

    await h.freeze_and_run()

    assert h.executor.calls == ids
    assert h.sleeps == [2.0, 4.0, 8.0]
    rows = {row.trial_id: row.state for row in await h.trials.list_by_batch(BATCH)}
    assert [rows[i] for i in ids] == ["invalid", "invalid", "invalid", "scored"]


async def test_a_trial_whose_provider_keeps_failing_runs_again_after_the_batch(build) -> None:
    h = await build(n_tasks=2)
    ids = attempt_ids(7)
    for trial_id in ids[:6]:  # the original attempt plus five provider retries
        h.executor.raises[trial_id] = EndpointUnavailable("upstream 503")

    await h.freeze_and_run()

    other = "web-002.alpha.terminus.e1.t01"
    assert h.executor.calls.index(other) < h.executor.calls.index(ids[6])
    assert h.executor.calls[-1] == ids[6]
    assert h.sleeps == [2.0, 4.0, 8.0, 16.0, 32.0]
    rows = {row.trial_id: row for row in await h.trials.list_by_batch(BATCH)}
    assert (rows[ids[6]].state, rows[ids[6]].extensions["retry_of"]) == ("scored", ids[5])
    invalidated = {e.trial_id: e.payload for e in await h.events_of(EventType.TRIAL_INVALIDATED)}
    assert (invalidated[ids[5]]["deferred"], invalidated[ids[5]]["next_trial_id"]) == (True, ids[6])


async def test_a_deferred_trial_is_not_deferred_twice(build) -> None:
    h = await build()
    ids = attempt_ids(13)
    for trial_id in ids:
        h.executor.raises[trial_id] = EndpointUnavailable("upstream 503")

    await h.freeze_and_run()

    assert h.executor.calls == ids[:12]  # two chains of six attempts, then it stops
    rows = {row.trial_id: row.state for row in await h.trials.list_by_batch(BATCH)}
    assert sorted(rows) == ids[:12]
    assert set(rows.values()) == {"invalid"}
    last = (await h.events_of(EventType.TRIAL_INVALIDATED))[-1]
    assert (last.trial_id, last.payload["deferred"], last.payload["next_trial_id"]) == (
        ids[11],
        False,
        None,
    )


async def test_two_batches_with_the_same_config_share_one_result_store(build) -> None:
    """NFR-01 rerun stability: the same config runs twice against one store (2026-11 defect:
    the trial ids collide because they do not include the batch, so the second run's
    trial rows overwrote the first and its grade version 1 re-insert failed)."""
    first = await build(batch="2026-11-b1")
    one = await first.freeze_and_run()
    # The same config planned again: identical trial ids, one shared store and event log.
    second = await build(batch="2026-11-b2", db=first.db, events=first.events)
    two = await second.freeze_and_run()

    assert one.state is BatchState.GRADED and two.state is BatchState.GRADED
    for harness, batch in ((first, "2026-11-b1"), (second, "2026-11-b2")):
        rows = await harness.trials.list_by_batch(batch)
        assert len(rows) == 1 and rows[0].trial_id == TRIAL
        assert {row.state for row in rows} == {"scored"}
        for row in rows:
            grades = await harness.grades.list_by_trial(row.batch_id, row.trial_id)
            assert [(g.version, g.tier) for g in grades] == [(1, "A")]
        # The batch's events replay cleanly against its own projection rows.
        report = await verify_projection(harness.events, harness.db, batch_id=batch)
        assert report.ok, report.mismatches
    # The first batch's rows survived the second run: both stores stay readable.
    reruns = {row.batch_id: row for row in await first.trials.list_by_batch("2026-11-b1")}
    assert list(reruns) == ["2026-11-b1"] and reruns["2026-11-b1"].state == "scored"
    reruns = {row.batch_id: row for row in await second.trials.list_by_batch("2026-11-b2")}
    assert list(reruns) == ["2026-11-b2"] and reruns["2026-11-b2"].state == "scored"
    # Both batches booked their token cost under batch-scoped entry ids.
    for harness, batch in ((first, "2026-11-b1"), (second, "2026-11-b2")):
        entries = await CostLedger(harness.db).entries(batch)
        assert [entry.entry_id for entry in entries] == [f"{batch}:{TRIAL}:tokens"]
