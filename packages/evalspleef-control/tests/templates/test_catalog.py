"""The registry file: (environment, carrier) builds and their cross-carrier check."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from evalspleef.control.templates import (
    CarrierBuild,
    TemplateCatalog,
    TemplateError,
    describe_comparison,
)

FINGERPRINT: dict[str, Any] = {
    "packages_hash": "abc",
    "toolchains": {"python": "Python 3.12.16", "bash": "GNU bash 5.2"},
    "user": {"uid": 10001, "gid": 10001},
    "permissions": {"sudo_present": False, "setuid_count": 0},
    "path": "/usr/bin:/bin",
}


def build(carrier: str, fingerprint: dict[str, Any] | None = None) -> CarrierBuild:
    return CarrierBuild(
        kind="oci",
        ref=f"llm-eval/logic-001:{carrier}",
        digest="sha256:" + "a" * 64,
        built_at="2026-12-04T10:00:00+00:00",
        fingerprint=copy.deepcopy(fingerprint or FINGERPRINT),
    )


def catalog() -> TemplateCatalog:
    return TemplateCatalog().with_build("logic-001", "docker", build("docker"))


def test_roundtrip_and_first_build_is_the_baseline(tmp_path: Path) -> None:
    original = catalog().with_build("logic-001", "apple-container", build("apple-container"))
    saved = original.with_build("web-001", "docker", build("docker"))
    saved.save(tmp_path / "registry.json")
    loaded = TemplateCatalog.load(tmp_path / "registry.json")
    assert loaded.environments["logic-001"].baseline == "docker"
    assert loaded.to_json() == saved.to_json()
    assert loaded.environments["logic-001"].baseline_build.template == build("docker").template
    assert loaded.environments["logic-001"].check().ok


def test_the_old_flat_shape_is_refused_with_a_migration_hint(tmp_path: Path) -> None:
    path = tmp_path / "registry.json"
    path.write_text(json.dumps({"logic-001": {"tag": "t", "image_id": "sha256:x"}}), "utf-8")
    with pytest.raises(TemplateError, match=r"unknown top-level keys.*logic-001"):
        TemplateCatalog.load(path)


def test_a_baseline_without_a_build_is_refused() -> None:
    with pytest.raises(TemplateError, match="baseline"):
        TemplateCatalog.parse({"environments": {"logic-001": {"baseline": "docker", "builds": {}}}})


def test_lookup_by_baseline_digest_and_vendor_section_passthrough() -> None:
    vendor = {"sha256:" + "a" * 64: {"built": {"template_id": "tpl-9"}}}
    original = TemplateCatalog.parse(
        {"environments": catalog().to_json()["environments"], "templates": vendor}
    )
    assert original.by_baseline_digest("sha256:" + "a" * 64) is not None
    assert original.by_baseline_digest("sha256:" + "b" * 64) is None
    assert original.to_json()["templates"] == vendor


@pytest.mark.parametrize(
    "field",
    sorted(
        {
            "packages_hash",
            "path",
            "toolchains.python",
            "toolchains.bash",
            "user.uid",
            "user.gid",
            "permissions.sudo_present",
            "permissions.setuid_count",
        }
    ),
)
def test_every_fingerprint_field_is_compared(field: str) -> None:
    # Dropping any one of these from the comparison makes the matching case fail here.
    other = copy.deepcopy(FINGERPRINT)
    section, _, leaf = field.rpartition(".")
    target = other[section] if section else other
    target[leaf or field] = "changed"
    both = catalog().with_build("logic-001", "apple-container", build("apple-container", other))
    comparison = both.environments["logic-001"].check()
    assert not comparison.ok
    assert describe_comparison(comparison) == [f"apple-container differs from docker in {field}"]


def test_a_missing_field_and_an_extra_field_both_deviate() -> None:
    missing = copy.deepcopy(FINGERPRINT)
    del missing["path"]
    both = catalog().with_build("logic-001", "apple-container", build("apple-container", missing))
    assert describe_comparison(both.environments["logic-001"].check()) == [
        "apple-container differs from docker in path"
    ]
