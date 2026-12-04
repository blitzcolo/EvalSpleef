"""Docker CLI helpers, origin/probe scripts and spec builders for the egress topology tests.

Loaded by ``conftest.py`` by file path: with pytest's importlib import mode this directory is
not a package, so a plain sibling import is not available.
"""

from __future__ import annotations

import json
import queue
import shutil
import subprocess
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from evalspleef_sbx_docker.egress import OWNER_LABEL, SCOPE_LABEL, ManagedEgress

from evalspleef.spi.caps import Arch, NetMode, OSFamily
from evalspleef.spi.sandbox import NetworkPolicy, Resources, Sandbox, SandboxSpec, TemplateRef

PREFIX = "spleef-egresslane"
LABEL = f"{PREFIX}=1"
BASE_IMAGE = "python:3.12-slim"
PROXY_IMAGE = f"{PREFIX}-proxy:test"
SANDBOX_IMAGE = f"{PREFIX}-sandbox:test"
PROXY_ALIAS = "egress-proxy"
PROXY_PORT = 3128
DOCS_MARKER = "docs-test-marker"
BLOCKED_MARKER = "blocked-test-marker"
TLS_MARKER = "tls-test-marker"
MIRROR_MARKER = "mirror-test-marker"
GATEWAY_MARKER = "gateway-test-marker"
GATEWAY_URL = "http://gateway.test:80"
MIRROR_URL = "http://pypi-mirror.test"
#: The managed provider instance; its egress objects carry ``OWNER_LABEL=<INSTANCE>``.
INSTANCE = f"egresslane-{uuid.uuid4().hex[:8]}"
ROOT = Path(__file__).resolve().parents[2]

# Serves the marker on "/" and the marker plus the request path elsewhere, so a rewritten
# mirror request shows which path arrived. With TLS_CERT/TLS_KEY it serves HTTPS on 443.
ORIGIN_SERVER = """
import http.server, os, ssl, sys
marker = sys.argv[1]
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = (marker if self.path == "/" else marker + self.path).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
if os.environ.get("TLS_CERT"):
    for name in ("TLS_CERT", "TLS_KEY"):
        with open(f"/tmp/{name}.pem", "w") as handle:
            handle.write(os.environ[name])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/tmp/TLS_CERT.pem", "/tmp/TLS_KEY.pem")
    server = http.server.ThreadingHTTPServer(("0.0.0.0", 443), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
else:
    server = http.server.ThreadingHTTPServer(("0.0.0.0", 80), Handler)
print("origin-ready", flush=True)
server.serve_forever()
"""

SANDBOX_DOCKERFILE = f"""\
FROM {BASE_IMAGE}
RUN useradd --create-home --uid 1000 --shell /bin/sh agent \
 && mkdir -p /workspace && chown -R agent:agent /workspace /home/agent
USER agent
"""

# Probe scripts run inside the sandbox; each prints one JSON object.
PROBES = {
    # GET through the proxy the environment names (urllib honours HTTP(S)_PROXY).
    "http_get": """
import json, ssl, sys, urllib.error, urllib.request
context = ssl.create_default_context(cadata=sys.argv[2]) if len(sys.argv) > 2 else None
try:
    response = urllib.request.urlopen(sys.argv[1], timeout=10, context=context)
    out = {"status": response.status, "body": response.read().decode()}
except urllib.error.HTTPError as exc:
    out = {"status": exc.code, "body": exc.read().decode()}
except Exception as exc:
    out = {"status": None, "error": repr(exc)}
print(json.dumps(out))
""",
    # GET by name with the proxy variables ignored.
    "direct_get": """
import json, sys, urllib.request
try:
    response = urllib.request.build_opener(urllib.request.ProxyHandler({})).open(sys.argv[1], timeout=5)
    out = {"status": response.status}
except Exception as exc:
    out = {"status": None, "error": repr(exc)}
print(json.dumps(out))
""",
    "raw_connect": """
import json, socket, sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=3).close()
    out = {"connected": True}
except OSError as exc:
    out = {"connected": False, "errno": exc.errno, "error": repr(exc)}
print(json.dumps(out))
""",
    # CONNECT proxy:port target:target_port, then a plain GET through the tunnel when allowed.
    "connect_tunnel": """
import json, socket, sys
proxy, port, target, target_port = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
sock = socket.create_connection((proxy, port), timeout=10)
sock.sendall(f"CONNECT {target}:{target_port} HTTP/1.1\\r\\nHost: {target}:{target_port}\\r\\n\\r\\n".encode())
head = b""
while b"\\r\\n\\r\\n" not in head:
    head += sock.recv(4096)
status = head.split(b" ")[1].decode()
body = b""
if status == "200" and target_port == "80":
    sock.sendall(f"GET / HTTP/1.0\\r\\nHost: {target}\\r\\n\\r\\n".encode())
    while chunk := sock.recv(4096):
        body += chunk
print(json.dumps({"status": status, "body": body.decode()}))
""",
}


