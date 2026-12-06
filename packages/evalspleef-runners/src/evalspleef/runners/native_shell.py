"""Native shell runners (``in-sandbox`` mode): Claude Code, Codex CLI, OpenCode.

Claude Code runs headless (``claude -p``) for real against the gateway's
``/v1/messages``; Codex CLI and OpenCode still speak the base class's serve/turn
protocol and are **not verified against the real CLIs**. Web search, telemetry and
auto-update are disabled through each CLI's documented settings (sources in
README.md). The ``gateway_url`` a runner receives is the data-plane root with the
``/v1`` suffix.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any, ClassVar

from evalspleef.spi.runner import StopReason, TokenUsage

from .common import Clock
from .native_base import (
    SETSID_LAUNCHER,
    WORKSPACE,
    NativeShellRunner,
    TurnOutcome,
)

__all__ = [
    "CLAUDE_CODE_CODE_MODE_SETTINGS",
    "CLAUDE_CODE_SETTINGS",
    "CLAUDE_CODE_VERSION",
    "WORKSPACE",
    "ClaudeCodeCodeModeRunner",
    "ClaudeCodeRunner",
    "CodexCliRunner",
    "NativeShellRunner",
    "OpenCodeRunner",
]

#: The Claude Code release the claude-code template layer installs (templates/shells/
#: claude-code/Dockerfile pins the same version); ``ClaudeCodeRunner.start`` refuses any other.
CLAUDE_CODE_VERSION = "2.1.318"

#: Claude Code's own settings in the sandbox (``~/.claude/settings.json``). The env block
#: turns side traffic, auto-memory and tool search off and bounds retries and timeouts
#: (the gateway already retries upstream calls); the gateway URL, the trial key and the
#: model slots stay in the process environment. Every key changes how the shell under
#: evaluation behaves, so its digest is part of ``version``.
CLAUDE_CODE_SETTINGS: dict[str, Any] = {
    "env": {
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_ERROR_REPORTING": "1",
        "DISABLE_FEEDBACK_COMMAND": "1",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        # Beta request fields the gateway's protocol conversion does not translate.
        "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
        "ENABLE_TOOL_SEARCH": "false",
        "API_TIMEOUT_MS": "900000",
        "CLAUDE_CODE_MAX_RETRIES": "5",
        "CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS": "240000",
        "CLAUDE_CODE_MAX_TOOL_USE_CONCURRENCY": "5",
        "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
    },
    "includeCoAuthoredBy": False,
    "idleCompaction": False,
    "skipWorkflowUsageWarning": True,
    # WebSearch is a server-side Anthropic tool and WebFetch calls out on its own;
    # neither may run in an evaluation sandbox.
    "permissions": {"deny": ["WebSearch", "WebFetch"]},
}
#: The experimental code mode on top of the defaults, as its own shell slug
#: (``claude-code-codemode``) so its results never mix with the default shell's.
CLAUDE_CODE_CODE_MODE_SETTINGS: dict[str, Any] = {
    **CLAUDE_CODE_SETTINGS,
    "env": {**CLAUDE_CODE_SETTINGS["env"], "CLAUDE_CODE_EXPERIMENTAL_CODE_MODE": "1"},
}


def _settings_json(settings: dict[str, Any]) -> str:
    return json.dumps(settings, indent=2, sort_keys=True)


def _claude_version(settings: dict[str, Any]) -> str:
    digest = hashlib.sha256(_settings_json(settings).encode("utf-8")).hexdigest()[:12]
    return f"{NativeShellRunner.version}+cli.{CLAUDE_CODE_VERSION}.cfg.{digest}"


# Every model slot Claude Code may call (main loop, background/small-fast calls,
# subagents) points at the trial's model alias, so no request names another model.
_CLAUDE_MODEL_VARS = (
    "ANTHROPIC_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)

# Records the turn's process group leader (the shell that execs claude) in the pid
# file, then runs claude with the round message on stdin.
_CLAUDE_TURN_SCRIPT = 'echo $$ >"$1"; msg=$2; shift 2; exec "$@" <"$msg"'


def _origin(gateway_url: str) -> str:
    """The gateway root without ``/v1``: Claude Code appends ``/v1/messages`` itself."""
    root = gateway_url.rstrip("/")
    return root[: -len("/v1")] if root.endswith("/v1") else root


class ClaudeCodeRunner(NativeShellRunner):
    """Claude Code (``claude``) speaking the ``anthropic_messages`` protocol.

    Each round is one ``claude -p --output-format json`` exec in its own process
    group; rounds share one conversation through ``--session-id`` / ``--resume``.
    """

    name = "claude-code"
    required_protocol = "anthropic_messages"
    cli = "claude"
    cli_version = CLAUDE_CODE_VERSION
    template_layer = "claude-code"
    settings: ClassVar[dict[str, Any]] = CLAUDE_CODE_SETTINGS
    version = _claude_version(CLAUDE_CODE_SETTINGS)

    def __init__(self, *, clock: Clock | None = None, cli: str | None = None) -> None:
        super().__init__(clock=clock, cli=cli)
        self._session_id = str(uuid.uuid4())
        self._turns = 0

    @property
    def _pid_file(self) -> str:
        return f"{self.home_rel}/turn.pid"

    def cli_env(self) -> dict[str, str]:
        return {
            "ANTHROPIC_BASE_URL": _origin(self._gateway_url),
            "ANTHROPIC_AUTH_TOKEN": self._trial_key,
            **dict.fromkeys(_CLAUDE_MODEL_VARS, self._model_alias),
        }

    def config_files(self) -> dict[str, str]:
        return {f"{self._home}/.claude/settings.json": _settings_json(self.settings)}

    async def _launch(self) -> None:
        """No daemon: check the installed CLI is the pinned release ``trial.versions`` names."""
        result = await self._require_sandbox().exec(
            [self.cli, "--version"],
            cwd=WORKSPACE,
            user="agent",
            env=self.whitelist_env(),
            timeout_s=60,
        )
        output = result.stdout.decode("utf-8", errors="replace").split()
        found = output[0] if result.exit_code == 0 and output else None
        if found != self.cli_version:
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                f"{self.cli} in the sandbox is {found or 'unavailable'}, the runner pins "
                f"{self.cli_version}; the agent template needs the {self.template_layer} layer "
                f"(spleef templates build --env <env> --layer {self.template_layer})"
                + (f": {detail}" if detail else "")
            )

    def next_turn_argv(self, message_file: str) -> list[str]:
        session = ["--session-id" if self._turns == 0 else "--resume", self._session_id]
        self._turns += 1
        return [
            "sh",
            "-c",
            SETSID_LAUNCHER,
            "spleef-launch",
            "sh",
            "-c",
            _CLAUDE_TURN_SCRIPT,
            "spleef-turn",
            self._pid_file,
            message_file,
            self.cli,
            "-p",
            "--output-format",
            "json",
            "--model",
            self._model_alias,
            "--dangerously-skip-permissions",
            *session,
        ]

    def parse_turn(self, stdout: str, stderr: str, exit_code: int) -> TurnOutcome:
        lines = stdout.strip().splitlines()
        try:
            payload = json.loads(lines[-1]) if lines else None
        except json.JSONDecodeError:
            payload = None
        if not isinstance(payload, dict) or payload.get("type") != "result":
            detail = stderr.strip() or stdout.strip() or f"{self.cli} exited with {exit_code}"
            return TurnOutcome(StopReason.CRASH, detail)
        raw_usage = payload.get("usage")
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        result = payload.get("result")
        message = result if isinstance(result, str) and result else None
        succeeded = payload.get("subtype") == "success" and not payload.get("is_error")
        num_turns = payload.get("num_turns")
        return TurnOutcome(
            StopReason.COMPLETED if succeeded else StopReason.CRASH,
            message if succeeded else message or str(payload.get("subtype")),
            steps=num_turns if isinstance(num_turns, int) and num_turns > 0 else 1,
            usage=TokenUsage(
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                cached_tokens=int(usage.get("cache_read_input_tokens") or 0),
            ),
        )

    def _kill_target(self) -> str | None:
        if self._turns == 0:
            return None
        return f'"$(cat {self._pid_file} 2>/dev/null)"'


class ClaudeCodeCodeModeRunner(ClaudeCodeRunner):
    """Claude Code with ``CLAUDE_CODE_EXPERIMENTAL_CODE_MODE`` on: a different shell under
    evaluation, so it has its own slug and settings digest."""

    name = "claude-code-codemode"
    settings = CLAUDE_CODE_CODE_MODE_SETTINGS
    version = _claude_version(CLAUDE_CODE_CODE_MODE_SETTINGS)


class CodexCliRunner(NativeShellRunner):
    """OpenAI Codex CLI (``codex``) through a gateway ``model_providers`` entry."""

    name = "codex-cli"
    required_protocol = "chat_completions"
    cli = "codex"

    def cli_env(self) -> dict[str, str]:
        return {
            "SPLEEF_KEY": self._trial_key,
            "CODEX_HOME": self._home,
        }

    def config_files(self) -> dict[str, str]:
        config = f"""model = {json.dumps(self._model_alias)}
