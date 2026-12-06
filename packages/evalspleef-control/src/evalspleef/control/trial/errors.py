"""Errors raised by the trial runner.

Each class declares ``error_class`` and ``disposition`` the way ``evalspleef.spi.errors`` does,
so the runner maps them to ``failed_infra`` or ``invalid`` with the same rule the batch driver
applies to any ``SpleefError`` (TECH-DESIGN section 5.3).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from evalspleef.core.error_taxonomy import ERROR_TAXONOMY
from evalspleef.spi.errors import SpleefError

__all__ = [
    "CanaryInjectionError",
    "ErrorVerdict",
    "EvaluationTimeout",
    "IdentityHygieneError",
    "IsolationPreflightFailed",
    "RunnerCrashed",
    "classify_error",
]


class IsolationPreflightFailed(SpleefError):
    """An isolation probe (I1-I9) failed on this sandbox instance (PRD appendix B.2a, S5)."""

    error_class = "isolation"
    disposition = "retry"
    retryable = True


class CanaryInjectionError(SpleefError):
    """The canary could not be written or its placement hashes do not match (S3 fails: invalid)."""

    error_class = "isolation"
    disposition = "discard"


class IdentityHygieneError(SpleefError):
    """The sandbox carries evaluation identifiers or credentials (S4 fails: invalid)."""

    error_class = "isolation"
    disposition = "discard"


class RunnerCrashed(SpleefError):
    """The agent runner crashed again after the one allowed retry (PRD appendix B.3)."""

    error_class = "environment"
    disposition = "retry"
    retryable = True


class EvaluationTimeout(SpleefError):
    """One observation or verification exceeded ``max_observe_s`` (PRD appendix B.5)."""

    error_class = "verification"
    disposition = "retry"
    retryable = True


@dataclass(frozen=True)
class ErrorVerdict:
    """How an exception ends a trial attempt."""

    status: Literal["failed_infra", "invalid"]
    error_class: str | None
    disposition: str | None


def classify_error(exc: BaseException) -> ErrorVerdict:
    """Map an exception through the SPI error taxonomy, the way the batch driver does.

    Retryable errors and environment losses are infrastructure failures (the trial is retried
    as a new record); everything else, including unknown exceptions, invalidates the attempt.
    """
    error_class: str | None = None
    disposition: str | None = None
    for klass in type(exc).__mro__:
        entry = ERROR_TAXONOMY.get(klass.__name__)
        if entry is not None:
            error_class, disposition = entry
            break
    else:
        if isinstance(exc, SpleefError):
            error_class, disposition = exc.error_class, exc.disposition
    retryable = isinstance(exc, SpleefError) and exc.retryable
    infra = (
        retryable
        or disposition == "retry"
        or (error_class == "environment" and disposition == "discard")
    )
    return ErrorVerdict("failed_infra" if infra else "invalid", error_class, disposition)
