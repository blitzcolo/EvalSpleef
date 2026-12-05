"""``Sandbox`` over envlink: exec/upload/download through the relay, lifecycle on the carrier.

Directory transfers travel as a tar archive rather than file by file: one hash-verified,
resumable stream preserves modes and symlinks, merges like a tar extraction, and costs one
round trip per direction instead of one per file. This needs ``tar`` in the guest: a POSIX shell
and tar on Linux, ``cmd.exe`` and the ``tar.exe`` Windows ships since Windows 10 1803 and Server
2019 on Windows (TECH-DESIGN 7.8).

The token is never in ``spec.env`` and never reaches a command's environment: exec builds its
environment from ``spec.env`` plus the caller's env only (I8, TECH-DESIGN 7.8).
"""

from __future__ import annotations

import asyncio
import io
import shlex
import shutil
import stat as stat_module
import tarfile
import tempfile
import uuid
from collections.abc import Coroutine, Mapping
from pathlib import Path
from typing import Any

from evalspleef.spi.caps import OSFamily
from evalspleef.spi.errors import CapabilityNotSupported
from evalspleef.spi.sandbox import ExecResult, NetworkPolicy, OutputCallback, Sandbox

from .client import EnvlinkClient
from .errors import EnvRequestError, SessionLost
from .exec_op import ExecOutcome

SCRATCH_DIR = "/tmp"


