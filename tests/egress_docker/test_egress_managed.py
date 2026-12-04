"""M1-M6: with no pre-built network (``egress``), the Docker adapter creates the internal
network and the egress proxy per trial scope, enforces the policy's own allowlist (HTTP,
HTTPS CONNECT, package-mirror rewriting) and removes both when the scope's last sandbox goes."""

from __future__ import annotations

import json
from typing import Any

from evalspleef_sbx_docker.egress import PROXY_ALIAS, PROXY_PORT

from evalspleef.control.leases import LeaseRequest
from evalspleef.spi.caps import Arch, Isolation, NetMode, OSFamily, RuntimeRequirements
from evalspleef.spi.sandbox import TemplateRef

NO_ROUTE = {101, 113}
DOCS = ("docs.test", "tls.test")
PROXY = (PROXY_ALIAS, str(PROXY_PORT))


async def test_m1_docs_whitelist_without_a_prebuilt_network(
    make_managed: Any, topology: Any, probe: Any, lane: Any
) -> None:
    assert lane.egress_objects() == ([], [])
    sandbox = await make_managed(lane.sandbox_spec(NetMode.DOCS_WHITELIST, allow_hosts=DOCS))
    networks, containers = lane.egress_objects()
    assert len(networks) == 1 and len(containers) == 1, (networks, containers)

    allowed = await probe(sandbox, "http_get", "http://docs.test/")
    assert (allowed["status"], allowed["body"]) == (200, topology.docs_marker), allowed

    denied = await probe(sandbox, "http_get", "http://blocked.test/")
    assert denied["status"] == 403, denied
    log = lane.managed_url_log(lane.scope_of(sandbox))
    lines = [row for row in log if row["host"] == "blocked.test"]
    assert lines and lines[-1]["status"] == 403, log
    assert lines[-1]["blocked_reason"] == json.loads(denied["body"])["blocked_reason"]
    assert lines[-1]["trial_id"] == sandbox.spec.trial_id

    for target in (topology.origin_ip, topology.origin_bridge_ip):
        direct = await probe(sandbox, "raw_connect", target, "80")
        assert direct["connected"] is False and direct["errno"] in NO_ROUTE, direct
    assert (await probe(sandbox, "direct_get", "http://docs.test/"))["status"] is None


async def test_m2_https_connect_is_tunnelled_or_refused_with_an_audit_line(
    make_managed: Any, topology: Any, probe: Any, lane: Any
) -> None:
    sandbox = await make_managed(lane.sandbox_spec(NetMode.DOCS_WHITELIST, allow_hosts=DOCS))
    tls = await probe(sandbox, "http_get", "https://tls.test/", topology.tls_ca)
    assert (tls["status"], tls["body"]) == (200, lane.tls_marker), tls

    refused = await probe(sandbox, "connect_tunnel", *PROXY, "blocked.test", "443")
    assert refused["status"] == "403", refused
    log = lane.managed_url_log(lane.scope_of(sandbox))
    audit = [row for row in log if row["method"] == "CONNECT"]
    assert [(row["host"], row["status"]) for row in audit] == [
        ("tls.test", 200),
        ("blocked.test", 403),
    ], log
    assert audit[-1]["blocked_reason"] == "host_not_allowed"


async def test_m3_package_mirror_rewrites_registry_requests(
    make_managed: Any, probe: Any, lane: Any
) -> None:
    sandbox = await make_managed(lane.sandbox_spec(NetMode.PACKAGE_MIRROR))
    mirrored = await probe(sandbox, "http_get", "http://pypi.org/simple/requests/")
    assert mirrored["status"] == 200, mirrored
    assert mirrored["body"] == f"{lane.mirror_marker}/simple/requests/"

    tunnel = await probe(sandbox, "connect_tunnel", *PROXY, "pypi.org", "443")
    assert tunnel["status"] == "403", tunnel
    log = lane.managed_url_log(lane.scope_of(sandbox))
    assert log[-1]["blocked_reason"] == "mirror_connect_not_supported", log


async def test_m4_scope_is_shared_and_removed_with_its_last_sandbox(
    managed_provider: Any, topology: Any, lane: Any
) -> None:
    spec = lane.sandbox_spec(NetMode.DOCS_WHITELIST, allow_hosts=DOCS, trial="egress-shared")
    first = await managed_provider.create(spec)
    second = await managed_provider.create(spec)
    scope = lane.scope_of(first)
    assert scope == lane.scope_of(second)
    assert [len(objects) for objects in lane.egress_objects()] == [1, 1]

    await first.destroy()
    assert [len(objects) for objects in lane.egress_objects()] == [1, 1], "removed while in use"
    await second.destroy()
    assert lane.egress_objects() == ([], []), "network or proxy left after the last sandbox"
    saved = (topology.egress_log_dir / scope / "url.jsonl").read_text(encoding="utf-8")
    assert saved == "", "no request was made, yet the saved audit log has lines"


async def test_m5_reap_removes_a_scope_whose_sandbox_vanished(
    managed_provider: Any, lane: Any
) -> None:
    sandbox = await managed_provider.create(
        lane.sandbox_spec(NetMode.DOCS_WHITELIST, allow_hosts=DOCS)
    )
    await managed_provider.lose(sandbox.id)
    assert [len(objects) for objects in lane.egress_objects()] == [1, 1]
    await managed_provider.reap({"spleef.provider": lane.instance}, older_than_s=10**6)
    assert lane.egress_objects() == ([], [])
    await sandbox.destroy()


async def test_m6_control_plane_adds_the_gateway_for_in_sandbox_shells(
    lease_manager: Any, probe: Any, lane: Any
) -> None:
    requirements = RuntimeRequirements(
        os=OSFamily.LINUX,
        arch=frozenset({Arch.ARM64}),
        min_isolation=Isolation.L1,
        network=NetMode.DOCS_WHITELIST,
        allow_hosts=("docs.test",),
        cpus=1,
        memory_mb=256,
        disk_mb=256,
        max_lifetime_s=600,
        execution_mode="in-sandbox",
    )
    request = LeaseRequest(
        batch_id="egress-batch",
        trial_id="egress-gateway",
        role="agent",
        instance=lane.instance,
        requirements=requirements,
        template=TemplateRef(kind="oci", ref=lane.sandbox_image, digest="sha256:" + "0" * 64),
    )
    async with lease_manager.lease(request) as leased:
        gateway = await probe(leased.sandbox, "http_get", "http://gateway.test/")
        assert (gateway["status"], gateway["body"]) == (200, lane.gateway_marker), gateway
        off_list = await probe(leased.sandbox, "http_get", "http://blocked.test/")
        assert off_list["status"] == 403, off_list
    assert lane.egress_objects() == ([], [])
