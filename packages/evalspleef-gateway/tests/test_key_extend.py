"""Extending a trial key's expiry for a paused trial: state, admin route and both clients."""

from __future__ import annotations

import httpx
import pytest

from evalspleef.gateway.admin_client import HttpGatewayAdmin, InProcessGatewayAdmin
from evalspleef.gateway.state import GatewayState
from evalspleef.spi.gateway import TrialKey
from evalspleef.testing.clock import FakeClock

from .conftest import make_state

ADMIN = {"Authorization": "Bearer admin-token"}
START = 1_800_000_000.0


async def test_the_sqlite_store_persists_the_new_expiry(tmp_path) -> None:
    from evalspleef.gateway.store import StoredKey
    from evalspleef.gateway.store.sqlite import SqliteStore

    store = SqliteStore(str(tmp_path / "gateway.sqlite3"))
    await store.insert_key(
        StoredKey(
            key_id="tk_1",
            secret_sha256="0" * 64,
            trial_id="t",
            endpoint_id="ep",
            max_budget_usd=1.0,
            max_tokens=10,
            expires_at="2099-01-01T00:00:00Z",
        )
    )
    await store.set_expiry("tk_1", "2100-01-01T00:00:00Z")
    stored = await store.key_by_id("tk_1")
    assert stored is not None and stored.expires_at == "2100-01-01T00:00:00Z"
    with pytest.raises(KeyError):
        await store.set_expiry("tk_missing", "2100-01-01T00:00:00Z")


async def issue(state: GatewayState, expires_at: str) -> TrialKey:
    return await state.issue_key(
        trial_id="logic-001.fake-ref-agent.terminus.e1.t01",
        endpoint_id="ep_fake-ref-agent_00000000",
        max_budget_usd=1.0,
        max_tokens=1000,
        expires_at=expires_at,
    )


async def test_extension_moves_the_expiry_and_is_audited(
    state: GatewayState, admin_client: httpx.AsyncClient
) -> None:
    key = await issue(state, "2099-01-01T00:00:00Z")

    response = await admin_client.post(
        f"/admin/keys/{key.key_id}/extend",
        json={"expires_at": "2100-01-01T00:00:00Z"},
        headers=ADMIN,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["expires_at"] == "2100-01-01T00:00:00Z"
    assert body["secret"] == ""  # key material never travels on this route
    assert "secret_sha256" not in body
    stored = await state.key_store.key_by_id(key.key_id)
    assert stored is not None and stored.expires_at == "2100-01-01T00:00:00Z"
    extended = [e for e in state.events() if e["type"] == "key.extended"]
    assert [(e["key_id"], e["expires_at"]) for e in extended] == [
        (key.key_id, "2100-01-01T00:00:00Z")
    ]


async def test_an_earlier_expiry_never_shortens_the_key(
    state: GatewayState, admin_client: httpx.AsyncClient
) -> None:
    key = await issue(state, "2100-01-01T00:00:00Z")

    response = await admin_client.post(
        f"/admin/keys/{key.key_id}/extend",
        json={"expires_at": "2099-01-01T00:00:00Z"},
        headers=ADMIN,
    )

    assert response.status_code == 200
    assert response.json()["expires_at"] == "2100-01-01T00:00:00Z"
    assert not [e for e in state.events() if e["type"] == "key.extended"]


async def test_unknown_and_revoked_keys_are_refused(
    state: GatewayState, admin_client: httpx.AsyncClient
) -> None:
    key = await issue(state, "2099-01-01T00:00:00Z")
    await state.revoke_key(key.key_id)

    for key_id in (key.key_id, "tk_unknown"):
        response = await admin_client.post(
            f"/admin/keys/{key_id}/extend",
            json={"expires_at": "2100-01-01T00:00:00Z"},
            headers=ADMIN,
        )
        assert response.status_code == 404


async def test_an_extended_key_authenticates_past_its_first_expiry() -> None:
    clock = FakeClock(START)
    state = make_state(clock=clock)
    key = await state.issue_key(
        trial_id="t",
        endpoint_id="ep",
        max_budget_usd=1.0,
        max_tokens=100,
        expires_at="2027-01-16T02:15:00Z",  # START + 100 s
    )
    await state.extend_key(key.key_id, expires_at="2027-01-16T02:30:00Z")  # + 1000 s

    clock.advance(200)
    authenticated = await state.authenticate(key.secret)
    assert authenticated is not None and authenticated.expires_at == "2027-01-16T02:30:00Z"


async def test_http_and_in_process_clients_extend_through_the_admin_route(
    state: GatewayState, admin_client: httpx.AsyncClient
) -> None:
    http = HttpGatewayAdmin("http://gw-admin.test", "admin-token", client=admin_client)
    embedded = InProcessGatewayAdmin(state)
    key = await issue(state, "2099-01-01T00:00:00Z")

    for admin in (http, embedded):
        assert admin.supports_key_extension
        extended = await admin.extend_key(key.key_id, expires_at="2100-06-01T00:00:00Z")
        assert extended.expires_at == "2100-06-01T00:00:00Z"
        assert extended.key_id == key.key_id

    with pytest.raises(KeyError):
        await embedded.extend_key("tk_unknown", expires_at="2100-01-01T00:00:00Z")
    with pytest.raises(RuntimeError, match="404"):
        await http.extend_key("tk_unknown", expires_at="2100-01-01T00:00:00Z")
