"""The trial runner: one trial from lease to grade (PRD appendix B.2-B.4, TECH-DESIGN section 10).

``TrialRunner`` is the ``TrialExecutor`` the batch driver calls with an already leased agent
sandbox. It drives ``core.state.TrialMachine`` and appends an event for every state change: the
event that carries a transition has a ``transition`` entry in its payload.

Event ownership follows ``batch.executor``: the driver (through ``LeaseManager``) appends
``trial.scored``, ``trial.invalidated``, ``teardown.*`` and destroys the leased sandboxes. With
``owns_terminal_events=True`` the runner does all of that itself, for use without a driver.

One attempt is an ``Attempt`` (its state) worked on by ``Launch`` (preparation and agent start),
``RoundLoop`` (turns, observation, feedback, verification) and ``Terminal`` (failure and teardown).
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Callable
from pathlib import Path

from evalspleef.core.canary import CanaryRegistry
from evalspleef.core.events import EventType
from evalspleef.core.feedback import LeakChecker, RegexLeakChecker
from evalspleef.core.models import TrialState
from evalspleef.spi.errors import SpleefError
from evalspleef.spi.gateway import GatewayAdmin

from ..batch.executor import PlannedTrial, TrialExecutor, TrialLeases, TrialOutcome
from ..environment import ProviderEnvironments
from ..events import EventStore
from ..taskpack.models import TaskPack
from .attempt import Attempt
from .feedback_text import PackFeedbackWriter
from .interrupts import MANUAL_WINDOW_S, Interruption, ManualRequests, ManualWindowExpired
from .launch import Launch
from .observation import Observation
from .protocols import (
    AgentSandboxReplacer,
    Clock,
    Evaluator,
    FeedbackWriter,
    ProviderDirectory,
    RunnerFactory,
    TrialSetupResolver,
)
from .resume import OPERATOR, ManualDecision, PausedVerification
from .rounds import RoundLoop
from .terminal import Terminal
from .verification import Verification

__all__ = ["TrialRunner"]


class TrialRunner(TrialExecutor):
    """Runs trials end to end. Holds no per-trial state, so one instance serves a whole batch."""

    def __init__(
        self,
        *,
        events: EventStore,
        gateway: GatewayAdmin,
        providers: ProviderDirectory,
        resolve: TrialSetupResolver,
        runner_factory: RunnerFactory,
        evaluator: Evaluator,
        canary: CanaryRegistry,
        clock: Clock,
        replacer: AgentSandboxReplacer | None = None,
        writer_factory: Callable[[TaskPack], FeedbackWriter] = PackFeedbackWriter.load,
        leak_checker: LeakChecker | None = None,
        owns_terminal_events: bool = False,
        scratch_root: Path | None = None,
        environments: ProviderEnvironments | None = None,
        retain_root: Path | None = None,
        manual_window_s: int = MANUAL_WINDOW_S,
    ) -> None:
        """``environments`` shares the batch run's provider environment snapshot with the
        freeze record; without it the runner collects its own, once per instance.
        ``retain_root`` keeps the evidence of trials paused in verifying for a human resume;
        it defaults to a directory under the system temp root. ``manual_window_s`` is how long
        a manually interrupted trial may wait for its resume (P5)."""
        self.manual_window_s = manual_window_s
        self.events = events
        self.gateway = gateway
        self.providers = providers
        self.resolve = resolve
        self.runner_factory = runner_factory
        self.evaluator = evaluator
        self.canary = canary
        self.clock = clock
        self.replacer = replacer
        self.writer_factory = writer_factory
        self.leak_checker: LeakChecker = leak_checker or RegexLeakChecker()
        self.owns_terminal_events = owns_terminal_events
        self.scratch_root = scratch_root
        self.environments = environments or ProviderEnvironments(providers)
        self.retain_root = retain_root or Path(tempfile.gettempdir()) / "evalspleef-retained"

    async def run_trial(self, trial: PlannedTrial, leases: TrialLeases) -> TrialOutcome:
        attempt = Attempt(self, trial, leases)
        terminal = Terminal(attempt)
        # Followed from before launch, so no request appended once the trial runs is missed.
        requests = ManualRequests(self.events, trial.batch_id, trial.trial_id)
        attempt.interruption = Interruption(attempt, requests)
        following = asyncio.ensure_future(requests.follow())
        try:
            instruction = await Launch(attempt).start()
            return await RoundLoop(attempt, terminal).run(instruction)
        except asyncio.CancelledError:
            raise
        except ManualWindowExpired as exc:
            return await terminal.expire_manual(exc)
        except Exception as exc:  # recorded as an incident event and mapped, never swallowed
            return await terminal.fail(exc)
        finally:
            following.cancel()
            await asyncio.gather(following, return_exceptions=True)
            await terminal.teardown()

    async def resume_verifying(
        self,
        trial: PlannedTrial,
        leases: TrialLeases,
        paused: PausedVerification,
        decision: ManualDecision,
    ) -> TrialOutcome:
        """A human resume of a trial paused in verifying (PRD B.2 ``paused_manual -> verifying``).

        ``leases.agent`` is ``paused.agent_handle()``; the evaluator verifies the retained tree
        in the verifier ``leases`` opens. The trial ends scored, invalid or paused again; a
        verification that fails, or is cancelled, returns it to the manual queue with the same
        evidence (a cancellation is re-raised afterwards), so no trial stays in ``verifying``
        without an owner.
        """
        attempt = Attempt(self, trial, leases, state=TrialState.PAUSED_MANUAL)
        terminal = Terminal(attempt)
        try:
            attempt.setup = self.resolve(trial)
            scratch = Path(tempfile.mkdtemp(prefix="evalspleef-resume-", dir=self.scratch_root))
            paused.restore(attempt, scratch)
            # Shielded: a cancellation must not separate the transition from its event.
            resumed = asyncio.ensure_future(
                attempt.journal.advance(
                    "resume_verifying",
                    EventType.INCIDENT_OPENED,
                    {
                        "kind": "manual_resume",
                        "reviewer": decision.reviewer,
                        "reason": decision.reason,
                        "judges": list(decision.judges),
                    },
                    actor=OPERATOR,
                )
            )
            verification = Verification(attempt, Observation(attempt), terminal)
            try:
                await asyncio.shield(resumed)
                return await verification.verify(
                    cannot_continue=paused.inputs.cannot_continue,
                    feedback_blocked=paused.inputs.feedback_blocked,
                )
            except (asyncio.CancelledError, KeyboardInterrupt) as exc:
                await resumed
                if attempt.machine.can("pause"):
                    await _back_to_human(attempt, terminal, paused, exc, "resume_interrupted")
                raise
            except Exception as exc:  # recorded, and the trial waits for a human again
                if not attempt.machine.can("pause"):
                    raise
                return await _back_to_human(attempt, terminal, paused, exc, "trial_error")
        finally:
            await terminal.teardown()


async def _back_to_human(
    attempt: Attempt,
    terminal: Terminal,
    paused: PausedVerification,
    exc: BaseException,
    kind: str,
) -> TrialOutcome:
    """Record why a resumed verification stopped and pause the trial on the same evidence."""
    message = exc.message if isinstance(exc, SpleefError) else str(exc)
    await attempt.journal.emit(
        EventType.INCIDENT_OPENED,
        {
            "kind": kind,
            "exception": type(exc).__name__,
            "message": message,
            "outcome": str(TrialState.PAUSED_MANUAL),
        },
    )
    verb = "interrupted" if kind == "resume_interrupted" else "failed"
    return await terminal.pause(
        [f"resumed verification {verb}: {type(exc).__name__}: {message}".rstrip(": ")],
        resume=paused,
    )
