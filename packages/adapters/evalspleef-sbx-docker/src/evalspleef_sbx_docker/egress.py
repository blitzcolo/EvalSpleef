"""Platform-managed egress for the proxied network modes (FR-SBX-03, TECH-DESIGN 7.3).

With an ``egress`` section in the provider config, the provider runs the egress proxy itself
instead of relying on an operator-built network. Per scope it creates an internal Docker
network (no gateway, so the proxy is the only route out) and a proxy container from the
egress image, dual-homed on that network (alias ``egress-proxy``) and on the upstream
network. The scope's last sandbox going away removes both; ``reap`` and the TTL sweep remove
scopes whose sandboxes vanished without a destroy.

Scope unit: one trial and one network policy. The proxy stamps a single trial id on every
``url.jsonl``/``dns.jsonl`` line (PRD appendix D.3), so a proxy shared across trials would
attribute one trial's requests to another. All sandboxes of a trial with the same policy
share one proxy. The audit logs are copied to ``<log_dir>/<scope>/`` before the proxy is
removed, so they never live in a sandbox and survive the scope.
"""

from __future__ import annotations

import asyncio
import hashlib
import tarfile
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from aiodocker.exceptions import DockerError

from evalspleef.spi.caps import NetMode
from evalspleef.spi.errors import PolicyNotEnforceable, SandboxCreateError, SpleefError
from evalspleef.spi.sandbox import NetworkPolicy, SandboxSpec

PROXIED_MODES = (NetMode.DOCS_WHITELIST, NetMode.PACKAGE_MIRROR)


def proxied(policy: NetworkPolicy) -> bool:
    """Whether an egress proxy enforces this policy. A gateway-only ``off`` policy
    (an in-sandbox shell on a network-off task) is proxied too: the gateway hosts
    are its only reachable hosts (TECH-DESIGN 8.3)."""
    return policy.mode in PROXIED_MODES or bool(policy.gateway_hosts)


PROXY_ALIAS = "egress-proxy"
PROXY_PORT = 3128
#: On sandboxes and egress objects: which scope they belong to.
SCOPE_LABEL = "spleef.egress.scope"
#: On egress objects only: the provider instance that owns them. Proxies deliberately do not
#: carry ``spleef.provider``, so sandbox listing, reaping and the TTL sweep never see them.
OWNER_LABEL = "spleef.egress.provider"
_PROXY_LOG_DIR = "/var/log/evalspleef"
_AUDIT_FILES = ("url.jsonl", "dns.jsonl")
_READY_LINE = "spleef-egress listening"
_PROXY_MEMORY = 256 << 20
_PROXY_PIDS = 128


@dataclass(frozen=True)
class EgressConfig:
    image: str
    log_dir: Path
    upstream_network: str = "bridge"
    mirrors: Mapping[str, str] = field(default_factory=dict)
    ready_timeout_s: float = 30.0

    @classmethod
    def parse(cls, raw: object) -> EgressConfig:
        if not isinstance(raw, Mapping) or not raw.get("image") or not raw.get("log_dir"):
            raise SpleefError("docker config 'egress' needs 'image' and 'log_dir'")
        mirrors = raw.get("mirrors") or {}
        if not isinstance(mirrors, Mapping):
            raise SpleefError("docker config 'egress.mirrors' must map registry names to URLs")
        return cls(
            image=str(raw["image"]),
            log_dir=Path(str(raw["log_dir"])),
            upstream_network=str(raw.get("upstream_network") or "bridge"),
            mirrors={str(name): str(url) for name, url in mirrors.items()},
            ready_timeout_s=float(raw.get("ready_timeout_s") or 30.0),
        )


@dataclass(frozen=True)
class Scope:
    id: str
    trial_id: str
    policy_yaml: str


