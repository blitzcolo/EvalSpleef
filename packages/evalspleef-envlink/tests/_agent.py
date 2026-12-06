"""An in-process env-agent written against envlink/spec/protocol.md sections 5 and 6.

Session state, jobs and temporary files survive a reconnect or a process restart; the
connection's seq/ack state does not. Commands are executed by an injected runner (a scripted
result, a gate, or the mock carrier's real exec), and each rid is started at most once.
Hooks let a test tamper with the handshake, the data offsets or the file hashes.
"""

from __future__ import annotations

import asyncio
import os
import ssl
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import aiohttp
from aiohttp import ClientWebSocketResponse, WSMsgType
from envlink_fakes_support import Watch, sha256

from evalspleef.envlink import frames
from evalspleef.envlink.frames import Header

CHUNK = 4096


@dataclass
class Job:
    rid: str
    request: Header
    exit_code: int = 0
    out: bytes = b""
    err: bytes = b""
    duration_s: float = 0.01
    timed_out: bool = False
    started: bool = False
    finished: bool = False
    final_seq: int | None = None
    task: asyncio.Task[None] | None = None


@dataclass
class Upload:
    path: str
    expected_sha256: str
    expected_size: int
    mode: int | None
    data: bytearray = field(default_factory=bytearray)
    committed: bool = False


Runner = Callable[[Job], Awaitable[None]]
ReadHook = Callable[["FakeEnvAgent", Header], Awaitable[bool]]


