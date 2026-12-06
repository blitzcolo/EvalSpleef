"""ClaudeCodeRunner against a fake ``claude`` in a MockSandbox.

The fake follows the headless contract of the real CLI (verified with Claude Code
2.1.318): ``claude --version`` prints ``<version> (Claude Code)``; ``claude -p
--output-format json`` reads the prompt from stdin and prints one ``result`` JSON
object. It logs its argv and environment so the wiring can be asserted.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from evalspleef.runners.native_shell import (
    CLAUDE_CODE_VERSION,
    ClaudeCodeCodeModeRunner,
    ClaudeCodeRunner,
)
from evalspleef.spi.runner import RunnerBudget, StopReason, TokenUsage
from evalspleef.testing.mock_sandbox import MockSandbox

GATEWAY_URL = "http://gateway.test:8080/v1"
MODEL_ALIAS = "ep_x"

FAKE_CLAUDE = """#!/bin/sh
if [ "$1" = "--version" ]; then
  echo "@VERSION@ (Claude Code)"
  exit 0
fi
message=$(cat)
echo "$*" >> .claude-argv.log
env | sort > .claude-env.dump
case "$message" in
  *GARBAGE*)
    echo "not json"
    echo "boom" >&2
    exit 1
    ;;
  *APIERR*)
    echo '{"type":"result","subtype":"success","is_error":true,"result":"API Error: 400","num_turns":1}'
    exit 1
    ;;
  *LINGER*)
    sleep 1000 >/dev/null 2>&1 </dev/null &
    echo $! > .claude-child.pid
    ;;
