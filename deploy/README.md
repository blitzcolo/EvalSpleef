# EvalSpleef Deployment Manifests

This directory contains container build files, single-machine docker compose orchestration, and Kubernetes Helm charts for EvalSpleef.

## Directory Structure

```
deploy/
├── docker/
│   ├── gateway.Dockerfile      # Multi-stage image for spleef-gateway (evalspleef-gateway)
│   ├── control.Dockerfile      # spleef CLI & control plane plus runners, docker sandbox adapter, OpenAI-compatible adapter
│   ├── egress.Dockerfile       # Multi-stage image for spleef-egress forward proxy (evalspleef-egress)
│   └── hostd.Dockerfile        # Multi-stage image for spleef-hostd daemon & gateway (evalspleef-hostd)
├── compose/
│   ├── docker-compose.yml      # Single-machine stack (PostgreSQL 16, MinIO, Gateway, Control, Egress, OTel)
│   ├── .env.example            # Environment variable template with secret placeholders
│   ├── config/providers.yaml   # Stack providers.yaml: local-docker via the socket, managed egress, gateway
│   ├── egress-policy.yaml      # Egress proxy policy rules
│   └── otel-collector.yaml     # OpenTelemetry collector configuration
├── helm/
│   └── evalspleef/
│       ├── Chart.yaml          # Helm chart definition
│       ├── values.yaml         # Configurable parameters (resources, secretRefs, probes)
│       └── templates/
│           ├── _helpers.tpl    # Shared naming and label templates
│           ├── configmaps.yaml # providers.yaml and models.yaml ConfigMap
│           ├── gateway.yaml    # Model Gateway Deployment & Service
│           ├── control.yaml    # Control Plane Deployment & Service
│           ├── egress.yaml     # Egress Proxy Deployment & Service
│           ├── hostd-gateway.yaml # hostd-gateway Deployment & Service
│           └── networkpolicies.yaml # Ingress & egress network isolation policies
└── README.md
```

## Running the Docker Compose Stack

The compose stack is designed for single-machine deployment (TECH-DESIGN 16.1):

### 1. Configure Secrets

Copy the `.env.example` file to `.env`:

```bash
cp deploy/compose/.env.example deploy/compose/.env
```

