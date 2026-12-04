"""Isolation profile (FR-SBX-11) and Linux probe set for the Docker provider.

The profile is defined here in code because that is what ``isolation_profile()``
must return; ``isolation_profile.yaml`` in this directory carries the same
content for the isolation audit and is checked against this definition by the
tests. ``probes/linux.sh`` is the preflight probe set for Linux containers
(PRD appendix D.2, TECH-DESIGN section 7.7): the control plane feeds it to the
sandbox over stdin and records the per-check results.
"""

from __future__ import annotations

from functools import lru_cache
from importlib import resources

from evalspleef.spi.caps import Isolation
from evalspleef.spi.isolation import InvariantEntry, IsolationProfile

_PROBE_PACKAGE = "evalspleef_sbx_docker"
_LINUX_PROBE_RESOURCE = "probes/linux.sh"


def _entries() -> dict[str, InvariantEntry]:
    return {
        "I1": InvariantEntry(
            how="every trial gets a fresh container from an immutable image and the "
            "container is destroyed after the trial; the lease id is recorded as a label",
            probe="$ test $(( $(date +%s) - $(stat -c %Y /proc/1) )) -lt 900",
        ),
        "I2": InvariantEntry(
            how="containers are created with a read-only root filesystem; the only "
            "writable paths are tmpfs mounts (/tmp, the agent home, /workspace and the "
            "paths the spec declares in writable_paths)",
            probe="$ ! touch /.spleef-probe 2>/dev/null",
        ),
        "I3": InvariantEntry(
            how="/tmp, the agent home, /workspace and declared writable paths are per-trial "
            "tmpfs mounts; no "
            "host directory is ever bind-mounted into the container",
            probe='$ awk \'$2 == "/tmp" { t = $3 } END { exit t != "tmpfs" }\' /proc/mounts',
        ),
        "I4": InvariantEntry(
            how="every container gets a private network namespace; NetMode.OFF maps "
            "to the Docker 'none' network so there is no external egress; proxied modes "
            "join an internal network whose only other member is the egress proxy",
            probe="$ test ! -e /sys/class/net/docker0",
        ),
        "I5": InvariantEntry(
            how="no host bind mounts, no Docker socket, --cap-drop ALL and "
            "no-new-privileges on every container",
            probe="$ test ! -S /var/run/docker.sock && test ! -S /run/docker.sock && ! grep -Eq '^CapEff:[[:space:]]*0*[13]?f{9,}' /proc/self/status",
        ),
        "I6": InvariantEntry(
            how="containers run as the non-root run_as_user; task images must not "
            "ship sudo (the conformance test image installs none)",
            probe='$ test "$(id -u)" != 0 && ! sudo -n true 2>/dev/null',
        ),
        "I7": InvariantEntry(
            how="cpu (nano_cpus), memory (memory + equal memory_swap) and pids "
            "(pids_limit) are enforced through cgroup v2",
            probe='$ test "$(cat /sys/fs/cgroup/memory.max)" != max && test "$(cat /sys/fs/cgroup/pids.max)" != max',
        ),
        "I8": InvariantEntry(
            how="the provider injects no evaluation identity: no task, batch or model "
            "variables enter the container environment and the hostname is the "
            "neutral container id",
            probe="$ ! env | grep -Eq '^[A-Z_]*(TASK|BATCH|MODEL|EVAL)[A-Z_]*='",
        ),
        "I9": InvariantEntry(
            how="images are referenced by digest in TemplateRef and pulled by digest "
            "when not present locally; the only credential allowed in a sandbox is "
            "the per-trial gateway key, which the provider never injects",
            probe="$ ! env | grep -Eiq '^[a-z_]*(api_key|secret|token|password)[a-z_]*='",
        ),
        "I10": InvariantEntry(
            how="verifier and judge roles are separate SandboxSpec roles scheduled to "
            "their own containers and leases; the provider never mixes them",
            probe="verifier_lease_id != agent_lease_id for a trial",
        ),
        "I11": InvariantEntry(
            how="download sanitises the artifact stream: symlinks that resolve "
            "outside the export root, special files and setuid bits are rejected, "
            "sizes are capped",
            probe="downloading a symlink pointing at /etc/passwd raises TransferError",
        ),
        "I12": InvariantEntry(
            how="hidden tests never enter agent-side images; hash locks live in the "
            "task pack, which the provider does not touch; upload(read_only=True) "
            "unpacks a tree as root without group/other write bits",
            probe="tests.sha256 manifest matches the verifier-side files",
        ),
        "I13": InvariantEntry(
            how="the provider creates a fresh container per trial so no state can "
            "carry over; canary token placement is a runner/control-plane concern",
            probe="cross-trial canary scan reports zero critical hits",
        ),
        "I14": InvariantEntry(
            how="containers are destroyed at trial end and never returned to a pool; "
            "orphans are reclaimed by label through reap() and the TTL sweep",
            probe="list(labels) is empty after destroy; spleef.expires_at bounds "
            "the container lifetime",
        ),
        "I15": InvariantEntry(
            how="judge contexts run in their own trial-scoped container like any other role",
            probe="judge session is unique per trial",
        ),
        "I16": InvariantEntry(
            how="docs_whitelist/package_mirror run through the logging egress proxy: with "
            "config 'egress' the provider creates an internal network and a proxy per trial "
            "with the policy's allowlist (the control plane adds the gateway host for "
            "in-sandbox shells) and removes both after the trial's last sandbox, saving "
            "url.jsonl/dns.jsonl outside the sandbox; with an operator 'egress_network' the "
            "policy must carry via_proxy; full networking stays platform-logged",
            probe="the egress proxy's url.jsonl has one line per request, CONNECT included; "
            "a direct connection from a proxied sandbox has no route",
        ),
    }


def isolation_profile(declared: Isolation = Isolation.L1) -> IsolationProfile:
    """The I1-I16 profile for this adapter, with ``declared`` as the isolation level."""
    return IsolationProfile(provider="docker", declared_isolation=declared, invariants=_entries())


@lru_cache(maxsize=1)
def linux_probe_script() -> str:
    """The Linux preflight probe script (PRD appendix D.2), delivered over exec stdin."""
    resource = resources.files(_PROBE_PACKAGE).joinpath(_LINUX_PROBE_RESOURCE)
    return resource.read_text(encoding="utf-8")
