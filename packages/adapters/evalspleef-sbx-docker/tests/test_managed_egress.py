"""Managed egress mapping of the Docker provider: capabilities, validation, scopes (no daemon)."""

from __future__ import annotations

from dataclasses import replace

import pytest
import yaml
from evalspleef_sbx_docker.egress import SCOPE_LABEL
from evalspleef_sbx_docker.provider import DockerProvider

from evalspleef.spi.caps import Arch, NetMode, OSFamily
from evalspleef.spi.errors import PolicyNotEnforceable, SpleefError
from evalspleef.spi.sandbox import NetworkPolicy, Resources, SandboxSpec, TemplateRef

_EGRESS = {"image": "spleef-egress:test", "log_dir": "/var/lib/spleef/egress"}


class _Secrets:
    def resolve(self, ref: str) -> str:
        raise RuntimeError(ref)


def _provider(**egress: object) -> DockerProvider:
    return DockerProvider("managed", {"egress": {**_EGRESS, **egress}}, _Secrets())


def _spec(policy: NetworkPolicy, trial: str = "trial-1") -> SandboxSpec:
    return SandboxSpec(
        trial_id=trial,
        lease_id=f"lease-{trial}",
        role="agent",
        os=OSFamily.LINUX,
        arch=Arch.ARM64,
        template=TemplateRef(kind="oci", ref="example:latest", digest="sha256:" + "0" * 64),
        resources=Resources(cpus=1, memory_mb=256, disk_mb=256),
        network=policy,
        max_lifetime_s=600,
    )


_DOCS = NetworkPolicy(mode=NetMode.DOCS_WHITELIST, allow_hosts=("docs.test",))


def test_managed_egress_offers_mirror_mode_only_with_mirrors() -> None:
    plain, mirrored = _provider(), _provider(mirrors={"pip": "http://pypi-mirror.test"})
    assert NetMode.DOCS_WHITELIST in plain.capabilities().net_modes
    assert NetMode.PACKAGE_MIRROR not in plain.capabilities().net_modes
    assert NetMode.PACKAGE_MIRROR in mirrored.capabilities().net_modes
    assert "hostname" in plain.capabilities().allowlist_kinds
    with pytest.raises(PolicyNotEnforceable):
        plain._validate_spec(_spec(NetworkPolicy(mode=NetMode.PACKAGE_MIRROR)))


@pytest.mark.parametrize(
    "policy",
    [replace(_DOCS, via_proxy="elsewhere:3128"), replace(_DOCS, allow_cidrs=("10.0.0.0/8",))],
)
def test_managed_egress_rejects_what_its_proxy_cannot_enforce(policy: NetworkPolicy) -> None:
    with pytest.raises(PolicyNotEnforceable):
        _provider()._validate_spec(_spec(policy))


def test_one_egress_source_per_instance() -> None:
    with pytest.raises(SpleefError):
        DockerProvider("both", {"egress": _EGRESS, "egress_network": "internal"}, _Secrets())


def test_proxied_sandbox_joins_its_trial_scope_network_and_proxy() -> None:
    provider = _provider()
    config = provider._container_config(
        _spec(_DOCS), "example:latest", provider._labels(_spec(_DOCS))
    )
    scope = config["Labels"][SCOPE_LABEL]
    assert config["HostConfig"]["NetworkMode"] == f"spleef-egress-{scope}"
    assert "HTTPS_PROXY=http://egress-proxy:3128" in config["Env"]

    same = provider._labels(_spec(_DOCS))[SCOPE_LABEL]
    other_trial = provider._labels(_spec(_DOCS, trial="trial-2"))[SCOPE_LABEL]
    other_policy = provider._labels(_spec(replace(_DOCS, allow_hosts=("x.test",))))[SCOPE_LABEL]
    assert same == scope
    assert len({scope, other_trial, other_policy}) == 3


@pytest.mark.parametrize("mode", [NetMode.OFF, NetMode.FULL])
def test_off_and_full_sandboxes_join_no_scope(mode: NetMode) -> None:
    provider = _provider()
    assert SCOPE_LABEL not in provider._labels(_spec(NetworkPolicy(mode=mode)))


def test_gateway_only_off_sandbox_gets_a_scoped_proxy_and_gateway_policy() -> None:
    provider = _provider()
    policy = NetworkPolicy(mode=NetMode.OFF, gateway_hosts=("gw.example",))
    spec = _spec(policy)
    config = provider._container_config(spec, "example:latest", provider._labels(spec))
    scope = config["Labels"][SCOPE_LABEL]
    assert config["HostConfig"]["NetworkMode"] == f"spleef-egress-{scope}"
    assert "HTTPS_PROXY=http://egress-proxy:3128" in config["Env"]

    scope_obj = provider._egress.sandbox_scope(spec)
    assert scope_obj is not None
    document = yaml.safe_load(scope_obj.policy_yaml)
    assert document == {"mode": "off", "allow": [], "gateway": ["gw.example"]}


def test_gateway_only_off_requires_an_egress_proxy() -> None:
    provider = DockerProvider("plain", {}, _Secrets())
    with pytest.raises(PolicyNotEnforceable):
        provider._validate_spec(
            _spec(NetworkPolicy(mode=NetMode.OFF, gateway_hosts=("gw.example",)))
        )
