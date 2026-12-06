"""The control plane's gateway admin client extends a trial key through the admin route."""

from __future__ import annotations

import json

import httpx
import pytest

from evalspleef.control.cli.gateway_admin import HttpGatewayAdmin


def transport(calls: list[httpx.Request], status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if status != 200:
            return httpx.Response(status, json={"detail": "unknown or revoked key"})
        return httpx.Response(
            200,
            json={
                "key_id": "tk_1",
                "secret": "",
                "trial_id": "logic-001.fake-ref-agent.terminus.e1.t01",
                "endpoint_id": "ep_fake-ref-agent_00000000",
                "max_budget_usd": 1.0,
                "max_tokens": 1000,
                "expires_at": "2100-01-01T00:00:00Z",
            },
        )

    return httpx.MockTransport(handler)


async def test_extend_key_posts_to_the_extension_route() -> None:
    calls: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=transport(calls))
    admin = HttpGatewayAdmin("http://gw-admin.test", "admin-token", client=client)

    assert admin.supports_key_extension
    key = await admin.extend_key("tk_1", expires_at="2100-01-01T00:00:00Z")

    (request,) = calls
    assert request.method == "POST"
    assert request.url.path == "/admin/keys/tk_1/extend"
    assert json.loads(request.content) == {"expires_at": "2100-01-01T00:00:00Z"}
    assert request.headers["authorization"] == "Bearer admin-token"
    assert key.expires_at == "2100-01-01T00:00:00Z"


async def test_a_refused_extension_surfaces_the_admin_error() -> None:
    calls: list[httpx.Request] = []
    client = httpx.AsyncClient(transport=transport(calls, status=404))
    admin = HttpGatewayAdmin("http://gw-admin.test", "admin-token", client=client)

    with pytest.raises(RuntimeError, match="unknown or revoked key"):
        await admin.extend_key("tk_1", expires_at="2100-01-01T00:00:00Z")
