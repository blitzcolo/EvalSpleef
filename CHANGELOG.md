# Changelog

## 0.2.0 (2026-12-06)

The second internal build: Claude Code runs as the agent, trials can be paused and resumed, dial-out hosts run trials, and the gaps testers of 0.1.0 would hit are closed. `QUICKSTART.md` section 7 sets up Claude Code.

### Added

- Claude Code lives in its own template layer: `spleef templates build --env <env> --layer claude-code` builds it on the environment's template, only claude-code cells use it, and `batch plan` names the build command when it is missing or older than the template. The logic-001 image is back to 205 MB for every other shell.
- `config/examples/quickstart/claude-code/` and QUICKSTART section 7: the egress proxy image, the `egress` provider section, `gateway.public_url` for Docker Desktop and for Linux.
- `spleef trials pause` interrupts a running trial: the trial key and the sandbox lifetime are extended, the agent is suspended with its session kept, and paused time does not count against the wall-clock budget. `spleef trials resume --to running` continues it on the same sandbox and endpoint; a pause left past its window ends the trial invalid and destroys the sandbox. Recorded with the `sandbox.extended` event and the `pause_requested`/`manual_interrupt`/`manual_resume` incidents.
- Claude Code runs in-sandbox for real (pinned CLI 2.1.318, real trials on the stock path); Codex CLI and OpenCode remain stubs. Its defaults live in the sandbox's `~/.claude/settings.json` (side traffic, auto-memory and tool search off, 5 client retries, a 15-minute API timeout, no co-author trailer), and `shell_version` carries their digest. `claude-code-codemode` is the same shell with Claude Code's experimental code mode on, recorded under its own slug and digest. Both ran for real against the official Anthropic API through the gateway. In-sandbox shells reach the gateway through `gateway.public_url`, the egress policy allows any method to the gateway host, and a network-off pack with an in-sandbox shell means "gateway only".
- `spleef trials resume`: a trial paused in verification (no judges, judges failed or disagreed) is verified again on the evidence kept at the pause, in a fresh verifier, and graded; its judge spend is booked.
- Dial-out hostd hosts run batch trials: `spleef batch run` serves the hostd-gateway, the host registry is persisted with `host.registered`/`host.drained`/`host.lost` events, and the resident service marks silent hosts lost.

### Changed

- A trial paused in verification no longer expires after 30 minutes; only a trial a human interrupted while running does.
- `templates/registry.json` is machine-local and no longer tracked: its digests name images built on one host, so every clone builds its own and a local build no longer dirties the tree.
- `spleef batch run` says what to do with cells left in the manual-review queue (no judge panel, `trials resume`, `trials resolve`).
- A trial whose egress proxy image is missing fails with the `docker build` command that makes it.
- `spleef batch plan` no longer counts skipped cells as runnable in its summary line.
- QUICKSTART covers installing through a PyPI mirror (a uv proxy index, so the lockfile is used as it is) where files.pythonhosted.org is slow.

### Fixed

- The traced sandbox wrapper forwards `extend_lifetime` (its absence made every live pause fail on real Docker), and a pause that cannot be set up is refused instead of invalidating the trial.
- `EventStore.subscribe(trial_id=…)` no longer yields the same event twice: the cursor follows the whole batch stream and the filter is applied to what is yielded.
- `spleef batch run` pushes the routes and prices of its endpoints and judges again before the first trial, so a gateway restarted since `models probe` no longer leaves the batch without routes.
- Trials of a batch whose run process died (`aborted`) are invalidated through legal transitions with their events; a paused trial still waits for a human or its timeout.
- `spleef models register` prints why a model was rejected.
- An uncounted `agent.step` (crash, hang, cancel, clarification) carries the round its `round.started` announced.
- When control runs in a container with the Docker socket mounted (the compose `control` service), the trial host is recorded as unreported (`engine_endpoint: mounted`) instead of describing the control container.
- The libvirt, k8s-agent-sandbox, windows-sandbox, hyperv, apple-container and tart adapters build as wheels.
- The compose stack pins `pgsty/minio` because upstream MinIO no longer publishes images.
- envlink: an `attach` removes the partial writes of the session it supersedes (spec 5.5).

### Verified

- A Postgres store populated by an earlier build migrates to head with its data (real `postgres:16`).
- Apple Container: I1-I9 preflight probes exit 0 on real VMs (`container` 1.7.1).
- envlink: a disconnect past the grace period, with its temporary files, on real Docker.
- A claude-code trial on the layered template, through the egress proxy, with DeepSeek through the gateway (hidden tests 7/7) on Docker Desktop.
- Native Linux (Ubuntu 24.04 x86_64, Docker 29): a fresh clone installs with `uv sync --locked --all-packages --all-extras`; the template and the claude-code layer build there; with the Docker Desktop settings a container cannot reach the gateway (`host.docker.internal` does not resolve, 127.0.0.1 refuses), and with the gateway bound to `docker0` a claude-code trial ran through the egress proxy (every request a POST to the gateway, answered 200) against the scripted fake model.