Edit `deploy/compose/.env` to configure:
- `POSTGRES_PASSWORD`: password for the PostgreSQL backend.
- `MINIO_ROOT_PASSWORD`: password for MinIO object storage.
- `SPLEEF_GATEWAY_ADMIN_TOKEN`: token for managing gateway virtual keys and budgets.
- Upstream provider credentials (`NOVITA_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `HF_TOKEN`).

### 2. Validate and Launch

Validate the docker compose syntax:

```bash
docker compose -f deploy/compose/docker-compose.yml config
```

Start the services in detached mode:

```bash
docker compose -f deploy/compose/docker-compose.yml up -d
```

MinIO is not needed for a batch; start a subset by name (`up -d postgres gateway control egress otel-collector`) when its image is unavailable. MinIO stopped publishing community images in October 2025 (`minio/minio` and `quay.io/minio/minio` no longer pull), so the stack pins `pgsty/minio`, a community build of the same server from source that ships `mc` for the healthcheck.

### 3. Run a batch through the stack

The `control` container drives the host's Docker daemon through the mounted socket, so `spleef` inside it creates sandboxes exactly as on the host. Its working directory `/home/spleef` lines up with the CLI defaults:

| In the container | From | Mode |
| --- | --- | --- |
| `config/` (`providers.yaml`, `models.yaml`, `batch.yaml`) | `SPLEEF_CONFIG_DIR`, default `deploy/compose/config` | read-only |
| `tasks/` | `tasks/` | read-only |
| `templates/` (`registry.json`) | `templates/` | read-only |
| `/var/lib/evalspleef` (freeze records, egress audit logs) | volume `control_state` | read-write |
| `/var/run/docker.sock` | `DOCKER_SOCKET` | socket |

No host path has to be valid inside a sandbox: the docker adapter uploads workspaces and hidden tests as tar archives through the API and never bind-mounts. Store and events live in Postgres (`SPLEEF_STORE_URL`), and `SPLEEF_GATEWAY_URL` points the runners and probes at `http://gateway:8390`.

1. Build the task templates on the host first (`spleef templates build`, see `docs/guides/running.md`); the image only runs them.
2. Put `models.yaml` and `batch.yaml` next to a copy of `deploy/compose/config/providers.yaml` with your model accounts, and set `SPLEEF_CONFIG_DIR` to that directory. Upstream API keys referenced as `env://NAME` are resolved by the gateway, so pass them to the `gateway` service (`.env` or an override file), never into the config.
3. Run the commands in the running service:

```bash
cd deploy/compose
docker compose exec control spleef config validate
docker compose exec control spleef models register
docker compose exec control spleef models probe
docker compose exec control spleef batch plan
docker compose exec control spleef batch freeze
docker compose exec control spleef batch run
docker compose exec control spleef batch report --json
```

The resident service (`service serve`, the container's default command) reaps orphaned sandboxes of every known batch through the same socket and records each as a `sandbox.orphan.reaped` event plus an `orphan_sandbox` alert (`docker compose exec control spleef service alerts`).

#### Docker socket access is root on the host

Whoever can talk to the Docker socket can start a privileged container with the host's root filesystem mounted, so access to it is equivalent to root on the host (on Docker Desktop, root in its VM plus the shared host paths). The stack grants it to `control` only: the image still runs as uid 10001, and `group_add` adds the socket's group instead of running as root. Set `DOCKER_GID` to the group that owns the socket as containers see it: `0` on Docker Desktop (the socket shows as `root:root 0660`), `stat -c %g /var/run/docker.sock` on Linux. Treat the `control` container, its image and everyone with `docker compose exec` rights as host administrators. Sandboxes themselves never receive the socket (no binds, `cap_drop ALL`, read-only rootfs).

#### Sandbox networking

Packs with `network: off` (most of them) get the Docker `none` network. For `docs_whitelist` packs the adapter's platform-managed egress creates, per trial, an internal network and a proxy from `evalspleef/egress:latest`; the proxy's upstream is the fixed-name network `SPLEEF_SANDBOX_NETWORK` (default `evalspleef-sandbox`), which the gateway joins, so a sandbox reaches `http://gateway:8390` only through its proxy and only for allowlisted hosts. The name is fixed because the control container hands it to the daemon outside compose's project prefix, which also means one stack per Docker host. `package_mirror` needs `egress.mirrors` in `providers.yaml`.

### 4. Service Endpoints

- **Gateway Public Data Port**: `http://localhost:8390` (accessible to agents and sandboxes for inference via trial keys).
- **Gateway Admin Port**: `http://127.0.0.1:8391` (loopback only; bearer authenticated via `SPLEEF_GATEWAY_ADMIN_TOKEN`).
- **Postgres**: `127.0.0.1:5432` (loopback only).
- **MinIO Console & API**: `127.0.0.1:9000` and `127.0.0.1:9001` (loopback only).
- **Egress Proxy**: `127.0.0.1:3128` (loopback only).
- **OTel Collector OTLP**: `127.0.0.1:4317` (gRPC) and `127.0.0.1:4318` (HTTP).

### Tracing

The gateway, control and (with the `hosts` profile) hostd export OpenTelemetry
traces to the collector when `OTEL_EXPORTER_OTLP_ENDPOINT` is set; the compose
services pin `OTEL_EXPORTER_OTLP_PROTOCOL` to `grpc` (the OTLP default) against
the collector's gRPC receiver on 4317. Set the protocol to `http/protobuf` to
use the HTTP receiver on 4318 instead. Spans land in the shared volume at
`/var/log/evalspleef/traces.jsonl` through the collector's file exporter. The
`hostd` service is opt-in (`docker compose --profile hosts up -d hostd`) and
needs `deploy/compose/hostd.yaml` adjusted to a reachable hostd-gateway before
it can register; see the comments in that file.

To tear down the stack and remove volumes:

```bash
docker compose -f deploy/compose/docker-compose.yml down -v
```

---

## Kubernetes Helm Chart

The Helm chart in `deploy/helm/evalspleef/` provides production Kubernetes manifests for the EvalSpleef control plane, gateway, egress proxy, and hostd-gateway (TECH-DESIGN 16.2).

### Features
- **Zero Raw Secrets in Git**: Uses `secretRefs` referencing Kubernetes Secret objects created out-of-band.
- **Resource Management**: Declares CPU/memory requests and limits for all components.
- **Readiness & Liveness Probes**: Configured for each workload (`/healthz` HTTP for gateway, TCP socket for egress and hostd-gateway, exec for control).
- **Network Policies**: Restricts gateway admin port to control plane pods, allows agent traffic on data port, and controls egress.
- **Non-Root Containers**: Runs with UID/GID 10001 (`spleef`).

### Usage

```bash
# Lint the chart (when helm is available)
helm lint deploy/helm/evalspleef/

# Render templates
helm template evalspleef deploy/helm/evalspleef/

# Install chart
helm install evalspleef deploy/helm/evalspleef/ -f custom-values.yaml
```

---

## Verification Summary

### Batch through the stack (2026-12-06, Docker Desktop 29.9.3 on macOS arm64)
- `docker compose up -d --wait postgres gateway control egress otel-collector`: every service healthy; `service serve` took the leader lease on Postgres.
- Inside `control` against the repository's scripted fake OpenAI-compatible server (host, reached through `host.docker.internal`): `config validate`, `models register` (3 endpoints), `models probe` (14/14 each), `batch plan`, `batch freeze`, `batch run` for one trial of `logic-001`. The agent and verifier sandboxes were created and destroyed through the socket (Docker's own event log, label `spleef.provider=local-docker`); the trial was graded `P` (`G-F0-PERFECT`), the report printed, and the trial, grade, sandbox lease and event rows (`sandbox.provisioned` x2, `grade.computed`, `batch.transitioned` x4, ...) are in Postgres.
- The resident service reaped a planted orphan with an expired TTL right after a restart: `sandbox.orphan.reaped` event and `orphan_sandbox` alert.
- From the control container, a `docs_whitelist` sandbox reached `http://gateway:8390/healthz` through its managed proxy (200), could not resolve the gateway without the proxy, and got 403 for a host outside the allowlist; the audit logs landed in `control_state` and the scope's proxy and network were removed.
- `docker compose down -v` left no container, network or volume of the stack.

### Verified Earlier
1. **Docker Compose Validation**:
   - `docker compose -f deploy/compose/docker-compose.yml config` passed with exit code 0.
2. **Dockerfile Image Build**:
   - `docker build -f deploy/docker/gateway.Dockerfile . -t evalspleef/gateway:test` built successfully (exit code 0), verifying uv multi-stage packaging and workspace dependency resolution.
3. **YAML Syntax Verification**:
   - Every YAML file under `deploy/compose/` and `deploy/helm/evalspleef/` (values.yaml, Chart.yaml) parsed cleanly with PyYAML.
   - All Helm templates in `deploy/helm/evalspleef/templates/` were evaluated and parsed against `values.yaml` using a Python script (11 Kubernetes resources successfully parsed).
4. **Clean Docker State**:
   - `docker ps -a --filter label=spleef` returned empty.

### Not Verified on a Real Host
- Helm CLI (`helm lint` / `helm template`) was not installed on the workstation environment; Helm template rendering and Kubernetes resource syntax were validated through an automated Python parsing script.
- The full multi-container stack was not run with live external endpoints (Novita/OpenAI/Anthropic) as this is a build and manifest configuration task.
- `hostd.Dockerfile` was not built.
- `DOCKER_GID` on a Linux host (only Docker Desktop was exercised).