def docker(*args: str, check: bool = True, timeout: float = 120) -> str:
    result = subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed: {result.stderr.strip()[:500]}")
    return result.stdout


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        result = subprocess.run(["docker", "info"], capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def wait_for_log(container: str, needle: str, timeout_s: float = 60) -> None:
    """Block until ``needle`` shows up in the container log; no sleeping, bounded wait."""
    process = subprocess.Popen(
        ["docker", "logs", "--follow", container],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    lines: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        assert process.stdout is not None
        for line in process.stdout:
            lines.put(line)
        lines.put(None)

    reader = threading.Thread(target=pump, daemon=True)
    reader.start()
    seen: list[str] = []
    try:
        while True:
            try:
                line = lines.get(timeout=timeout_s)
            except queue.Empty:
                raise TimeoutError(f"{container}: no {needle!r} in log: {seen}") from None
            if line is None:
                raise RuntimeError(f"{container} exited before {needle!r}: {seen}")
            seen.append(line)
            if needle in line:
                return
    finally:
        process.kill()
        process.wait()
        reader.join(timeout=10)  # the killed process closed the pipe, so the pump ends
        assert process.stdout is not None
        process.stdout.close()


def container_ip(container: str, network: str) -> str:
    template = '{{(index .NetworkSettings.Networks "' + network + '").IPAddress}}'
    return docker("inspect", "-f", template, container).strip()


@dataclass(frozen=True)
class Topology:
    internal_net: str
    origin_net: str
    proxy: str
    proxy_via: str
    origin_ip: str  # docs.test on the origin network
    origin_bridge_ip: str  # docs.test on the default bridge, a path that skips the proxy
    proxy_image_built: bool
    tls_ca: str  # PEM of the self-signed tls.test certificate
    egress_log_dir: Path  # where the managed provider saves each scope's audit logs
    docs_marker: str = DOCS_MARKER
    blocked_marker: str = BLOCKED_MARKER

    def proxy_url_log(self) -> list[dict[str, Any]]:
        return url_log(self.proxy, "/tmp/url.jsonl")


def url_log(container: str, path: str) -> list[dict[str, Any]]:
    text = docker("exec", container, "cat", path, check=False)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def egress_objects() -> tuple[list[str], list[str]]:
    """Networks and containers (any state) the managed provider created and still owns."""
    owner = f"label={OWNER_LABEL}={INSTANCE}"
    networks = docker("network", "ls", "-q", "--filter", owner).split()
    containers = docker("ps", "-aq", "--filter", owner).split()
    return networks, containers


def scope_of(sandbox: Sandbox) -> str:
    template = '{{index .Config.Labels "' + SCOPE_LABEL + '"}}'
    return docker("inspect", "-f", template, sandbox.id).strip()


def managed_url_log(scope: str) -> list[dict[str, Any]]:
    """The live ``url.jsonl`` of a managed scope's proxy."""
    return url_log(ManagedEgress.proxy_name(scope), "/var/log/evalspleef/url.jsonl")


def try_build_proxy_image() -> bool:
    result = subprocess.run(
        [
            "docker", "build", "--label", LABEL, "-t", PROXY_IMAGE,
            "-f", str(ROOT / "deploy/docker/egress.Dockerfile"), str(ROOT),
        ],
        capture_output=True, text=True, timeout=600, check=False,
    )  # fmt: skip
    return result.returncode == 0


def remove_lane_objects() -> None:
    for label in (LABEL, f"{OWNER_LABEL}={INSTANCE}"):
        containers = docker("ps", "-aq", "--filter", f"label={label}", check=False).split()
        if containers:
            docker("rm", "-f", *containers, check=False)
    for label in (LABEL, f"{OWNER_LABEL}={INSTANCE}"):
        networks = docker("network", "ls", "-q", "--filter", f"label={label}", check=False)
        if networks.split():
            docker("network", "rm", *networks.split(), check=False)
    for image in (PROXY_IMAGE, SANDBOX_IMAGE):
        docker("rmi", "-f", image, check=False)


def self_signed(workdir: Path, host: str) -> tuple[str, str]:
    cert, key = workdir / "tls-cert.pem", workdir / "tls-key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", f"/CN={host}", "-addext", f"subjectAltName=DNS:{host}",
            "-keyout", str(key), "-out", str(cert),
        ],
        capture_output=True, timeout=60, check=True,
    )  # fmt: skip
    return cert.read_text(encoding="utf-8"), key.read_text(encoding="utf-8")


def skip_native(_directory: str, names: list[str]) -> list[str]:
    return [name for name in names if name.endswith((".so", ".pyc")) or name == "__pycache__"]


def sandbox_spec(
    mode: NetMode,
    *,
    via_proxy: str | None = None,
    allow_hosts: tuple[str, ...] = (),
    trial: str | None = None,
) -> SandboxSpec:
    trial = trial or f"egress-{uuid.uuid4().hex[:8]}"
    return SandboxSpec(
        trial_id=trial,
        lease_id=f"lease-{uuid.uuid4().hex[:8]}",
        role="agent",
        os=OSFamily.LINUX,
        arch=Arch.ARM64,
        template=TemplateRef(kind="oci", ref=SANDBOX_IMAGE, digest="sha256:" + "0" * 64),
        resources=Resources(cpus=1, memory_mb=256, disk_mb=256),
        network=NetworkPolicy(mode=mode, allow_hosts=allow_hosts, via_proxy=via_proxy),
        max_lifetime_s=600,
        labels={PREFIX: "1", "trial": trial},
    )
