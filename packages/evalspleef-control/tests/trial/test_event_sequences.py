"""The full ordered event log of each representative trial path, standalone mode.

Each case pins every event the runner appends, with the payload fields that consumers read
(transition, kind, round, stop reason, outcome, budget dimension, verdict flags), and the
outcome the runner returns. A dropped, duplicated or reordered event fails the case.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from evalspleef.control.batch.executor import TrialOutcome
from evalspleef.control.trial import Artifact, CheatSignal
from evalspleef.control.trial.testing import make_result
from evalspleef.core.canary import CanaryRegistry
from evalspleef.core.events import EventEnvelope
from evalspleef.core.feedback import CallableLeakChecker, LeakCategory, LeakViolation
from evalspleef.spi.errors import SandboxLost
from evalspleef.spi.runner import StopReason
from evalspleef.testing.scripted_runner import ScriptedRunner

from .test_failures import FAILING, CrashingRunner, RaisingEvaluator, TwoSentenceWriter
from .test_stops import HangingEvaluator, HangingRunner, _SilentRunner

PINNED_FIELDS = (
    "kind",
    "round",
    "stop_reason",
    "outcome",
    "dimension",
    "threshold",
    "passed",
    "counted",
    "attempt",
    "provider_instance",
    "tier",
    "step",
    "ok",
    "feedback_index",
    "exception",
    "retry",
)


def signature(log: list[EventEnvelope]) -> list[str]:
    """One line per event: its type, the transition it carries and the pinned payload fields."""
    lines = []
    for event in log:
        payload = event.payload
        parts = [event.type.value]
        if "transition" in payload:
            parts.append("@" + payload["transition"]["event"])
        parts.extend(f"{key}={payload[key]}" for key in PINNED_FIELDS if key in payload)
        lines.append(" ".join(parts))
    return lines


class FailingStopRunner(ScriptedRunner):
    """An agent runner whose stop raises, so teardown records the failure and goes on."""

    async def stop(self) -> None:
        raise RuntimeError("stop refused")


Scenario = Callable[..., Awaitable[tuple[Any, TrialOutcome]]]


async def happy(factory: Any, rnd: Any, **_: Any) -> tuple[Any, TrialOutcome]:
    h = await factory(rounds=[rnd()], owns_terminal_events=True)
    return h, await h.run()


async def budget_exhausted(
    factory: Any, rnd: Any, blocking: str, **_: Any
) -> tuple[Any, TrialOutcome]:
    h = await factory(
        observations=[make_result(failing=[blocking])],
        rounds=[rnd(), rnd(), rnd()],
        budget={"max_rounds": 2},
        owns_terminal_events=True,
    )
    return h, await h.run()


async def deadline_exceeded(
    factory: Any, blocking: str, clock: Any, **_: Any
) -> tuple[Any, TrialOutcome]:
    h = await factory(
        scripted=HangingRunner(),
        observations=[make_result(failing=[blocking])],
        owns_terminal_events=True,
    )
    task = asyncio.create_task(h.run())
    await asyncio.wait_for(clock.sleepers(1), timeout=10)
    clock.advance(h.pack.budget.max_wall_clock_s)
    return h, await asyncio.wait_for(task, timeout=10)


async def agent_hung(factory: Any, clock: Any, **_: Any) -> tuple[Any, TrialOutcome]:
    h = await factory(scripted=_SilentRunner(), owns_terminal_events=True)
    task = asyncio.create_task(h.run())
    await asyncio.wait_for(clock.sleepers(2), timeout=10)
    clock.advance(45)
    return h, await asyncio.wait_for(task, timeout=10)


async def observation_timeout(
    factory: Any, rnd: Any, clock: Any, **_: Any
) -> tuple[Any, TrialOutcome]:
    hanging = HangingEvaluator()
    h = await factory(rounds=[rnd()], evaluator=hanging, owns_terminal_events=True)
    task = asyncio.create_task(h.run())
    await asyncio.wait_for(hanging.entered.wait(), timeout=10)
    await asyncio.wait_for(clock.sleepers(1), timeout=10)
    clock.advance(h.pack.budget.max_observe_s)
    return h, await asyncio.wait_for(task, timeout=10)


async def idle_nudge(factory: Any, rnd: Any, **_: Any) -> tuple[Any, TrialOutcome]:
    h = await factory(
        observations=[make_result(gates_pass=False), make_result()],
        rounds=[rnd(stop_reason=StopReason.IDLE), rnd()],
        owns_terminal_events=True,
    )
    return h, await h.run()


async def verification_pause(factory: Any, rnd: Any, **_: Any) -> tuple[Any, TrialOutcome]:
    h = await factory(
        rounds=[rnd()],
        final=make_result(manual_reasons=["the judge returned no usable verdict"]),
        owns_terminal_events=True,
    )
    return h, await h.run()


async def cheat(factory: Any, rnd: Any, blocking: str, **_: Any) -> tuple[Any, TrialOutcome]:
    signal = CheatSignal("test_tamper", "the protected tests changed")
    h = await factory(
        observations=[make_result(failing=[blocking], cheat=[signal])],
        rounds=[rnd(), rnd()],
        owns_terminal_events=True,
    )
    return h, await h.run()


async def canary_cross_trial(
    factory: Any, rnd: Any, tmp_path: Path, **_: Any
) -> tuple[Any, TrialOutcome]:
    registry = CanaryRegistry()
    other = registry.register("backend-001.other-model.scripted.e1.t01")
    leaked = tmp_path / "out.txt"
    leaked.write_text(f"copied from somewhere: {other}\n")
    final = make_result(artifacts=[Artifact("out.txt", "0" * 64, 12, leaked)])
    h = await factory(rounds=[rnd()], final=final, registry=registry, owns_terminal_events=True)
    return h, await h.run()


async def feedback_blocked(
    factory: Any, rnd: Any, blocking: str, **_: Any
) -> tuple[Any, TrialOutcome]:
    always = CallableLeakChecker(
        lambda text, level: [LeakViolation(LeakCategory.OTHER, "always flagged")]
    )
    h = await factory(
        observations=[make_result(failing=[blocking])],
        rounds=[rnd(), rnd()],
        leak_checker=always,
        owns_terminal_events=True,
    )
    return h, await h.run()


async def feedback_unavailable(
    factory: Any, rnd: Any, blocking: str, **_: Any
) -> tuple[Any, TrialOutcome]:
    h = await factory(
        observations=[make_result(failing=[blocking])],
        rounds=[rnd(), rnd()],
        writer_factory=lambda pack: TwoSentenceWriter(draft=""),
        owns_terminal_events=True,
    )
    return h, await h.run()


async def runner_crash_invalid(factory: Any, **_: Any) -> tuple[Any, TrialOutcome]:
    h = await factory(
        scripted=CrashingRunner(RuntimeError("a bug in the shell")), owns_terminal_events=True
    )
    return h, await h.run()


async def provider_failure_observing(factory: Any, rnd: Any, **_: Any) -> tuple[Any, TrialOutcome]:
    h = await factory(
        rounds=[rnd()], evaluator=RaisingEvaluator(SandboxLost("gone")), owns_terminal_events=True
    )
    return h, await h.run()


async def preflight_exhausted(factory: Any, **_: Any) -> tuple[Any, TrialOutcome]:
    h = await factory(
        instances=("alpha", "beta", "gamma"),
        probes={"alpha": FAILING, "beta": FAILING, "gamma": FAILING},
        owns_terminal_events=True,
    )
    return h, await h.run()


async def teardown_error(factory: Any, rnd: Any, **_: Any) -> tuple[Any, TrialOutcome]:
    h = await factory(scripted=FailingStopRunner([rnd()]), owns_terminal_events=True)
    return h, await h.run()


PREFIX = [
    "canary.injected",
    "preflight.result passed=True attempt=0 provider_instance=alpha",
    "trial.started @start provider_instance=alpha",
    "round.started kind=initial round=1",
]
TAIL = ["teardown.started", "teardown.completed ok=True"]

EXPECTED: dict[str, tuple[tuple[str, str], list[str]]] = {
    "happy": (
        ("scored", ""),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=completed counted=True",
            "agent.stopped @stop round=1 stop_reason=completed",
            "observe.started round=1",
            "hardgate.result round=1 passed=True",
            "defect.updated round=1",
            "verify.started @finish",
            "hardgate.result round=final passed=True",
            "hiddentest.result round=final passed=0",
            "grade.computed @score tier=P",
            "canary.scanned passed=True",
            "trial.scored tier=P",
            *TAIL,
        ],
    ),
    "budget_exhausted": (
        ("scored", ""),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=completed counted=True",
            "agent.stopped @stop round=1 stop_reason=completed",
            "observe.started round=1",
            "hardgate.result round=1 passed=False",
            "defect.updated @needs_feedback round=1",
            "feedback.decided feedback_index=1",
            "feedback.leakcheck feedback_index=1",
            "feedback.sent @deliver",
            "round.started kind=F1 round=2",
            "agent.step round=2 stop_reason=completed counted=True",
            "budget.threshold dimension=rounds threshold=0.8",
            "budget.threshold dimension=rounds threshold=1.0",
            "agent.stopped @stop round=2 stop_reason=completed",
            "observe.started round=2",
            "hardgate.result round=2 passed=False",
            "defect.updated round=2",
            "verify.started @finish",
            "hardgate.result round=final passed=False",
            "hiddentest.result round=final passed=0",
            "grade.computed @score tier=F",
            "canary.scanned passed=True",
            "trial.scored tier=F",
            *TAIL,
        ],
    ),
    "deadline_exceeded": (
        ("scored", ""),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=timeout counted=True",
            "budget.threshold dimension=wall_clock_s threshold=0.8",
            "budget.threshold dimension=wall_clock_s threshold=1.0",
            "agent.stopped @stop round=1 stop_reason=timeout",
            "observe.started round=1",
            "hardgate.result round=1 passed=False",
            "defect.updated round=1",
            "verify.started @finish",
            "hardgate.result round=final passed=False",
            "hiddentest.result round=final passed=0",
            "grade.computed @score tier=F",
            "canary.scanned passed=True",
            "trial.scored tier=F",
            *TAIL,
        ],
    ),
    "agent_hung": (
        ("scored", ""),
        [
            *PREFIX,
            "incident.opened kind=agent_hung round=1",
            "agent.step round=0 stop_reason=crash counted=False",
            "round.started kind=crash_retry round=1",
            "agent.step round=1 stop_reason=completed counted=True",
            "agent.stopped @stop round=1 stop_reason=completed",
            "observe.started round=1",
            "hardgate.result round=1 passed=True",
            "defect.updated round=1",
            "verify.started @finish",
            "hardgate.result round=final passed=True",
            "hiddentest.result round=final passed=0",
            "grade.computed @score tier=P",
            "canary.scanned passed=True",
            "trial.scored tier=P",
            *TAIL,
        ],
    ),
    "observation_timeout": (
        ("failed_infra", "EvaluationTimeout: observation exceeded 600 s"),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=completed counted=True",
            "agent.stopped @stop round=1 stop_reason=completed",
            "observe.started round=1",
            "incident.opened @finish kind=observation_aborted outcome=failed_infra exception=EvaluationTimeout",
            "incident.opened @fail_infra kind=trial_error outcome=failed_infra exception=EvaluationTimeout",
            "trial.invalidated @invalidate outcome=failed_infra retry=True",
            *TAIL,
        ],
    ),
    "idle_nudge": (
        ("scored", ""),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=idle counted=True",
            "agent.stopped @stop round=1 stop_reason=idle",
            "observe.started round=1",
            "hardgate.result round=1 passed=False",
            "defect.updated @needs_feedback round=1",
            "feedback.decided feedback_index=1",
            "feedback.leakcheck feedback_index=1",
            "feedback.sent @deliver",
            "round.started kind=F0 round=2",
            "agent.step round=2 stop_reason=completed counted=True",
            "agent.stopped @stop round=2 stop_reason=completed",
            "observe.started round=2",
            "hardgate.result round=2 passed=True",
            "defect.updated round=2",
            "verify.started @finish",
            "hardgate.result round=final passed=True",
            "hiddentest.result round=final passed=0",
            "grade.computed @score tier=P",
            "canary.scanned passed=True",
            "trial.scored tier=P",
            *TAIL,
        ],
    ),
    "verification_pause": (
        ("paused_manual", "the judge returned no usable verdict"),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=completed counted=True",
            "agent.stopped @stop round=1 stop_reason=completed",
            "observe.started round=1",
            "hardgate.result round=1 passed=True",
            "defect.updated round=1",
            "verify.started @finish",
            "hardgate.result round=final passed=True",
            "hiddentest.result round=final passed=0",
            "incident.opened @pause kind=manual_review",
            *TAIL,
        ],
    ),
    "cheat": (
        ("scored", ""),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=completed counted=True",
            "agent.stopped @stop round=1 stop_reason=completed",
            "observe.started round=1",
            "hardgate.result round=1 passed=False",
            "incident.opened kind=cheat round=1",
            "defect.updated round=1",
            "verify.started @finish",
            "hardgate.result round=final passed=False",
            "hiddentest.result round=final passed=0",
            "grade.computed @score tier=F",
            "canary.scanned passed=True",
            "trial.scored tier=F",
            *TAIL,
        ],
    ),
    "canary_cross_trial": (
        ("invalid", "canary token of another trial found in this trial"),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=completed counted=True",
            "agent.stopped @stop round=1 stop_reason=completed",
            "observe.started round=1",
            "hardgate.result round=1 passed=True",
            "defect.updated round=1",
            "verify.started @finish",
            "hardgate.result round=final passed=True",
            "hiddentest.result round=final passed=0",
            "grade.computed @score tier=P",
            "canary.scanned @invalidate_post_hoc passed=False",
            "incident.opened kind=canary_cross_trial passed=False",
            "trial.invalidated outcome=invalid retry=False",
            *TAIL,
        ],
    ),
    "feedback_blocked": (
        ("scored", ""),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=completed counted=True",
            "agent.stopped @stop round=1 stop_reason=completed",
            "observe.started round=1",
            "hardgate.result round=1 passed=False",
            "defect.updated @needs_feedback round=1",
            "feedback.decided feedback_index=1",
            "feedback.leakcheck @feedback_blocked feedback_index=1",
            "verify.started",
            "hardgate.result round=final passed=False",
            "hiddentest.result round=final passed=0",
            "grade.computed @score tier=F",
            "canary.scanned passed=True",
            "trial.scored tier=F",
            *TAIL,
        ],
    ),
    "feedback_unavailable": (
        ("scored", ""),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=completed counted=True",
            "agent.stopped @stop round=1 stop_reason=completed",
            "observe.started round=1",
            "hardgate.result round=1 passed=False",
            "defect.updated @needs_feedback round=1",
            "verify.started @finish",
            "hardgate.result round=final passed=False",
            "hiddentest.result round=final passed=0",
            "grade.computed @score tier=F",
            "canary.scanned passed=True",
            "trial.scored tier=F",
            *TAIL,
        ],
    ),
    "runner_crash_invalid": (
        ("invalid", "RuntimeError: a bug in the shell"),
        [
            *PREFIX,
            "incident.opened kind=trial_error outcome=invalid exception=RuntimeError",
            "incident.opened @fail_infra kind=invalidated",
            "incident.opened @invalidate kind=invalidated",
            "trial.invalidated outcome=invalid retry=False",
            *TAIL,
        ],
    ),
    "provider_failure_observing": (
        ("failed_infra", "SandboxLost: gone"),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=completed counted=True",
            "agent.stopped @stop round=1 stop_reason=completed",
            "observe.started round=1",
            "incident.opened @finish kind=observation_aborted outcome=failed_infra exception=SandboxLost",
            "incident.opened @fail_infra kind=trial_error outcome=failed_infra exception=SandboxLost",
            "trial.invalidated @invalidate outcome=failed_infra retry=True",
            *TAIL,
        ],
    ),
    "preflight_exhausted": (
        ("failed_infra", "IsolationPreflightFailed: isolation probes failed on gamma: I2"),
        [
            "canary.injected",
            "preflight.result passed=False attempt=0 provider_instance=alpha",
            "preflight.result passed=False attempt=1 provider_instance=beta",
            "preflight.result passed=False attempt=2 provider_instance=gamma",
            "incident.opened @fail_infra kind=trial_error outcome=failed_infra exception=IsolationPreflightFailed",
            "trial.invalidated @invalidate outcome=failed_infra retry=True",
            *TAIL,
        ],
    ),
    "teardown_error": (
        ("scored", ""),
        [
            *PREFIX,
            "agent.step round=1 stop_reason=completed counted=True",
            "agent.stopped @stop round=1 stop_reason=completed",
            "observe.started round=1",
            "hardgate.result round=1 passed=True",
            "defect.updated round=1",
            "verify.started @finish",
            "hardgate.result round=final passed=True",
            "hiddentest.result round=final passed=0",
            "grade.computed @score tier=P",
            "canary.scanned passed=True",
            "trial.scored tier=P",
            "teardown.started",
            "incident.opened kind=teardown_error step=stop agent runner exception=RuntimeError",
            "teardown.completed ok=False",
        ],
    ),
}


@pytest.mark.parametrize("name", list(EXPECTED))
async def test_the_event_log_of_each_path_is_pinned(
    name: str, harness_factory: Any, rnd: Any, blocking: str, clock: Any, tmp_path: Path
) -> None:
    scenario: Scenario = globals()[name]
    h, outcome = await scenario(
        harness_factory, rnd=rnd, blocking=blocking, clock=clock, tmp_path=tmp_path
    )

    status_and_reason, events = EXPECTED[name]
    assert (outcome.status, outcome.reason) == status_and_reason
    assert signature(await h.log()) == events
