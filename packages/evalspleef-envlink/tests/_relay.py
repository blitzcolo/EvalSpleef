"""An in-process relay written against envlink/spec/protocol.md section 4.

It verifies Ed25519 tokens, registers env and client connections, assigns subscription ids,
forwards inner frames unparsed, reports presence and fences the other subscriptions when the
env activates one. Test controls drop connections and count hellos/pings; the clone probe and
back-pressure watermarks are not simulated.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field

from aiohttp import WSMsgType, web
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from envlink_fakes_support import TLSMaterial, Watch

from evalspleef.envlink import frames, tokens
from evalspleef.envlink.errors import FrameError, TokenError
from evalspleef.envlink.frames import Header


@dataclass
class EnvConn:
    ws: web.WebSocketResponse
    env_id: str
    agent_instance: str
    conn_seq: int
    closes: int = 0


@dataclass
class Sub:
    ws: web.WebSocketResponse
    env_id: str
    sub_id: str
    client_instance: str
    conn_seq: int
    transport: asyncio.Transport | None = None
    active: bool = False
    fenced: bool = False


@dataclass
class FakeRelay:
    public_key: Ed25519PublicKey
    tls: TLSMaterial
    answer_pings: bool = True
    envs: dict[str, EnvConn] = field(default_factory=dict)
    subs: dict[str, Sub] = field(default_factory=dict)
    client_hellos: int = 0
    env_hellos: int = 0
    client_pings: int = 0
    dropped_clients: int = 0
    from_client: list[Header] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.watch = Watch()
        self._runner: web.AppRunner | None = None
        self.url = ""

    async def start(self) -> FakeRelay:
        app = web.Application()
        app.router.add_get("/v1/env", self._env)
        app.router.add_get("/v1/client", self._client)
        app.router.add_get("/healthz", self._health)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0, ssl_context=self.tls.server_context())
        await site.start()
        server = site._server
        assert server is not None
        port = server.sockets[0].getsockname()[1]
        self.url = f"wss://127.0.0.1:{port}"
        return self

    async def stop(self) -> None:
        for conn in [*self.envs.values()]:
            await conn.ws.close(code=1001, message=b"relay stopping")
        for sub in [*self.subs.values()]:
            await sub.ws.close(code=1001, message=b"relay stopping")
        if self._runner is not None:
            await self._runner.cleanup()
        self.envs.clear()
        self.subs.clear()
        self.watch.notify()

    async def _health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    def env_online(self, env_id: str) -> bool:
        return env_id in self.envs

    def sub_count(self, env_id: str) -> int:
        return sum(1 for sub in self.subs.values() if sub.env_id == env_id)

    async def drop_clients(self, reason: bytes = b"dropped") -> None:
        """Close every client connection without any error frame, like a dead network path."""
        for sub in [*self.subs.values()]:
            self.dropped_clients += 1
            await sub.ws.close(code=1001, message=reason)
        self.watch.notify()

    def write_raw_to_clients(self, data: bytes) -> None:
        """Put bytes straight on every client socket, e.g. one WebSocket frame in pieces."""
        for sub in self.subs.values():
            assert sub.transport is not None
            sub.transport.write(data)

    async def announce_env_online(self, env_id: str) -> None:
        """Tell env_id's subscribers it registered, as after replacing its connection."""
        for sub in self.subs.values():
            if sub.env_id == env_id and not sub.ws.closed:
                await self._send(sub.ws, {"t": "peer", "env_id": env_id, "online": True})

    async def drop_env(self, env_id: str) -> None:
        conn = self.envs.get(env_id)
        if conn is not None:
            conn.closes += 1
            await conn.ws.close(code=1001, message=b"dropped")

    # -- socket handling -----------------------------------------------------

    async def _env(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=frames.FRAME_MAX, heartbeat=None)
        await ws.prepare(request)
        registered = await self._hello(ws, role="env")
        if registered is None:
            return ws
        hello, _claims = registered
        env_id = str(hello["env_id"])
        previous = self.envs.get(env_id)
        if previous is not None:
            if previous.agent_instance == hello["agent_instance"] and previous.conn_seq >= int(
                hello["conn_seq"]
            ):
                await self._send(ws, {"t": "error", "code": "stale_conn", "msg": "older conn_seq"})
                await ws.close(code=1000)
                return ws
            await self._send(previous.ws, {"t": "kick", "reason": "superseded"})
            await previous.ws.close(code=1000)
        conn = EnvConn(
            ws=ws,
            env_id=env_id,
            agent_instance=str(hello["agent_instance"]),
            conn_seq=int(hello["conn_seq"]),
        )
        self.envs[env_id] = conn
        self.env_hellos += 1
        await self._send(ws, {"t": "welcome", "v": 1, "now": int(time.time()), "conn_id": "e1"})
        for sub in self.subs.values():
            if sub.env_id == env_id:
                await self._send(sub.ws, {"t": "peer", "env_id": env_id, "online": True})
        self.watch.notify()
        try:
            async for message in ws:
                if message.type != WSMsgType.BINARY:
                    await ws.close(code=1003)
                    break
                header, payload = self._frame(message.data)
                match header.get("t"):
                    case "ping":
                        await self._send(ws, {"t": "pong", "n": header.get("n", 0)})
                    case "fwd":
                        sub = self.subs.get(str(header.get("sub_id")))
                        if sub is not None and not sub.ws.closed:
                            await self._send(
                                sub.ws, {"t": "fwd", "env_id": env_id}, payload=payload
                            )
                    case "activate":
                        await self._activate(env_id, str(header.get("sub_id")))
                    case _:
                        await self._send(ws, {"t": "error", "code": "unknown_type", "msg": ""})
                        await ws.close(code=1002)
                        break
        finally:
            if self.envs.get(env_id) is conn:
                del self.envs[env_id]
                for sub in self.subs.values():
                    if sub.env_id == env_id and not sub.ws.closed:
                        await self._send(sub.ws, {"t": "peer", "env_id": env_id, "online": False})
                self.watch.notify()
        return ws

    async def _client(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=frames.FRAME_MAX, heartbeat=None)
        await ws.prepare(request)
        registered = await self._hello(ws, role="client")
        if registered is None:
            return ws
        hello, claims = registered
        instance = str(hello["client_instance"])
        conn_seq = int(hello["conn_seq"])
        for sub in [*self.subs.values()]:
            if sub.client_instance == instance:
                if sub.conn_seq >= conn_seq:
                    await self._send(ws, {"t": "error", "code": "stale_conn", "msg": ""})
                    await ws.close(code=1000)
                    return ws
                await self._send(sub.ws, {"t": "kick", "reason": "superseded"})
                await sub.ws.close(code=1000)
        self.client_hellos += 1
        await self._send(ws, {"t": "welcome", "v": 1, "now": int(time.time()), "conn_id": "c1"})
        self.watch.notify()
        owned: list[str] = []
        try:
            async for message in ws:
                if message.type != WSMsgType.BINARY:
                    await ws.close(code=1003)
                    break
                header, payload = self._frame(message.data)
                self.from_client.append(header)
                match header.get("t"):
                    case "ping":
                        self.client_pings += 1
                        if self.answer_pings:
                            await self._send(ws, {"t": "pong", "n": header.get("n", 0)})
                        self.watch.notify()
                    case "sub":
                        env_id = str(header.get("env_id"))
                        allowed = claims.get("env_ids", [])
                        if claims.get("sub") != "client" or (
                            "*" not in allowed and env_id not in allowed
                        ):
                            await self._send(ws, {"t": "error", "code": "forbidden", "msg": env_id})
                            await ws.close(code=1000)
                            break
                        sub_id = uuid.uuid4().hex[:8]
                        sub = Sub(
                            ws=ws,
                            env_id=env_id,
                            sub_id=sub_id,
                            client_instance=instance,
                            conn_seq=conn_seq,
                            transport=request.transport,
                        )
                        self.subs[sub_id] = sub
                        owned.append(sub_id)
                        await self._send(
                            ws,
                            {
                                "t": "subbed",
                                "env_id": env_id,
                                "sub_id": sub_id,
                                "env_online": env_id in self.envs,
                            },
                        )
                        self.watch.notify()
                    case "unsub":
                        for sub_id in [*owned]:
                            self.subs.pop(sub_id, None)
                    case "fwd":
                        env_id = str(header.get("env_id"))
                        conn = self.envs.get(env_id)
                        sub_id = next((s for s in owned if self.subs[s].env_id == env_id), None)
                        if conn is None or sub_id is None:
                            await self._send(
                                ws, {"t": "error", "code": "env_offline", "env_id": env_id}
                            )
                        else:
                            await self._send(
                                conn.ws,
                                {"t": "fwd", "sub_id": sub_id, "client_instance": instance},
                                payload=payload,
                            )
                    case _:
                        await self._send(ws, {"t": "error", "code": "unknown_type", "msg": ""})
                        await ws.close(code=1002)
                        break
        finally:
            for sub_id in owned:
                self.subs.pop(sub_id, None)
            self.watch.notify()
        return ws

    async def _activate(self, env_id: str, sub_id: str) -> None:
        winner = self.subs.get(sub_id)
        if winner is None:
            return
        winner.active = True
        for other in [*self.subs.values()]:
            if other.env_id == env_id and other.sub_id != sub_id:
                other.fenced = True
                await self._send(other.ws, {"t": "unsub", "env_id": env_id, "reason": "fenced"})
                await other.ws.close(code=1000)
                self.subs.pop(other.sub_id, None)
        self.watch.notify()

    async def _hello(self, ws: web.WebSocketResponse, *, role: str) -> tuple[Header, dict] | None:
        message = await ws.receive()
        if message.type != WSMsgType.BINARY:
            await ws.close(code=1003)
            return None
        try:
            header, _ = self._frame(message.data)
            claims = tokens.verify(
                str(header.get("token", "")), self.public_key, now=int(time.time())
            )
        except (FrameError, TokenError) as exc:
            await self._send(ws, {"t": "error", "code": "auth", "msg": str(exc)})
            await ws.close(code=1000)
            return None
        if header.get("t") != "hello" or header.get("role") != role:
            await self._send(ws, {"t": "error", "code": "bad_frame", "msg": "expected hello"})
            await ws.close(code=1000)
            return None
        if role == "env" and (
            claims.get("sub") != "env" or claims.get("env_id") != header.get("env_id")
        ):
            await self._send(ws, {"t": "error", "code": "forbidden", "msg": "wrong env"})
            await ws.close(code=1000)
            return None
        return header, dict(claims)

    def _frame(self, data: bytes) -> tuple[Header, bytes]:
        frame = frames.decode(data)
        return frame.header, frame.payload

    async def _send(self, ws: web.WebSocketResponse, header: Header, payload: bytes = b"") -> None:
        if not ws.closed:
            await ws.send_bytes(frames.encode(header, payload))
