"""The agent.step event carries the gateway's per-request timing of its turn."""

from __future__ import annotations

from typing import Any

import pytest

from evalspleef.spi.gateway import PriceSpec
from evalspleef.spi.model import UpstreamRoute
from evalspleef.spi.runner import ShellTurn
from evalspleef.testing.scripted_runner import ScriptedRound, ScriptedRunner


class _TimedRunner(ScriptedRunner):
    """Its first turn makes one timed and one untimed request through the gateway."""

    def __init__(self, rounds: list[ScriptedRound] | None = None) -> None:
        super().__init__(rounds)
        self.gateway: Any = None
        self.trial_id = ""
        self.sent = 0

    async def send(self, message: str, *, deadline_s: int) -> ShellTurn:
        self.sent += 1
        if self.sent == 1:
            self.gateway.record_usage(
                trial_id=self.trial_id,
                round=1,
                route_name="ep_timed",
                input_tokens=100,
                output_tokens=9,
                cached_tokens=40,
                ttft_ms=812.5,
                e2e_ms=1500.0,
                tpot_ms=15.0,
                itl_mean_ms=14.0,
                itl_p95_ms=30.0,
                itl_max_ms=55.0,
                itl_count=8,
            )
            self.gateway.record_usage(
                trial_id=self.trial_id,
                round=1,
                route_name="ep_timed",
                input_tokens=50,
                output_tokens=5,
            )
        return await super().send(message, deadline_s=deadline_s)


async def test_agent_step_records_the_turns_gateway_request_timing(harness_factory: Any) -> None:
    runner = _TimedRunner()
    h = await harness_factory(scripted=runner)
    await h.gateway.upsert_route(
        "ep_timed",
        UpstreamRoute(
            api_base="http://upstream.invalid/v1",
            model="m",
            protocol="chat_completions",
            api_key_ref="vault://models/test",
        ),
    )
    await h.gateway.set_price("ep_timed", PriceSpec(input_per_mtok=0.0, output_per_mtok=0.0))
    runner.gateway, runner.trial_id = h.gateway, h.trial.trial_id

    await h.run()

    steps = await h.of_type("agent.step")
    first, *rest = steps
    timed, untimed = first.payload["gateway_requests"]
    assert timed["endpoint_id"] == "ep_timed"
    assert (timed["ttft_ms"], timed["e2e_ms"], timed["itl_count"]) == (812.5, 1500.0, 8)
    assert (timed["cached_tokens"], timed["output_tokens"]) == (40, 9)
    assert untimed["ttft_ms"] is None and untimed["output_tokens"] == 5
    # Each request is reported once, on the step of the turn that made it.
    assert all(step.payload["gateway_requests"] == [] for step in rest)


async def _priced_trial(harness_factory: Any, runner: _TimedRunner) -> float:
    h = await harness_factory(scripted=runner)
    await h.gateway.upsert_route(
        "ep_timed",
        UpstreamRoute(
            api_base="http://upstream.invalid/v1",
            model="m",
            protocol="chat_completions",
            api_key_ref="vault://models/test",
        ),
    )
    await h.gateway.set_price("ep_timed", PriceSpec(input_per_mtok=1.0, output_per_mtok=2.0))
    runner.gateway, runner.trial_id = h.gateway, h.trial.trial_id
    await h.run()
    costs = [
        event.payload["cost"]["agent"]
        for event in await h.log()
        if isinstance(event.payload.get("cost"), dict)
    ]
    assert costs, "the trial booked no cost"
    return costs[-1]


async def test_native_shell_turn_cost_comes_from_the_gateway_ledger(
    harness_factory: Any,
) -> None:
    # Native shells cannot see per-request prices and report cost 0; the trial books
    # what the gateway charged for the turn's requests: 150 input + 14 output tokens.
    cost = await _priced_trial(harness_factory, _TimedRunner())

    assert cost == pytest.approx(150 * 1e-6 + 14 * 2e-6)


async def test_a_runner_reported_cost_is_not_double_counted(harness_factory: Any) -> None:
    # The unified shell reports the gateway's cost header itself: its 0.25 must not
    # grow by the same requests' ledger cost.
    runner = _TimedRunner(
        [ScriptedRound(files={"solution.txt": "work\n"}, final_message="done", cost_usd=0.25)]
    )

    cost = await _priced_trial(harness_factory, runner)

    assert cost == pytest.approx(0.25)
