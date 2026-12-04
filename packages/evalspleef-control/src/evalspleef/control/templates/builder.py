"""Template Builder: build one environment's template on one carrier (TECH-DESIGN 7.6).

The build itself is carrier work, so it lives in the adapter: a provider that can build
templates on this host offers ``build_template(context, tag, no_cache=...)``; a carrier whose templates
are built on its own host (a macOS image, a golden VHDX) does not, and the build is refused
with ``CapabilityNotSupported``. The fingerprint is carrier-neutral: the built template is
booted through the ordinary ``SandboxProvider.create`` path, as a trial would boot it, and
the ``env-fingerprint`` script runs inside it.
"""

from __future__ import annotations

import json
import platform
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from evalspleef.spi.caps import Arch, NetMode, OSFamily
from evalspleef.spi.environment import normalise_arch
from evalspleef.spi.errors import CapabilityNotSupported
from evalspleef.spi.sandbox import (
    NetworkPolicy,
    Resources,
    SandboxProvider,
    SandboxSpec,
    TemplateRef,
)

from .catalog import CarrierBuild
from .registry import TemplateError

__all__ = ["FINGERPRINT_SCRIPT", "BuildTarget", "TemplateBuilding", "build_on_carrier"]

_FINGERPRINT_TIMEOUT_S = 300.0

#: Runs inside the built template as the sandbox user and prints one JSON object.
FINGERPRINT_SCRIPT = r"""
import hashlib
import json
import os
import shutil
import subprocess


def run_cmd(args):
    try:
        res = subprocess.run(args, capture_output=True, text=True, check=False)
    except OSError:
        return ""
    return res.stdout.strip()


def first_line(args):
    out = run_cmd(args)
    return out.splitlines()[0] if out else ""


packages = run_cmd(["dpkg-query", "-W"]) + "\n---\n" + run_cmd(["python3", "-m", "pip", "list"])
home = os.environ.get("HOME", "")
setuid = run_cmd(["find", "/", "-xdev", "-perm", "/6000", "-type", "f"])
print(json.dumps({
    "packages_hash": hashlib.sha256(packages.encode("utf-8")).hexdigest(),
    "toolchains": {
        "python": run_cmd(["python3", "--version"]),
        "bash": first_line(["bash", "--version"]),
        "patch": first_line(["patch", "--version"]),
    },
    "user": {"uid": os.getuid(), "gid": os.getgid(), "id": run_cmd(["id"])},
    "permissions": {
        "workspace_writable": os.access("/workspace", os.W_OK),
        "home_writable": os.access(home, os.W_OK) if home else False,
        "sudo_present": shutil.which("sudo") is not None,
        "setuid_count": len(setuid.splitlines()) if setuid else 0,
    },
    "path": os.environ.get("PATH", ""),
}))
"""


@runtime_checkable
class TemplateBuilding(Protocol):
    """A carrier that builds templates from an environment definition on this host."""

    async def build_template(self, context: Path, tag: str, *, no_cache: bool) -> TemplateRef:
        """Build ``context`` (a ``templates/<env>`` directory) as ``tag``; the returned
        reference is what ``create`` boots, pinned by digest. ``no_cache`` resolves every
        package anew, so builds made for a cross-carrier comparison see the same archive."""
        ...


@dataclass(frozen=True)
class BuildTarget:
    env_id: str
    context: Path
    tag: str
    no_cache: bool = False


async def build_on_carrier(
    carrier: SandboxProvider, target: BuildTarget, *, built_at: str
) -> CarrierBuild:
    if not isinstance(carrier, TemplateBuilding):
        kinds = ", ".join(sorted(carrier.capabilities().template_kinds))
        raise CapabilityNotSupported(
            f"{carrier.name} instance {carrier.instance!r} boots {kinds} templates, which are "
            "built on the carrier's own host; this host cannot build them"
        )
    template = await carrier.build_template(target.context, target.tag, no_cache=target.no_cache)
    fingerprint = await _measure_fingerprint(carrier, template, target.env_id)
    return CarrierBuild(
        kind=template.kind,
        ref=template.ref,
        digest=template.digest,
        built_at=built_at,
        fingerprint=fingerprint,
    )


def _host_arch(declared: frozenset[Arch]) -> Arch:
    host = normalise_arch(platform.machine())
    for arch in declared:
        if arch.value == host:
            return arch
    raise CapabilityNotSupported(f"the carrier cannot run this host's arch {host!r}")


async def _measure_fingerprint(
    carrier: SandboxProvider, template: TemplateRef, env_id: str
) -> dict[str, Any]:
    caps = carrier.capabilities()
    if OSFamily.LINUX not in caps.os_families:
        raise CapabilityNotSupported(f"{carrier.name} boots no linux guest to fingerprint")
    lease_id = f"template-build-{secrets.token_hex(4)}"
    trial_id = f"template-build-{env_id}"
    spec = SandboxSpec(
        trial_id=trial_id,
        lease_id=lease_id,
        role="agent",
        os=OSFamily.LINUX,
        arch=_host_arch(caps.arches),
        template=template,
        resources=Resources(cpus=1, memory_mb=1024, disk_mb=1024),
        network=NetworkPolicy(mode=NetMode.OFF),
        labels={
            "batch": "template-build",
            "trial": trial_id,
            "lease": lease_id,
            "provider": carrier.instance,
        },
        max_lifetime_s=900,
    )
    sandbox = await carrier.create(spec)
    try:
        result = await sandbox.exec(
            ["python3", "-c", FINGERPRINT_SCRIPT], timeout_s=_FINGERPRINT_TIMEOUT_S
        )
    finally:
        await sandbox.destroy()
    output = result.stdout.decode("utf-8", "replace").strip()
    if result.exit_code != 0 or result.timed_out:
        error = result.stderr.decode("utf-8", "replace").strip()[-400:]
        raise TemplateError(
            f"env-fingerprint failed in {template.ref} (exit {result.exit_code}): {error}"
        )
    try:
        fingerprint = json.loads(output)
    except ValueError:
        raise TemplateError(f"env-fingerprint printed no JSON: {output[-400:]!r}") from None
    if not isinstance(fingerprint, dict):
        raise TemplateError(f"env-fingerprint printed {type(fingerprint).__name__}, not an object")
    return fingerprint
