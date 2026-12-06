"""In-sandbox shells get the gateway's public URL; remote-tools keep the internal one."""

from __future__ import annotations

from pathlib import Path

from evalspleef.control.batch.executor import PlannedTrial
from evalspleef.control.cli.context import AppContext, Settings
from evalspleef.spi.caps import Arch, Isolation, NetMode, OSFamily, RuntimeRequirements
from evalspleef.spi.sandbox import TemplateRef

TASKS_DIR = Path(__file__).parents[4] / "tasks"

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
  internal_url: http://internal.test:8711
  public_url: http://public.test:8711
"""


def _trial(shell: str) -> PlannedTrial:
    return PlannedTrial(
        trial_id=f"logic-001.ds-v4-1-flash.{shell}.e1.t01",
        batch_id="2026-12-b1",
        cell_id=f"logic-001.ds-v4-1-flash.{shell}",
        task_id="logic-001",
        model="ds-v4-1-flash",
        shell=shell,
        epoch=1,
        index=1,
        requirements=RuntimeRequirements(
            os=OSFamily.LINUX,
            arch=frozenset({Arch.ARM64}),
            min_isolation=Isolation.L1,
            network=NetMode.OFF,
        ),
        template=TemplateRef(
            kind="oci", ref="llm-eval/logic-001:local", digest="sha256:" + "0" * 64
        ),
        agent_routes=("mock",),
        verifier_routes=("mock",),
        endpoint_id="ep_test",
    )


def _settings(tmp_path: Path, providers_yaml: str) -> Settings:
    (tmp_path / "models.yaml").write_text("models: []\n", encoding="utf-8")
    (tmp_path / "providers.yaml").write_text(providers_yaml, encoding="utf-8")
    environ = {
        "SPLEEF_GATEWAY_ADMIN_URL": "http://gw.test",
        "SPLEEF_GATEWAY_ADMIN_TOKEN": "t",
    }
    return Settings.from_options(
        models=tmp_path / "models.yaml",
        providers=tmp_path / "providers.yaml",
        batch=None,
        tasks_dir=TASKS_DIR,
        templates_registry=None,
        store_url=f"sqlite:///{tmp_path}/store.sqlite3",
        events_url=f"jsonl://{tmp_path}/events",
        state_dir=tmp_path / "state",
        environ=environ,
    )


async def test_in_sandbox_shells_resolve_the_public_gateway_url(tmp_path: Path) -> None:
    async with AppContext(_settings(tmp_path, PROVIDERS_YAML)) as ctx:
        runner = ctx.make_trial_runner(gateway_url="http://internal.test:8711")

        native = runner.resolve(_trial("claude-code"))
        unified = runner.resolve(_trial("terminus"))

    assert native.endpoint.gateway_url == "http://public.test:8711/v1"
    assert unified.endpoint.gateway_url == "http://internal.test:8711/v1"


async def test_without_a_public_url_in_sandbox_shells_fall_back_to_the_data_url(
    tmp_path: Path,
) -> None:
    providers = PROVIDERS_YAML.replace("  public_url: http://public.test:8711\n", "")
    async with AppContext(_settings(tmp_path, providers)) as ctx:
        runner = ctx.make_trial_runner(gateway_url="http://internal.test:8711")

        native = runner.resolve(_trial("claude-code"))

    assert native.endpoint.gateway_url == "http://internal.test:8711/v1"
