"""Typed envlink errors.

``SessionLost`` is the SDK's "the session cannot continue" (spec section 7). It is a
``SandboxLost``, so a trial that hits it fails as ``failed_infra`` with error class
``environment`` without any mapping layer in between.
"""

from __future__ import annotations

from typing import Literal

from evalspleef.spi.errors import SandboxLost, SpleefError, TransferError

LossReason = Literal[
    "rejected",
    "causality",
    "incarnation_changed",
    "fenced",
    "job_unknown",
    "grace_exceeded",
    "attach_timeout",
    "protocol",
    "closed",
]
"""Why a session was voided: the spec 7 causes plus ``protocol`` (an env frame that breaks
the contract), ``attach_timeout`` and ``closed`` (the client was closed)."""

FrameErrorCode = Literal["frame_too_large", "bad_frame"]


class EnvlinkError(SpleefError):
    """Base class of envlink failures that do not void a session."""


class FrameError(EnvlinkError):
    """A frame that cannot be encoded or decoded (spec section 2)."""

    def __init__(self, code: FrameErrorCode, message: str) -> None:
        super().__init__(message, detail={"code": code})
        self.code: FrameErrorCode = code


class TokenError(EnvlinkError):
    """A token that cannot be built or does not verify (spec section 3.2)."""


class SessionLost(SandboxLost):
    """The session cannot continue; the environment must be reset and the trial rerun."""

    def __init__(self, reason: LossReason, message: str) -> None:
        super().__init__(f"{reason}: {message}", detail={"reason": reason})
        self.reason: LossReason = reason


class EnvRequestError(TransferError):
    """The env-agent refused a request (a spec 5.9 code) or a transfer failed verification."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}", detail={"code": code})
        self.code = code
