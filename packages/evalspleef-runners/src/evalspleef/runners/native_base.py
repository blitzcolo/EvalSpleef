"""The in-sandbox native shell base: configuration upload, one CLI exec per turn, cleanup.

The CLI is preinstalled in the sandbox template and runs inside it; the only model
egress is the gateway, authenticated with the per-trial key (TECH-DESIGN section
8.3). The runner uploads a generated configuration, runs the CLI with a whitelisted
environment (PATH, HOME and only the variables that CLI needs) and drives one turn
per ``send``. Concrete CLIs live in :mod:`evalspleef.runners.native_shell`.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from evalspleef.spi.runner import AgentRunner, RunnerBudget, ShellTurn, StopReason, TokenUsage
from evalspleef.spi.sandbox import Sandbox

from . import tracing
from .common import Clock, InterruptClock, SystemClock

WORKSPACE = "/workspace"

# Output contract of the generic serve/turn protocol: the last line of a turn's
# stdout may carry ``SPLEEF_RESULT {json}`` with keys ``stop_reason`` and
# ``message``. Without the marker the runner maps exit code 0 to ``completed``
# with the raw stdout as the final message, and a non-zero exit to ``crash``.
RESULT_MARKER = "SPLEEF_RESULT "

# setsid makes the CLI its own process group leader where available (Linux
# templates), so stop() can kill the whole group; elsewhere the kill falls back
# to the recorded pid.
SETSID_LAUNCHER = 'if command -v setsid >/dev/null 2>&1; then exec setsid "$@"; else exec "$@"; fi'


@dataclass(frozen=True)
class TurnOutcome:
    """What one CLI turn reported, before the runner adds timing."""

    stop_reason: StopReason
    final_message: str | None
    steps: int = 1
    usage: TokenUsage = field(default_factory=TokenUsage)


def kill_group_command(pid: str) -> str:
    """Kill the process group led by ``pid`` (a shell word), falling back to the pid."""
    return (
        f'pg={pid}; [ -n "$pg" ] || exit 0; '
        'kill -TERM -"$pg" 2>/dev/null || kill -TERM "$pg" 2>/dev/null; '
        'kill -KILL -"$pg" 2>/dev/null || kill -KILL "$pg" 2>/dev/null; true'
    )


class NativeShellRunner(AgentRunner):
    """Base class for in-sandbox native shells.

    The default turn protocol is a long-lived ``<cli> --serve`` process plus one
    ``<cli> --turn <message-file>`` exec per round; a CLI with its own headless mode
    overrides :meth:`_launch`, :meth:`next_turn_argv`, :meth:`parse_turn` and
    :meth:`_kill_target`.
    """

    supported_modes = frozenset({"in-sandbox"})
    version = "0.1.0"
    supports_interrupt = True

    #: Executable name inside the sandbox template.
    cli: str = ""

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        cli: str | None = None,
        serve_args: tuple[str, ...] = ("--serve",),
        turn_args: tuple[str, ...] = ("--turn",),
    ) -> None:
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._interrupt = InterruptClock(self._clock)
        if cli is not None:
            self.cli = cli
        if not self.cli:
            raise ValueError("cli executable is not set")
        self._serve_args = serve_args
        self._turn_args = turn_args
        self._sandbox: Sandbox | None = None
        self._gateway_url = ""
        self._trial_key = ""
        self._model_alias = ""
        self._home = ""
        self._pgid: int | None = None
        self._started = False

    # -- per-CLI contract ---------------------------------------------------------

    def cli_env(self) -> dict[str, str]:
        """CLI-specific environment variables; merged into the whitelist."""
        raise NotImplementedError

    def config_files(self) -> dict[str, str]:
        """Remote path -> content for the generated configuration files."""
        raise NotImplementedError

    @property
    def home_rel(self) -> str:
        """The CLI's HOME relative to the workspace (exec arguments stay workspace-relative)."""
        return f".spleef-native/{self.name}-home"

    async def _launch(self) -> None:
        """Start the long-lived ``--serve`` process and record its process group."""
        sandbox = self._require_sandbox()
        command = (
            f"nohup sh -c {shlex.quote(SETSID_LAUNCHER)} spleef-launch "
            f"{shlex.join([self.cli, *self._serve_args])} "
            f">{shlex.quote(self.home_rel + '/serve.log')} 2>&1 </dev/null & echo $!"
        )
        launched = await sandbox.exec(
            command, cwd=WORKSPACE, user="agent", env=self.whitelist_env(), timeout_s=30
        )
        if launched.exit_code != 0:
            raise RuntimeError(
                f"failed to launch {self.cli}: {launched.stderr.decode('utf-8', errors='replace')}"
            )
        try:
            self._pgid = int(launched.stdout.decode("utf-8", errors="replace").strip())
        except ValueError as exc:
            raise RuntimeError(f"failed to parse {self.cli} pid from: {launched.stdout!r}") from exc

    def next_turn_argv(self, message_file: str) -> list[str]:
        """The argv of the next turn; ``message_file`` is relative to the workspace."""
        return [self.cli, *self._turn_args, message_file]

    def parse_turn(self, stdout: str, stderr: str, exit_code: int) -> TurnOutcome:
        for line in reversed(stdout.splitlines()):
            if line.startswith(RESULT_MARKER):
                try:
                    payload = json.loads(line[len(RESULT_MARKER) :])
                except json.JSONDecodeError:
                    break
                try:
                    stop = StopReason(str(payload.get("stop_reason", "completed")))
                except ValueError:
                    stop = StopReason.CRASH
                message = payload.get("message")
                return TurnOutcome(stop, str(message) if message is not None else None)
        if exit_code == 0:
            return TurnOutcome(StopReason.COMPLETED, stdout.strip() or None)
        return TurnOutcome(StopReason.CRASH, stderr.strip() or stdout.strip() or None)

    def _kill_target(self) -> str | None:
        """Shell word naming the process group ``stop`` kills, or None when nothing runs."""
        pgid, self._pgid = self._pgid, None
        return None if pgid is None else str(pgid)

    # -- AgentRunner -----------------------------------------------------------------

    async def start(
        self,
        sandbox: Sandbox,
        *,
        gateway_url: str,
        trial_key: str,
        model_alias: str,
        instruction: str,
        budget: RunnerBudget,
    ) -> None:
        del instruction, budget  # the CLI reads the task from its turn message
        self._sandbox = sandbox
        self._gateway_url = gateway_url
        self._trial_key = trial_key
        self._model_alias = model_alias
        self._home = f"{WORKSPACE}/{self.home_rel}"
        for remote, content in self.config_files().items():
            await self._upload_text(remote, content)
        await self._launch()
        self._started = True

    async def send(self, message: str, *, deadline_s: int) -> ShellTurn:
        if not self._started or self._sandbox is None:
            raise RuntimeError("runner is not started")
        turn_start = self._interrupt.active_now()
        # Sandboxes that remap the workspace only translate cwd, so file arguments
        # stay relative to /workspace (the turn exec's cwd).
        with tracing.tracer().start_as_current_span(
            "runner.turn", attributes=tracing.turn_attributes(self.name, self._sandbox)
        ) as turn_span:
            message_file = f"{self.home_rel}/turn-{uuid.uuid4().hex}.txt"
            await self._upload_text(f"{WORKSPACE}/{message_file}", message)
            work = asyncio.ensure_future(
                self._sandbox.exec(
                    self.next_turn_argv(message_file),
                    cwd=WORKSPACE,
                    user="agent",
                    env=self.whitelist_env(),
                    # Real-time backstop: the deadline plus the time suspended before this turn.
                    timeout_s=max(1, deadline_s + int(self._interrupt.paused_s)),
                )
            )
            try:
                await self._interrupt.wait_active(work, turn_start + deadline_s)
                result = work.result()
            except TimeoutError:
                work.cancel()
                await asyncio.gather(work, return_exceptions=True)
                await self._signal("KILL")
                outcome = TurnOutcome(StopReason.TIMEOUT, None)
            else:
                if result.timed_out:
                    outcome = TurnOutcome(StopReason.TIMEOUT, None)
                else:
                    outcome = self.parse_turn(
                        result.stdout.decode("utf-8", errors="replace"),
                        result.stderr.decode("utf-8", errors="replace"),
                        result.exit_code,
                    )
            turn_span.set_attribute("runner.stop_reason", str(outcome.stop_reason))
        return ShellTurn(
            stop_reason=outcome.stop_reason,
            final_message=outcome.final_message,
            steps=outcome.steps,
            usage=outcome.usage,
            cost_usd=0.0,  # the gateway's cost ledger is authoritative
            duration_s=self._interrupt.active_now() - turn_start,
            trace_ref=None,
        )

    async def interrupt(self) -> None:
        """SIGSTOP the CLI's process group; the session and the pending turn stay."""
        self._interrupt.interrupt()
        await self._signal("STOP")

    async def resume(self) -> None:
        """SIGCONT it; the turn continues where it stopped."""
        await self._signal("CONT")
        self._interrupt.resume()

    async def _signal(self, signal: str) -> None:
        """Signal the serve group and every CLI process (a turn exec has its own group)."""
        if not self._started or self._sandbox is None:
            return
        target = self._pgid
        group = f'kill -{signal} -"{target}" 2>/dev/null; ' if target is not None else ""
        await self._sandbox.exec(
            f"{group}pkill -{signal} -x {shlex.quote(self.cli)} 2>/dev/null; true",
            cwd=WORKSPACE,
            user="agent",
            timeout_s=10,
        )

    async def stop(self) -> None:
        """Idempotent: kill the CLI process group."""
        if not self._started:
            return
        self._started = False
        target = self._kill_target()
        if self._sandbox is None or target is None:
            return
        await self._sandbox.exec(
            kill_group_command(target), cwd=WORKSPACE, user="agent", timeout_s=10
        )

    # -- helpers ----------------------------------------------------------------------

    def whitelist_env(self) -> dict[str, str]:
        """The ``env -i`` style whitelist: PATH, HOME plus CLI-specific variables."""
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": self._home}
        env.update(self.cli_env())
        return env

    def _require_sandbox(self) -> Sandbox:
        if self._sandbox is None:
            raise RuntimeError("runner is not started")
        return self._sandbox

    async def _upload_text(self, remote: str, content: str) -> None:
        sandbox = self._require_sandbox()
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            handle.write(content)
            local = Path(handle.name)
        try:
            await sandbox.upload(local, remote)
        finally:
            await asyncio.to_thread(local.unlink, missing_ok=True)
