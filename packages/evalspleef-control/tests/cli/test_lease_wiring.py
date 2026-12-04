"""The command line hands the lease manager the gateway address in-sandbox shells call (FR-SBX-03)."""

from __future__ import annotations

from pathlib import Path

import pytest

from evalspleef.control.cli.context import AppContext, Settings

PROVIDERS_YAML = """\
model_accounts: {}
sandbox_instances:
  mock:
    adapter: mock-sandbox
    config: {}
routes:
  - when: {os: linux}
    prefer: [mock]
gateway:
  internal_url: http://gateway.internal:4000
"""


def _settings(tmp_path: Path, providers_yaml: str) -> Settings:
    (tmp_path / "models.yaml").write_text("models: []\n", encoding="utf-8")
    (tmp_path / "providers.yaml").write_text(providers_yaml, encoding="utf-8")
    return Settings.from_options(
        models=tmp_path / "models.yaml",
        providers=tmp_path / "providers.yaml",
        batch=None,
        tasks_dir=tmp_path,
        templates_registry=None,
        store_url=f"sqlite:///{tmp_path}/store.sqlite3",
        events_url=f"jsonl://{tmp_path}/events",
        state_dir=tmp_path / "state",
        environ={},
    )


@pytest.mark.parametrize(
    ("extra", "host"),
    [
        ("  public_url: https://gw.public.example/v1\n", "gw.public.example"),
        ("", "gateway.internal"),
    ],
)
async def test_the_lease_manager_gets_the_public_gateway_host(
    tmp_path: Path, extra: str, host: str
) -> None:
    async with AppContext(_settings(tmp_path, PROVIDERS_YAML + extra), environ={}) as ctx:
        assert ctx.lease_manager()._gateway_host == host
