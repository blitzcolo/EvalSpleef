"""The CLI maps a plan's baseline template to the build a provider instance boots."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evalspleef.control.cli.context import AppContext, Settings
from evalspleef.control.cli.errors import UsageError
from evalspleef.spi.sandbox import TemplateRef

DIGEST = "sha256:" + "ab" * 32
OTHER_DIGEST = "sha256:" + "cd" * 32
OCI = TemplateRef(kind="oci", ref="llm-eval/logic-001:local", digest=DIGEST)
FINGERPRINT = {"packages_hash": "abc", "toolchains": {"python": "Python 3.12.16"}}
PROVIDERS_YAML = """\
model_accounts: {}
sandbox_instances:
  mock:
    adapter: mock-sandbox
    config: {}
  built:
    adapter: mock-sandbox
    config: {template_kinds: [novita_template]}
routes:
  - when: {os: linux}
    prefer: [mock]
"""


def _build(
    kind: str = "oci", digest: str = OTHER_DIGEST, fingerprint: Any = None
) -> dict[str, Any]:
    return {
        "kind": kind,
        "ref": "built-template",
        "digest": digest,
        "built_at": "2026-12-04T10:00:00+00:00",
        "fingerprint": FINGERPRINT if fingerprint is None else fingerprint,
    }


def _registry(**builds: Any) -> dict[str, Any]:
    return {
        "environments": {
            "logic-001": {
                "baseline": "baseline-carrier",
                "builds": {"baseline-carrier": _build(digest=DIGEST), **builds},
            }
        }
    }


def _settings(tmp_path: Path, registry: dict[str, object]) -> Settings:
    (tmp_path / "models.yaml").write_text("models: []\n", encoding="utf-8")
    (tmp_path / "providers.yaml").write_text(PROVIDERS_YAML, encoding="utf-8")
    (tmp_path / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
    return Settings.from_options(
        models=tmp_path / "models.yaml",
        providers=tmp_path / "providers.yaml",
        batch=None,
        tasks_dir=tmp_path,
        templates_registry=tmp_path / "registry.json",
        store_url=f"sqlite:///{tmp_path}/store.sqlite3",
        events_url=f"jsonl://{tmp_path}/events",
        state_dir=tmp_path / "state",
        environ={},
    )


async def test_built_template_has_the_kind_its_instance_declares(tmp_path: Path) -> None:
    # A vendor template builder's digest-keyed entry: the kind comes from the carrier,
    # the descriptive vendor field is not consulted.
    registry = {"templates": {DIGEST: {"built": {"template_id": "tpl-9", "vendor": "acme"}}}}
    async with AppContext(_settings(tmp_path, registry), environ={}) as ctx:
        assert ctx.carrier_template(OCI, "built") == TemplateRef(
            kind="novita_template", ref="tpl-9", digest=DIGEST
        )
        # Instances without a built template (Docker) boot the OCI image itself.
        assert ctx.carrier_template(OCI, "docker-local") == OCI


async def test_a_recorded_kind_the_instance_does_not_boot_is_refused(tmp_path: Path) -> None:
    entry = {"template_id": "tpl-9", "kind": "e2b_template"}
    registry = {"templates": {DIGEST: {"built": entry}}}
    async with AppContext(_settings(tmp_path, registry), environ={}) as ctx:
        with pytest.raises(UsageError, match="has kind 'e2b_template'"):
            ctx.carrier_template(OCI, "built")
        entry["kind"] = "novita_template"
        (tmp_path / "registry.json").write_text(json.dumps(registry), encoding="utf-8")
        assert ctx.carrier_template(OCI, "built").kind == "novita_template"


async def test_a_built_template_for_an_oci_only_instance_is_refused(tmp_path: Path) -> None:
    registry = {"templates": {DIGEST: {"mock": {"template_id": "tpl-9"}}}}
    async with AppContext(_settings(tmp_path, registry), environ={}) as ctx:
        with pytest.raises(UsageError, match="names no kind"):
            ctx.carrier_template(OCI, "mock")


async def test_an_instance_boots_its_own_build_of_the_environment(tmp_path: Path) -> None:
    # Two carriers build the same environment from one Dockerfile; each boots its own store.
    # A build is keyed by the instance name or, for every instance of an adapter, its name.
    registry = _registry(
        built=_build(kind="novita_template"), **{"mock-sandbox": _build(kind="oci")}
    )
    async with AppContext(_settings(tmp_path, registry), environ={}) as ctx:
        assert ctx.carrier_template(OCI, "built") == TemplateRef(
            kind="novita_template", ref="built-template", digest=OTHER_DIGEST
        )
        assert ctx.carrier_template(OCI, "mock") == TemplateRef(
            kind="oci", ref="built-template", digest=OTHER_DIGEST
        )
        assert ctx.carrier_template(OCI, "docker-local") == OCI


async def test_an_own_build_of_a_kind_the_instance_cannot_boot_is_refused(
    tmp_path: Path,
) -> None:
    registry = _registry(mock=_build(kind="novita_template"))
    async with AppContext(_settings(tmp_path, registry), environ={}) as ctx:
        with pytest.raises(UsageError, match="cannot boot there"):
            ctx.carrier_template(OCI, "mock")


async def test_planning_refuses_an_environment_whose_carrier_builds_differ(
    tmp_path: Path,
) -> None:
    # The batch hook: plan, freeze and run all resolve templates through template_for.
    drifted = dict(FINGERPRINT, toolchains={"python": "Python 3.11.9"})
    registry = _registry(**{"carrier-b": _build(fingerprint=drifted)})
    pack = type("Pack", (), {"task_id": "logic-001", "metadata": {}})()
    async with AppContext(_settings(tmp_path, registry), environ={}) as ctx:
        with pytest.raises(UsageError, match=r"toolchains\.python"):
            ctx.template_for(pack)  # type: ignore[arg-type]
        consistent = _registry(**{"carrier-b": _build()})
        (tmp_path / "registry.json").write_text(json.dumps(consistent), encoding="utf-8")
        assert ctx.template_for(pack).digest == DIGEST  # type: ignore[arg-type]


async def test_a_layer_built_on_an_earlier_build_is_not_offered(tmp_path: Path) -> None:
    layer = dict(_build(), ref="llm-eval/logic-001:local-claude-code")

    def registry(base_digest: str) -> dict[str, Any]:
        document = _registry()
        document["environments"]["logic-001+claude-code"] = {
            "baseline": "baseline-carrier",
            "builds": {"baseline-carrier": dict(layer, base_digest=base_digest)},
        }
        return document

    pack = type("Pack", (), {"task_id": "logic-001", "metadata": {}})()
    async with AppContext(_settings(tmp_path, registry(DIGEST)), environ={}) as ctx:
        assert ctx.layer_templates_for(pack) == {  # type: ignore[arg-type]
            "claude-code": TemplateRef(
                kind="oci", ref="llm-eval/logic-001:local-claude-code", digest=OTHER_DIGEST
            )
        }
        stale = registry("sha256:" + "ef" * 32)
        (tmp_path / "registry.json").write_text(json.dumps(stale), encoding="utf-8")
        assert ctx.layer_templates_for(pack) == {}  # type: ignore[arg-type]
