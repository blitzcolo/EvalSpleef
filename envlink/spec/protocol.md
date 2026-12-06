# envlink protocol, version 1

envlink lets an evaluation process control an environment that sits behind NAT and survive
broken connections without the caller noticing. It implements `docs/design/break-nat_v4.md` (the design): an env-agent inside the environment and
the evaluation-side SDK both dial out to a relay; sessions, sequence numbers, acknowledgements,
idempotent commands and on-disk jobs make a dropped connection look like a slow call.

This file is the contract between the three implementations: the relay and the env-agent (Go,
`envlink/`) and the SDK (Python, `packages/evalspleef-envlink`). Each implementation must pass the
frame vectors in `envlink/spec/vectors/`. A change to this file changes all three.

Words: **C** is the client (the SDK in the evaluation process), **R** the relay, **E** the
env-agent. MUST, MUST NOT and MAY are used as in RFC 2119.

## 1. Transport

- WebSocket over TLS. E connects to `wss://<relay>/v1/env`, C to `wss://<relay>/v1/client`.
- One WebSocket binary message carries exactly one frame. Text messages are a protocol error:
  the receiver closes with code 1003.
- A frame, including everything nested in it, is at most **32768 bytes**. A larger frame is a
  protocol error (close code 1009). Senders split payloads; there is no fragmentation inside a
  frame.
- TLS to the relay MUST chain to the pinned root CA the endpoint is configured with (`ca_file`;
  an optional second, offline backup root may be listed). System roots are not trusted for the
  relay. Through an HTTPS proxy (`HTTPS_PROXY`), the TLS session to the proxy uses system roots
  and the tunnelled TLS session to the relay uses the pinned roots.
- Certificate validity is checked against the system clock first. If that fails only because
  of the validity period, it is checked again against the *trusted lower bound* (section 3.3).
- R also answers `GET /healthz` with 200 and a JSON body on the same listener.

## 2. Frame encoding

```
+----------------+------------------------------+---------------------+
| u16 header_len | header: UTF-8 JSON object     | payload: raw bytes  |
| (big endian)   | (header_len bytes, <= 4096)   | (rest of the frame) |
+----------------+------------------------------+---------------------+
```

- The header is a JSON object with a string field `t` (the frame type). Keys are ASCII. Integers
  are JSON numbers within the signed 53-bit range. Unknown keys MUST be ignored; an unknown `t`
  is handled as section 4.6 and 5.9 say.
- The payload is empty for most frames. Only `fwd` (section 4.4) and `data` (section 5.6) carry
  one.
- Encoders write the header canonically: object keys sorted by code point at every level, no
  insignificant whitespace, UTF-8 without escaping non-ASCII characters and without HTML
  escaping (`<`, `>`, `&` stay as they are). Decoders accept any valid JSON object.
- `envlink/spec/vectors/frames.json` lists frames as `{name, header, payload_hex, frame_hex}`;
  encoders must produce exactly `frame_hex` from `header` and `payload_hex`, and decoders must
  recover both from `frame_hex`. `envlink/spec/vectors/invalid.json` lists
  frames every decoder must reject, with the reason.

## 3. Identities, credentials and time

### 3.1 Identifiers

| Name | Who makes it | Lifetime | Use |
| --- | --- | --- | --- |
| `env_id` | control plane, at sandbox creation | the environment | relay routing key |
| `agent_instance` | E, random 128-bit hex at process start | one E process | relay tells a reconnect from a clone; triggers control-flow reset |
| `client_instance` | C, random 128-bit hex per SDK client object | one environment session of one SDK process | relay tells a reconnect from another client |
| `conn_seq` | each endpoint, +1 per connection attempt of the same instance | one instance | relay drops older connections and late registrations |
| `incarnation` | E, at start (section 6.2) | one generation of environment state | detects reboot, snapshot restore, lost state |
| `session_id` | the scheduler, before the first attach | one evaluation run | resumption context, persisted by E |
| `epoch` | E, +1 on every explicit attach | persisted by E | fencing token between two clients |
| `rid` | the scheduler, persisted before the call | one command or transfer | idempotency key |
| `state_rev` | E, persisted | monotonic | rollback check during reconciliation |
| `seq` / `ack` | each side, per direction | until a control-flow reset | control frame dedup and replay |
| offsets | E (job output, files) | per stream or file | data-plane resume position |