### Known limits

- Codex CLI and OpenCode are stubs and the Inspect runner has not run for real; Claude Code is the one native shell that has.
- Judges are not calibrated: the agreement thresholds need labelled data. `agent_judge` has only run with a scripted judge model.
- Every carrier other than local Docker and Apple Container (Tart, Hyper-V, libvirt, Kubernetes, E2B, Windows Sandbox, device pool) is tested only against fakes; Novita is discontinued. Dial-out hosts ran on one machine over loopback, not through a real NAT.
- Pack images are built on each machine (`spleef templates build`) and not pinned to registry digests.
- One epoch without judges ends in the manual queue, not with a tier: a cell needs at least 2 epochs to be ranked and `llm_judge` items need a judge panel.
- Pausing a running trial needs a carrier that extends a sandbox's lifetime (Docker) and the gateway's key extension; elsewhere the pause is refused.
- The command line and the control plane have no authentication; the gateway admin plane has one bearer token. The compose stack reaches the Docker socket, which means root on the Docker host, and was verified on Docker Desktop only.
- envlink relays are deployed only on this Mac and the test VPS; under heavy loss on Docker Desktop its liveness still misjudges.
- CI is defined but has not run on GitHub (nothing is pushed).

## 0.1.0 (internal test release)

The first build handed to a small internal group. Start with `QUICKSTART.md`; `docs/guides/running.md` is the full guide and `PLAN.md` records how every part was verified.

### What you can use

- **Batches end to end:** task packs, plan and freeze, trials in fresh sandboxes, the feedback ladder (F0-F3), hidden tests, deterministic grading (tiers P to F), regrade, cost ledger, Markdown and JSON reports (`spleef batch run`, `spleef batch report`).
- **Models:** any OpenAI-compatible API behind the model gateway (per-trial keys, budgets, usage and latency records). Self-served models on Beam pods work but were run by hand.
- **Agent under test:** the built-in unified shell runner.
- **Sandbox carrier:** local Docker (also Apple Container on a Mac). The platform creates a per-trial internal network and egress proxy.
- **Resident service:** `spleef service serve` (leader lease, reaping, ticket expiry, alerts; a batch whose run process dies ends `aborted`).
- **Judges:** a judge panel through the gateway, calibration and agreement commands; `agent_judge` is off unless `batch.yaml` configures it.
- **envlink (optional):** exec over a relay for environments behind NAT, with a Windows env-agent. Local Docker does not need it.

### Task packs

| Status | Packs |
| --- | --- |
| Run with real models through a batch on local Docker | logic-001, data-001, debug-001 |
| Template built on Docker and self-test passing; no real-model batch yet | rust-001, game-001 |
| Linux packs whose self-test passes; not yet run through a batch here | backend-001, logic-002, video-001, web-001 |
| Need a carrier this release does not support | vulkan-001 (GPU node), harmony-001 (HarmonyOS), macos-001 (Tart) |

web-001 falls back to a static contract check when the image lacks Playwright and Chromium; video-001 item R8 needs image input that the judge protocol does not carry, so it stays inconclusive.

### Known limits

- Native in-sandbox shells (Claude Code, Codex CLI, OpenCode) and the Inspect runner exist only as stubs; they have not run for real.
- Judges are not calibrated: the agreement thresholds need labelled data. `agent_judge` has only run with a scripted judge model.
- Every carrier other than local Docker and Apple Container (Tart, Hyper-V, libvirt, Kubernetes, E2B, Windows Sandbox, device pool) is tested only against fakes; Novita is discontinued.
- Pack images are built locally (`spleef templates build`) and not pinned to registry digests; that build rewrites the tracked `templates/registry.json`, so it shows up as a local change.
- One epoch on logic-001 with no judges is expected to end in the manual queue, not with a tier: the cell needs at least 2 epochs to be ranked, and `llm_judge` items stay inconclusive without a judge panel. Add judges and epochs for a scored leaderboard.
- The command line and the control plane have no authentication; the gateway admin plane has one bearer token.
- A Postgres migration on a database that already holds data from an earlier build has not been tried.
- Trial rows of an aborted batch keep the state they had.
- The compose stack (`deploy/README.md`) runs batches from its `control` container through the Docker socket; it was verified on Docker Desktop only. One stack per Docker host (the sandbox network has a fixed name); when control runs in a container, the host facts recorded for each trial describe that container; the MinIO image pin no longer pulls. Socket access means root on the Docker host.
- Six adapters other than Docker (libvirt, k8s-agent-sandbox, windows-sandbox, hyperv, apple-container, tart) cannot be built as wheels (a duplicate force-include), so they install only in editable mode.
- envlink relays are not deployed anywhere but this Mac and the test VPS; under heavy loss on Docker Desktop its liveness still misjudges and the combined loss-and-delay fault case can take close to its 900 s bound.

### Not in this release

Native shells for real, judge calibration data, registry-pinned images, carriers beyond Docker, a web interface, multi-user access control.
