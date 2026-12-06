"""Extending a container's lifetime past its creation label, on the real Docker daemon."""

from __future__ import annotations

import time
from typing import Any


async def _name(provider: Any, sandbox_id: str) -> str:
    details = await provider.client().containers.container(sandbox_id).show()
    return str(details["Name"])


async def test_an_extended_container_survives_the_sweep_and_the_reaper(
    provider: Any, spec_factory: Any
) -> None:
    sandbox = await provider.create(spec_factory("lifetime-1", max_lifetime_s=0))
    until = int(time.time()) + 3600
    try:
        assert provider.capabilities().lifetime_extension
        await sandbox.extend_lifetime(until)
        await sandbox.extend_lifetime(until - 600)  # never moves it earlier

        assert (await _name(provider, sandbox.id)).endswith(f".expires-{until}")
        await provider._sweep_once()
        assert await provider.reap({"trial": "lifetime-1"}, older_than_s=0) == 0
        (entry,) = await provider.list({"trial": "lifetime-1"})
        assert entry["state"] == "running"
        # Past the extension the TTL sweep removes it like any other expired container.
        await provider._sweep_once(now=until + 1)
        assert await provider.list({"trial": "lifetime-1"}) == []
    finally:
        await sandbox.destroy()
