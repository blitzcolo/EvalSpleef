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
| `internal/winacl` | Windows only: protected DACLs for state and secrets, grants for the run-as account |
| `internal/client` | a Go test client (the C side) used by the end-to-end tests |
| `cmd/envlink-relay` | relay binary |
| `cmd/env-agent` | env-agent binary, including the `shim` subcommand and, on Windows, `service` and `account` |
| `cmd/envlink-dev` | dev credentials: CA, relay leaf with SANs, Ed25519 keys, env/client tokens |

## Build

Static binaries, no cgo:

```sh
cd envlink
CGO_ENABLED=0 go build ./cmd/...
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build ./...
CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build ./...
CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go build -o env-agent.exe ./cmd/env-agent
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
`ENVLINK_STATE_DIR`, `ENVLINK_TOKEN_FILE` (preferred) or `ENVLINK_TOKEN`, `ENVLINK_RUN_AS`
(`-run-as`) and, on Windows, `ENVLINK_RUN_AS_PASSWORD_FILE` (`-run-as-password-file`).
`-log-file` sends diagnostics to a file instead of stderr.
`HTTPS_PROXY`/`https_proxy` (and `NO_PROXY`) are honoured with a CONNECT tunnel: the proxy's
own TLS uses system roots, the tunnelled relay session uses only the pinned roots.

The token is read once at start and every `ENVLINK_*` variable is then removed from the
agent's own environment. User commands get an environment built from scratch (PATH, HOME,
LANG, TERM, USER for the run-as account, plus exactly the request's `env` object), so no
`ENVLINK_*` value can leak into a job. State directory files are 0600, directories 0700.

### Windows

Production runs env-agent as a LocalSystem service. As Administrator:

```powershell
env-agent.exe account ensure --name envlink-run --password-file C:\ProgramData\envlink\run.pw
env-agent.exe service install -name envlink-agent -relays wss://relay.example:8443 `
  -ca C:\ProgramData\envlink\ca.pem -env-id env-7 -state C:\ProgramData\envlink\state `
  -token-file C:\ProgramData\envlink\env.token `
  -run-as envlink-run -run-as-password-file C:\ProgramData\envlink\run.pw
env-agent.exe service uninstall -name envlink-agent
env-agent.exe account remove --name envlink-run
```

`account ensure` creates (or keeps) a local standard user in Users only, with a random password
written to a file readable by SYSTEM and Administrators only; it is idempotent. `account remove`
deletes the account's profile (directory and ProfileList entry) and then the account, and also
removes profiles an already deleted account left behind; a profile that is still loaded makes it
fail with a message and keeps the account. `service install`
gives the token, CA, password and log files and the state directory a protected DACL (SYSTEM and
Administrators; the agent re-applies it whenever it opens `-log-file`), registers an auto-start service whose arguments reference those files (the
token is never embedded), sets restart-on-failure, starts it and returns once it runs; it
replaces the configuration of an existing service of that name.

Each job runs in its own Job Object without kill-on-close: background processes outlive the
main process and the shim, and `timeout_s` terminates the whole tree. The agent loads the run-as
account's profile once and holds it while it runs, so every command gets the account's
environment and HKCU; the shim only logs the account on (interactive logon) and builds the
command's environment from that account's environment block plus the request's `env`. If the
logon fails, the job fails with exit 127 instead of running as SYSTEM. A shim killed mid-job
therefore leaves no profile load behind. The load is recorded in `meta/profile.json`: a clean
stop (`service uninstall`, a service stop) unloads it, and an agent that was killed or replaced
by a self-update leaves the record so the next agent adopts the load instead of adding one. `shell` runs under `cmd.exe /d /s /c`. An agent started from
an OpenSSH session sits in the session's kill-on-close job; it starts its shims with
`CREATE_BREAKAWAY_FROM_JOB` when that job allows it, but jobs only outlive the session reliably
under the service.

## Self-update

The client writes the new binary with `write_file`, then sends the `update` control kind with its
path, size and SHA-256. The agent copies the file next to its own executable, checks the copy
(never the uploaded file, which the run-as account owns), and swaps it in: on Unix a rename over
the executable, then a re-exec in the same process, so a container whose entry point is env-agent
keeps running; on Windows the running exe is renamed to `env-agent.<agent_instance>.old`, the new
one takes its place and the agent ends with a service-specific error, which the service recovery
actions answer with a start of the new binary after 5 s. Shims keep running and the new agent
adopts them from the state directory. The answer, `update.r` with the new `agent_instance`, comes
from the agent that runs the requested binary, after the client re-sends the request on the reset
that the new `agent_instance` causes. Old binaries still held by a shim are deleted at a later
start. A plain (non-service) run on Windows has nothing that restarts it and exits.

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
mid-transfer and checks the hash and the exactly-once property, restarts the agent under a client
whose relay connection stays up, and (`TestSelfUpdateWithARunningJob`, Unix) builds the real
env-agent, or takes `ENVLINK_TEST_AGENT_EXE`, and updates it twice while a job runs.

Windows tests build on any host and run on a Windows machine without Go:

```sh
CGO_ENABLED=0 GOOS=windows GOARCH=amd64 go test -c -o jobs.test.exe ./internal/jobs   # and so on
```

Run them there with `-test.v`. The frame tests read `../../spec/vectors`. The run-as tests need
a local standard account (`env-agent account ensure`) named by `ENVLINK_TEST_RUN_AS` and
`ENVLINK_TEST_RUN_AS_PASSWORD_FILE`. The service test in `internal/e2e` installs the real
binary as the service `envlink-agent-test` and needs `ENVLINK_TEST_SERVICE=1` and
`ENVLINK_TEST_AGENT_EXE`; it also needs the run-as variables, because only a LocalSystem
process can create a process for another account. It kills a shim mid-job and the agent itself,
then uninstalls and runs `account remove`, which fails if any profile load was left behind. The
Windows self-update test installs a copy of that binary the same way and updates it twice while
a job runs.

## Version 1 limits

- Linux and Windows (amd64, verified on Windows Server 2025) are supported targets. Darwin works
  for development and tests.
- On Windows the VM generation id is empty: there is no documented user-mode interface to it.
  The Windows session helper for GUI tasks is not implemented.
- `pty.*` frames are reserved and answered with `unknown_kind`.
- The registration token is the session credential; a separate session credential is not
  implemented (section 9).
- Log reclamation follows the scheduler's `gc` list and always keeps the most recent finished
  job's log. A live shim is told through a marker file and closes its log handles.
