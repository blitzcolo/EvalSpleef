"""PostgreSQL tests against a throw-away real container.

Spins up ``postgres:16`` on a random host port with the docker CLI, waits for a
real connection inside a bounded readiness loop, runs the migration and CRUD
checks against the real backend, and always removes the container afterwards.
When the Docker daemon is unreachable the module skips with an explicit
message naming Docker.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import socket
import subprocess
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import psycopg
import pytest
import pytest_asyncio

from evalspleef.control.service import LeaderLease
from evalspleef.control.store import (
    GradeRepository,
    GradeRow,
    ModelSpecExistsError,
    ModelSpecRepository,
    ModelSpecRow,
    TrialRepository,
    TrialRow,
    connect,
    migrate,
)
from evalspleef.control.store import migrations as migrations_module
from evalspleef.control.store.batches import BatchStateRepository, BatchStateRow
from evalspleef.control.store.db import PostgresDatabase
from evalspleef.control.store.repos import HostRepository, RoundRepository
from evalspleef.testing.clock import FakeClock

POSTGRES_IMAGE = "postgres:16"
PULL_TIMEOUT_S = 600
POSTGRES_PASSWORD = "spleef-test"
READINESS_TIMEOUT_S = 180
CONNECT_TIMEOUT_S = 5
BACKOFF_S = 1.0
NOW = "2026-11-06T12:00:00Z"


def _docker_available() -> tuple[bool, str]:
    """Check the Docker daemon, returning (available, diagnostic message)."""
    try:
        result = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"docker CLI unreachable: {exc}"
    if result.returncode != 0:
        return False, f"docker daemon unreachable: {result.stderr.strip() or result.stdout.strip()}"
    return True, f"docker server {result.stdout.strip()}"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _spec_row(slug: str = "qwen3-32b", version: int = 1) -> ModelSpecRow:
    return ModelSpecRow(
        slug=slug,
        spec_version=version,
        family="qwen",
        roles=("target",),
        source={"vendor": "novita"},
        deployment={"adapter": "novita-dedicated"},
        declared_context_tokens=131072,
        declared_max_output_tokens=8192,
        pricing_ref="pricing/v3",
        license="apache-2.0",
        owner="eval-team",
        created_at=NOW,
    )


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    """Start postgres:16, yield a connection URL, remove the container in finally."""
    available, message = _docker_available()
    if not available:
        pytest.skip(f"Docker not usable for the PostgreSQL test: {message}")

    # Pull first, under its own deadline: on a machine without the image the pull alone can take
    # longer than starting the container is allowed to.
    pull = subprocess.run(
        ["docker", "pull", "--quiet", POSTGRES_IMAGE],
        capture_output=True,
        text=True,
        timeout=PULL_TIMEOUT_S,
        check=False,
    )
    if pull.returncode != 0:
        pytest.skip(f"Docker could not pull {POSTGRES_IMAGE}: {pull.stderr.strip()}")
    container = f"evalspleef-pg-test-{uuid.uuid4().hex[:12]}"
    port = _free_port()
    run = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--detach",
            "--name",
            container,
            "--env",
            f"POSTGRES_PASSWORD={POSTGRES_PASSWORD}",
            "--env",
            "POSTGRES_USER=postgres",
            "--env",
            "POSTGRES_DB=spleef",
            "--publish",
            f"127.0.0.1:{port}:5432",
            POSTGRES_IMAGE,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if run.returncode != 0:
        pytest.skip(f"Docker could not start {POSTGRES_IMAGE}: {run.stderr.strip()}")

    url = f"postgresql://postgres:{POSTGRES_PASSWORD}@127.0.0.1:{port}/spleef"
    try:
        # Bounded readiness loop on a real connection, one second between tries.
        deadline = time.monotonic() + READINESS_TIMEOUT_S
        while True:
            try:
                conn = psycopg.Connection.connect(url, connect_timeout=CONNECT_TIMEOUT_S)
            except psycopg.OperationalError:
                if time.monotonic() >= deadline:
                    pytest.fail(f"postgres:16 not ready within {READINESS_TIMEOUT_S}s")
                time.sleep(BACKOFF_S)
                continue
            conn.close()
            break
        yield url
    finally:
        subprocess.run(
            ["docker", "rm", "--force", "--volumes", container],
            capture_output=True,
            timeout=60,
            check=False,
        )


@pytest_asyncio.fixture
async def db(postgres_url: str) -> AsyncIterator[PostgresDatabase]:
    database = await connect(postgres_url)
    assert isinstance(database, PostgresDatabase)
    await migrate(database)
    yield database
    await database.close()


async def test_migrations_create_schema(db: PostgresDatabase) -> None:
    rows = await db.fetch(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public'"
    )
    tables = {str(row["table_name"]) for row in rows}
    assert {
        "model_spec",
        "hf_artifact",
        "endpoint",
        "endpoint_ticket",
        "probe_report",
        "provider_instance",
        "host",
        "template_build",
        "sandbox_lease",
        "gateway_key",
        "cost_ledger",
        "trial",
        "grade",
        "round",
        "artifact",
        "incident",
        "canary",
        "schema_migration",
    } <= tables


async def test_model_spec_immutability_on_postgres(db: PostgresDatabase) -> None:
    repo = ModelSpecRepository(db)
    await repo.insert(_spec_row())
    fetched = await repo.get("qwen3-32b", 1)
    assert fetched is not None
    assert fetched.roles == ("target",)
    assert fetched.source == {"vendor": "novita"}
    with pytest.raises(ModelSpecExistsError):
        await repo.insert(_spec_row())


async def test_trial_roundtrip_and_transaction_rollback(db: PostgresDatabase) -> None:
    repo = TrialRepository(db)
    row = TrialRow(
        trial_id="web-001.m.s.e1.t01",
        batch_id="2026-11-b1",
        task_id="web-001",
        model="m",
        shell="s",
        state="pending",
        validity="pending",
        created_at=NOW,
        updated_at=NOW,
    )
    await repo.upsert(row)
    await repo.update_state("2026-11-b1", "web-001.m.s.e1.t01", "leased", updated_at=NOW)
    fetched = await repo.get("2026-11-b1", "web-001.m.s.e1.t01")
    assert fetched is not None and fetched.state == "leased"

    with pytest.raises(RuntimeError, match="boom"):
        async with db.transaction():
            await repo.update_state("2026-11-b1", "web-001.m.s.e1.t01", "scored")
            raise RuntimeError("boom")
    rolled_back = await repo.get("2026-11-b1", "web-001.m.s.e1.t01")
    assert rolled_back is not None and rolled_back.state == "leased"


async def test_two_batches_with_the_same_config_coexist(db: PostgresDatabase) -> None:
    """Identical trial ids under two batches stay separate rows (NFR-01 rerun stability)."""
    trials = TrialRepository(db)
    grades = GradeRepository(db)
    for batch in ("2026-11-b1", "2026-11-b2"):
        await trials.upsert(
            TrialRow(
                trial_id="web-001.m.s.e1.t01",
                batch_id=batch,
                task_id="web-001",
                model="m",
                shell="s",
                state="scored",
                validity="valid",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        await grades.insert(
            GradeRow(
                trial_id="web-001.m.s.e1.t01",
                batch_id=batch,
                version=1,
                tier="A",
                status="final",
                decided_by="auto",
                payload={"rule": "G-FIXTURE"},
                created_at=NOW,
            )
        )
    assert len(await trials.list_by_batch("2026-11-b1")) == 1
    assert len(await trials.list_by_batch("2026-11-b2")) == 1
    assert (await trials.get("2026-11-b1", "web-001.m.s.e1.t01")).batch_id == "2026-11-b1"  # type: ignore[union-attr]
    for batch in ("2026-11-b1", "2026-11-b2"):
        versions = await grades.list_by_trial(batch, "web-001.m.s.e1.t01")
        assert [(g.version, g.tier) for g in versions] == [(1, "A")]


async def test_the_control_lease_admits_one_holder_on_postgres(
    postgres_url: str, db: PostgresDatabase
) -> None:
    other = await connect(postgres_url)
    try:
        clock = FakeClock(1_800_000_000.0)
        first = LeaderLease(db, holder="a", clock=clock, ttl_s=30.0)
        second = LeaderLease(other, holder="b", clock=clock, ttl_s=30.0)
        assert await first.claim()
        assert not await second.claim()
        clock.advance(31)
        assert await second.claim()
        assert not await first.claim()
    finally:
        await other.close()


EARLIER_BUILD_HEAD = "0002_endpoint_benchmark.sql"
"""The last migration of a build before trial projections were batch-scoped."""


@pytest_asyncio.fixture
async def earlier_db(
    postgres_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[PostgresDatabase]:
    """A fresh database migrated only up to ``EARLIER_BUILD_HEAD``, as that build left it."""
    name = f"spleef_upgrade_{uuid.uuid4().hex[:8]}"
    with psycopg.Connection.connect(postgres_url, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    earlier = tmp_path / "migrations"
    earlier.mkdir()
    for script in sorted(migrations_module.MIGRATIONS_DIR.glob("*.sql")):
        if script.name <= EARLIER_BUILD_HEAD:
            shutil.copy(script, earlier / script.name)
    database = await connect(f"{postgres_url.rsplit('/', 1)[0]}/{name}")
    assert isinstance(database, PostgresDatabase)
    with monkeypatch.context() as patch:
        patch.setattr(migrations_module, "MIGRATIONS_DIR", earlier)
        assert (await migrate(database))[-1] == EARLIER_BUILD_HEAD
    yield database
    await database.close()


async def test_migrating_a_populated_earlier_database_keeps_its_data(
    earlier_db: PostgresDatabase,
) -> None:
    """Rows an earlier build wrote survive the upgrade to head and read back through the app."""
    db = earlier_db
    await ModelSpecRepository(db).insert(_spec_row())
    trials = [
        ("web-001.m.s.e1.t01", "scored", "valid"),
        ("web-001.m.s.e1.t02", "running", "pending"),
    ]
    for trial_id, state, validity in trials:
        await db.execute(
            "INSERT INTO trial (trial_id, batch_id, cell, task_id, model, shell, state, validity,"
            " epoch, idx, extensions, created_at, updated_at)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (trial_id, "2026-10-b1", "web-001|m|s", "web-001", "m", "s", state, validity,
             1, 0, json.dumps({"endpoint_id": "ep_m_1"}), NOW, NOW),
        )  # fmt: skip
    for version, tier in ((1, "B"), (2, "A")):
        await db.execute(
            "INSERT INTO grade (trial_id, version, tier, status, decided_by, rule_id, payload,"
            " created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            ("web-001.m.s.e1.t01", version, tier, "final", "auto", "G-04",
             json.dumps({"tier": tier}), NOW),
        )  # fmt: skip
    await db.execute(
        "INSERT INTO round (trial_id, round_no, started_at, stopped_at, agent_steps, payload)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        ("web-001.m.s.e1.t01", 1, NOW, NOW, 7, json.dumps({"stop_reason": "completed"})),
    )
    await db.execute(
        "INSERT INTO host (host_id, instance, os, hw, hostd_version, state, last_heartbeat)"
        " VALUES (%s, %s, %s, %s, %s, %s, %s)",
        ("mini-01", "remote-mini", "macos", "arm64", "0.1.0", "active", NOW),
    )

    assert await migrate(db) == [
        "0003_batch_scoped_trial_keys.sql",
        "0004_resident_service.sql",
        "0005_host_registry.sql",
        "0006_sandbox_lease_expiry.sql",
    ]
    host = await HostRepository(db).get("mini-01")
    assert host is not None
    assert (host.state, host.last_heartbeat, host.registered_at, host.info) == (
        "active",
        NOW,
        "",
        {},
    )

    scored = await TrialRepository(db).get("2026-10-b1", "web-001.m.s.e1.t01")
    assert scored is not None
    assert (scored.state, scored.validity, scored.cell) == ("scored", "valid", "web-001|m|s")
    assert scored.extensions == {"endpoint_id": "ep_m_1"}
    listed = await TrialRepository(db).list_by_batch("2026-10-b1")
    assert [(row.trial_id, row.state) for row in listed] == [
        ("web-001.m.s.e1.t01", "scored"),
        ("web-001.m.s.e1.t02", "running"),
    ]
    grades = await GradeRepository(db).list_by_trial("2026-10-b1", "web-001.m.s.e1.t01")
    assert [(g.version, g.tier, g.batch_id, g.payload) for g in grades] == [
        (1, "B", "2026-10-b1", {"tier": "B"}),
        (2, "A", "2026-10-b1", {"tier": "A"}),
    ]
    rounds = await RoundRepository(db).list_by_trial("2026-10-b1", "web-001.m.s.e1.t01")
    assert [(r.round_no, r.agent_steps, r.payload) for r in rounds] == [
        (1, 7, {"stop_reason": "completed"})
    ]
    spec = await ModelSpecRepository(db).get("qwen3-32b", 1)
    assert spec is not None and spec.roles == ("target",)
    # The upgraded schema accepts what the current build writes: a rerun of the same trial id.
    await TrialRepository(db).upsert(dataclasses.replace(scored, batch_id="2026-10-b2"))
    assert len(await TrialRepository(db).list_by_batch("2026-10-b2")) == 1
    await BatchStateRepository(db).upsert(BatchStateRow("2026-10-b2", "running", (), 1, NOW))


async def test_batch_state_upsert_on_postgres(db: PostgresDatabase) -> None:
    batches = BatchStateRepository(db)
    row = BatchStateRow("2026-11-pg", "running", ("ep_a",), 2, NOW)
    await batches.upsert(row)
    await batches.upsert(BatchStateRow("2026-11-pg", "graded", ("ep_a",), 3, NOW))
    assert await batches.get("2026-11-pg") == BatchStateRow(
        "2026-11-pg", "graded", ("ep_a",), 3, NOW
    )
