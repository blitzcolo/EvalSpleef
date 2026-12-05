# envlink (Go)

envlink lets an evaluation process control an environment behind NAT and survive broken
connections. The env-agent inside the environment and the SDK in the evaluation process both
dial out to a relay over TLS WebSockets; sequenced control frames, per-job on-disk state and
offset-based data reads make a dropped connection look like a slow call.

The contract is `spec/protocol.md`; the design rationale is `docs/design/break-nat_v4.md`.
This module is the relay and the env-agent. The Python SDK lives in
`packages/evalspleef-envlink` and shares only the spec and the frame vectors.

## Layout

| Path | What it is |
| --- | --- |
| `internal/frame` | frame codec (section 2): canonical header, 32768/4096/32000 limits, spec vectors |
| `internal/token` | Ed25519 registration tokens (section 3.2), sign and verify |
| `internal/hop` | one endpoint-relay link: ping/pong liveness, prioritised write queue, back-pressure |
| `internal/ctlflow` | control-plane seq/ack, 8 MiB replay buffer, strict in-order delivery |
| `internal/relay` | the relay: registration, clone probe, subscription envelopes, fencing, forwarding |
| `internal/agent` | env-agent: dialling, reconnect, session handshake, files, dispatch |
| `internal/jobs` | job table, WAL intent, shim lock, head/ring logs, the shim itself, reclamation |
| `internal/state` | state directory, incarnation, atomic fsync+rename writes, the 16 MiB meta reserve |
| `internal/sysclock` | suspend-aware clock, wall-jump detection, trusted lower bound of time |
| `internal/client` | a Go test client (the C side) used by the end-to-end tests |
| `cmd/envlink-relay` | relay binary |
| `cmd/env-agent` | env-agent binary, including the `shim` subcommand |
| `cmd/envlink-dev` | dev credentials: CA, relay leaf with SANs, Ed25519 keys, env/client tokens |

## Build

Static binaries, no cgo:

```sh
cd envlink
CGO_ENABLED=0 go build ./cmd/...
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build ./...
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build ./...
```

Images (linux/amd64 and linux/arm64 through `--platform`):

```sh
docker build --target relay -t envlink/relay:dev envlink/
docker build --target agent -t envlink/agent:dev envlink/
```

The final images are `scratch`: the relay needs its certificate and key mounted, the agent
needs a state directory and a token mounted. Neither image contains a shell or a CA bundle;
the agent pins its relay root CA explicitly.

## Run

Generate development credentials:

```sh
go run ./cmd/envlink-dev -dir /tmp/envlink-dev -sans localhost,127.0.0.1 -env-id env-7
```

Relay (flags override the environment):

```sh
envlink-relay \
  -listen :8443 \
  -cert /tmp/envlink-dev/relay.pem -key /tmp/envlink-dev/relay-key.pem \
  -verify-keys k1=/tmp/envlink-dev/token-k1.pub
```

Endpoints: `wss://host/v1/env`, `wss://host/v1/client`, and `GET /healthz` (200, JSON).
The relay holds no durable state; restarting it never loses job output or files, because the
env-agent and the client re-synchronise by sequence numbers and offsets.

env-agent:

```sh
env-agent \
  -relays wss://relay.example:8443 \
  -ca /tmp/envlink-dev/ca.pem \
  -env-id env-7 \
  -state /var/lib/envlink \
  -token-file /run/secrets/envlink-token
```

Environment equivalents: `ENVLINK_RELAYS` (comma separated), `ENVLINK_CA_FILE`,
`ENVLINK_BACKUP_CA_FILE` (optional offline backup root), `ENVLINK_ENV_ID`,
`ENVLINK_STATE_DIR`, `ENVLINK_TOKEN_FILE` (preferred) or `ENVLINK_TOKEN`.
`HTTPS_PROXY`/`https_proxy` (and `NO_PROXY`) are honoured with a CONNECT tunnel: the proxy's
own TLS uses system roots, the tunnelled relay session uses only the pinned roots.

The token is read once at start and every `ENVLINK_*` variable is then removed from the
agent's own environment. User commands get an environment built from scratch (PATH, HOME,
LANG, TERM, USER for the run-as account, plus exactly the request's `env` object), so no
`ENVLINK_*` value can leak into a job. State directory files are 0600, directories 0700.

## Test

```sh
cd envlink
gofmt -l .
go vet ./...
go test ./...
go test -race ./...
```

`internal/frame` runs every vector in `spec/vectors/frames.json` (exact bytes both ways) and
`invalid.json`. `internal/jobs` runs real shims through the test binary, including killing a
shim mid-job, `timeout_s`, background-process draining and log reclamation. `internal/e2e`
runs a real relay, a real agent and a Go test client over TLS on loopback, kills the relay
mid-transfer and checks the hash and the exactly-once property.

## Version 1 limits

- Linux is the supported target. Darwin works for development and tests. On Windows the code
  compiles, but the shim refuses to run: Job Object handling and boot identification are not
  implemented, so `exec` fails loudly there instead of running without its guarantees.
- `pty.*` frames are reserved and answered with `unknown_kind`.
- The registration token is the session credential; a separate session credential is not
  implemented (section 9).
- Log reclamation follows the scheduler's `gc` list and always keeps the most recent finished
  job's log. A live shim is told through a marker file and closes its log handles.
