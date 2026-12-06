"""The resident service's reap duty with a dial-out instance configured (TECH-DESIGN 7.5)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from evalspleef.control.cli.context import AppContext, Settings
from evalspleef.control.probes.clock import SystemClock, iso_utc
from evalspleef.control.service import (
    ALERT_STREAM,
    AlertLog,
    BatchOwnerLeases,
    Duties,
    Duty,
    LeaderLease,
    ResidentService,
    ServiceStores,
)
from evalspleef.control.store import BatchStateRepository, BatchStateRow
from evalspleef.spi.caps import Arch, NetMode, OSFamily
from evalspleef.spi.sandbox import NetworkPolicy, Resources, SandboxSpec, TemplateRef

BATCH = "2026-12-b1"
PROVIDERS_YAML = """\
model_accounts: {}
sandbox_instances:
  remote-mini:
    adapter: remote
    config: {host_id: mini-01, provider: docker}
  mock:
    adapter: mock-sandbox
    config: {}
routes:
  - when: {os: linux}
    prefer: [mock]
hostd_gateway:
  registration_port: 7443
  gateway_port: 7444
  ca_cert_file: /nonexistent/ca.pem
  ca_key_ref: env://UNUSED_CA_KEY
"""


def _settings(tmp_path: Path) -> Settings:
    (tmp_path / "models.yaml").write_text("models: []\n", encoding="utf-8")
    (tmp_path / "providers.yaml").write_text(PROVIDERS_YAML, encoding="utf-8")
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


def _orphan_spec() -> SandboxSpec:
    return SandboxSpec(
        trial_id="logic-001.m.terminus.e1.t01",
        lease_id="lse_orphan",
        role="agent",
        os=OSFamily.LINUX,
        arch=Arch.ARM64,
        template=TemplateRef(kind="oci", ref="mock", digest="sha256:" + "0" * 64),
        resources=Resources(cpus=1, memory_mb=256, disk_mb=512),
        network=NetworkPolicy(mode=NetMode.OFF),
        max_lifetime_s=600,
        labels={"batch": BATCH, "lease": "lse_orphan", "trial": "logic-001.m.terminus.e1.t01"},
    )


async def test_reap_skips_the_dial_out_instance_and_reaps_a_reachable_orphan(
    tmp_path: Path,
) -> None:
    clock = SystemClock()
    async with AppContext(_settings(tmp_path), environ={}) as ctx:
        mock = ctx.providers.sandbox_instance("mock")
        await mock.create(_orphan_spec())
        await BatchStateRepository(ctx.db).upsert(
            BatchStateRow(BATCH, "running", (), 1, iso_utc(clock.now()))
        )
        stores = ServiceStores(
            events=ctx.events,
            batches=BatchStateRepository(ctx.db),
            trials=ctx.trials,
            grades=ctx.grades,
            hosts=ctx.hosts,
            endpoints=ctx.endpoints,
            owners=BatchOwnerLeases(ctx.db, holder="control-service", clock=clock),
        )
        alerts = AlertLog(ctx.events, clock=clock, actor="control-service")
        duties = Duties(
            stores,
            alerts=alerts,
            clock=clock,
            endpoint_manager=None,
            lease_manager=ctx.orphan_reaper(
                now=lambda: datetime.fromtimestamp(clock.now(), UTC), orphan_after_s=0
            ),
            hf_token_expiry={},
        )
        service = ResidentService(
            leader=LeaderLease(ctx.db, holder="test", clock=clock, ttl_s=30),
            duties=[Duty("reap", 600.0, duties.reap_orphans)],
            clock=clock,
            notices=alerts,
            on_leadership=duties.on_leadership,
            log=lambda _message: None,
        )

        assert await service.tick() == ["reap"]

        notices = [e.payload.get("kind") for e in await ctx.events.read(ALERT_STREAM)]
        assert "duty_failed" not in notices
        reaped = [
            e.payload["provider"]
            for e in await ctx.events.read(BATCH)
            if str(e.type) == "sandbox.orphan.reaped"
        ]
        assert reaped == ["mock"]
        assert await mock.list({"batch": BATCH}) == []
