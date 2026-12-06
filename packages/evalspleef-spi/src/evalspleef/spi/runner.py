"""Agent runner SPI (TECH-DESIGN section 8.1)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from .caps import ExecutionMode
from .errors import CapabilityNotSupported
from .model import WireProtocol
from .sandbox import Sandbox


class StopReason(StrEnum):
    """PRD appendix B.3."""

    COMPLETED = "completed"
    IDLE = "idle"
    NEED_CLARIFICATION = "need_clarification"
    TIMEOUT = "timeout"
    COST_CAP = "cost_cap"
    TOKEN_CAP = "token_cap"
    LOOP_DETECTED = "loop_detected"
    CRASH = "crash"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    reasoning_tokens: int = 0


@dataclass(frozen=True)
class RunnerBudget:
    """The subset of the trial budget a runner enforces locally; the gateway enforces the rest."""

    max_total_tokens: int
    max_cost_usd: float
    max_wall_clock_s: int


@dataclass(frozen=True)
class ShellTurn:
    """The outcome of one agent round."""

    stop_reason: StopReason
    final_message: str | None
    steps: int
    usage: TokenUsage
    cost_usd: float
    duration_s: float
    trace_ref: str | None = None


class AgentRunner(ABC):
    name: str
    """Shell slug from PRD appendix A.1, for example ``terminus`` or ``claude-code``."""
    version: str
    supported_modes: frozenset[ExecutionMode]
    required_protocol: WireProtocol

    @abstractmethod
    async def start(
        self,
        sandbox: Sandbox,
        *,
        gateway_url: str,
        trial_key: str,
        model_alias: str,
        instruction: str,
        budget: RunnerBudget,
    ) -> None: ...

    @abstractmethod
    async def send(self, message: str, *, deadline_s: int) -> ShellTurn: ...

    @abstractmethod
    async def stop(self) -> None:
        """Idempotent; kills the agent's process group."""

    supports_interrupt: bool = False
    """The runner implements :meth:`interrupt` and :meth:`resume` (PRD B.2 人工中断)."""
    template_layer: str | None = None
    """A shell layer the agent's template must carry (``templates/shells/<layer>``, built on
    the task's own template); ``None`` runs on the task's template as it is."""

    async def interrupt(self) -> None:
        """Suspend the agent with its session kept; return once it no longer acts.

        The turn in flight stays pending: ``send`` returns only after :meth:`resume`, and the
        time spent suspended counts neither against ``deadline_s`` nor in ``duration_s``.
        """
        raise CapabilityNotSupported("interrupt")

    async def resume(self) -> None:
        """Let an interrupted agent continue where it was suspended."""
        raise CapabilityNotSupported("interrupt")

    def watch_heartbeat(self, on_beat: Callable[[], None]) -> bool:
        """Call ``on_beat`` on every liveness beat (PRD B.3: every 15 s while a turn runs).

        Returns whether this runner sends beats at all; one that does not returns False and
        the control plane does not judge it by missing beats.
        """
        del on_beat
        return False
