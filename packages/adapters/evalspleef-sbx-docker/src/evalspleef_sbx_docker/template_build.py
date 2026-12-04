"""Template builds on the Docker engine (TECH-DESIGN 7.6): ``docker build`` of an
environment's Dockerfile, pinned by the image id the engine reports."""

from __future__ import annotations

import asyncio
import contextlib
import os
from pathlib import Path

from evalspleef.spi.errors import SandboxCreateError
from evalspleef.spi.sandbox import TemplateRef

BUILD_TIMEOUT_S = 1800.0
_INSPECT_TIMEOUT_S = 60.0


async def _docker(argv: list[str], engine_url: str | None, timeout_s: float) -> str:
    env = dict(os.environ)
    if engine_url is not None:
        env["DOCKER_HOST"] = engine_url
    process = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout_s)
    except (TimeoutError, asyncio.CancelledError):
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise
    if process.returncode != 0:
        raise SandboxCreateError(
            f"'{' '.join(argv[:3])}' exited {process.returncode}",
            detail={"stderr": stderr.decode("utf-8", "replace")[-2000:]},
        )
    return stdout.decode("utf-8", "replace").strip()


async def build_image(
    docker_bin: str, engine_url: str | None, context: Path, tag: str, *, no_cache: bool
) -> TemplateRef:
    # A provenance attestation embeds the build time, so every rebuild, even one served
    # wholly from cache, would get a new image id and the registry digest would churn.
    cache = ["--no-cache", "--pull"] if no_cache else []
    await _docker(
        [docker_bin, "build", "--provenance=false", *cache, "--tag", tag, str(context)],
        engine_url,
        BUILD_TIMEOUT_S,
    )
    image_id = await _docker(
        [docker_bin, "image", "inspect", "--format", "{{.Id}}", tag],
        engine_url,
        _INSPECT_TIMEOUT_S,
    )
    return TemplateRef(kind="oci", ref=tag, digest=image_id)
