"""Template builds into the Apple image store (TECH-DESIGN 7.6).

``container build`` builds an environment's Dockerfile inside the builder VM and stores
the image under its tag. ``create`` boots ``<tag>@<digest>``, which the store resolves
only through a stored digest reference, so the build records that reference as well.
"""

from __future__ import annotations

import json
from pathlib import Path

from evalspleef.spi.errors import SandboxCreateError
from evalspleef.spi.sandbox import TemplateRef

from ._cli import ContainerCLI

BUILD_TIMEOUT_S = 1800.0
_STORE_TIMEOUT_S = 60.0


async def _container(cli: ContainerCLI, args: list[str], timeout_s: float) -> str:
    result = await cli.run(args, timeout_s=timeout_s)
    if result.exit_code != 0:
        raise SandboxCreateError(
            f"'container {' '.join(args[:2])}' exited {result.exit_code}",
            detail={"stderr": result.stderr_text[-2000:]},
        )
    return result.stdout_text


def _repository(tag: str) -> str:
    name, separator, suffix = tag.rpartition(":")
    return name if separator and "/" not in suffix else tag


async def build_image(cli: ContainerCLI, context: Path, tag: str, *, no_cache: bool) -> TemplateRef:
    cache = ["--no-cache", "--pull"] if no_cache else []
    await _container(
        cli,
        [
            "build",
            *cache,
            "--progress",
            "plain",
            "--tag",
            tag,
            "--file",
            str(context / "Dockerfile"),
            str(context),
        ],
        BUILD_TIMEOUT_S,
    )
    inspected = json.loads(await _container(cli, ["image", "inspect", tag], _STORE_TIMEOUT_S))
    try:
        digest = str(inspected[0]["configuration"]["descriptor"]["digest"])
    except (IndexError, KeyError, TypeError):
        raise SandboxCreateError(f"'container image inspect {tag}' reported no digest") from None
    await _container(cli, ["image", "tag", tag, f"{_repository(tag)}@{digest}"], _STORE_TIMEOUT_S)
    return TemplateRef(kind="oci", ref=tag, digest=digest)
