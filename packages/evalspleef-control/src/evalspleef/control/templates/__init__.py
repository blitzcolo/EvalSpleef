"""Template registry (TECH-DESIGN section 7.6).

Maps ``(env_id, env_version)`` to the OCI digest, the per-provider template ids
and the ``env-fingerprint`` results, persisted through the store's
``template_build`` table. :func:`compare_fingerprints` implements the
cross-provider consistency check against the OCI baseline.
:class:`TemplateCatalog` is the ``templates/registry.json`` file the CLI resolves
templates from, keyed by (environment, carrier); :func:`build_on_carrier` fills it.
"""

from .builder import FINGERPRINT_SCRIPT, BuildTarget, TemplateBuilding, build_on_carrier
from .catalog import CarrierBuild, EnvironmentTemplates, TemplateCatalog, describe_comparison
from .registry import (
    BASELINE_KEY,
    STATUS_PENDING,
    STATUS_READY,
    STATUS_REJECTED,
    FingerprintComparison,
    ProviderFingerprintDiff,
    TemplateBuild,
    TemplateError,
    TemplateRegistry,
    compare_fingerprints,
)

__all__ = [
    "BASELINE_KEY",
    "FINGERPRINT_SCRIPT",
    "STATUS_PENDING",
    "STATUS_READY",
    "STATUS_REJECTED",
    "BuildTarget",
    "CarrierBuild",
    "EnvironmentTemplates",
    "FingerprintComparison",
    "ProviderFingerprintDiff",
    "TemplateBuild",
    "TemplateBuilding",
    "TemplateCatalog",
    "TemplateError",
    "TemplateRegistry",
    "build_on_carrier",
    "compare_fingerprints",
    "describe_comparison",
]
