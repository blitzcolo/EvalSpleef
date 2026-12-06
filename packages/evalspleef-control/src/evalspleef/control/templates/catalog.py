"""The template registry file: built templates keyed by (environment, carrier).

``templates/registry.json`` records, for every task environment, one build per
carrier (an adapter name such as the local container runtime, or a provider
instance name when one instance needs its own build) and which carrier is the
baseline every other build is compared with (TECH-DESIGN 7.6)::

    {
      "environments": {
        "logic-001": {
          "baseline": "<carrier>",
          "builds": {
            "<carrier>": {
              "kind": "oci", "ref": "llm-eval/logic-001:local", "digest": "sha256:...",
              "built_at": "2026-12-04T10:00:00+00:00", "fingerprint": {...}
            }
          }
        }
      },
      "templates": {"sha256:<oci digest>": {"<instance>": {"template_id": "...", "kind": "..."}}}
    }

``templates`` is the digest-keyed section the vendor template builders inside the
E2B-family adapter write; it is read as it is until that builder writes builds.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast, get_args

from evalspleef.spi.sandbox import TemplateKind, TemplateRef

from .registry import FingerprintComparison, TemplateError, compare_fingerprints

__all__ = ["CarrierBuild", "EnvironmentTemplates", "TemplateCatalog", "describe_comparison"]

_KINDS = frozenset(get_args(TemplateKind))
_SECTIONS = frozenset({"environments", "templates"})


@dataclass(frozen=True)
class CarrierBuild:
    """One template built for one carrier, with the fingerprint measured inside it."""

    kind: TemplateKind
    ref: str
    digest: str
    built_at: str
    fingerprint: Mapping[str, Any]
    size_bytes: int | None = None
    base_digest: str | None = None
    """For a shell layer (environment ``<env>+<layer>``): the digest of the environment's
    build it was built on, so a layer left over from an earlier build is not used."""

    @property
    def template(self) -> TemplateRef:
        return TemplateRef(kind=self.kind, ref=self.ref, digest=self.digest)

    @classmethod
    def parse(cls, where: str, document: Any) -> CarrierBuild:
        if not isinstance(document, Mapping):
            raise TemplateError(f"{where}: a build must be an object")
        kind = document.get("kind")
        if kind not in _KINDS:
            raise TemplateError(f"{where}: kind {kind!r} is not one of {sorted(_KINDS)}")
        fingerprint = document.get("fingerprint")
        if not isinstance(fingerprint, Mapping):
            raise TemplateError(f"{where}: fingerprint must be an object")
        for name in ("ref", "digest", "built_at"):
            if not isinstance(document.get(name), str) or not document[name]:
                raise TemplateError(f"{where}: {name} must be a non-empty string")
        size = document.get("size_bytes")
        base_digest = document.get("base_digest")
        if base_digest is not None and (not isinstance(base_digest, str) or not base_digest):
            raise TemplateError(f"{where}: base_digest must be a non-empty string")
        return cls(
            kind=cast(TemplateKind, kind),
            ref=document["ref"],
            digest=document["digest"],
            built_at=document["built_at"],
            fingerprint=dict(fingerprint),
            size_bytes=int(size) if size is not None else None,
            base_digest=base_digest,
        )

    def to_json(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "kind": self.kind,
            "ref": self.ref,
            "digest": self.digest,
            "built_at": self.built_at,
            "fingerprint": dict(self.fingerprint),
        }
        if self.size_bytes is not None:
            document["size_bytes"] = self.size_bytes
        if self.base_digest is not None:
            document["base_digest"] = self.base_digest
        return document


@dataclass(frozen=True)
class EnvironmentTemplates:
    """Every carrier's build of one environment and the carrier they are compared with."""

    baseline: str
    builds: Mapping[str, CarrierBuild]

    @property
    def baseline_build(self) -> CarrierBuild:
        return self.builds[self.baseline]

    def build_for(self, *carriers: str) -> CarrierBuild | None:
        for carrier in carriers:
            build = self.builds.get(carrier)
            if build is not None:
                return build
        return None

    def check(self) -> FingerprintComparison:
        """Every build's fingerprint against the baseline's (TECH-DESIGN 7.6)."""
        return compare_fingerprints(
            {carrier: build.fingerprint for carrier, build in self.builds.items()},
            baseline=self.baseline,
        )

    @classmethod
    def parse(cls, env_id: str, document: Any) -> EnvironmentTemplates:
        where = f"template registry environment {env_id!r}"
        if not isinstance(document, Mapping) or not isinstance(document.get("builds"), Mapping):
            raise TemplateError(f"{where}: expected an object with 'baseline' and 'builds'")
        builds = {
            str(carrier): CarrierBuild.parse(f"{where}, carrier {carrier!r}", build)
            for carrier, build in document["builds"].items()
        }
        baseline = document.get("baseline")
        if baseline not in builds:
            raise TemplateError(f"{where}: baseline {baseline!r} names no build")
        return cls(baseline=str(baseline), builds=builds)

    def to_json(self) -> dict[str, Any]:
        return {
            "baseline": self.baseline,
            "builds": {carrier: build.to_json() for carrier, build in sorted(self.builds.items())},
        }


