"""The round loop of PRD appendix B.3-B.4: agent turn, observation, then feedback or the verdict."""

from __future__ import annotations

from evalspleef.core.events import EventType
from evalspleef.core.models import TrialState
from evalspleef.core.state import TerminalDecision
from evalspleef.spi.runner import StopReason

from ..batch.executor import TrialOutcome
from .attempt import Attempt
from .delivery import FeedbackDelivery
from .errors import RunnerCrashed
from .observation import Observation
from .terminal import Terminal
from .turns import AgentTurns
from .verification import Verification

MAX_CLARIFICATIONS = 3
MAX_CRASH_RETRIES = 1


class RoundLoop:
    """Drives rounds from the first instruction until the attempt is verified or paused."""

    def __init__(self, attempt: Attempt, terminal: Terminal) -> None:
        self.attempt = attempt
        self.turns = AgentTurns(attempt)
        self.observation = Observation(attempt)
        self.delivery = FeedbackDelivery(attempt)
        self.verification = Verification(attempt, self.observation, terminal)

    async def run(self, first_message: str) -> TrialOutcome:
        attempt, turns = self.attempt, self.turns
        journal, usage, tracker = attempt.journal, attempt.usage, attempt.tracker
        message, kind = first_message, "initial"
        clarifications = crash_retries = 0
        while True:
            # Every step of this turn, counted or not, belongs to the round announced here.
            announced = usage.rounds + 1
            await journal.emit(EventType.ROUND_STARTED, {"round": announced, "kind": kind})
            attempt.transcript.append(f"user: {message}")
            turn, elapsed = await turns.send(message)
            cold_s = await turns.after_turn()
            if turn.stop_reason is StopReason.CRASH:
                turns.account(turn, elapsed, cold_s, count_round=False)
                await turns.step_event(turn, announced, counted=False)
                if crash_retries >= MAX_CRASH_RETRIES:
                    raise RunnerCrashed("the agent runner crashed again after a retry")
                crash_retries += 1
                if attempt.agent_stopped:
                    # A hung agent was stopped: the retry resumes it in the same sandbox (PRD B.4).
                    await attempt.start_agent()
                    attempt.agent_stopped = False
                kind = "crash_retry"
                continue
            if turn.stop_reason is StopReason.CANCELLED:
                turns.account(turn, elapsed, cold_s, count_round=False)
                await turns.step_event(turn, announced, counted=False)
                raise RunnerCrashed("the agent runner was cancelled")
            if turn.stop_reason is StopReason.NEED_CLARIFICATION and (
                clarifications < MAX_CLARIFICATIONS
            ):
                # A reasonable question is answered from the FAQ; it is no feedback and no round.
                turns.account(turn, elapsed, cold_s, count_round=False)
                await turns.step_event(turn, announced, counted=False)
                clarifications += 1
                turns.record_reply(turn)
                message, kind = attempt.writer.answer(turn.final_message or ""), "clarification"
                continue

            turns.account(turn, elapsed, cold_s, count_round=True)
            turns.mark_exhausted(turn.stop_reason)
            turns.record_reply(turn)
            attempt.stop_reasons.append(turn.stop_reason.value)
            round_no = usage.rounds
            await turns.step_event(turn, round_no, counted=True)
            await turns.threshold_events()
            await journal.advance(
                "stop",
                EventType.AGENT_STOPPED,
                {"round": round_no, "stop_reason": turn.stop_reason.value},
            )
            await journal.emit(EventType.OBSERVE_STARTED, {"round": round_no})
            result = await self.observation.evaluate(round_no, final=False)
            await self.observation.observed(round_no, result)

            plan = self.observation.plan(result, turn.stop_reason)
            defect_payload = {
                "round": round_no,
                "open": [d.defect_id for d in tracker.active_defects()],
                "blocking_open": [d.defect_id for d in tracker.blocking_open()],
                "summary": tracker.summary(),
            }
            if plan.terminal is not None:
                await journal.emit(EventType.DEFECT_UPDATED, defect_payload)
                return await self._conclude(
                    plan.terminal.reason, plan.terminal, cannot_continue=plan.cannot_continue
                )
            assert plan.feedback is not None  # no terminal and no decision cannot happen
            await journal.advance("needs_feedback", EventType.DEFECT_UPDATED, defect_payload)
            delivery, text = await self.delivery.deliver(plan.feedback)
            if delivery == "blocked":
                return await self._conclude("feedback_blocked", None, feedback_blocked=True)
            if delivery == "unavailable":
                await journal.advance(
                    "finish", EventType.VERIFY_STARTED, {"reason": "feedback unavailable"}
                )
                return await self.verification.verify(cannot_continue=True)
            await turns.threshold_events()
            message, kind = text, plan.feedback.level.value

    async def _conclude(
        self,
        reason: str,
        terminal: TerminalDecision | None,
        *,
        cannot_continue: bool = False,
        feedback_blocked: bool = False,
    ) -> TrialOutcome:
        journal = self.attempt.journal
        payload = {"reason": reason, "terminal": None if terminal is None else terminal.to_dict()}
        if self.attempt.machine.state is TrialState.OBSERVING:
            await journal.advance("finish", EventType.VERIFY_STARTED, payload)
        else:
            await journal.emit(EventType.VERIFY_STARTED, payload)
        return await self.verification.verify(
            cannot_continue=cannot_continue, feedback_blocked=feedback_blocked
        )