`rid` and `session_id` match `^[A-Za-z0-9._:-]{1,128}$`. `env_id` matches `^[A-Za-z0-9._-]{1,128}$`.

### 3.2 Tokens

A token is `base64url(payload_json) "." base64url(signature)`, unpadded. The signature is
Ed25519 over the ASCII bytes of the first part. The payload:

```json
{"v": 1, "kid": "k1", "sub": "env", "env_id": "env-7", "iat": 1796440390, "exp": 1796526790, "jti": "..."}
{"v": 1, "kid": "k1", "sub": "client", "env_ids": ["env-7"], "iat": 1796440390, "exp": 1796526790, "jti": "..."}
```

- `sub: "env"` tokens name exactly one `env_id`; `sub: "client"` tokens list the env ids the
  client may subscribe to, or `["*"]`.
- The control plane signs tokens with a key it reads through a `SecretRef`; R verifies them
  with the public keys it is configured with, by `kid`. E and C never verify tokens.
- An env token is injected by the host when the environment is created (an environment
  variable or a file only E's account can read), never baked into an image. Its lifetime is the
  trial's lifetime plus a margin, at most 24 hours. It is scoped to its `env_id`, so a leaked
  token reaches nothing but that environment's own session. This is the "short-lived,
  environment-scoped credential" AGENTS.md rule 5 allows.
- R rejects a token whose `exp` is not after R's clock, whose `iat` is more than 300 s ahead of
  it, or whose signature does not verify.

Version 1 uses the registration token itself as the session credential. Exchanging it for a
separate session credential at the relay is reserved for a later version.

### 3.3 Trusted lower bound of time

E and C keep a *trusted lower bound* of wall-clock time, used only to re-check a certificate
whose validity period failed against the system clock. It only rises, and only signed sources
raise it: the `iat` of the endpoint's own token plus the elapsed boot-time clock
(`CLOCK_BOOTTIME`, or the platform's equivalent that counts suspension) since the token was
read. The system clock never raises it, and neither does any time the relay reports.

## 4. Hop protocol (endpoint and relay)

### 4.1 Registration

E sends, as its first frame:

```json
{"t": "hello", "v": 1, "role": "env", "token": "...", "env_id": "env-7", "agent_instance": "9f...", "conn_seq": 3}
```

C sends:

```json
{"t": "hello", "v": 1, "role": "client", "token": "...", "client_instance": "4c...", "conn_seq": 1}
```

R answers `{"t": "welcome", "v": 1, "now": <relay unix seconds>, "conn_id": "<opaque>"}` or
`{"t": "error", "code": "<code>", "msg": "..."}` and closes. `now` is informational only; it
never feeds a clock. An unsupported `v` gets `error` code `version`.

### 4.2 Environment connection rules

When an env connection registers for an `env_id` that already has a live connection:

1. Same `agent_instance`, higher `conn_seq`: R accepts the new one and closes the old one after
   sending it `{"t": "kick", "reason": "superseded"}`.
2. Same `agent_instance`, equal or lower `conn_seq`: R rejects the new one with `stale_conn`.
3. Different `agent_instance`: R sends the old connection a `ping` and waits up to 2 s. If it
   answers, R rejects the new connection with `clone_suspected` and logs an alert. If it does
   not, R kicks the old one (`superseded`) and accepts the new one.

The token's `env_id` MUST equal the hello's `env_id` (`forbidden` otherwise).

### 4.3 Client connections and subscriptions

- Same `client_instance` with a higher `conn_seq` supersedes an older client connection
  (`kick` reason `superseded`); equal or lower is `stale_conn`.
- After `welcome`, C subscribes to environments:
  `{"t": "sub", "env_id": "env-7", "session_id": "s-1", "epoch": 4}`. R checks the token covers
  the env id (`forbidden` otherwise), assigns a subscription id and answers
  `{"t": "subbed", "env_id": "env-7", "sub_id": "u12", "env_online": true}`.
- `{"t": "unsub", "env_id": "env-7"}` from C ends a subscription; R sends
  `{"t": "unsub", "env_id": "env-7", "reason": "fenced" | "client" | "superseded"}` when it ends
  one itself.
- Several subscriptions from different `client_instance`s may exist for one env. Each keeps its
  own `sub_id`, so frames never mix. R forwards C to E from every subscription, but E to C only to
  the subscription E names. E sends `{"t": "activate", "sub_id": "u12"}` once it has accepted that
  client's attach or resume (section 5.2); R then ends every other subscription of that env with
  reason `fenced`. A fenced SDK MUST NOT re-subscribe on its own; it reports a fatal error to its
  caller.

### 4.4 Forwarding

Hop frames carry end-to-end frames in their payload, unchanged:

| Direction | Hop header | Payload |
| --- | --- | --- |
| C to R | `{"t": "fwd", "env_id": "env-7"}` | one end-to-end frame |
| R to E | `{"t": "fwd", "sub_id": "u12", "client_instance": "4c..."}` | the same bytes |
| E to R | `{"t": "fwd", "sub_id": "u12"}` | one end-to-end frame |
| R to C | `{"t": "fwd", "env_id": "env-7"}` | the same bytes |

Because the outer frame is limited to 32768 bytes, an end-to-end frame is at most **32000**
bytes. R checks both limits and never parses the inner frame.

Presence: R sends C `{"t": "peer", "env_id": "env-7", "online": false}` when the env connection
goes away and `online: true` when one registers; it sends E `{"t": "peer", "sub_id": "u12",
"online": false}` when a subscription's connection goes away. On `online: true` C sends `resume`
on that connection even when its path is active: the new env connection may belong to a restarted E
that knows nothing of C's path (R may replace an env connection without sending `online: false`).

### 4.5 Liveness and back-pressure

- Any received byte counts as life, as soon as the endpoint's transport delivers it, also inside an
  unfinished WebSocket frame (with TLS: per decrypted record), so a large frame arriving slowly over
  a lossy path is not silence. An endpoint that has received nothing for 10 s sends
  `{"t": "ping", "n": <counter>}`; the peer answers `{"t": "pong", "n": <same>}`. No byte within
  5 s of a ping is one failure; three consecutive failures declare the hop dead. Both sides use a
  clock that counts suspension. On a lossy path TCP retransmission backoff keeps a live peer silent
  far longer than that, so after a hop to a peer was declared dead (by either side: a close with
  reason `dead` counts, because one stalled direction stalls the other's acknowledgements) the next hop to the same peer
  (R: the same `env_id` or `client_instance`; E and C: the same relay) waits four times longer for
  a pong, up to 40 s; a hop that ends any other way returns the peer to 5 s. After a detected wall-clock jump or resume from sleep an endpoint
  reconnects at once.
- R keeps a 1 MiB write buffer per connection. When a destination is above it, R stops reading
  from the source until the destination drains. Endpoints keep their socket send buffer around
  128 KiB and queue frames in user space by priority: hop `ping`/`pong`, control frames, job
  output, file data.

### 4.6 Errors

Hop-level error codes: `version`, `auth`, `forbidden`, `stale_conn`, `clone_suspected`,
`frame_too_large`, `bad_frame`, `unknown_type`, `env_offline`, `rate_limited`. A hop frame with an
unknown `t` gets `unknown_type` and the connection is closed. `fwd` to an env with no live
connection gets `{"t": "error", "code": "env_offline", "env_id": "..."}` and is dropped.

### 4.7 Dialling

- Each attempt (TCP + TLS + hello/welcome) has a 6 s budget; after each whole failed round (C:
  each consecutive failure of one relay) the budget doubles, up to 120 s. With a 2 s one-way delay
  an attempt needs about 8 s, and with 30% loss on top SYN and TLS retransmission backoff push it
  past 30 s, so a small fixed budget would never bring an endpoint back. Several addresses of one host are
  raced as one attempt; with dual stack, attempts race only up to the TLS handshake, and only the
  winner sends `hello`.
- E holds an ordered relay list and connects to one at a time. C connects to every relay it is
  configured with and subscribes on each; frames from an env arrive on whichever relay holds it.
- C sends end-to-end frames only on the path whose handshake completed; frames still arriving on
  any other relay connection after a handshake elsewhere are dropped.
- R waits up to 120 s for TLS, the WebSocket upgrade and `hello` on a new connection, so that no
  attempt within the longest budget is cut off by R.
- A failed relay moves to the end of the current round without waiting. Only after a whole round
  fails does the endpoint back off: 0.5 s, doubling, capped at 30 s, with full jitter.

## 5. End-to-end session protocol (client and env-agent)

### 5.1 Planes

| Plane | Frames | Reliability |
| --- | --- | --- |
| control | `ctl`, `ack`, handshake frames | `seq`/`ack`, in-memory replay buffer (8 MiB per direction; a full buffer blocks the sender) |
| data | `data` | not sequenced, not replayed; the receiver re-requests from the offset it holds |

### 5.2 Handshake

On every new path (a reconnect, a relay switch, a client restart) C sends, unsequenced:

```json
{"t": "resume", "session_id": "s-1", "mode": "attach" | "resume", "epoch": 4,
 "client_instance": "4c...",
 "seen": {"agent_instance": "9f...", "incarnation": "ab...", "state_rev": 41, "epoch": 4, "ctl_sent": 17, "ctl_recv": 22}}
```

`seen` is empty (`{}`) on the very first attach of a session.

E answers `{"t": "resumed", "session_id", "epoch", "agent_instance", "incarnation", "state_rev",
"ctl_recv", "reset": bool}` or `{"t": "rejected", "code": "...", "msg": "..."}`.

E's rules:

1. No session stored and `mode: attach`: create it (persist `session_id`, `epoch = 1`,
   `state_rev += 1`), `reset = true`.
2. A session stored with a different `session_id`: `rejected` `session_busy` for `attach`,
   `unknown_session` for `resume`.
3. `mode: attach` on the stored session: `epoch += 1`, persist, `state_rev += 1`, `reset = true`.
4. `mode: resume`: `epoch` MUST equal the stored epoch (`fenced` if lower, `causality` if
   higher). If `seen.agent_instance` equals E's current `agent_instance`, `reset = false` and
   both sides replay from the other's gap; otherwise `reset = true`.
5. After a successful answer E sends `activate` for that subscription (section 4.3).

C's checks on `resumed`; any failure voids the session (`SessionLost`, section 7):

- `incarnation` differs from `seen.incarnation`;
- `state_rev < seen.state_rev`, or `epoch < seen.epoch`;
- `reset = false` but E's `ctl_recv` is greater than C's `ctl_sent` (E claims frames C never sent);
- a later data read shows an offset C already holds beyond the env's current length.

`reset = true` means: both control flows restart at `seq = 1`; C re-sends every request that has
no answer yet (safe, they are idempotent by `rid`); E re-sends every job event whose delivery
was not acknowledged (section 6.4). A final job event can therefore reach C twice after a reset
(re-sent as unacknowledged and as the answer to the re-sent `exec`); C keeps the first per `rid`.

### 5.3 Control frames

`{"t": "ctl", "seq": 18, "ack": 22, "k": "<kind>", ...}`; `{"t": "ack", "ack": 22}` acknowledges
without a payload. The standalone `ack` carries neither `seq` nor `state_rev`; a receiver sends it after
each delivered `ctl` frame, so the sender's replay buffer drains without waiting for traffic the other way. `seq` starts at 1 after a reset and increases by one per frame. `ack` is
cumulative: the highest `seq` received in order. Receivers deliver strictly in `seq` order,
drop duplicates and hold nothing beyond a gap (the sender replays). An `ack` that moves
backwards voids the session.

Kinds, C to E:

| `k` | Fields | Answer |
| --- | --- | --- |
| `exec` | `rid`, `argv` (list of strings) or `shell` (string), `cwd`, `env` (object), `timeout_s`, `background` (bool), `gc` (list of rids) | `job` events |
| `read` | `rid`, `stream` (`out` or `err`), `off`, `max` | `data` frames |
| `fstat` | `rid`, `path` | `fstat.r` |
| `fput.begin` | `rid`, `path`, `size`, `sha256`, `mode` (octal string, optional) | `fput.r` |
| `fput.commit` | `rid` | `fput.done` |
| `fput.abort` | `rid` | `fput.done` (`ok: false`, `code: aborted`) |
| `fget` | `rid`, `path`, `off`, `max` | `data` frames |
| `update` | `rid`, `path` (absolute; a file already written with `write_file`), `size`, `sha256` | `update.r` (section 5.10) |
| `pty.*` | reserved, not implemented in version 1 | `error` `unknown_kind` |

Kinds, E to C:

| `k` | Fields |
| --- | --- |
| `job` | `rid`, `state` (`accepted`, `running`, `exited`, `unknown`, `reclaimed`), `exit_code`, `duration_s`, `end_off` (`{"out": n, "err": n}`), `truncated` (bool), `timed_out` (bool, true when `timeout_s` fired), `state_rev` |
| `fstat.r` | `rid`, `exists`, `size`, `dir` (bool), `sha256` (omitted for directories) |
| `fput.r` | `rid`, `have` (bytes already on disk in the temporary file), `prefix_sha256` (of those bytes) |
| `fput.done` | `rid`, `ok`, `code`, `msg`, `state_rev` |
| `update.r` | `rid`, `sha256`, `agent_instance` |
| `error` | `rid` (optional), `code`, `msg` |

Every E-to-C control frame carries `state_rev`.

### 5.4 Commands

Rules for `exec` (they follow break-nat_v4.md mechanism 4):

- A new `rid`: E writes the intent record, takes the exclusive lock `meta/jobs/<rid>.lock`, then
  starts the shim, which inherits the lock and writes the start marker before it starts the
  command. E answers `job` `accepted`, then `running`.
- A known `rid` with a finished record: E answers the stored `job` `exited` (or `reclaimed`).
- A known `rid` whose lock cannot be taken: the shim runs or is starting; E attaches and answers
  `running` when it is.
- A known `rid` whose lock can be taken and that has no start marker: never started; E starts
  it now.
- A known `rid` whose lock can be taken, with a start marker and no end record: the shim died;
  E answers `job` `unknown`. E also finds such jobs itself on start and when a shim exits, and
  pushes `unknown` without waiting for a repeated `rid`.

`exec` completes, from C's point of view, when C has received `job` `exited` and read both
streams up to `end_off`. A background process left behind by the command does not hold `exec`
open (the shim keeps draining it, section 6.3).

`gc` lists rids whose logs E may reclaim. The scheduler sends it with its next request, after it
has persisted those results. E always keeps the log of the most recent finished job, so a rid
listed while it is the newest is not reclaimed; the scheduler lists each persisted rid again with a
later request (for example the rids of its last two finished requests). Reading a
reclaimed job's output returns a `data` frame with `reclaimed: true` and no payload.

When a `read` names a running job and no bytes exist at `off` yet, E MAY hold the request up to 20 s
until bytes arrive or the job ends, and then answers with an empty `data` frame at `off` if there
is still nothing, so C never busy-polls.

Commands run as the run-as account E is configured with (`ENVLINK_RUN_AS`), never as E's own,
privileged account; E resolves a bare command name on the `PATH` of the environment it builds for
the command. A carrier that cannot switch accounts makes the start fail (exit 127 and a message on
the job's stderr), never run as E's account. A shim that exits before its start marker while E is
alive failed by itself: the job is reported `unknown`, not started again.

`timeout_s` is enforced by the shim: on expiry it kills the process group and records exit code
124 with `timed_out: true` in the job record.

### 5.5 Files

Write (`write_file`):

1. C sends `fput.begin`. E opens or creates `<dir of path>/.tmp.<rid>`, registers the path in the
   metadata region, and answers `fput.r` with the bytes already in it and their SHA-256.
2. C checks `prefix_sha256` against its own data. If it differs, it sends `fput.abort` and starts
   again with a new `rid`. Otherwise it sends `data` frames `{"t": "data", "ch": "fput", "rid":
   "...", "off": n}` from `have` on. E accepts a chunk only if `off` equals its current length and
   drops anything else.
3. After the last byte C sends `fput.commit`. E checks the size and the whole SHA-256, fsyncs,
   and renames atomically onto `path`. On Windows, a read-only target is cleared first and a busy
   target is retried for 5 s, then reported as `target_busy`.
4. After any reconnect C sends `fput.begin` again with the same `rid` and continues from the
   returned `have`. It never assumes that bytes it sent reached the disk.
5. If the target already holds exactly `size` bytes whose SHA-256 equals the request's (a commit
   whose answer was lost), E answers `fput.r` with `have = size`, and a following `fput.commit`
   succeeds without rewriting the file.
6. A `fput.commit` replayed after a path switch can arrive before the data plane caught up. When
   it fails with `hash_mismatch` or `bad_request` and the path switched since it was first sent, C
   sends `fput.begin` again and continues from `have`; the number of such re-opens is bounded.

Files and the directories E creates for them belong to the run-as account: directories when
created, a file right before the atomic rename, so a resumable write keeps a temporary file E can
reopen.

Temporary files of a session are removed when a write is aborted and when the session ends for E: on an `attach`, which fences every earlier client of the session (E removes every registered temporary file before it answers `resumed`), and when E clears its state for a new incarnation (6.2). A `resume`, including one after E restarted, keeps them, so the write continues from `have`. E cannot observe a client's grace period; a client that gave up past it leaves its temporary files until the next attach or a new incarnation.

Read (`read_file`): C sends `fget` with `off` and `max` (at most 4 MiB per request). E answers
with `data` frames `{"ch": "fget", "rid", "off"}`; the last frame of the file has `eof: true`,
`size` and `sha256` (of the whole file) in its header. C requests the next window from the
offset it holds; after a reconnect it simply sends `fget` again.

### 5.6 Data frames

`{"t": "data", "ch": "out" | "err" | "fput" | "fget", "rid": "...", "off": n}` followed by the
payload. Extra header fields:

- job output: `eof: true` once `off + len(payload)` equals the stream's `end_off` of an exited
  job; `gap: [from, to]` when the requested range fell into the truncated middle (C receives the
  bytes after `to` next); `reclaimed: true` when the log was reclaimed.
- `read` answers at most `max` bytes (at most 4 MiB), in frames of at most 32000 bytes total.
  A read of an exited job stops at its `end_off`; output a background process writes later is
  drained into the log but never served.
- Data frames overlapping bytes C already holds are replays, not errors: C accepts them only when
  the overlapping bytes are identical. An offset ahead of what C holds, or an `eof`, `size` or
  `end_off` below it, voids the session.

### 5.7 Untrusted input

E's side of the connection is untrusted (the agent under test may be root). C MUST check, for
every frame from E: frame and header sizes; that `rid`s are ones it issued; that offsets are
contiguous and never move backwards; that a file's received size and hash match before it writes
anything; that paths in answers are not used to write on the evaluation host without
normalisation and a containment check. C never executes anything E sends. R checks sizes and
never parses inner frames.

### 5.8 Path switching

A relay switch or a reconnect is the same thing: the old path stops sending; on the new path C
sends `resume` with `mode: resume`; after `resumed`, both sides replay unacknowledged control
frames. As soon as the handshake completes, each side closes the old path and drops anything
still arriving on it.

### 5.9 End-to-end errors

Codes: `unknown_kind`, `bad_request`, `unknown_rid`, `session_busy`, `unknown_session`,
`fenced`, `causality`, `incarnation_changed`, `path_denied`, `not_found`, `target_busy`,
`hash_mismatch`, `aborted`, `quota`, `internal`.

### 5.10 Self-update

E copies `path` next to its own executable and checks `size` and SHA-256 on the copy, never on
`path` (which the run-as account owns). It then replaces its executable: on Unix it renames the
copy over it and re-executes in the same process, so a container whose entry point is E keeps
running; on Windows it renames the running file to `<name>.<agent_instance>.old`, moves the copy
into place and ends with a service-specific error, so the service manager starts the new binary.
Shims keep running and the new E adopts them (section 6.4). E answers `update.r` only when its own
executable already has the requested SHA-256; C re-sends the request after the reset that the new
`agent_instance` causes, so a repeated `rid` is idempotent without a stored record. Failures are
`error` with `not_found`, `hash_mismatch` or `internal`. Old executables still held by a shim are
deleted at a later start.

## 6. env-agent internals that the protocol depends on

### 6.1 State directory

The state directory is separate from the agent's work area and has two regions with their own
limits:

| Region | Content | Limit |
| --- | --- | --- |
| `meta/` | `session.json` (`session_id`, `epoch`, `state_rev`, `nonce`), `jobs/<rid>.json` (intent, start marker, end record, `event_acked`), `jobs/<rid>.lock`, the registry of temporary files, `profile.json` (Windows: the run-as profile load E holds, section 6.5) | 16 MiB, held by a preallocated file where the region cannot be a separate mount |
| `logs/` | per job and stream: a head file, a ring file and an index | 240 MiB for the logs of jobs not reclaimed: a job whose shim lives counts with its cap, any other job with the bytes it holds; a new job's cap is half of what is left free, at most 64 MiB and at least 1 MiB, and only that floor can take the total past the budget |

Writes to `meta/` go to a temporary file in the same directory, fsync, then rename.

### 6.2 Incarnation

`incarnation = hex(sha256(boot_id || "/" || vm_generation_id || "/" || nonce))`, where `boot_id`
is `/proc/sys/kernel/random/boot_id` followed by `/` and the start time of PID 1 (`/proc/1/stat`
field 22) on Linux, so a restarted container that shares the host kernel's `boot_id` is still a new
generation; on Windows it is `SYSTEM_TIMEOFDAY_INFORMATION.BootTime - BootTimeBias` in 100 ns
units (the boot time elsewhere). `vm_generation_id` is
empty when the platform does not provide one, and `nonce` is a random value stored in
`meta/session.json` and created when absent. When E starts and the stored incarnation differs from
the computed one, E clears the state directory: a new generation never inherits old state.

### 6.3 Shim

Each job runs under its own shim process (`env-agent shim`), started by E:

1. The shim inherits the job lock and marks it not inheritable (`FD_CLOEXEC`; on Windows only the
   standard handles are passed on).
2. It writes the start marker, then starts the command in a new session and process group with
   stdout and stderr on pipes it owns.
3. It copies each pipe into the head file until the head is full, then into the ring file, and
   keeps a virtual total offset in the index. Readers check the write pointer before and after a
   ring read and retry on a mismatch.
4. When the main process exits, the shim drains what the pipes hold right now, fsyncs, and writes
   the end record with the exit code, the durations from the environment's monotonic clock and
   `end_off`. Only then does E report `exited`.
5. The shim keeps draining the pipes until every writer has closed them (a background process
   group) or the session ends, so background processes are never killed by a closed pipe.
6. On a reclaim instruction a shim of a non-background job closes its log files and discards what
   it reads afterwards.

Head and ring sizes per stream: 1/16 and 7/16 of the per-job cap (4 MiB and 28 MiB at 64 MiB).

### 6.4 Reconciliation

On start, E reads every job record. Jobs with a start marker, no end record and a lock it can
take are marked `unknown`. Jobs whose end record has `event_acked: false` are re-sent after the
next reset. E sets `event_acked` when C acknowledges the control frame that carried the final
event.

### 6.5 Windows

The same rules hold on Windows; only the mechanisms differ.

- E runs as a Windows service under LocalSystem, auto start; `env-agent service install` makes the
  service manager restart E 5 s after a failure, three times within a 24 h reset period, also when
  E stops with an error. Its token, the run-as password file and the state directory carry a protected
  DACL granting only SYSTEM and Administrators (state directory: also E's own account).
- A `LockFileEx` lock does not follow an inherited handle, so on Windows the job lock is
  `meta/jobs/<rid>.lock` opened with no sharing: while the shim holds its handle no other open
  succeeds, which gives the lock the shim's lifetime as flock does on Linux. The shim receives that
  handle and the status pipe as listed inherited handles named by `--lock-handle` and
  `--status-handle`, clears their inherit flags, and creates the command with a handle list of its
  three standard handles only.
- Each job runs in its own Job Object, created suspended, assigned, then resumed. The Job Object
  does not kill on close, so background processes outlive the main process and the shim, as
  `setsid` does on Linux. `timeout_s` terminates the whole job; a reclaim closes the shim's log
  files and kills nothing, as on Linux.
- `argv` is quoted with the standard Windows rules; `shell` runs as
  `%SystemRoot%\System32\cmd.exe /d /s /c <shell>`; the default working directory is the system
  drive root.
  A bare `argv[0]` is looked up on the command's own `PATH` with `PATHEXT`.
- The command's environment is the run-as account's default environment block (its profile
  loaded) plus the request's `env`, never E's own environment.
- Commands run as the run-as account (`ENVLINK_RUN_AS`), logged on with the password E keeps in
  `ENVLINK_RUN_AS_PASSWORD_FILE`; `env-agent account ensure` creates that standard local account
  with a random password. A start that cannot switch accounts fails (exit 127), never runs as E.
- E loads the run-as account's profile once and holds it while it runs; shims only log the account
  on, so a killed shim leaves no profile load behind. The load is recorded in `meta/profile.json`:
  a clean stop unloads it, and an E that was killed or replaced by a self-update leaves the record
  so the next E adopts that load instead of adding one.
- Files E writes for a session get an access entry for the
  run-as account; a rename into place retries while the target is held open and then fails with
  `target_busy`.

## 7. What the SDK reports to its caller

- During a disconnect, calls block; the caller sees a slow call, not an error.
- The SDK raises `SessionLost` (mapped to the SPI's `SandboxLost`, so the trial becomes
  `failed_infra` with error class `environment`, PRD FR-FLOW-03/05) when the session cannot
  continue: `rejected`, a failed causality check, an incarnation change, a job in state
  `unknown`, or a disconnect longer than the grace period (600 s for command-line tasks, 60 s for
  GUI and web tasks; configurable).
- It records each disconnect interval on its own clock, from the last frame received to the
  first frame after recovery, so the caller can log it.

## 8. Initial parameters

| Parameter | Value |
| --- | --- |
| frame limit, end-to-end frame limit | 32768, 32000 bytes |
| header limit | 4096 bytes |
| socket send buffer | about 128 KiB |
| idle ping, pong timeout, failures to declare dead | 10 s, 5 s (four times longer per liveness death of the previous hop to that peer, at most 40 s), 3 |
| attempt budget | 6 s, doubling after each failed round, 120 s at most |
| backoff | 0.5 s doubling to 30 s, full jitter, only after a full round |
| R wait for TLS, upgrade and `hello` | 120 s |
| C handshake budget | 20 s, doubling after each timed-out handshake, 120 s at most; reset by a completed handshake |
| control replay buffer | 8 MiB per direction |
| relay write buffer per connection | 1 MiB |
| per-job output cap | 64 MiB |
| state directory | `meta/` 16 MiB, `logs/` 240 MiB |
| `read` / `fget` window | at most 4 MiB per request |
| grace period | 600 s (command line), 60 s (GUI, web) |
| clone probe | 2 s |

## 9. Not in version 1

Direct-connection upgrade, the signed entry manifest, the PTY stream, GUI actions and the Windows
session helper for GUI tasks, the container sidecar mode, and exchanging the registration token for
a separate session credential. Frame types for PTY are reserved (`pty.*`).
