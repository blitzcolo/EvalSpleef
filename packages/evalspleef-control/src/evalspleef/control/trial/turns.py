"""One agent turn: the wall-clock and heartbeat races, the gateway readback and budget accounting."""

from __future__ import annotations

from typing import Any

from evalspleef.core.events import EventType
from evalspleef.spi.errors import EndpointMismatch
from evalspleef.spi.gateway import ENDPOINT_MISMATCH, UsageRecord
from evalspleef.spi.runner import ShellTurn, StopReason, TokenUsage

from .attempt import Attempt
from .deadlines import MISSED_HEARTBEATS, AgentHung, DeadlineExceeded, race

THRESHOLD_RATIO = 0.8


class AgentTurns:
    """Sends messages to the agent and books what each turn used against the budget."""

    def __init__(self, attempt: Attempt) -> None:
        self.attempt = attempt
        self.usage_records_seen = 0
        """Gateway usage records already read after earlier turns."""
        self.turn_requests: list[dict[str, Any]] = []
        """Timing fields of the gateway requests of the current turn, for its agent.step event."""
        self.turn_cost_usd = 0.0
        """The gateway's own cost for the current turn's requests (native shells report 0)."""
        self.announced: set[tuple[str, float]] = set()

    async def send(self, message: str) -> tuple[ShellTurn, float]:
        """One agent turn under the wall-clock budget; a missed deadline ends it as ``timeout``."""
        attempt = self.attempt
        agent_runner = attempt.agent_runner
        assert agent_runner is not None
        clock = attempt.owner.clock
        heartbeat = attempt.heartbeat
        remaining = attempt.budget.max_wall_clock_s - attempt.usage.wall_clock_s
        started = clock.now()
        # Time a human holds the trial (B.2 manual interrupt) is not wall-clock budget.
        held_before = attempt.suspension.paused_s
        timed_out = remaining <= 0
        if not timed_out:
            work = attempt.interruption.guard(
                agent_runner.send(message, deadline_s=max(1, int(remaining)))
            )
            try:
                turn = await race(
                    clock,
                    heartbeat.watched(work) if heartbeat.enabled else work,
                    remaining,
                    attempt.suspension,
                )
            except DeadlineExceeded:
                timed_out = True
            except AgentHung:
                await agent_runner.stop()
                attempt.agent_stopped = True
                await attempt.journal.emit(
                    EventType.INCIDENT_OPENED,
                    {
                        "kind": "agent_hung",
                        "round": attempt.usage.rounds + 1,
                        "missed_beats": MISSED_HEARTBEATS,
                    },
                )
                elapsed = clock.now() - started
                hung = ShellTurn(
                    stop_reason=StopReason.CRASH,
                    final_message=None,
                    steps=0,
                    usage=TokenUsage(),
                    cost_usd=0.0,
                    duration_s=elapsed,
                )
                return hung, elapsed
        if timed_out:
            await agent_runner.stop()
            turn = ShellTurn(
                stop_reason=StopReason.TIMEOUT,
                final_message=None,
                steps=0,
                usage=TokenUsage(),
                cost_usd=0.0,
                duration_s=max(remaining, 0.0),
            )
        return turn, clock.now() - started - (attempt.suspension.paused_s - held_before)

    async def after_turn(self) -> float:
        """Read the turn's gateway records; return the cold-start seconds the gateway absorbed.

        A refused answer for the provider lock voids the trial (FR-MOD-04): another vendor
        served the model, so whatever the agent did afterwards no longer measures it. Cold
        start waits are kept out of the trial wall clock but logged (FR-MOD-06, FR-FLOW-06).
        """
        attempt = self.attempt
        records = await attempt.owner.gateway.usage(attempt.trial.trial_id)
        refused = [record for record in records if record.error_code == ENDPOINT_MISMATCH]
        if refused:
            raise EndpointMismatch(
                f"{len(refused)} upstream answer(s) came from a vendor the provider lock refuses",
                detail={"reason": "provider_lock", "rounds": sorted({r.round for r in refused})},
            )
        fresh = records[self.usage_records_seen :]
        self.usage_records_seen = len(records)
        self.turn_requests = [_request_timing(record) for record in fresh]
        self.turn_cost_usd = sum(record.cost_usd for record in fresh)
        cold_ms = sum(record.cold_start_ms for record in fresh)
        if cold_ms > 0:
            await attempt.journal.emit(
                EventType.ENDPOINT_COLD_START,
                {
                    "round": attempt.usage.rounds + 1,
                    "endpoint_ids": sorted({r.endpoint_id for r in fresh if r.cold_start_ms}),
                    "cold_start_ms": cold_ms,
                },
            )
        return cold_ms / 1000

    def account(self, turn: ShellTurn, elapsed: float, cold_s: float, *, count_round: bool) -> None:
        usage = self.attempt.usage
        tokens = turn.usage.input_tokens + turn.usage.output_tokens
        wall = max(max(elapsed, turn.duration_s) - cold_s, 0.0)
        # The gateway's ledger is authoritative: a runner that cannot see per-request
        # prices (in-sandbox native shells) reports 0, so book what the gateway charged.
        cost = turn.cost_usd if turn.cost_usd > 0 else self.turn_cost_usd
        self.turn_cost_usd = 0.0
        if count_round:
            usage.add_round(tokens=tokens, agent_cost_usd=cost, wall_clock_s=wall)
        else:
            usage.total_tokens += tokens
            usage.agent_cost_usd += cost
            usage.wall_clock_s += wall

    def mark_exhausted(self, stop_reason: StopReason) -> None:
        """A cap-type stop reason means that budget item is spent, whatever the counters say."""
        usage, budget = self.attempt.usage, self.attempt.budget
        if stop_reason is StopReason.TIMEOUT:
            usage.wall_clock_s = max(usage.wall_clock_s, float(budget.max_wall_clock_s))
        elif stop_reason is StopReason.COST_CAP:
            usage.agent_cost_usd = max(usage.agent_cost_usd, budget.max_cost_usd)
        elif stop_reason is StopReason.TOKEN_CAP:
            usage.total_tokens = max(usage.total_tokens, budget.max_total_tokens)

    def record_reply(self, turn: ShellTurn) -> None:
        if turn.final_message:
            self.attempt.transcript.append(f"agent: {turn.final_message}")

    async def step_event(self, turn: ShellTurn, round_no: int, *, counted: bool) -> None:
        await self.attempt.journal.emit(
            EventType.AGENT_STEP,
            {
                "round": round_no,
                "counted": counted,
                "stop_reason": turn.stop_reason.value,
                "steps": turn.steps,
                "input_tokens": turn.usage.input_tokens,
                "output_tokens": turn.usage.output_tokens,
                "cost_usd": turn.cost_usd,
                "duration_s": turn.duration_s,
                "trace_ref": turn.trace_ref,
                # The gateway's per-request timing, so a release can recompute in-batch
                # latency distributions from the event log alone.
                "gateway_requests": self.turn_requests,
            },
        )
        self.turn_requests = []

    async def threshold_events(self) -> None:
        usage, budget = self.attempt.usage, self.attempt.budget
        dimensions = {
            "rounds": (usage.rounds, budget.max_rounds),
            "feedback_rounds": (usage.feedback_rounds, budget.max_feedback_rounds),
            "tokens": (usage.total_tokens, budget.max_total_tokens),
            "wall_clock_s": (usage.wall_clock_s, budget.max_wall_clock_s),
            "cost_usd": (usage.agent_cost_usd, budget.max_cost_usd),
        }
        for name, (used, limit) in dimensions.items():
            if limit <= 0:
                continue
            for mark in (THRESHOLD_RATIO, 1.0):
                if used / limit >= mark and (name, mark) not in self.announced:
                    self.announced.add((name, mark))
                    await self.attempt.journal.emit(
                        EventType.BUDGET_THRESHOLD,
                        {"dimension": name, "threshold": mark, "used": used, "limit": limit},
                    )


_REQUEST_TIMING_FIELDS = (
    "ts",
    "endpoint_id",
    "status_code",
    "input_tokens",
    "cached_tokens",
    "output_tokens",
    "ttft_ms",
    "e2e_ms",
    "tpot_ms",
    "itl_mean_ms",
    "itl_p95_ms",
    "itl_max_ms",
    "itl_count",
)


def _request_timing(record: UsageRecord) -> dict[str, Any]:
    """The fields of one gateway usage record that the release's performance section reads."""
    return {name: getattr(record, name) for name in _REQUEST_TIMING_FIELDS}
