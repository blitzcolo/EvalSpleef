# evalspleef-hostd

The host daemon (`spleef-hostd`) that exposes local sandbox providers (Docker, Tart, Hyper-V, ...)
to the control plane over mutually authenticated gRPC, and `RemoteProvider`, the SPI implementation
on the control-plane side that forwards every call to it. Spec: TECH-DESIGN sections 7.4.10 and 7.5.

## Moving parts

| Module | Role |
| --- | --- |
| `proto/hostd.proto`, `_pb/` | Wire contract and committed generated stubs (`proto/generate.sh` regenerates them) |
| `daemon.py` | `HostDaemon`: providers from entry points, local concurrency cap, TTL guard, drain and maintenance, registration, 15 s heartbeat, certificate rotation; `main()` reads a YAML config |
| `dialout.py` | `TunnelClient`: the daemon's one outbound mTLS stream to hostd-gateway, reconnection with capped backoff |
| `tunnel.py`, `tunnel_stub.py`, `hub.py` | Tunnel framing, request-id routing and dispatch on both ends; a stub with the gRPC stubs' call shapes; `TunnelHub` (live tunnels by host id, on the gateway's loop) |
| `remote.py` | `RemoteProvider`: full SPI (including `environment()`) over either transport, typed error translation, streamed exec output |
| `gateway.py`, `hosts.py` | Control-plane side (hostd-gateway) and `HostRegistry`: inventory, slot accounting, states `active`, `draining`, `lost`, `maintenance` |
| `security.py` | CA, one-time registration tokens, CSR signing (30 day certificates), rotation helper |
| `transfer.py` | 4 MiB chunks, sha256 per chunk and per payload, tar framing |
| `conformance.py`, `loopback.py` | `remote-mock` and `remote-docker` conformance targets; a full loopback stack for tests |

## Flow

1. The control plane issues a one-time token for a host id (`RegistrationTokens.issue`).
2. The daemon dials hostd-gateway's registration port (TLS, server authentication only), sends the
   token and a CSR, and receives a 30 day client+server certificate. Its private key never leaves the host.
3. The daemon opens one bidirectional `HostGateway.Tunnel` stream to the gateway's mTLS port and
   keeps it (transport `dial-out`, the default). Its hello must name the host id its certificate
   carries and the host must be registered; the gateway then answers the hello and both sides
   multiplex calls over the stream, routed by request id. The daemon heartbeats up the tunnel at
   once and every 15 s; after 60 s of silence `HostRegistry.sweep()` marks the host `lost` and
   listeners fail its trials as environment errors. The daemon opens no listening socket.
4. `RemoteProvider` (config `host_id`) sends every SPI call down that host's tunnel: create, exec
   with streamed output, chunked upload and download (paced so a transfer never buffers whole
   files), destroy, list, reap, preflight, capabilities, isolation profile, environment, inventory,
   drain and maintenance. When the tunnel drops, calls in flight fail at once and calls made before
   the host reconnects fail at once, with the same typed error a broken gRPC connection gives
   (`SandboxLost` on a live sandbox, `SandboxCreateError` for a create).
   `CapabilityNotSupported`, `PolicyNotEnforceable`, `QuotaExceeded`, `SandboxCreateError` and
   `TransferError` keep their type across the wire.
5. When the stream breaks, the daemon reconnects with capped exponential backoff (0.5 s doubling to
   30 s, reset after an accepted stream); a reconnecting host replaces its stale tunnel. A renewed
   certificate is presented on the next connection.

The `listen` transport (`transport: listen`, plus `listen`, `advertise`, `service_names`)
keeps the earlier shape for hosts the control plane can reach: the daemon serves `Hostd` on an
mTLS port that accepts only the `control-plane` identity, and `RemoteProvider` (config
`address`) dials it.

Identity on the tunnel: the gateway checks the daemon's client certificate (our CA, CN equal to
the hello's host id, registered host); the daemon checks the gateway's server certificate (our CA,
the configured server name), as it always did for heartbeats. Calls arriving on the tunnel are
therefore authorised as a whole and need no per-call identity.

Drain refuses new creates while existing sandboxes continue. Maintenance refuses every call. The TTL
guard destroys instances past `max_lifetime_s` even while the gateway is unreachable and reports the
reclaimed list on the next successful heartbeat.

## Daemon configuration

```yaml
host_id: mini-01
transport: dial-out                # default; `listen` also needs listen, advertise, service_names
control:
  registration_address: gateway.example:7443
  gateway_address: gateway.example:7444
  ca_file: ca.pem                  # relative to this file
credentials_dir: credentials       # key.pem (0600) and cert.pem are stored here
registration_token_env: HOSTD_REGISTRATION_TOKEN   # only needed for the first start
providers:
  - name: macos
    adapter: tart                  # entry point in group evalspleef.sandbox_providers
    max_concurrency: 2
    config: {}
```

`HOSTD_REGISTRATION_TOKEN=... spleef-hostd hostd.yaml`. On the control-plane side, a process that runs
`HostGateway` publishes its tunnels under the gateway's name (default `default`), and a
`remote` provider configured with `host_id` and `provider` (optionally `gateway`) calls
through it. hostd holds no model or vendor secrets: its
secret resolver rejects every lookup.

## Conformance

```bash
uv run pytest --spleef-provider remote-mock --spleef-report /tmp/remote-mock packages/evalspleef-hostd
```

`conformance` extra: `evalspleef-conformance` and `evalspleef-testing` are needed only for
`conformance.py`.

## Verification status

- Verified against real loopback sockets, over both transports: registration, mTLS (missing,
  foreign, expired and wrong-identity certificates are rejected; a tunnel hello naming another
  host or an unregistered host is refused), heartbeats, chunked transfers, drain, maintenance,
  concurrent request routing, dropped-tunnel and killed-server behaviour, reconnection, tracing.
- Conformance through dial-out (2026-12-04): `remote-mock` 29 passed / 10 not applicable,
  `remote-docker` (real local Docker 29.9.3) 32 passed / 7 not applicable.
- Real surface (2026-12-04, `docs/evidence/hostd-dial-out.md`): a real `spleef-hostd` process in
  dial-out mode against a control-plane process on one Mac: no listening TCP socket, create, exec,
  transfer and destroy on real Docker, `kill -9` and restart with typed fail-fast errors meanwhile.
- Multi-machine operation (non-loopback addresses, real DNS names, an actual NAT) has not been
  exercised; the dial-out path is what makes it possible, but it has only run on loopback.

## Known limits

- No control-plane command starts a `HostGateway` yet: a process that wants remote providers from
  configuration must run one (as the tests and the evidence driver do).
- A tunnel keeps the certificate it was opened with; a renewed certificate is used from the next
  connection, so a stream that stays up past its certificate's expiry is not cut.
- Upload parts are queued on the receiving daemon as fast as the stream delivers them; the sender is
  paced (about 32 MiB in flight per stream), the receiver relies on writing to disk faster.
- A restarted daemon has lost its sandbox table: calls on sandboxes it ran before fail as
  `SandboxLost`; `reap` by labels removes their containers.
- `HostRegistry` is in memory; a gateway restart forgets hosts until they register again.
- `RemoteProvider.capabilities()` and `isolation_profile()` are synchronous in the SPI. The first
  call blocks for one round trip; `await provider.preflight()` fills the cache without blocking.
- `GRPC_ENABLE_FORK_SUPPORT=0` is set when the package is imported (before gRPC loads), so gRPC's
  fork handlers cannot write into the stderr of sandbox subprocesses.