class FakeEnvAgent:
    def __init__(
        self,
        *,
        relay_url: str,
        ca_file: str,
        token: str,
        env_id: str,
        root: Path | None = None,
        runner: Runner | None = None,
    ) -> None:
        self.relay_url = relay_url
        self.token = token
        self.env_id = env_id
        self.root = root
        self.runner = runner
        self.agent_instance = uuid.uuid4().hex
        self.incarnation = uuid.uuid4().hex * 2
        self.session_id: str | None = None
        self.epoch = 0
        self.state_rev = 0
        self.jobs: dict[str, Job] = {}
        self.uploads: dict[str, Upload] = {}
        self.exec_starts: list[str] = []
        self.ctl_log: list[Header] = []
        self.resumed_log: list[Header] = []
        self.watch = Watch()
        self.drop_after_bytes: int | None = None
        self.restart_after_bytes: int | None = None
        self.state_rev_delta = 0
        self.fget_hash_override: str | None = None
        self.read_hook: ReadHook | None = None
        self.reject_next: str | None = None
        self._ca_file = ca_file
        self._conn_seq = 0
        self._closed = False
        self._task: asyncio.Task[None] | None = None
        self._ws: ClientWebSocketResponse | None = None
        self._sent = 0
        self._recv = 0
        self._client_ack = 0
        self._replay: list[tuple[int, Header]] = []
        self._sub_id: str | None = None
        self.errors: list[str] = []

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        attempts = 0
        while not self._closed and attempts < 20:
            attempts += 1
            try:
                await self._connect_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                import traceback

                self.errors.append(traceback.format_exc())
                continue  # tests keep the relay up; a dead relay simply ends the fake

    async def _connect_once(self) -> None:
        context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        context.load_verify_locations(cafile=self._ca_file)
        async with (
            aiohttp.ClientSession() as session,
            session.ws_connect(f"{self.relay_url}/v1/env", ssl=context, heartbeat=None) as ws,
        ):
            self._ws = ws
            self._conn_seq += 1
            await self._hop(
                ws,
                {
                    "t": "hello",
                    "v": 1,
                    "role": "env",
                    "token": self.token,
                    "env_id": self.env_id,
                    "agent_instance": self.agent_instance,
                    "conn_seq": self._conn_seq,
                },
            )
            message = await ws.receive()
            if message.type != WSMsgType.BINARY:
                raise ConnectionError(f"relay refused env hello: {message}")
            if frames.decode(message.data).header.get("t") != "welcome":
                raise ConnectionError("no welcome")
            async for message in ws:
                if message.type != WSMsgType.BINARY:
                    break
                frame = frames.decode(message.data)
                match frame.header.get("t"):
                    case "ping":
                        await self._hop(ws, {"t": "pong", "n": frame.header.get("n", 0)})
                    case "kick":
                        break
                    case "fwd":
                        self._sub_id = str(frame.header["sub_id"])
                        inner = frames.decode(frame.payload)
                        await self._end_to_end(ws, inner.header, inner.payload)

    async def drop(self) -> None:
        """Lose the connection, keeping the session and job state."""
        if self._ws is not None:
            await self._ws.close(code=1001, message=b"dropped")

    def restart_in_place(self) -> None:
        """A new agent process behind the same relay connection: the relay replaced the env
        connection without telling the client it went offline."""
        self.agent_instance = uuid.uuid4().hex
        self._sent = 0
        self._recv = 0
        self._replay.clear()
        self._client_ack = 0

    async def restart(self) -> None:
        """A new agent process: a new instance id, the same persisted state."""
        self.agent_instance = uuid.uuid4().hex
        self._sent = 0
        self._recv = 0
        self._replay.clear()
        self._client_ack = 0
        await self.drop()

    async def close(self) -> None:
        self._closed = True
        await self.drop()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        tasks = [job.task for job in self.jobs.values() if job.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # -- end-to-end ----------------------------------------------------------

    async def _end_to_end(
        self, ws: ClientWebSocketResponse, header: Header, payload: bytes
    ) -> None:
        match header.get("t"):
            case "resume":
                await self._resume(ws, header)
            case "ack":
                self._on_ack(int(header.get("ack", 0)))
            case "data":
                await self._fput_data(header, payload)
            case "ctl":
                seq = int(header.get("seq", 0))
                if seq != self._recv + 1:
                    await self._hop_inner(ws, {"t": "ack", "ack": self._recv})
                    return
                self._recv = seq
                self._on_ack(int(header.get("ack", 0)))
                self.ctl_log.append(header)
                self.watch.notify()
                await self._ctl(ws, header)
                await self._hop_inner(ws, {"t": "ack", "ack": self._recv})

    async def _resume(self, ws: ClientWebSocketResponse, header: Header) -> None:
        mode = header.get("mode")
        session_id = header.get("session_id")
        seen = header.get("seen") or {}
        if self.reject_next is not None:
            await self._hop_inner(
                ws, {"t": "rejected", "code": self.reject_next, "msg": "injected"}
            )
            self.reject_next = None
            return
        if self.session_id is None:
            if mode != "attach":
                await self._hop_inner(ws, {"t": "rejected", "code": "unknown_session", "msg": ""})
                return
            self.session_id = str(session_id)
            self.epoch = 1
            self.state_rev += 1
            reset = True
        elif session_id != self.session_id:
            code = "session_busy" if mode == "attach" else "unknown_session"
            await self._hop_inner(ws, {"t": "rejected", "code": code, "msg": ""})
            return
        elif mode == "attach":
            self.epoch += 1
            self.state_rev += 1
            reset = True
        else:
            epoch = int(header.get("epoch", 0))
            if epoch < self.epoch:
                await self._hop_inner(ws, {"t": "rejected", "code": "fenced", "msg": "old epoch"})
                return
            if epoch > self.epoch:
                await self._hop_inner(
                    ws, {"t": "rejected", "code": "causality", "msg": "future epoch"}
                )
                return
            reset = seen.get("agent_instance") != self.agent_instance
        client_recv = int(seen.get("ctl_recv", 0))  # the E-to-C frames the client already holds
        answer = {
            "t": "resumed",
            "session_id": self.session_id,
            "epoch": self.epoch,
            "agent_instance": self.agent_instance,
            "incarnation": self.incarnation,
            "state_rev": self.state_rev + self.state_rev_delta,
            "ctl_recv": self._recv,
            "reset": reset,
        }
        self.resumed_log.append(answer)
        await self._hop_inner(ws, answer)
        await self._hop(ws, {"t": "activate", "sub_id": self._sub_id})
        if reset:
            self._sent = 0
            self._recv = 0
            self._replay.clear()
            for job in self.jobs.values():
                if job.finished and not self._final_acked(job):
                    await self._job_event(ws, job, "exited")
        else:
            self._replay = [entry for entry in self._replay if entry[0] > client_recv]
            for _, replayed in self._replay:
                await self._hop_inner(ws, {**replayed, "ack": self._recv})

    def _final_acked(self, job: Job) -> bool:
        return job.final_seq is not None and job.final_seq <= self._client_ack

    def _on_ack(self, ack: int) -> None:
        self._client_ack = max(self._client_ack, ack)
        self._replay = [entry for entry in self._replay if entry[0] > ack]

    # -- requests ------------------------------------------------------------

    async def _ctl(self, ws: ClientWebSocketResponse, header: Header) -> None:
        match header.get("k"):
            case "exec":
                await self._exec(ws, header)
            case "read":
                if self.read_hook is None or not await self.read_hook(self, header):
                    await self._read(ws, header)
            case "fget":
                await self._fget(ws, header)
            case "fstat":
                await self._fstat(ws, header)
            case "fput.begin":
                await self._fput_begin(ws, header)
            case "fput.commit":
                await self._fput_commit(ws, header)
            case "fput.abort":
                self.uploads.pop(str(header["rid"]), None)
                await self._ctl_send(
                    ws,
                    {
                        "k": "fput.done",
                        "rid": header["rid"],
                        "ok": False,
                        "code": "aborted",
                        "msg": "",
                    },
                )
            case kind:
                await self._ctl_send(
                    ws,
                    {
                        "k": "error",
                        "rid": header.get("rid"),
                        "code": "unknown_kind",
                        "msg": str(kind),
                    },
                )

    async def _exec(self, ws: ClientWebSocketResponse, header: Header) -> None:
        rid = str(header["rid"])
        timeout = header.get("timeout_s", 0)
        if isinstance(timeout, bool) or not isinstance(timeout, int | float):
            # As the Go env-agent: a timeout_s that is present must be a number.
            error = {"k": "error", "rid": rid, "code": "bad_request", "msg": "bad timeout_s"}
            await self._ctl_send(ws, error)
            return
        job = self.jobs.get(rid)
        if job is not None:
            # Idempotency: a known rid never runs again; it re-attaches or replays the record.
            await self._job_event(ws, job, "exited" if job.finished else "running")
            return
        job = Job(rid=rid, request=header)
        self.jobs[rid] = job
        await self._job_event(ws, job, "accepted")
        job.started = True
        self.exec_starts.append(rid)
        await self._job_event(ws, job, "running")
        job.task = asyncio.create_task(self._run_job(job, ws))
        self.watch.notify()

    async def _run_job(self, job: Job, ws: ClientWebSocketResponse) -> None:
        if self.runner is not None:
            await self.runner(job)
        job.finished = True
        self.watch.notify()
        await self._job_event(ws, job, "exited")

    async def _job_event(self, ws: ClientWebSocketResponse, job: Job, state: str) -> None:
        header: Header = {"k": "job", "rid": job.rid, "state": state}
        if state in ("exited", "reclaimed"):
            header.update(
                {
                    "exit_code": job.exit_code,
                    "duration_s": job.duration_s,
                    "timed_out": job.timed_out,
                    "end_off": {"out": len(job.out), "err": len(job.err)},
                    "truncated": False,
                }
            )
        seq = await self._ctl_send(ws, header)
        if state == "exited":
            job.final_seq = seq

    async def _read(self, ws: ClientWebSocketResponse, header: Header) -> None:
        job = self.jobs.get(str(header["rid"]))
        if job is None:
            await self._ctl_send(
                ws, {"k": "error", "rid": header["rid"], "code": "unknown_rid", "msg": ""}
            )
            return
        stream = str(header["stream"])
        data = job.out if stream == "out" else job.err
        off = int(header["off"])
        end = min(len(data), off + int(header["max"]))
        while off < end:
            chunk = data[off : min(end, off + CHUNK)]
            off += len(chunk)
            last = job.finished and off >= len(data)
            await self._data(ws, stream, job.rid, off - len(chunk), chunk, eof=last)

    async def _fstat(self, ws: ClientWebSocketResponse, header: Header) -> None:
        answer: Header = {"k": "fstat.r", "rid": header["rid"], "exists": False}
        if self.root is not None:
            target = self._map(str(header["path"]))
            if target.exists():
                answer["exists"] = True
                if target.is_dir():
                    answer["size"] = 0
                else:
                    data = target.read_bytes()
                    answer["size"] = len(data)
                    answer["sha256"] = sha256(data)
        await self._ctl_send(ws, answer)

    async def _fget(self, ws: ClientWebSocketResponse, header: Header) -> None:
        rid = str(header["rid"])
        target = self._map(str(header["path"])) if self.root is not None else None
        if target is None or not target.is_file():
            await self._ctl_send(ws, {"k": "error", "rid": rid, "code": "not_found", "msg": ""})
            return
        data = target.read_bytes()
        off = int(header["off"])
        end = min(len(data), off + int(header["max"]))
        if off >= len(data):
            await self._data(ws, "fget", rid, off, b"", eof=True, data=data)
            return
        while off < end:
            chunk = data[off : min(end, off + CHUNK)]
            off += len(chunk)
            await self._data(
                ws, "fget", rid, off - len(chunk), chunk, eof=off >= len(data), data=data
            )

    async def _fput_begin(self, ws: ClientWebSocketResponse, header: Header) -> None:
        rid = str(header["rid"])
        upload = self.uploads.get(rid)
        if upload is None:
            upload = Upload(
                path=str(header["path"]),
                expected_sha256=str(header["sha256"]),
                expected_size=int(header["size"]),
                mode=int(str(header["mode"]), 8) if "mode" in header else None,
            )
            self.uploads[rid] = upload
        await self._ctl_send(
            ws,
            {
                "k": "fput.r",
                "rid": rid,
                "have": len(upload.data),
                "prefix_sha256": sha256(bytes(upload.data)),
            },
        )

    async def _fput_data(self, header: Header, payload: bytes) -> None:
        upload = self.uploads.get(str(header["rid"]))
        if upload is None or upload.committed:
            return
        if int(header["off"]) != len(upload.data):
            return  # only the byte offset already on disk is accepted (spec 5.5)
        upload.data.extend(payload)
        self.watch.notify()
        if self.drop_after_bytes is not None and len(upload.data) >= self.drop_after_bytes:
            self.drop_after_bytes = None
            await self.drop()
        if self.restart_after_bytes is not None and len(upload.data) >= self.restart_after_bytes:
            self.restart_after_bytes = None
            await self.restart()

    async def _fput_commit(self, ws: ClientWebSocketResponse, header: Header) -> None:
        rid = str(header["rid"])
        upload = self.uploads.get(rid)
        if upload is None:
            await self._ctl_send(ws, {"k": "error", "rid": rid, "code": "unknown_rid", "msg": ""})
            return
        ok = len(upload.data) == upload.expected_size and (
            sha256(bytes(upload.data)) == upload.expected_sha256
        )
        if ok and self.root is not None:
            target = self._map(upload.path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(bytes(upload.data))
            if upload.mode is not None:
                target.chmod(upload.mode)
            upload.committed = True
        await self._ctl_send(
            ws,
            {
                "k": "fput.done",
                "rid": rid,
                "ok": ok,
                "code": "" if ok else "hash_mismatch",
                "msg": "" if ok else "content hash differs",
            },
        )
        self.watch.notify()

    def _map(self, path: str) -> Path:
        assert self.root is not None
        root = self.root.resolve()
        target = Path(os.path.normpath(str(root / path.lstrip("/"))))
        if os.path.commonpath([str(root), str(target)]) != str(root):
            raise ValueError(f"path escapes the guest root: {path}")
        return target

    # -- sending -------------------------------------------------------------

    async def _ctl_send(self, ws: ClientWebSocketResponse, header: Header) -> int:
        self._sent += 1
        stamped = {
            "t": "ctl",
            **header,
            "seq": self._sent,
            "ack": self._recv,
            "state_rev": self.state_rev,
        }
        self._replay.append((self._sent, stamped))
        await self._hop_inner(ws, stamped)
        return self._sent

    async def _data(
        self,
        ws: ClientWebSocketResponse,
        channel: str,
        rid: str,
        off: int,
        payload: bytes,
        *,
        eof: bool = False,
        data: bytes | None = None,
    ) -> None:
        header: Header = {"t": "data", "ch": channel, "rid": rid, "off": off}
        if eof:
            header["eof"] = True
            if data is not None:
                header["size"] = len(data)
                header["sha256"] = self.fget_hash_override or sha256(data)
        await self._hop_inner(ws, header, payload)

    async def send_raw(self, header: Header, payload: bytes = b"") -> None:
        """Test hook: send exactly this header, without touching the sequence counter."""
        if self._ws is not None:
            await self._hop_inner(self._ws, header, payload)

    @property
    def sent_seq(self) -> int:
        return self._sent

    async def force_unknown(self, rid: str) -> None:
        """Test hook: the shim of this job died, so the job is unknown (spec 5.4)."""
        if self._ws is not None:
            await self._ctl_send(self._ws, {"k": "job", "rid": rid, "state": "unknown"})

    async def _hop_inner(
        self, ws: ClientWebSocketResponse, header: Header, payload: bytes = b""
    ) -> None:
        if self._sub_id is None:
            return
        body = frames.encode(header, payload, limit=frames.INNER_FRAME_MAX)
        await ws.send_bytes(frames.encode({"t": "fwd", "sub_id": self._sub_id}, body))

    async def _hop(self, ws: ClientWebSocketResponse, header: Header) -> None:
        await ws.send_bytes(frames.encode(header))