class RelaySandbox(Sandbox):
    def __init__(self, carrier: Sandbox, client: EnvlinkClient) -> None:
        self._carrier = carrier
        self._client = client
        self.id = carrier.id
        self.spec = carrier.spec
        self._windows = carrier.spec.os == OSFamily.WINDOWS
        self._windows_temp: str | None = None

    @property
    def client(self) -> EnvlinkClient:
        return self._client

    @property
    def carrier(self) -> Sandbox:
        return self._carrier

    async def exec(
        self,
        cmd: str | list[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        user: str | None = None,
        timeout_s: float | None = None,
        stdin: bytes | None = None,
        on_output: OutputCallback | None = None,
        max_output_bytes: int = 8 << 20,
    ) -> ExecResult:
        if stdin is not None:
            raise CapabilityNotSupported("stdin over envlink (the protocol has no stdin frame)")
        if user is not None and user != self.spec.run_as_user:
            # The protocol has no user field; commands run as the account the agent runs them as.
            raise CapabilityNotSupported(f"exec as {user!r} over envlink")
        if on_output is not None:
            raise CapabilityNotSupported("streaming output over envlink (results arrive at exit)")
        merged = dict(self.spec.env)
        merged.update(env or {})
        rid = new_rid()
        outcome = await self._bounded(
            self._client.exec(
                rid,
                cmd,
                cwd=cwd or (None if self._windows else "/workspace"),
                env=merged,
                timeout_s=timeout_s,
                max_output_bytes=max_output_bytes,
            ),
            timeout_s,
        )
        return _exec_result(outcome)

    async def _bounded(
        self, call: Coroutine[Any, Any, ExecOutcome], timeout_s: float | None
    ) -> ExecOutcome:
        if timeout_s is None:
            return await call
        # Wall-clock backstop (design 计时与计分): the step timeout plus the disconnect grace.
        try:
            async with asyncio.timeout(timeout_s + self._client.config.grace_s):
                return await call
        except TimeoutError:
            raise SessionLost(
                "grace_exceeded",
                f"command exceeded its {timeout_s}s timeout plus the "
                f"{self._client.config.grace_s}s disconnect grace",
            ) from None

    async def upload(self, local: Path, remote: str, *, read_only: bool = False) -> None:
        if read_only:
            raise CapabilityNotSupported("read_only upload over envlink")
        local = Path(local)
        if local.is_dir():
            archive = await asyncio.to_thread(_pack_directory, local)
            staging = await self._scratch("upload")
            try:
                await self._client.write_file(new_rid(), staging, archive)
                await self._checked_exec(self._extract_command(staging, remote))
            finally:
                await self._cleanup(staging)
            return
        try:
            data = await asyncio.to_thread(local.read_bytes)
            mode = stat_module.S_IMODE((await asyncio.to_thread(local.stat)).st_mode)
        except OSError as exc:
            raise EnvRequestError("not_found", f"cannot read {local}: {exc}") from None
        await self._client.write_file(new_rid(), remote, data, mode=mode)

    async def download(self, remote: str, local: Path, *, max_bytes: int | None = None) -> None:
        local = Path(local)
        info = await self._client.stat(new_rid(), remote)
        if not info.get("exists"):
            raise EnvRequestError("not_found", f"remote path does not exist: {remote}")
        if info.get("sha256") is None:
            # fstat omits the hash for directories; a directory travels as a tar archive.
            staging = await self._scratch("download")
            try:
                if self._windows:
                    await self._checked_exec(f'tar -cf "{staging}" -C "{remote}" .')
                else:
                    await self._checked_exec(
                        f"tar -cf {shlex.quote(staging)} -C {shlex.quote(remote)} ."
                    )
                archive = await self._client.read_file(new_rid(), staging, max_bytes=max_bytes)
            finally:
                await self._cleanup(staging)
            await asyncio.to_thread(_unpack_directory, archive, local)
            return
        data = await self._client.read_file(new_rid(), remote, max_bytes=max_bytes)
        await asyncio.to_thread(_write_local, local, data)

    async def _checked_exec(self, command: str) -> None:
        result = await self._client.exec(new_rid(), command, timeout_s=600)
        if result.exit_code != 0:
            raise EnvRequestError(
                "internal",
                f"{command!r} exited {result.exit_code}: "
                f"{result.stderr.decode(errors='replace')[:2000]}",
            )

    async def _scratch(self, kind: str) -> str:
        name = f".envlink-{kind}-{uuid.uuid4().hex}.tar"
        if not self._windows:
            return f"{SCRATCH_DIR}/{name}"
        # The command account cannot create files in C:\Windows\Temp; its own TEMP it can.
        if self._windows_temp is None:
            found = await self._client.exec(new_rid(), "echo %TEMP%", timeout_s=60)
            temp = found.stdout.decode(errors="replace").strip()
            if found.exit_code != 0 or not temp or "%" in temp:
                raise EnvRequestError("internal", f"cannot resolve the guest's TEMP: {temp!r}")
            self._windows_temp = temp
        return f"{self._windows_temp}\\{name}"

    def _extract_command(self, staging: str, remote: str) -> str:
        if self._windows:
            # cmd.exe quoting: a Windows path cannot contain a double quote.
            return (
                f'(if not exist "{remote}" mkdir "{remote}") && tar -xf "{staging}" -C "{remote}"'
            )
        return (
            f"mkdir -p {shlex.quote(remote)} && "
            f"tar -xf {shlex.quote(staging)} -C {shlex.quote(remote)}"
        )

    async def _cleanup(self, remote: str) -> None:
        command: str | list[str] = (
            f'del /f /q "{remote}"' if self._windows else ["rm", "-f", remote]
        )
        await self._client.exec(new_rid(), command, timeout_s=60)

    async def destroy(self) -> None:
        await self._client.close()
        await self._carrier.destroy()

    async def snapshot(self, name: str) -> str:
        return await self._carrier.snapshot(name)

    async def set_network(self, policy: NetworkPolicy) -> None:
        await self._carrier.set_network(policy)

    async def gui_endpoint(self) -> str:
        return await self._carrier.gui_endpoint()

    async def expose_port(self, port: int) -> str:
        return await self._carrier.expose_port(port)

    async def describe(self) -> dict[str, Any]:
        described = await self._carrier.describe()
        return {
            **described,
            "exec_channel": "relay",
            "env_id": self._client.env_id,
            "session_id": self._client.session_id,
        }


def new_rid() -> str:
    """A request id. The scheduler persists its own ids when it drives the SDK directly."""
    return f"r-{uuid.uuid4().hex}"


def _exec_result(outcome: ExecOutcome) -> ExecResult:
    return ExecResult(
        exit_code=outcome.exit_code,
        stdout=outcome.stdout,
        stderr=outcome.stderr,
        timed_out=outcome.timed_out,
        duration_s=outcome.duration_s,
        truncated=outcome.truncated,
    )


def _pack_directory(local: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", dereference=False) as tar:
        for entry in sorted(local.iterdir()):
            tar.add(entry, arcname=entry.name, recursive=True)
    return buffer.getvalue()


def _unpack_directory(archive: bytes, local: Path) -> None:
    if local.exists() and not local.is_symlink():
        shutil.rmtree(local)
    elif local.is_symlink():
        local.unlink()
    local.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:*") as tar:
        # The env is untrusted: the data filter refuses absolute paths, escapes and devices.
        tar.extractall(local, filter="data")


def _write_local(local: Path, data: bytes) -> None:
    local.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=local.parent, delete=False) as handle:
        handle.write(data)
        temp = Path(handle.name)
    temp.replace(local)
