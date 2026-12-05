"""Token claims, signing and the relay-side verification helper."""

from __future__ import annotations

import time

import pytest
from envlink_fakes_support import pem_of, signing_key

from evalspleef.envlink import tokens
from evalspleef.envlink.errors import TokenError


def test_env_token_round_trip() -> None:
    key = signing_key()
    now = int(time.time())
    claims = tokens.env_claims(kid="k1", env_id="env-7", iat=now, lifetime_s=3900)
    token = tokens.sign(claims, key)
    assert len(token.split(".")) == 2
    assert "=" not in token
    verified = tokens.verify(token, key.public_key(), now=now)
    assert verified["sub"] == "env"
    assert verified["env_id"] == "env-7"
    assert verified["exp"] == now + 3900
    assert verified["jti"]


def test_client_token_scopes_env_ids() -> None:
    key = signing_key()
    now = int(time.time())
    token = tokens.sign(
        tokens.client_claims(kid="k2", env_ids=["env-7", "env-8"], iat=now, lifetime_s=60), key
    )
    assert tokens.verify(token, key.public_key(), now=now)["env_ids"] == ["env-7", "env-8"]


def test_expired_and_future_tokens_are_refused() -> None:
    key = signing_key()
    now = int(time.time())
    expired = tokens.sign(
        tokens.env_claims(kid="k1", env_id="e", iat=now - 100, lifetime_s=10), key
    )
    with pytest.raises(TokenError, match="expired"):
        tokens.verify(expired, key.public_key(), now=now)
    future = tokens.sign(
        tokens.env_claims(kid="k1", env_id="e", iat=now + 1000, lifetime_s=60), key
    )
    with pytest.raises(TokenError, match="future"):
        tokens.verify(future, key.public_key(), now=now)


def test_tampering_and_the_wrong_key_break_verification() -> None:
    key = signing_key()
    now = int(time.time())
    token = tokens.sign(tokens.env_claims(kid="k1", env_id="e", iat=now, lifetime_s=60), key)
    with pytest.raises(TokenError):
        tokens.verify(token, signing_key().public_key(), now=now)
    body, _, signature = token.partition(".")
    with pytest.raises(TokenError):
        tokens.verify(f"{body}x.{signature}", key.public_key(), now=now)
    with pytest.raises(TokenError):
        tokens.verify("not-a-token", key.public_key(), now=now)


def test_lifetime_is_capped_at_24_hours() -> None:
    with pytest.raises(TokenError, match="lifetime"):
        tokens.env_claims(kid="k1", env_id="e", iat=0, lifetime_s=86401)
    with pytest.raises(TokenError):
        tokens.env_claims(kid="k1", env_id="bad env", iat=0, lifetime_s=60)
    with pytest.raises(TokenError):
        tokens.client_claims(kid="k1", env_ids=[], iat=0, lifetime_s=60)


def test_key_loading_requires_ed25519_pkcs8_pem() -> None:
    key = signing_key()
    assert tokens.load_private_key(pem_of(key)).private_bytes_raw() == key.private_bytes_raw()
    with pytest.raises(TokenError):
        tokens.load_private_key("not a pem")
