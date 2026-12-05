"""Relay tokens (envlink/spec/protocol.md section 3.2).

A token is ``base64url(payload_json) "." base64url(ed25519 signature)``, unpadded. The control
plane signs; the key arrives as PKCS#8 PEM text the caller resolved from a ``SecretRef``.
``verify`` is what a relay does and exists for relays written in Python and for tests.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
import secrets
from collections.abc import Mapping, Sequence
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from .errors import TokenError
from .frames import canonical_json

ENV_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
MAX_LIFETIME_S = 86400
"""Tokens live at most 24 hours."""
IAT_SKEW_S = 300


def env_claims(*, kid: str, env_id: str, iat: int, lifetime_s: int) -> dict[str, object]:
    """Claims of the token injected into one environment."""
    _check_env_id(env_id)
    return _claims(kid, {"sub": "env", "env_id": env_id}, iat, lifetime_s)


def client_claims(
    *, kid: str, env_ids: Sequence[str], iat: int, lifetime_s: int
) -> dict[str, object]:
    """Claims of an SDK token; ``env_ids`` may be ``["*"]``."""
    if not env_ids:
        raise TokenError("a client token must name at least one env id")
    if list(env_ids) != ["*"]:
        for env_id in env_ids:
            _check_env_id(env_id)
    return _claims(kid, {"sub": "client", "env_ids": list(env_ids)}, iat, lifetime_s)


def load_private_key(pem: str) -> Ed25519PrivateKey:
    """Parse the PKCS#8 PEM text of an Ed25519 signing key."""
    try:
        key = load_pem_private_key(pem.encode("ascii"), password=None)
    except (ValueError, TypeError, UnicodeEncodeError) as exc:
        raise TokenError(f"signing key is not a PKCS#8 PEM private key: {exc}") from None
    if not isinstance(key, Ed25519PrivateKey):
        raise TokenError(f"signing key is {type(key).__name__}, not Ed25519")
    return key


def sign(claims: Mapping[str, object], key: Ed25519PrivateKey) -> str:
    body = _b64encode(canonical_json(dict(claims)))
    return f"{body}.{_b64encode(key.sign(body.encode('ascii')))}"


def verify(token: str, key: Ed25519PublicKey, *, now: int) -> dict[str, Any]:
    """Check the signature and the time window as a relay does; return the claims."""
    body, sep, signature = token.partition(".")
    if not sep or "." in signature:
        raise TokenError("token is not two dot-separated parts")
    try:
        key.verify(_b64decode(signature), body.encode("ascii"))
        claims = json.loads(_b64decode(body))
    except (InvalidSignature, binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise TokenError(f"token does not verify: {type(exc).__name__}") from None
    if not isinstance(claims, dict) or claims.get("v") != 1:
        raise TokenError("token payload is not a version 1 object")
    exp, iat = claims.get("exp"), claims.get("iat")
    if not isinstance(exp, int) or not isinstance(iat, int):
        raise TokenError("token has no integer iat/exp")
    if exp <= now:
        raise TokenError("token expired")
    if iat > now + IAT_SKEW_S:
        raise TokenError("token issued in the future")
    return claims


def _claims(kid: str, scope: dict[str, object], iat: int, lifetime_s: int) -> dict[str, object]:
    if not 0 < lifetime_s <= MAX_LIFETIME_S:
        raise TokenError(f"token lifetime {lifetime_s}s is outside (0, {MAX_LIFETIME_S}]")
    if not kid:
        raise TokenError("token needs a kid")
    return {
        "v": 1,
        "kid": kid,
        **scope,
        "iat": iat,
        "exp": iat + lifetime_s,
        "jti": secrets.token_hex(16),
    }


def _check_env_id(env_id: str) -> None:
    if not ENV_ID_PATTERN.fullmatch(env_id):
        raise TokenError(f"env id {env_id!r} does not match {ENV_ID_PATTERN.pattern}")


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
