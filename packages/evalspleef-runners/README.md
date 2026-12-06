# evalspleef-runners

Agent runners for EvalSpleef (TECH-DESIGN section 8, PRD FR-RUN). A runner drives one
agent round: `start()` wires it to a sandbox, the gateway and a per-trial key,
`send()` runs one round (the task instruction or a feedback message) and returns a
`ShellTurn`, `stop()` tears the agent's process group down idempotently.

Registered through entry points in `pyproject.toml`:

| Slug | Class | Mode | Protocol |
| --- | --- | --- | --- |
| `terminus` | `unified_shell.UnifiedShellRunner` | `remote-tools` | `chat_completions` |
| `claude-code` | `native_shell.ClaudeCodeRunner` | `in-sandbox` | `anthropic_messages` |
| `codex-cli` | `native_shell.CodexCliRunner` | `in-sandbox` | `chat_completions` |
| `opencode` | `native_shell.OpenCodeRunner` | `in-sandbox` | `chat_completions` |
| `inspect` | `inspect_runner.InspectRunner` | `remote-tools` (no sandbox) | `chat_completions` |

## Unified shell (`terminus`, remote-tools)

The platform-owned agent loop runs outside the sandbox. Model calls go to the
gateway with the OpenAI Python client (`AsyncOpenAI(base_url=gateway_url,
api_key=trial_key, model=model_alias)`); tool calls enter the sandbox through the
`Sandbox` SPI, so the sandbox can stay fully offline.

Tools (function tools over chat completions):

- `bash(command, timeout_s)` → `sandbox.exec(command, cwd=/workspace, user=agent)`
  with the timeout bounded by the runner.
- `read(path)` → `sandbox.exec(["cat", path])`.
- `write(path, content)` / `edit(path, old, new)` → upload a staging file, then
  `mv` over the target for an atomic replace (`edit` requires exactly one match).
- `ask_user(question)` → ends the round with `need_clarification`; the question is
  the final message.

The loop never invents tool results: malformed tool-call JSON is returned to the
model as a tool error, and tool output is only what the sandbox produced.

Stop reasons (PRD appendix B.3): `completed` (assistant ends without a tool call),
`idle` (N consecutive empty assistant turns), `need_clarification`, `timeout`
(wall clock on an injected `Clock`), `cost_cap` / `token_cap` (gateway HTTP 429
with those error codes, or the runner's local counters against `RunnerBudget`),
`loop_detected` (the same tool call N times in a row), `crash` (unrecoverable
model/sandbox failure; details in `runner.last_error`), `cancelled`
(`runner.cancel()`).

Usage and cost: token usage is summed from the API usage fields; cost comes from
the `x-spleef-cost` response header when present, else 0. Every round appends to a
JSONL transcript (`ShellTurn.trace_ref`) with the trial key and any `sk-` shaped
literal redacted. The system prompt is neutral — no task id, no model name, no
mention of evaluation. A heartbeat fires every 15 s of clock time while a round
runs (PRD appendix B.3); pass `heartbeat=<callable>` to wire it to control-plane
reporting.

## Native shells (in-sandbox)

`NativeShellRunner.start()` (`native_base.py`) uploads the generated CLI
configuration into the sandbox; every CLI runs with a whitelisted environment
(`env -i` style: only `PATH`, `HOME` and the variables that specific CLI needs —
the per-trial key is the only credential, per FR-ISO-03). `send()` uploads the
round message and runs one turn; a turn past its deadline is `timeout`. `stop()`
kills the CLI's process group (`setsid` where available, with a plain-pid
fallback). The `gateway_url` a runner gets is the data-plane root with `/v1`.

### Claude Code (real trials, 2026-12-06)

Run for real on local Docker with DeepSeek through the gateway's `/v1/messages`
conversion: completed, hard gates and hidden tests passed. The second run took the
stock path: the stock logic-001 (network off, so the egress proxy lets only the
gateway through), a plain-HTTP gateway reached through `gateway.public_url`, and the
settings below; its egress log holds only the gateway's `POST /v1/messages`.
Both `claude-code` and `claude-code-codemode` then ran logic-001 with Claude Sonnet 5.5
on the official Anthropic API behind the gateway (an `anthropic_messages` route): both
completed with hard gates and 7/7 hidden tests passed and only the gateway in the
egress log.