model_provider = "spleef"
check_for_update_on_startup = false
web_search = false

[analytics]
enabled = false

[feedback]
enabled = false

[model_providers.spleef]
name = "Spleef Gateway"
base_url = {json.dumps(self._gateway_url)}
env_key = "SPLEEF_KEY"
wire_api = "chat"
"""
        return {f"{self._home}/config.toml": config}


class OpenCodeRunner(NativeShellRunner):
    """OpenCode (``opencode``) with an openai-compatible provider entry."""

    name = "opencode"
    required_protocol = "chat_completions"
    cli = "opencode"

    def cli_env(self) -> dict[str, str]:
        return {
            "SPLEEF_KEY": self._trial_key,
            "HOME": self._home,
        }

    def config_files(self) -> dict[str, str]:
        config = {
            "model": f"spleef/{self._model_alias}",
            "share": "disabled",
            "update": "disable",
            "provider": {
                "spleef": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "Spleef Gateway",
                    "options": {
                        "baseURL": self._gateway_url,
                        "apiKey": "{env:SPLEEF_KEY}",
                    },
                    "models": {self._model_alias: {"name": self._model_alias}},
                }
            },
            "permission": {"websearch": "deny", "webfetch": "deny"},
        }
        return {f"{self._home}/.config/opencode/opencode.json": json.dumps(config, indent=2)}