@dataclass(frozen=True)
class TemplateCatalog:
    environments: Mapping[str, EnvironmentTemplates] = field(default_factory=dict)
    vendor_templates: Mapping[str, Any] = field(default_factory=dict)
    """The digest-keyed ``templates`` section, passed through unchanged."""

    @classmethod
    def load(cls, path: Path) -> TemplateCatalog:
        """The registry at ``path``; a missing file is an empty registry."""
        if not path.is_file():
            return cls()
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise TemplateError(f"template registry {path} is not JSON: {exc}") from None
        return cls.parse(document, source=str(path))

    @classmethod
    def parse(cls, document: Any, *, source: str = "template registry") -> TemplateCatalog:
        if not isinstance(document, Mapping):
            raise TemplateError(f"{source}: expected a JSON object")
        unknown = sorted(set(document) - _SECTIONS)
        if unknown:
            raise TemplateError(
                f"{source}: unknown top-level keys {unknown}; environments live under "
                "'environments' as (environment, carrier) builds; rebuild them with "
                "'spleef templates build'"
            )
        environments = document.get("environments", {})
        vendor_templates = document.get("templates", {})
        if not isinstance(environments, Mapping) or not isinstance(vendor_templates, Mapping):
            raise TemplateError(f"{source}: 'environments' and 'templates' must be objects")
        return cls(
            environments={
                str(env_id): EnvironmentTemplates.parse(str(env_id), entry)
                for env_id, entry in environments.items()
            },
            vendor_templates=dict(vendor_templates),
        )

    def with_build(self, env_id: str, carrier: str, build: CarrierBuild) -> TemplateCatalog:
        """This registry with ``build`` recorded; the first build of an environment is its
        baseline."""
        current = self.environments.get(env_id)
        if current is None:
            updated = EnvironmentTemplates(baseline=carrier, builds={carrier: build})
        else:
            updated = replace(current, builds={**current.builds, carrier: build})
        return replace(self, environments={**self.environments, env_id: updated})

    def by_baseline_digest(self, digest: str) -> EnvironmentTemplates | None:
        """The environment whose baseline build has ``digest`` (what a plan carries)."""
        for environment in self.environments.values():
            if environment.baseline_build.digest == digest:
                return environment
        return None

    def to_json(self) -> dict[str, Any]:
        document: dict[str, Any] = {
            "environments": {
                env_id: environment.to_json()
                for env_id, environment in sorted(self.environments.items())
            }
        }
        if self.vendor_templates:
            document["templates"] = dict(self.vendor_templates)
        return document

    def save(self, path: Path) -> None:
        """Write atomically: a crashed build never leaves half a registry."""
        path.parent.mkdir(parents=True, exist_ok=True)
        staging = path.with_suffix(".tmp")
        staging.write_text(json.dumps(self.to_json(), indent=2, sort_keys=True) + "\n", "utf-8")
        staging.replace(path)


def describe_comparison(comparison: FingerprintComparison) -> list[str]:
    """One line per carrier whose fingerprint deviates, naming the fields."""
    return [
        f"{diff.provider} differs from {comparison.baseline} in {', '.join(diff.unexpected)}"
        for diff in comparison.diffs
        if not diff.ok
    ]