Claude Code lives in its own template layer, so packs run by other shells do not carry
it: `spleef templates build --env <env> --layer claude-code` builds
`templates/shells/claude-code` on the environment's build, and the planner gives
claude-code cells that layered template (`ClaudeCodeRunner.template_layer`). The layer
installs a pinned release (`CLAUDE_CODE_VERSION` in `native_shell.py`, the same `ARG` in
the layer's Dockerfile). `start()`
runs `claude --version` and refuses any other release, so the version that
`trial.versions.shell_version` records
(`claude-code@0.1.0+cli.<version>.cfg.<settings digest>`, from
`ClaudeCodeRunner.version`) is the one that ran, with the settings it ran under. Each round is one
`claude -p --output-format json --model <alias> --dangerously-skip-permissions`
exec, the round message on stdin, in its own process group (the group leader's
pid goes to `turn.pid` for `stop()`); rounds share one conversation through
`--session-id` on the first round and `--resume` afterwards. The `result` JSON
maps to `completed` (`subtype: success`, not `is_error`) or `crash`, with
`num_turns` as steps and the reported token usage; cost stays 0 because the
gateway's ledger is authoritative.

Model traffic: `ANTHROPIC_BASE_URL` is the gateway origin (Claude Code appends
`/v1/messages`), `ANTHROPIC_AUTH_TOKEN` the trial key, and every model slot
(`ANTHROPIC_MODEL`, `ANTHROPIC_SMALL_FAST_MODEL`, `ANTHROPIC_DEFAULT_{HAIKU,SONNET,OPUS,FABLE}_MODEL`,
`CLAUDE_CODE_SUBAGENT_MODEL`) names the trial's alias, so background and subagent
calls hit the same endpoint. Everything else Claude Code is told lives in the
sandbox's `~/.claude/settings.json` (`CLAUDE_CODE_SETTINGS`): its `env` block turns
side traffic off (`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`, `DISABLE_AUTOUPDATER`,
`DISABLE_TELEMETRY`, `DISABLE_ERROR_REPORTING`, `DISABLE_FEEDBACK_COMMAND`), as well
as auto-memory, tool search and beta request fields the protocol conversion does not
translate, and bounds the client (`API_TIMEOUT_MS=900000`, `CLAUDE_CODE_MAX_RETRIES=5`
because the gateway already retries upstream, a 240 s async-agent stall timeout, 5
concurrent tool uses, no attribution header); `includeCoAuthoredBy`, `idleCompaction`
are off, `skipWorkflowUsageWarning` on, and `WebSearch`/`WebFetch` are denied. Variable
names were checked against the 2.1.318 binary. `CLAUDE_CODE_EXPERIMENTAL_CODE_MODE` is
not in the default: it changes the shell under evaluation, so it is its own shell,
`claude-code-codemode` (the same settings plus that switch, its own digest). The egress proxy is still
the enforcement: the sandbox can reach only the gateway.

### Codex CLI and OpenCode (stub-only)

They still speak the base class's own serve/turn protocol (`<cli> --serve`, then
`<cli> --turn <message-file>` per round, with an optional last stdout line
`SPLEEF_RESULT {"stop_reason": ..., "message": ...}`); **not verified against the
real CLIs**.

### Disabling web search, telemetry and auto-update

Codex CLI and OpenCode setting names were checked against the vendors' current
documentation on 2026-11-07 and are **not verified against the real CLIs**
(Claude Code's are above, checked against the 2.1.318 binary):

- **Codex CLI** — `~/.codex/config.toml` with `model_provider = "spleef"` and a
  `[model_providers.spleef]` entry (`base_url`, `env_key = "SPLEEF_KEY"`,
  `wire_api`); `web_search = false`, `check_for_update_on_startup = false`,
  `[analytics] enabled = false`, `[feedback] enabled = false`.
  Source: <https://developers.openai.com/codex/config-reference>.
  Note: current Codex docs list `wire_api = "responses"` as the only supported
  value; the assignment specifies `chat`, which is what we emit. Flagged as an
  open contract question.
- **OpenCode** — `opencode.json` with an `@ai-sdk/openai-compatible` provider
  (`options.baseURL`, `options.apiKey: "{env:SPLEEF_KEY}"`), `"share": "disabled"`
  (usage-data sharing), `"update": "disable"` (update checks) and
  `"permission": {"websearch": "deny", "webfetch": "deny"}`.
  Sources: <https://opencode.ai/docs/config/>,
  <https://opencode.ai/docs/providers/>.

## Inspect runner (logical track)

`InspectRunner` runs `inspect eval --model openai/<alias>` as a subprocess with
`OPENAI_BASE_URL` / `OPENAI_API_KEY` pointing at the gateway and
`INSPECT_LOG_DIR` set to a temporary directory; no sandbox is used (TECH-DESIGN
section 10). The newest `*.json` eval log in the log dir is parsed: `status`
(other than `success`) maps to `crash`, `usage` fields map to `TokenUsage`, and
the log's `message` becomes the final message. A non-zero exit maps to `crash`,
and the `deadline_s` bound maps to `timeout`.

## Verification status

- Unified shell: tested against `FakeOpenAIServer` (real HTTP) and
  `MockSandboxProvider` (real subprocesses in a temp dir) — tool loop, every stop
  reason, 429 error-code mapping, cost header, transcript redaction, heartbeat.
  Not verified against a real gateway or a real provider sandbox.
- Native shells: tested against a stub CLI script placed in a `MockSandboxProvider`
  sandbox. **Not verified against the real Claude Code, Codex CLI or OpenCode**;
  the documented setting names above are unverified assumptions until run on a
  template that has the real CLIs pinned.
- Inspect runner: tested against a stub `inspect` executable on `PATH`. **Not
  verified against real Inspect AI**; the log-parsing contract is our own
  minimal mapping.

## Tests

```bash
uv run pytest packages/evalspleef-runners
```

Tests are deterministic: time behaviour is driven by `FakeClock`, scripted
replies and bounded waits; there are no fixed sleeps or polling delays.
