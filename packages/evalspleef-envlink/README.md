# evalspleef-envlink

Python SDK for envlink: talks to an env-agent through a relay as `envlink/spec/protocol.md` defines.

## Layout

| Module | Owns |
| --- | --- |
| `frames.py` | The frame codec: canonical headers, limits, typed decode errors. Passes `envlink/spec/vectors/` byte for byte. |
| `tokens.py` | Ed25519 registration tokens (sign/verify), claims, the 24 h lifetime cap. |
| `link.py` | One hop connection per relay: hello/sub/fwd, backoff with full jitter. |
| `liveness.py` | Idle 10 s ping, 5 s pong window, three failures declare the hop dead. |
| `session.py` | Paths, attach/resume, the pump. |
| `sender.py` | The send lock, stamping, back-pressure, replay. |
| `timing.py` | Bounded timers and disconnect intervals on the injected clock. |
| `ctl.py` | seq/ack, the 8 MiB replay buffer, the `seen` record. |
| `handshake.py` | The causality checks on `resumed` (pure function). |
| `receiver.py` | Inbound frame validation and routing to the rid's inbox. |
| `exec_op.py` | Idempotent exec and offset-based output reads (head/tail over the output budget). |
| `files.py` | `fput`/`fget` with prefix verification, resume and hash checks. |
| `client.py` | `EnvlinkClient`: pinned-root TLS, attach timeout, the public API. |
| `sandbox.py` | `RelaySandbox`: the Sandbox SPI over the client; directories travel as tar. |
| `channel.py` | `RelayChannelProvider`: carrier lifecycle plus the relay exec channel. |
| `settings.py` | Channel configuration and the relay-host network policy. |

## Usage

```python
async with EnvlinkClient(config) as client:
    result = await client.exec("r-1", ["make"], cwd="/workspace", timeout_s=300)
    await client.write_file("r-2", "/workspace/a.bin", data, mode=0o644)
    blob = await client.read_file("r-3", "/workspace/a.bin")
```

Calls block across reconnects. `SessionLost` is a `SandboxLost`, so a trial whose session cannot
continue (rejected, causality, incarnation change, unknown job, grace exceeded) becomes
`failed_infra` with error class `environment`.

## The env-agent contract this package relies on

`RelayChannelProvider` uploads into `agent_dir` (default `/var/lib/envlink`):

- `token`: the per-environment Ed25519 token, mode 0600, never in `SandboxSpec.env`;
- `ca.pem`: the pinned root CA bundle;
- `envlink.env`: `ENVLINK_ENV_ID`, `ENVLINK_RELAYS` (comma separated), `ENVLINK_CA_FILE`,
  `ENVLINK_TOKEN_FILE`;
- `env-agent`: the binary from `agent_binaries/<os>-<arch>/env-agent`, mode 0755, uploaded only
  when the template does not autostart the agent.

Without autostart the agent is started detached through the carrier's own exec, with those
`ENVLINK_*` values in that single process's environment only. Commands started by env-agent must
build their environment from scratch and never inherit them (I8).

The channel accepts Linux and Windows guests. On Windows it uploads `env-agent.exe` to
`windows_agent_dir` (default `C:\ProgramData\envlink`), then runs `env-agent account ensure`
(the run-as account and its password file) and `env-agent service install` (a LocalSystem
service, started before the call returns) through the carrier's exec. Directory transfers use
`tar` and a POSIX shell on Linux, `cmd.exe` and Windows' own `tar.exe` on Windows.

## Verification

`packages/evalspleef-envlink/tests` runs an in-process relay and env-agent over real TLS
WebSockets, with injected clocks (no sleeps). Runs against the Go relay and env-agent on real
Docker, two VPS and a Windows Server 2025 host are recorded in PLAN.md.