esac
printf '{"type":"result","subtype":"success","is_error":false,"result":"done: %s","num_turns":3,' "$message"
echo '"usage":{"input_tokens":10,"output_tokens":5,"cache_read_input_tokens":2}}'
"""


@pytest.fixture
def fake_claude(tmp_path: Path) -> Callable[[str], Path]:
    def make(version: str) -> Path:
        script = tmp_path / f"claude-{version}"
        script.write_text(FAKE_CLAUDE.replace("@VERSION@", version), encoding="utf-8")
        script.chmod(0o755)
        return script

    return make


async def started(sandbox: MockSandbox, cli: Path) -> ClaudeCodeRunner:
    runner = ClaudeCodeRunner(cli=str(cli))
    await runner.start(
        sandbox,
        gateway_url=GATEWAY_URL,
        trial_key="trial-key-claude",
        model_alias=MODEL_ALIAS,
        instruction="unused",
        budget=RunnerBudget(max_total_tokens=1_000_000, max_cost_usd=10.0, max_wall_clock_s=600),
    )
    return runner


async def workspace_text(sandbox: MockSandbox, relative: str) -> str:
    result = await sandbox.exec(["cat", relative], cwd="/workspace")
    assert result.exit_code == 0, result.stderr
    return result.stdout.decode("utf-8")


async def test_env_points_every_model_slot_at_the_gateway_alias(
    sandbox: MockSandbox, fake_claude: Callable[[str], Path]
) -> None:
    runner = await started(sandbox, fake_claude(CLAUDE_CODE_VERSION))
    await runner.send("hello", deadline_s=30)

    env = dict(
        line.split("=", 1)
        for line in (await workspace_text(sandbox, ".claude-env.dump")).splitlines()
        if "=" in line
    )
    # Claude Code appends /v1/messages itself, so the base URL is the bare origin.
    assert env["ANTHROPIC_BASE_URL"] == "http://gateway.test:8080"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "trial-key-claude"
    for slot in (
        "ANTHROPIC_MODEL",
        "ANTHROPIC_SMALL_FAST_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_FABLE_MODEL",
        "CLAUDE_CODE_SUBAGENT_MODEL",
    ):
        assert env[slot] == MODEL_ALIAS, slot
    assert env["HOME"] == "/workspace/.spleef-native/claude-code-home"
    assert "ANTHROPIC_API_KEY" not in env
    assert "SPLEEF_KEY" not in env

    settings = json.loads(
        await workspace_text(sandbox, ".spleef-native/claude-code-home/.claude/settings.json")
    )
    assert settings["permissions"]["deny"] == ["WebSearch", "WebFetch"]
    await runner.stop()


async def test_settings_turn_side_traffic_off_and_their_digest_is_in_the_version(
    sandbox: MockSandbox, fake_claude: Callable[[str], Path]
) -> None:
    runner = await started(sandbox, fake_claude(CLAUDE_CODE_VERSION))
    written = await workspace_text(sandbox, ".spleef-native/claude-code-home/.claude/settings.json")
    await runner.stop()
    settings = json.loads(written)

    env = settings["env"]
    # The names Claude Code 2.1.318 reads; CLAUDE_CODE_DISABLE_TELEMETRY and its
    # siblings are not among them.
    for switch in (
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "DISABLE_AUTOUPDATER",
        "DISABLE_TELEMETRY",
        "DISABLE_ERROR_REPORTING",
        "DISABLE_FEEDBACK_COMMAND",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",
    ):
        assert env[switch] == "1", switch
    assert env["ENABLE_TOOL_SEARCH"] == "false"
    assert env["CLAUDE_CODE_MAX_RETRIES"] == "5"
    assert env["CLAUDE_CODE_ATTRIBUTION_HEADER"] == "0"
    assert "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE" not in env
    assert not any(name.startswith("ANTHROPIC_") for name in env)
    assert settings["includeCoAuthoredBy"] is False
    assert settings["idleCompaction"] is False
    assert settings["skipWorkflowUsageWarning"] is True
    # trial.versions records the shell as name@version: the configuration that ran is in it.
    digest = hashlib.sha256(written.encode("utf-8")).hexdigest()[:12]
    assert ClaudeCodeRunner.version.endswith(f"+cli.{CLAUDE_CODE_VERSION}.cfg.{digest}")


async def test_rounds_share_one_headless_session(
    sandbox: MockSandbox, fake_claude: Callable[[str], Path]
) -> None:
    runner = await started(sandbox, fake_claude(CLAUDE_CODE_VERSION))

    first = await runner.send("solve it", deadline_s=30)
    second = await runner.send("fix the answer", deadline_s=30)

    assert first.stop_reason is StopReason.COMPLETED
    assert first.final_message == "done: solve it"
    assert first.steps == 3
    assert first.usage == TokenUsage(input_tokens=10, output_tokens=5, cached_tokens=2)
    assert second.final_message == "done: fix the answer"
    calls = [
        line.split() for line in (await workspace_text(sandbox, ".claude-argv.log")).splitlines()
    ]
    assert len(calls) == 2
    for argv in calls:
        assert argv[:6] == [
            "-p",
            "--output-format",
            "json",
            "--model",
            MODEL_ALIAS,
            "--dangerously-skip-permissions",
        ]
    assert calls[0][6] == "--session-id"
    assert calls[1][6] == "--resume"
    assert calls[0][7] == calls[1][7]
    await runner.stop()


async def test_error_results_and_unparseable_output_are_crashes(
    sandbox: MockSandbox, fake_claude: Callable[[str], Path]
) -> None:
    runner = await started(sandbox, fake_claude(CLAUDE_CODE_VERSION))

    api_error = await runner.send("APIERR", deadline_s=30)
    garbage = await runner.send("GARBAGE", deadline_s=30)

    assert api_error.stop_reason is StopReason.CRASH
    assert api_error.final_message == "API Error: 400"
    assert garbage.stop_reason is StopReason.CRASH
    assert garbage.final_message == "boom"
    await runner.stop()


async def test_start_refuses_a_cli_other_than_the_recorded_pin(
    sandbox: MockSandbox, fake_claude: Callable[[str], Path]
) -> None:
    # trial.versions records runner.version, so the pin it names must be what start enforces.
    assert f"+cli.{CLAUDE_CODE_VERSION}." in ClaudeCodeRunner.version
    with pytest.raises(RuntimeError, match=CLAUDE_CODE_VERSION):
        await started(sandbox, fake_claude("2.0.0"))


async def test_stop_kills_processes_a_round_left_behind(
    sandbox: MockSandbox, fake_claude: Callable[[str], Path]
) -> None:
    runner = await started(sandbox, fake_claude(CLAUDE_CODE_VERSION))
    turn = await runner.send("LINGER", deadline_s=30)
    assert turn.stop_reason is StopReason.COMPLETED
    child = (await workspace_text(sandbox, ".claude-child.pid")).strip()
    assert (await sandbox.exec(["kill", "-0", child])).exit_code == 0

    await runner.stop()

    assert (await sandbox.exec(["kill", "-0", child])).exit_code != 0
    await runner.stop()


async def test_code_mode_is_its_own_shell_with_its_own_digest(
    sandbox: MockSandbox, fake_claude: Callable[[str], Path]
) -> None:
    from importlib.metadata import entry_points

    runners = {point.name: point for point in entry_points(group="evalspleef.runners")}
    assert runners["claude-code-codemode"].load() is ClaudeCodeCodeModeRunner
    runner = ClaudeCodeCodeModeRunner(cli=str(fake_claude(CLAUDE_CODE_VERSION)))
    await runner.start(
        sandbox,
        gateway_url=GATEWAY_URL,
        trial_key="trial-key-claude",
        model_alias=MODEL_ALIAS,
        instruction="unused",
        budget=RunnerBudget(max_total_tokens=1_000_000, max_cost_usd=10.0, max_wall_clock_s=600),
    )
    written = await workspace_text(
        sandbox, ".spleef-native/claude-code-codemode-home/.claude/settings.json"
    )
    await runner.stop()
    env = json.loads(written)["env"]

    assert env.pop("CLAUDE_CODE_EXPERIMENTAL_CODE_MODE") == "1"
    assert env == ClaudeCodeRunner.settings["env"]
    digest = hashlib.sha256(written.encode("utf-8")).hexdigest()[:12]
    assert ClaudeCodeCodeModeRunner.version.endswith(f".cfg.{digest}")
    assert ClaudeCodeCodeModeRunner.version != ClaudeCodeRunner.version
