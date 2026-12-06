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
from collections.abc import Callable
from pathlib import Path

from evalspleef.core.canary import CanaryRegistry
from evalspleef.core.feedback import LeakChecker, RegexLeakChecker
from evalspleef.spi.gateway import GatewayAdmin

from ..batch.executor import PlannedTrial, TrialExecutor, TrialLeases, TrialOutcome
from ..environment import ProviderEnvironments
from ..events import EventStore
from ..taskpack.models import TaskPack
from .attempt import Attempt
from .feedback_text import PackFeedbackWriter
from .launch import Launch
from .protocols import (
    AgentSandboxReplacer,
    Clock,
    Evaluator,
    FeedbackWriter,
    ProviderDirectory,
    RunnerFactory,
    TrialSetupResolver,
)
from .rounds import RoundLoop
from .terminal import Terminal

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
    ) -> None:
        """``environments`` shares the batch run's provider environment snapshot with the
        freeze record; without it the runner collects its own, once per instance."""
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

    async def run_trial(self, trial: PlannedTrial, leases: TrialLeases) -> TrialOutcome:
        attempt = Attempt(self, trial, leases)
        terminal = Terminal(attempt)
        try:
            instruction = await Launch(attempt).start()
            return await RoundLoop(attempt, terminal).run(instruction)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # recorded as an incident event and mapped, never swallowed
            return await terminal.fail(exc)
        finally:
            await terminal.teardown()
