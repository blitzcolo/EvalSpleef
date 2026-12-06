# Quickstart: from clone to a graded trial

This runs one model on one task pack (logic-001) in a local Docker sandbox and prints the graded report. It takes about 15 minutes, most of it the first template build. The full guide is `docs/guides/running.md`; what this release can and cannot do is in `CHANGELOG.md`.

Verified by following these steps against a real OpenAI-compatible router (OrcaRouter) with one trial: the template build, the gateway, registration, probes, plan, freeze, run (the agent finished, hard gates and hidden tests passed, judge-less items went to the manual queue) and the report. The install step was run in this repository's checkout, not in a second fresh clone.

## What you need

- macOS or Linux with Docker running (`docker info` works).
- [uv](https://docs.astral.sh/uv/) 0.13 or later. It installs Python 3.12 for you.
- An API key for an OpenAI-compatible model. The example uses DeepSeek; any other OpenAI-compatible vendor works by changing `base_url`, the key variable and the model name in `config/examples/quickstart/`.

## 1. Install

```bash
git clone https://github.com/blitzcolo/EvalSpleef.git
cd EvalSpleef
uv sync --all-packages --all-extras
git config core.hooksPath .githooks
```

## 2. Build the sandbox template

```bash
uv run spleef templates build --env logic-001 --carrier docker
```

This builds the image the pack runs in and records its fingerprint in `templates/registry.json`, a machine-local file that git ignores.

## 3. Start the gateway (shell 1)

All model traffic goes through the gateway, which holds your key; the sandbox only ever sees a per-trial gateway key.

```bash
export DEEPSEEK_API_KEY=...                          # your key
export SPLEEF_GATEWAY_ADMIN_TOKEN=$(openssl rand -hex 16)
echo "$SPLEEF_GATEWAY_ADMIN_TOKEN"                   # you need it in shell 2
export SPLEEF_GATEWAY_DATA_PORT=8701 SPLEEF_GATEWAY_ADMIN_PORT=8702
mkdir -p .state
export SPLEEF_GATEWAY_STORE=sqlite:///$PWD/.state/gateway.sqlite3
uv run spleef gateway serve
```

## 4. Run the batch (shell 2)

```bash
export DEEPSEEK_API_KEY=...                          # the same key
export SPLEEF_GATEWAY_ADMIN_TOKEN=...                # the token shell 1 printed
export SPLEEF_GATEWAY_URL=http://127.0.0.1:8701
export SPLEEF_GATEWAY_ADMIN_URL=http://127.0.0.1:8702
export SPLEEF_STORE_URL=sqlite:///$PWD/.state/store.sqlite3
export SPLEEF_EVENTS_URL=jsonl://$PWD/.state/events
export SPLEEF_STATE_DIR=$PWD/.state
Q=config/examples/quickstart
C="--models $Q/models.yaml --providers $Q/providers.yaml --tasks-dir tasks"

uv run spleef config validate $C --batch $Q/batch.yaml
uv run spleef models register $C          # registers the model's gateway route
uv run spleef models probe $C             # capability probes, frozen into the batch
uv run spleef batch plan   $C --batch $Q/batch.yaml
uv run spleef batch freeze $C --batch $Q/batch.yaml
uv run spleef batch run    $C --batch $Q/batch.yaml
```

`batch freeze` refuses a batch whose worst-case spend (every trial spending its pack cap) exceeds `budget.max_total_usd`. logic-001's worst case is 3 USD per trial, so the example sets the cap to 5 USD. If the guard rejects your batch, raise the cap or pick fewer tasks; do not raise it past what you are willing to spend.

`batch run` prints the report when it ends. It exits 1 with one `error:` line if a cell has no result because every trial failed for infrastructure reasons; `uv run spleef trials list --batch-id 2026-12-b1` shows why.

## 5. Read the results

```bash
uv run spleef batch report $C --batch $Q/batch.yaml --release out/quickstart
uv run spleef trials list --batch-id 2026-12-b1
```

`out/quickstart/leaderboard.md` is the summary, with the cell drill-down, probe summary, inference performance and costs next to it. The example batch has no judges, so rubric items that need one wait in the manual queue: `uv run spleef trials resolve --help` records a human decision.

## 6. Run it again

Use a new batch id (`YYYY-MM-bN`) in `batch.yaml` for every run. To start clean, stop the gateway and delete `.state/` and `out/`. Sandboxes are removed after each trial; `docker ps -a --filter label=spleef` should be empty.

## Troubleshooting

- **"registration rejected" / the identity probe fails:** the upstream answers under another model name than the one requested (routers do this). Read the name in the probe report's P-14 entry (`response_model`) and list it under `response_model_aliases` in `models.yaml`. The model spec is immutable: bump `spec_version` and run `models register` again, or the probe keeps the snapshot stored at registration.
- **"freeze guard failed: budget is not approved":** the worst-case spend (every trial spending its pack cap) exceeds `budget.max_total_usd`. logic-001 alone is 3 USD per trial; raise the cap to what you are willing to spend.
- **"batch run ... model mismatch"** is the same alias problem in the health check; the fix above covers it.
- **Upstream connection failures:** retry; if the model's route keeps failing, `spleef models probe` prints which capability failed.

## Next

- Add a second epoch and judges (a model from another vendor family) for a ranked leaderboard: `docs/guides/running.md`, "models.yaml" and "batch.yaml".
- More packs: `CHANGELOG.md` lists which ones run on local Docker.
- Run the platform as a compose stack: `deploy/README.md`.
- Report problems with the command you ran, its output and `.state/events`.
