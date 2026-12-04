"""The dial-out tunnel over real loopback mTLS: routing, reconnection, identity, new SPI calls."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import grpc
import pytest

from evalspleef.hostd._pb import hostd_pb2 as pb
from evalspleef.hostd.rpcerrors import ERROR_METADATA_KEY
from evalspleef.hostd.stubs import gateway_stub
from evalspleef.spi.errors import SandboxCreateError, SandboxLost
from evalspleef.testing.clock import FakeClock
from evalspleef.testing.mock_sandbox import MockSandboxProvider
from evalspleef.testing.secrets import DictSecretResolver

if TYPE_CHECKING:
    from conftest import SpecMaker, Stacks

TIMEOUT_S = 30


async def test_concurrent_calls_are_routed_to_their_own_callers(
    stacks: Stacks, spec: SpecMaker
) -> None:
    stack, _ = await stacks.start()
    remote = stack.remote("mock")
    sandbox = await remote.create(spec())
    tokens = [f"token-{index}" for index in range(24)]
    live: dict[str, bytearray] = {token: bytearray() for token in tokens}

    async def echo(token: str) -> bytes:
        result = await sandbox.exec(
            ["echo", token], on_output=lambda _stream, data: live[token].extend(data)
        )
        return result.stdout.strip()

    results = await asyncio.wait_for(asyncio.gather(*(echo(token) for token in tokens)), TIMEOUT_S)
    assert results == [token.encode() for token in tokens]
    assert {token: bytes(data).strip() for token, data in live.items()} == {
        token: token.encode() for token in tokens
    }
    await sandbox.destroy()


async def test_dropped_tunnel_fails_calls_fast_and_reconnects(
    stacks: Stacks, spec: SpecMaker
) -> None:
    stack, _ = await stacks.start()
    remote = stack.remote("mock")
    sandbox = await remote.create(spec())
    started = asyncio.Event()
    in_flight = asyncio.create_task(
        sandbox.exec("echo started; sleep 60", on_output=lambda *_: started.set())
    )
    await asyncio.wait_for(started.wait(), TIMEOUT_S)
    registration_port, gateway_port = stack.gateway.registration_port, stack.gateway.gateway_port

    await stack.gateway.stop()
    with pytest.raises(SandboxLost, match="host connection failed"):
        await asyncio.wait_for(in_flight, TIMEOUT_S)
    with pytest.raises(SandboxLost, match="no live tunnel"):
        await asyncio.wait_for(sandbox.exec(["true"]), TIMEOUT_S)
    with pytest.raises(SandboxCreateError, match="no live tunnel"):
        await asyncio.wait_for(remote.create(spec("during-outage")), TIMEOUT_S)

    await stack.gateway.start(
        "127.0.0.1", registration_port=registration_port, gateway_port=gateway_port
    )
    await stack.wait_connected()
    assert stack.daemon.tunnel is not None and stack.daemon.tunnel.sessions == 2
    after = await remote.create(spec("after-reconnect"))
    assert (await after.exec(["echo", "back"])).stdout.strip() == b"back"
    await after.destroy()


async def test_late_answer_after_a_deadline_leaves_the_tunnel_up(stacks: Stacks) -> None:
    stack, _ = await stacks.start()
    impatient = stack.remote("mock", rpc_timeout_s=0)
    with pytest.raises(SandboxLost, match="deadline"):
        await impatient.preflight()
    report = await stack.remote("mock").preflight()
    assert report["healthy"] is True
    assert stack.daemon.tunnel is not None and stack.daemon.tunnel.sessions == 1


async def _open_tunnel(
    address: str, credentials: grpc.ChannelCredentials, host_id: str
) -> grpc.aio.AioRpcError:
    async def hello() -> AsyncIterator[pb.TunnelFrame]:
        yield pb.TunnelFrame(hello=pb.TunnelHello(host_id=host_id))
        await asyncio.Event().wait()  # keep the request side open until the gateway decides

    async with grpc.aio.secure_channel(address, credentials) as channel:
        call = gateway_stub(channel).Tunnel(hello(), timeout=TIMEOUT_S)
        with pytest.raises(grpc.aio.AioRpcError) as caught:
            async for _ in call:
                pass
    return caught.value


async def test_tunnel_hello_must_name_the_certificate_identity(stacks: Stacks) -> None:
    stack, _ = await stacks.start()
    address = f"127.0.0.1:{stack.gateway.gateway_port}"
    other_host = stack.ca.issue_credentials("host-2").channel_credentials()
    error = await _open_tunnel(address, other_host, "host-1")
    assert error.code() == grpc.StatusCode.PERMISSION_DENIED
    assert dict(error.trailing_metadata())[ERROR_METADATA_KEY] == "HostdAuthError"
    unregistered = stack.ca.issue_credentials("host-9").channel_credentials()
    error = await _open_tunnel(address, unregistered, "host-9")
    assert error.code() == grpc.StatusCode.PERMISSION_DENIED
    anonymous = grpc.ssl_channel_credentials(root_certificates=stack.ca.cert_pem)
    error = await _open_tunnel(address, anonymous, "host-1")
    assert error.code() == grpc.StatusCode.UNAVAILABLE
    # The real host's tunnel was never displaced by the impostors.
    assert stack.daemon.tunnel is not None and stack.daemon.tunnel.sessions == 1
    assert (await stack.remote("mock").preflight())["healthy"] is True


@pytest.mark.parametrize("stacks", ["dial-out", "listen"], indirect=True)
async def test_environment_and_template_kinds_cross_the_wire(stacks: Stacks) -> None:
    mock = MockSandboxProvider(
        "mock", {"template_kinds": ["oci", "qcow2"]}, DictSecretResolver({}), clock=FakeClock()
    )
    stack, _ = await stacks.start(mock)
    remote = stack.remote("mock")
    await remote.preflight()  # fills the capability cache without blocking this loop
    assert remote.capabilities().template_kinds == frozenset({"oci", "qcow2"})
    reported = await remote.environment()
    assert reported == await mock.environment()
    assert reported.reported
