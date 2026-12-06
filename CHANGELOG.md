# Changelog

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
