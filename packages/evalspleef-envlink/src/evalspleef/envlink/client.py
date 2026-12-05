"""The envlink SDK entry point.

```python
async with EnvlinkClient(config) as client:      # dials every relay, attaches
    result = await client.exec("r-1", ["make"], cwd="/workspace", timeout_s=300)
    await client.write_file("r-2", "/workspace/a.bin", data)
    blob = await client.read_file("r-3", "/workspace/a.bin")
```

Calls block across reconnects and raise :class:`SessionLost` (a ``SandboxLost``) when the
session cannot continue. ``rid`` values come from the caller, which persists them before the
call so a restarted evaluation process can re-attach to the same command.
"""

from __future__ import annotations

import asyncio
import os
import re
import ssl
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from .clock import BootClock, Clock
from .errors import SessionLost
from .exec_op import ExecOutcome, run_command
from .files import read_file as _read_file
from .files import stat_file
from .files import write_file as _write_file
from .frames import Header
from .link import RelaySettings
from .session import Session
from .timing import Disconnect
from .tokens import ENV_ID_PATTERN

RID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
SESSION_ID_PATTERN = RID_PATTERN


@dataclass(frozen=True)
class ClientConfig:
    env_id: str
    session_id: str
    token: str
    relays: tuple[str, ...]
    ca_files: tuple[str, ...]
    grace_s: float = 600.0
    attach_timeout_s: float = 120.0
    handshake_timeout_s: float = 20.0
    proxy: str | None = None
    """HTTPS proxy URL; when None, ``HTTPS_PROXY`` from the process environment applies."""
    ws_heartbeat_s: float | None = None


def pinned_ssl_context(ca_files: Sequence[str]) -> ssl.SSLContext:
    """Trust only the pinned root CA files; system roots are never used for the relay."""
    if not ca_files:
        raise ValueError("envlink needs at least one pinned root CA file")
    context = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
    for ca_file in ca_files:
        context.load_verify_locations(cafile=ca_file)
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    return context


class EnvlinkClient:
    def __init__(
        self,
        config: ClientConfig,
        *,
        clock: Clock | None = None,
        client_instance: str | None = None,
        rng_seed: int | None = None,
    ) -> None:
        if not ENV_ID_PATTERN.fullmatch(config.env_id):
            raise ValueError(f"invalid env id {config.env_id!r}")
        if not SESSION_ID_PATTERN.fullmatch(config.session_id):
            raise ValueError(f"invalid session id {config.session_id!r}")
        if not config.relays:
            raise ValueError("envlink needs at least one relay")
        self.config = config
        self.session_id = config.session_id
        self.env_id = config.env_id
        self.client_instance = client_instance or uuid.uuid4().hex
        proxy = config.proxy
        if proxy is None:
            proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
        context = pinned_ssl_context(config.ca_files)
        self._session = Session(
            session_id=config.session_id,
            env_id=config.env_id,
            client_instance=self.client_instance,
            clock=clock or BootClock(),
            grace_s=config.grace_s,
            handshake_timeout_s=config.handshake_timeout_s,
            rng_seed=rng_seed,
            relays=[
                RelaySettings(
                    url=url,
                    context=context,
                    token=config.token,
                    proxy=proxy,
                    heartbeat_s=config.ws_heartbeat_s,
                )
                for url in config.relays
            ],
        )
        self._started = False

    @property
    def disconnects(self) -> tuple[Disconnect, ...]:
        """Recorded disconnect intervals, for the caller's log (spec 7)."""
        return tuple(self._session.disconnect_log.items)

    def start(self) -> None:
        if not self._started:
            self._session.start()
            self._started = True

    async def attach(self, session_id: str | None = None) -> None:
        """Complete the handshake, within ``attach_timeout_s`` on the SDK clock."""
        self.start()
        attaching = asyncio.create_task(self._session.attach(session_id or self.session_id))
        # An absolute deadline on the SDK clock: advancing the clock past it fires at once.
        deadline = self._session.clock.now() + self.config.attach_timeout_s
        timeout = asyncio.create_task(
            self.clock_sleep(max(0.0, deadline - self._session.clock.now()))
        )
        done, pending = await asyncio.wait(
            {attaching, timeout}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if attaching in done:
            return attaching.result()
        raise SessionLost(
            "attach_timeout",
            f"no env session within {self.config.attach_timeout_s}s; "
            f"relays: {dict(self._session.link_errors())}",
        )

    async def clock_sleep(self, seconds: float) -> None:
        await self._session.clock.sleep(seconds)

    async def exec(
        self,
        rid: str,
        command: str | Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        timeout_s: float | None = None,
        background: bool = False,
        gc: Sequence[str] = (),
        max_output_bytes: int = 8 << 20,
    ) -> ExecOutcome:
        _check_rid(rid)
        return await run_command(
            self._session,
            rid=rid,
            command=command,
            cwd=cwd,
            env=env or {},
            timeout_s=timeout_s,
            background=background,
            gc=gc,
            max_output_bytes=max_output_bytes,
        )

    async def read_file(self, rid: str, path: str, *, max_bytes: int | None = None) -> bytes:
        _check_rid(rid)
        return await _read_file(self._session, rid, path, max_bytes=max_bytes)

    async def write_file(
        self,
        rid: str,
        path: str,
        data: bytes | None = None,
        *,
        file: str | Path | None = None,
        mode: int | None = None,
    ) -> None:
        _check_rid(rid)
        if (data is None) == (file is None):
            raise ValueError("write_file takes exactly one of data and file")
        payload = (
            data if data is not None else await asyncio.to_thread(Path(file).read_bytes)  # type: ignore[arg-type]
        )
        await _write_file(self._session, rid, path, payload, mode=mode)

    async def stat(self, rid: str, path: str) -> Header:
        _check_rid(rid)
        return await stat_file(self._session, rid, path)

    async def close(self) -> None:
        await self._session.close()

    async def __aenter__(self) -> EnvlinkClient:
        await self.attach()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()


def _check_rid(rid: str) -> None:
    if not RID_PATTERN.fullmatch(rid):
        raise ValueError(f"rid {rid!r} does not match ^[A-Za-z0-9._:-]{{1,128}}$")
