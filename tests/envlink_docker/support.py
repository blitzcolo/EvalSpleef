"""Docker objects, the env box and SDK probes for the envlink fault-injection suite.

Loaded by ``conftest.py`` by file path (importlib collection gives no sibling imports). Every
container, network and image carries ``LABEL``; ``remove_lane_objects`` removes them all.
"""

from __future__ import annotations

import asyncio
import os
import shlex
import ssl
import subprocess
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from evalspleef.envlink import ClientConfig
from evalspleef.envlink.frames import decode
from evalspleef.envlink.inbox import Control, Inbox, Item
from evalspleef.envlink.receiver import Receiver
from evalspleef.envlink.tokens import client_claims, env_claims, load_private_key, sign

LABEL = "spleef.qa=envlink-faults"
PREFIX = "envlink-faults"
ENV_IMAGE = f"{PREFIX}/env:test"
RELAY_IMAGE = f"{PREFIX}/relay:test"
BASE_IMAGE = "debian:bookworm-slim"
ROOT = Path(__file__).resolve().parents[2]
STATE = "/var/lib/envlink/state"
AGENT_LOG = "/var/log/env-agent.log"
AGENT_PID = "/run/env-agent.pid"
RUN_AS = "agent"

ENV_DOCKERFILE = f"""\
FROM {BASE_IMAGE}
RUN apt-get update \\
 && apt-get install -y --no-install-recommends iproute2 iptables procps coreutils \\
 && rm -rf /var/lib/apt/lists/* \\
 && useradd -u 10001 -m {RUN_AS} && mkdir -p /work && chown {RUN_AS} /work
"""


def docker(*args: str, timeout: float = 120, check: bool = True) -> str:
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )
    if check and result.returncode != 0:
        raise AssertionError(f"docker {' '.join(args[:3])}: {result.stderr.strip()[-2000:]}")
    return result.stdout


def remove_lane_objects() -> None:
    for kind, flag in (("container", "-a"), ("network", "")):
        ids = docker(kind, "ls", *([flag] if flag else []), "-q", "--filter", f"label={LABEL}")
        if ids.split():
            docker(kind, "rm", *(["-f"] if kind == "container" else []), *ids.split())


def off[T](fn: Callable[..., T], *args: object) -> asyncio.Future[T]:
    """Run a blocking Docker step without stalling the SDK's event loop."""
    return asyncio.ensure_future(asyncio.to_thread(fn, *args))


@dataclass
class Pki:
    dir: Path

    def signing_key(self) -> str:
        return (self.dir / "token-k1.key").read_text(encoding="ascii")

    def env_token(self, env_id: str) -> str:
        claims = env_claims(kid="k1", env_id=env_id, iat=int(time.time()), lifetime_s=7200)
        return sign(claims, load_private_key(self.signing_key()))

    def client_token(self) -> str:
        claims = client_claims(kid="k1", env_ids=["*"], iat=int(time.time()), lifetime_s=7200)
        return sign(claims, load_private_key(self.signing_key()))


@dataclass
class Relay:
    """The Go relay in a container on a fixed host port; kill and start keep the port."""

    port: int
    pki: Pki
    name: str = ""

    def start(self) -> None:
        self.name = f"{PREFIX}-relay-{self.port}"
        docker(
            "run", "-d", "--name", self.name, "--label", LABEL, "-p", f"{self.port}:8443",
            "-v", f"{self.pki.dir}:/pki:ro", RELAY_IMAGE, "-listen", ":8443",
            "-cert", "/pki/relay.pem", "-key", "/pki/relay-key.pem",
            "-verify-keys", "k1=/pki/token-k1.pub",
        )  # fmt: skip
        context = ssl.create_default_context(cafile=str(self.pki.dir / "ca.pem"))
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                url = f"https://127.0.0.1:{self.port}/healthz"
                with urllib.request.urlopen(url, context=context, timeout=2) as response:
                    if response.status == 200:
                        return
            except OSError:
                time.sleep(0.1)
        pytest.fail(f"relay {self.name} never became healthy: {self.logs()}")

    def kill(self) -> None:
        docker("rm", "-f", self.name)

    def partition(self, cut: bool) -> None:
        """Drop every packet to and from the relay port inside the relay's network namespace.

        Both peers lose the relay at the same instant, with no RST. A throwaway container with
        ``NET_ADMIN`` joins the namespace to edit its rules; the relay image has no iptables.
        """
        op = "-A" if cut else "-D"
        script = (
            f"iptables {op} INPUT -p tcp --dport 8443 -j DROP && "
            f"iptables {op} OUTPUT -p tcp --sport 8443 -j DROP"
        )
        docker(
            "run", "--rm", "--label", LABEL, "--net", f"container:{self.name}",
            "--cap-add", "NET_ADMIN", ENV_IMAGE, "sh", "-c", script,
        )  # fmt: skip

    def running(self) -> bool:
        out = docker("ps", "-q", "--filter", f"name=^{self.name}$", check=False)
        return bool(out.strip())

    def logs(self) -> str:
        result = subprocess.run(
            ["docker", "logs", self.name], capture_output=True, text=True, timeout=30, check=False
        )
        return (result.stdout + result.stderr)[-4000:]


