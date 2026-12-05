"""Fixtures: an in-process relay and env-agent talking over real TLS WebSockets.

The helper modules are loaded by path (test directories are not importable packages), under
stable module names so they can import each other.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from evalspleef.envlink import ClientConfig, EnvlinkClient
from evalspleef.testing.clock import FakeClock

_HERE = Path(__file__).resolve().parent


def _load(name: str, filename: str) -> Any:
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, _HERE / filename)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


support = _load("envlink_fakes_support", "_support.py")
relay_module = _load("envlink_fakes_relay", "_relay.py")
agent_module = _load("envlink_fakes_agent", "_agent.py")


@pytest.fixture(scope="session")
def tls(tmp_path_factory: pytest.TempPathFactory) -> Any:
    return support.make_tls(tmp_path_factory.mktemp("envlink-tls"))


@pytest.fixture
def signing_key() -> Ed25519PrivateKey:
    return support.signing_key()


@dataclass
class Harness:
    relay: Any
    tls: Any
    key: Ed25519PrivateKey
    clock: FakeClock
    env_id: str = "env-test"
    session_id: str = "s-test"
    clients: list[EnvlinkClient] = field(default_factory=list)
    agents: list[Any] = field(default_factory=list)

    def token(self, *, env: bool = True, lifetime_s: int = 3600) -> str:
        import time

        from evalspleef.envlink import tokens

        now = int(time.time())
        claims = (
            tokens.env_claims(kid="k1", env_id=self.env_id, iat=now, lifetime_s=lifetime_s)
            if env
            else tokens.client_claims(
                kid="k1", env_ids=[self.env_id], iat=now, lifetime_s=lifetime_s
            )
        )
        return tokens.sign(claims, self.key)

    def client(self, *, session_id: str | None = None, **overrides: Any) -> EnvlinkClient:
        settings: dict[str, Any] = {
            "env_id": self.env_id,
            "session_id": session_id or self.session_id,
            "token": self.token(env=False),
            "relays": (self.relay.url,),
            "ca_files": (self.tls.ca_file,),
            "grace_s": 600.0,
            "attach_timeout_s": 60.0,
        }
        settings.update(overrides)
        client = EnvlinkClient(ClientConfig(**settings), clock=self.clock, rng_seed=7)
        self.clients.append(client)
        return client

    def agent(self, **kwargs: Any) -> Any:
        agent = agent_module.FakeEnvAgent(
            relay_url=self.relay.url,
            ca_file=self.tls.ca_file,
            token=self.token(),
            env_id=self.env_id,
            **kwargs,
        )
        self.agents.append(agent)
        return agent

    async def connected(self, **agent_kwargs: Any) -> tuple[EnvlinkClient, Any]:
        agent = self.agent(**agent_kwargs)
        agent.start()
        await self.relay.watch.until(lambda: self.relay.env_online(self.env_id))
        client = self.client()
        await client.attach()
        return client, agent

    async def close(self) -> None:
        for client in self.clients:
            await client.close()
        for agent in self.agents:
            await agent.close()


@pytest.fixture
async def harness(relay: Any, tls: Any, signing_key: Ed25519PrivateKey) -> AsyncIterator[Harness]:
    value = Harness(relay=relay, tls=tls, key=signing_key, clock=FakeClock(start=1_000.0))
    yield value
    await value.close()


@pytest.fixture
async def relay(tls: Any, signing_key: Ed25519PrivateKey) -> AsyncIterator[Any]:
    instance = relay_module.FakeRelay(public_key=signing_key.public_key(), tls=tls)
    await instance.start()
    yield instance
    await instance.stop()