class ManagedEgress:
    proxy_url = f"http://{PROXY_ALIAS}:{PROXY_PORT}"

    def __init__(self, instance: str, config: EgressConfig, client: Callable[[], Any]) -> None:
        self._instance = instance
        self.config = config
        self._client = client
        self._locks: dict[str, asyncio.Lock] = {}

    # -- pure mapping ------------------------------------------------------------------

    def validate(self, policy: NetworkPolicy) -> None:
        if policy.via_proxy:
            raise PolicyNotEnforceable(
                "this docker instance runs its own egress proxy; policy.via_proxy must be unset"
            )
        if policy.allow_cidrs:
            raise PolicyNotEnforceable(
                "the egress proxy matches hosts; allow_cidrs is not enforced"
            )
        if policy.mode == NetMode.PACKAGE_MIRROR and not self.config.mirrors:
            raise PolicyNotEnforceable("package_mirror needs config 'egress.mirrors'")

    def sandbox_scope(self, spec: SandboxSpec) -> Scope | None:
        """The scope a sandbox joins; ``None`` for unproxied ``off`` and ``full``."""
        policy = spec.network
        if not proxied(policy):
            return None
        document: dict[str, Any] = {"mode": policy.mode.value, "allow": list(policy.allow_hosts)}
        if policy.gateway_hosts:
            document["gateway"] = list(policy.gateway_hosts)
        if policy.mode == NetMode.PACKAGE_MIRROR:
            document["mirrors"] = dict(self.config.mirrors)
        text = yaml.safe_dump(document, sort_keys=True)
        key = f"{self._instance}\n{spec.trial_id}\n{text}".encode()
        return Scope(hashlib.sha256(key).hexdigest()[:16], spec.trial_id, text)

    @staticmethod
    def network_name(scope_id: str) -> str:
        return f"spleef-egress-{scope_id}"

    @staticmethod
    def proxy_name(scope_id: str) -> str:
        return f"spleef-egress-{scope_id}-proxy"

    # -- lifecycle ---------------------------------------------------------------------

    @asynccontextmanager
    async def hold(self, scope_id: str, start: Scope | None = None) -> AsyncIterator[None]:
        """Serialise work on one scope, starting it first when ``start`` is given.

        On exit the scope is removed if none of its sandboxes is left: after the last
        destroy, after a failed create, or when its sandboxes were reaped behind our back.
        """
        lock = self._locks.setdefault(scope_id, asyncio.Lock())
        async with lock:
            try:
                if start is not None:
                    try:
                        await self._ensure(start)
                    except DockerError as exc:
                        detail = f"egress scope {scope_id} could not be started: {exc}"
                        if exc.status == 404 and "image" in str(exc.message).lower():
                            detail += (
                                "; build the egress proxy image from the repository root: "
                                f"docker build -t {self.config.image} "
                                "-f deploy/docker/egress.Dockerfile ."
                            )
                        raise SandboxCreateError(detail) from exc
                yield
            finally:
                if not await self._sandboxes(scope_id):
                    await self._teardown(scope_id)

    async def remove_unused_scopes(self) -> None:
        filters = {"label": [f"{OWNER_LABEL}={self._instance}"]}
        for network in await self._client().networks.list(filters=filters):
            scope_id = (network.get("Labels") or {}).get(SCOPE_LABEL)
            if scope_id:
                async with self.hold(scope_id):
                    pass

    async def _sandboxes(self, scope_id: str) -> list[Any]:
        labels = [f"spleef.provider={self._instance}", f"{SCOPE_LABEL}={scope_id}"]
        result: list[Any] = await self._client().containers.list(
            all=True, filters={"label": labels}
        )
        return result

    async def _ensure(self, scope: Scope) -> None:
        client = self._client()
        filters = {"label": [f"{OWNER_LABEL}={self._instance}", f"{SCOPE_LABEL}={scope.id}"]}
        if await client.networks.list(filters=filters):
            return  # network and proxy are created and removed together under this lock
        labels = {OWNER_LABEL: self._instance, SCOPE_LABEL: scope.id}
        network = await client.networks.create(
            {"Name": self.network_name(scope.id), "Internal": True, "Labels": labels}
        )
        proxy = await client.containers.create(
            {
                "Image": self.config.image,
                "Cmd": [
                    "--policy-inline",
                    scope.policy_yaml,
                    "--listen",
                    f"0.0.0.0:{PROXY_PORT}",
                    "--log-dir",
                    _PROXY_LOG_DIR,
                    "--trial-id",
                    scope.trial_id,
                ],
                "Labels": labels,
                "HostConfig": {
                    "NetworkMode": self.config.upstream_network,
                    "CapDrop": ["ALL"],
                    "SecurityOpt": ["no-new-privileges:true"],
                    "PidsLimit": _PROXY_PIDS,
                    "Memory": _PROXY_MEMORY,
                    "Init": True,
                },
            },
            name=self.proxy_name(scope.id),
        )
        await network.connect({"Container": proxy.id, "EndpointConfig": {"Aliases": [PROXY_ALIAS]}})
        await proxy.start()
        await self._wait_ready(scope.id, proxy)

    async def _wait_ready(self, scope_id: str, proxy: Any) -> None:
        seen: list[str] = []
        try:
            async with asyncio.timeout(self.config.ready_timeout_s):
                async for line in proxy.log(stdout=True, stderr=True, follow=True):
                    seen.append(line)
                    if _READY_LINE in line:
                        return
        except TimeoutError:
            pass
        raise SandboxCreateError(
            f"egress proxy of scope {scope_id} did not report ready: {''.join(seen)[-500:]!r}"
        )

    async def _teardown(self, scope_id: str) -> None:
        """Save the audit logs, then remove the proxy and the network; gone counts as done."""
        client = self._client()
        proxy = client.containers.container(self.proxy_name(scope_id))
        problems: list[str] = []
        try:
            archive = await proxy.get_archive(_PROXY_LOG_DIR)
            await asyncio.to_thread(_save_audit_logs, archive, self.config.log_dir / scope_id)
        except DockerError as exc:
            if exc.status != 404:
                problems.append(f"audit logs not saved: {exc}")
        try:
            await proxy.delete(force=True)
        except DockerError as exc:
            if exc.status != 404:
                problems.append(f"proxy not removed: {exc}")
        try:
            network = await client.networks.get(self.network_name(scope_id))
            await network.delete()
        except DockerError as exc:
            if exc.status != 404:
                problems.append(f"network not removed: {exc}")
        if problems:
            raise SpleefError(f"egress scope {scope_id} teardown: {'; '.join(problems)}")


def _save_audit_logs(archive: tarfile.TarFile, target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    with archive:
        for member in archive.getmembers():
            name = Path(member.name).name
            extracted = archive.extractfile(member) if member.isfile() else None
            if extracted is not None and name in _AUDIT_FILES:
                (target / name).write_bytes(extracted.read())