@dataclass
class EnvBox:
    """One environment container: env-agent runs in it as root, commands as uid 10001."""

    name: str
    env_id: str
    relay_port: int
    agent_bin: Path
    token_dir: Path
    pki: Pki
    extra_run: tuple[str, ...] = field(default_factory=tuple)

    def create(self) -> None:
        self.token_dir.mkdir(parents=True, exist_ok=True)
        token = self.token_dir / "token"
        token.write_text(self.pki.env_token(self.env_id), encoding="ascii")
        token.chmod(0o644)
        docker(
            "run", "-d", "--init", "--name", self.name, "--label", LABEL,
            "--cap-add", "NET_ADMIN", *self.extra_run,
            "-v", f"{self.agent_bin}:/opt/envlink/env-agent:ro",
            "-v", f"{self.token_dir}:/run/envlink-token:ro",
            "-v", f"{self.pki.dir / 'ca.pem'}:/run/envlink-ca.pem:ro",
            ENV_IMAGE, "sleep", "infinity",
        )  # fmt: skip

    def start_agent(self) -> None:
        settings = {
            "ENVLINK_ENV_ID": self.env_id,
            "ENVLINK_RELAYS": f"wss://host.docker.internal:{self.relay_port}",
            "ENVLINK_CA_FILE": "/run/envlink-ca.pem",
            "ENVLINK_TOKEN_FILE": "/run/envlink-token/token",
            "ENVLINK_STATE_DIR": STATE,
            "ENVLINK_RUN_AS": RUN_AS,
        }
        env_args = [arg for key, value in settings.items() for arg in ("-e", f"{key}={value}")]
        script = f"echo $$ > {AGENT_PID}; exec /opt/envlink/env-agent >>{AGENT_LOG} 2>&1"
        self.sh(f"rm -f {AGENT_PID}")
        docker("exec", "-d", *env_args, self.name, "sh", "-c", script)
        self.wait(f"[ -s {AGENT_PID} ] && kill -0 $(cat {AGENT_PID})", 10, "env-agent start")

    def kill_agent(self) -> None:
        """SIGKILL env-agent itself by pid; its shims (same executable) keep running."""
        self.sh(f"kill -9 $(cat {AGENT_PID}) && rm -f {AGENT_PID}")

    def sh(self, script: str, timeout: float = 60) -> str:
        result = subprocess.run(
            ["docker", "exec", self.name, "sh", "-c", script],
            capture_output=True, text=True, timeout=timeout, check=False,
        )  # fmt: skip
        assert result.returncode == 0, f"{script!r}: {result.stderr.strip()[-1500:]}"
        return result.stdout

    def wait(self, condition: str, timeout: float, what: str) -> None:
        """Block until ``condition`` (a shell test) holds in the container, or fail."""
        try:
            self.sh(f"until {condition}; do sleep 0.05; done", timeout=timeout)
        except subprocess.TimeoutExpired:
            pytest.fail(f"{what}: not within {timeout}s; agent log:\n{self.agent_log()}")

    def agent_log(self) -> str:
        result = subprocess.run(
            ["docker", "exec", self.name, "tail", "-n", "40", AGENT_LOG],
            capture_output=True, text=True, timeout=30, check=False,
        )  # fmt: skip
        return result.stdout + result.stderr

    def count(self, rid: str) -> int:
        """How many times the command of ``rid`` ran (each run appends one line)."""
        return int(self.sh(f"cat /work/{rid}.count 2>/dev/null | wc -l").strip())

    def relay_ip(self) -> str:
        return self.sh("getent ahostsv4 host.docker.internal | head -n1").split()[0]

    def remove(self) -> None:
        docker("rm", "-f", self.name, check=False)


def counted(rid: str, body: str) -> str:
    """A shell command that records each execution of ``rid`` before running ``body``."""
    return f"echo ran >> /work/{shlex.quote(rid)}.count; {body}"


def client_config(pki: Pki, port: int, env_id: str, session_id: str) -> ClientConfig:
    return ClientConfig(
        env_id=env_id,
        session_id=session_id,
        token=pki.client_token(),
        relays=(f"wss://127.0.0.1:{port}",),
        ca_files=(str(pki.dir / "ca.pem"),),
        attach_timeout_s=120,
    )


class PumpGate:
    """Holds the client's inbound pump once ``threshold`` data bytes of ``rid`` arrived.

    The relay can then be killed while a transfer is provably in flight; ``release`` lets the
    pump continue, after which it sees the path go down.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rid: str, threshold: int) -> None:
        self.reached = asyncio.Event()
        self.release = asyncio.Event()
        self.received = 0
        original = Receiver.route

        async def route(receiver: Receiver, payload: bytes) -> object:
            answer = await original(receiver, payload)
            frame = decode(payload)
            if frame.header.get("t") == "data" and frame.header.get("rid") == rid:
                self.received += len(frame.payload)
                if self.received >= threshold and not self.release.is_set():
                    self.reached.set()
                    await self.release.wait()
            return answer

        monkeypatch.setattr(Receiver, "route", route)


class InboxTap:
    """Records every control answer the SDK delivers to a request's inbox."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.controls: list[dict[str, object]] = []
        original = Inbox.put

        def put(inbox: Inbox, item: Item) -> None:
            if isinstance(item, Control):
                self.controls.append(dict(item.header))
            original(inbox, item)

        monkeypatch.setattr(Inbox, "put", put)

    def of(self, rid: str, kind: str, **match: object) -> list[dict[str, object]]:
        return [
            c
            for c in self.controls
            if c.get("rid") == rid
            and c.get("k") == kind
            and all(c.get(k) == v for k, v in match.items())
        ]


def agent_binary_override() -> Path | None:
    """``SPLEEF_ENVLINK_AGENT_BIN``: a prebuilt linux env-agent instead of building one."""
    value = os.environ.get("SPLEEF_ENVLINK_AGENT_BIN")
    return Path(value).resolve() if value else None
