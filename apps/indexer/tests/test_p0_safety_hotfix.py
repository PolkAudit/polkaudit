"""Regression tests for the P0 production safety hotfix:
- deploy/alibaba/prune-old-blocks.sh
- deploy/alibaba/remote-deploy.sh

Runs against disposable local PostgreSQL 16 (never production).
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import func, select, text

from src.identity import extrinsic_event_key, system_event_key
from src.models import (
    Block,
    DeadLetterQueue,
    Extrinsic,
    IndexerCursor,
    ProcessedBlock,
    Proposal,
    TreasurySpend,
    Vote,
)
from src.persistence import advance_cursor
from src.writer_lock import ADVISORY_LOCK_KEY, WriterLock

REPO = Path(__file__).resolve().parents[3]
PRUNE_SCRIPT = REPO / "deploy" / "alibaba" / "prune-old-blocks.sh"
DEPLOY_SCRIPT = REPO / "deploy" / "alibaba" / "remote-deploy.sh"

# Verified dedicated prune advisory lock: 0x504F4C4B5052554E = "POLKPRUN"
PRUNE_LOCK_KEY = 5786927932548207950
PRUNE_LOCK_CLASSID = 1347374155
PRUNE_LOCK_OBJID = 1347573070

FWD_START = 33761048
FWD_TIP = 33761200
RETAIN = 100
CUTOFF = FWD_TIP - RETAIN  # 33761100

pytestmark = pytest.mark.skipif(shutil.which("psql") is None, reason="psql required")


def _psql_url(database_url: str) -> str:
    assert "localhost" in database_url or "127.0.0.1" in database_url
    return database_url.replace("+asyncpg", "")


def _run_prune(
    database_url: str,
    retain: str | int = RETAIN,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "ENV_FILE": "/nonexistent/polkaudit-indexer.env",
        "DATABASE_URL": _psql_url(database_url),
        "RETAIN_BLOCKS": str(retain),
        **(extra_env or {}),
    }
    return subprocess.run(
        ["bash", str(PRUNE_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
    )


async def _seed_production_like_state(session_maker):
    """Seed dense forward window, governance rows below cutoff, and historical DLQ rows."""
    async with session_maker() as s:
        s.add(
            IndexerCursor(
                id=1,
                range_start=FWD_START,
                contiguous_through=FWD_TIP,
                historical_gaps=[
                    {"start": 1, "end": FWD_START - 1, "reason": "below_verified_range"}
                ],
                coverage_complete=0,
            )
        )
        for bn in range(FWD_START, FWD_TIP + 1):
            h = f"0x{bn:064x}"
            s.add(ProcessedBlock(block_number=bn, block_hash=h))
            s.add(
                Block(
                    block_number=bn,
                    block_hash=h,
                    parent_hash=f"0x{(bn - 1):064x}",
                    events_count=2,
                    extrinsics_count=1,
                )
            )
            s.add(
                Extrinsic(
                    block_number=bn,
                    extrinsic_index=0,
                    event_key=extrinsic_event_key(bn, 0, "Timestamp", "set", block_hash=h),
                    extrinsic_hash=f"0xext{bn}",
                    module="Timestamp",
                    call="set",
                    success="True",
                )
            )

        # Durable governance records below cutoff (must NEVER be pruned)
        gov_bn = FWD_START + 5
        gov_hash = f"0x{gov_bn:064x}"
        s.add(
            Proposal(
                proposal_index=1674,
                event_key=system_event_key(gov_bn, 0, "Referenda", "Submitted", block_hash=gov_hash),
                block_number=gov_bn,
                event_index=0,
                source="event",
                section="Referenda",
                method="Submitted",
                proposer="1abc",
                status="Submitted",
            )
        )
        s.add(
            Vote(
                proposal_index=1674,
                event_key=extrinsic_event_key(gov_bn, 1, "ConvictionVoting", "vote", block_hash=gov_hash),
                block_number=gov_bn,
                extrinsic_index=1,
                source="extrinsic",
                voter="1voter",
                vote="Aye",
                balance="10000000000",
            )
        )
        s.add(
            TreasurySpend(
                event_key=system_event_key(gov_bn, 2, "Treasury", "AssetSpendApproved", block_hash=gov_hash),
                block_number=gov_bn,
                event_index=2,
                source="event",
                beneficiary="1benef",
                value="50000000000",
            )
        )

        # Historical DLQ rows below & above cutoff (must NEVER be purged without authorization)
        s.add(DeadLetterQueue(block_number=FWD_START + 1, error_message="historical incident row 1"))
        s.add(DeadLetterQueue(block_number=FWD_START + 10, error_message="historical incident row 2"))
        s.add(DeadLetterQueue(block_number=FWD_TIP, error_message="recent row"))
        await s.commit()


# ---------------------------------------------------------------------------
# 1. Shell syntax & advisory lock representation verification
# ---------------------------------------------------------------------------


def test_shell_scripts_syntax_valid():
    for script in (PRUNE_SCRIPT, DEPLOY_SCRIPT):
        proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert proc.returncode == 0, f"{script}: {proc.stderr}"


@pytest.mark.asyncio
async def test_prune_lock_key_postgres_representation(engine):
    assert PRUNE_LOCK_KEY != ADVISORY_LOCK_KEY
    async with engine.connect() as conn:
        async with conn.begin():
            got = await conn.scalar(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": PRUNE_LOCK_KEY})
            assert got is True
            row = (
                await conn.execute(
                    text(
                        """
                        SELECT classid, objid, objsubid,
                               ((classid::bigint << 32) | objid::bigint) AS key_val,
                               upper(to_hex((classid::bigint << 32) | objid::bigint)) AS hex_val
                          FROM pg_locks
                         WHERE locktype = 'advisory'
                           AND pid = pg_backend_pid()
                           AND objsubid = 1
                           AND classid = :cid
                           AND objid = :oid
                        """
                    ),
                    {"cid": PRUNE_LOCK_CLASSID, "oid": PRUNE_LOCK_OBJID},
                )
            ).one()
            assert row.classid == PRUNE_LOCK_CLASSID
            assert row.objid == PRUNE_LOCK_OBJID
            assert row.objsubid == 1
            assert row.key_val == PRUNE_LOCK_KEY
            assert row.hex_val == "504F4C4B5052554E"


# ---------------------------------------------------------------------------
# 2. Prune tests: current schema, future island schema, invalid inputs,
#    cursor inconsistency, concurrency serialization, live indexer compatibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prune_current_production_schema_preserves_cursor_gov_and_dlq(
    session_maker, engine, database_url
):
    """Pre-i9 production shape: drop island table so prune reports islands_table=f."""
    await _seed_production_like_state(session_maker)
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE IF EXISTS historical_island_blocks"))
    try:
        proc = _run_prune(database_url, retain=RETAIN)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        out = proc.stdout + proc.stderr

        expected_deleted = CUTOFF - FWD_START  # 52
        assert f"logical_coverage=[{FWD_START}..{FWD_TIP}]" in out
        assert f"physical_retention_cutoff={CUTOFF}" in out
        assert f"physical_min_retained={CUTOFF}" in out
        assert "islands_table=f" in out
        assert f"deleted_extrinsics={expected_deleted}" in out
        assert f"deleted_blocks={expected_deleted}" in out
        assert f"deleted_processed_blocks={expected_deleted}" in out
        assert "dead_letter_queue=preserved" in out
        assert "Running non-blocking VACUUM (ANALYZE)" in out

        async with session_maker() as s:
            assert await s.scalar(select(func.min(ProcessedBlock.block_number))) == CUTOFF
            assert await s.scalar(select(func.max(ProcessedBlock.block_number))) == FWD_TIP
            assert await s.scalar(select(func.count(ProcessedBlock.block_number))) == FWD_TIP - CUTOFF + 1
            assert await s.scalar(select(func.count(Block.id))) == FWD_TIP - CUTOFF + 1
            assert await s.scalar(select(func.count(Extrinsic.id))) == FWD_TIP - CUTOFF + 1

            # Cursor coverage metadata untouched
            cur = await s.get(IndexerCursor, 1)
            assert cur.range_start == FWD_START
            assert cur.contiguous_through == FWD_TIP
            assert cur.historical_gaps == [
                {"start": 1, "end": FWD_START - 1, "reason": "below_verified_range"}
            ]
            assert cur.coverage_complete == 0

            # Governance & DLQ untouched
            assert await s.scalar(select(func.count(Proposal.id))) == 1
            assert await s.scalar(select(func.count(Vote.id))) == 1
            assert await s.scalar(select(func.count(TreasurySpend.id))) == 1
            assert await s.scalar(select(func.count(DeadLetterQueue.id))) == 3

        # Idempotent second run: 0 deleted, skips VACUUM
        proc2 = _run_prune(database_url, retain=RETAIN)
        assert proc2.returncode == 0, proc2.stdout + proc2.stderr
        out2 = proc2.stdout + proc2.stderr
        assert "deleted_extrinsics=0 deleted_blocks=0 deleted_processed_blocks=0" in out2
        assert "Skipping VACUUM (ANALYZE): 0 raw-block rows deleted." in out2
    finally:
        from src.models import HistoricalIslandBlock

        async with engine.begin() as conn:
            await conn.run_sync(HistoricalIslandBlock.__table__.create, checkfirst=True)


@pytest.mark.asyncio
async def test_prune_future_island_schema_protects_island_blocks(
    session_maker, engine, database_url
):
    await _seed_production_like_state(session_maker)
    island_heights = [26863938, 28040602]

    # Table may already exist via HistoricalIslandBlock model (P0–8A); ensure present.
    async with engine.begin() as conn:
        await conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS historical_island_blocks (
                    block_number BIGINT PRIMARY KEY,
                    block_hash VARCHAR NOT NULL,
                    source VARCHAR NOT NULL DEFAULT 'island_ingest',
                    status VARCHAR NOT NULL DEFAULT 'ok',
                    ingested_at TIMESTAMPTZ DEFAULT now()
                )
                """
            )
        )
    try:
        async with session_maker() as s:
            for bn in island_heights:
                h = f"0x{bn:064x}"
                s.add(ProcessedBlock(block_number=bn, block_hash=h))
                s.add(Block(block_number=bn, block_hash=h, parent_hash="0x0", events_count=1, extrinsics_count=1))
                s.add(
                    Extrinsic(
                        block_number=bn,
                        extrinsic_index=3,
                        event_key=extrinsic_event_key(bn, 3, "ConvictionVoting", "vote", block_hash=h),
                        extrinsic_hash=f"0xisl{bn}",
                        module="ConvictionVoting",
                        call="vote",
                        success="True",
                    )
                )
                await s.execute(
                    text(
                        "INSERT INTO historical_island_blocks (block_number, block_hash, source, status) "
                        "VALUES (:bn, :h, 'island_ingest', 'ok')"
                    ),
                    {"bn": bn, "h": h},
                )
            await s.commit()

        proc = _run_prune(database_url, retain=RETAIN)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        out = proc.stdout + proc.stderr
        assert "islands_table=t" in out
        assert f"deleted_processed_blocks={CUTOFF - FWD_START}" in out

        async with session_maker() as s:
            for bn in island_heights:
                assert await s.get(ProcessedBlock, bn) is not None
                assert await s.scalar(select(func.count(Block.id)).where(Block.block_number == bn)) == 1
                assert await s.scalar(select(func.count(Extrinsic.id)).where(Extrinsic.block_number == bn)) == 1
            # Forward rows below cutoff were pruned; window retained
            fwd_below = await s.scalar(
                select(func.count(ProcessedBlock.block_number)).where(
                    ProcessedBlock.block_number >= FWD_START,
                    ProcessedBlock.block_number < CUTOFF,
                )
            )
            assert fwd_below == 0
            assert await s.scalar(select(func.max(ProcessedBlock.block_number))) == FWD_TIP
            assert await s.scalar(select(func.count(DeadLetterQueue.id))) == 3
    finally:
        async with engine.begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS historical_island_blocks"))


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_retain", ["0", "-10", "abc", "", "100; DROP TABLE blocks;"])
async def test_prune_rejects_invalid_retain_blocks(session_maker, database_url, bad_retain):
    await _seed_production_like_state(session_maker)
    proc = _run_prune(database_url, retain=bad_retain)
    assert proc.returncode != 0
    assert "RETAIN_BLOCKS must be a positive integer" in (proc.stdout + proc.stderr)
    async with session_maker() as s:
        assert await s.scalar(select(func.count(ProcessedBlock.block_number))) == FWD_TIP - FWD_START + 1


@pytest.mark.asyncio
async def test_prune_aborts_on_cursor_inconsistency(session_maker, database_url):
    await _seed_production_like_state(session_maker)
    # Reproduce Nov 10 split-brain pattern: MAX(processed_blocks) > contiguous_through
    async with session_maker() as s:
        extra_bn = FWD_TIP + 1
        s.add(ProcessedBlock(block_number=extra_bn, block_hash=f"0x{extra_bn:064x}"))
        await s.commit()

    proc = _run_prune(database_url, retain=RETAIN)
    assert proc.returncode != 0
    assert "cursor inconsistency" in (proc.stdout + proc.stderr)

    # Zero rows deleted
    async with session_maker() as s:
        assert await s.scalar(select(func.min(ProcessedBlock.block_number))) == FWD_START
        assert await s.scalar(select(func.count(ProcessedBlock.block_number))) == (FWD_TIP - FWD_START + 2)


@pytest.mark.asyncio
async def test_prune_aborts_when_cursor_row_missing_on_nonempty_db(session_maker, database_url):
    await _seed_production_like_state(session_maker)
    async with session_maker() as s:
        await s.execute(text("DELETE FROM indexer_cursor"))
        await s.commit()

    proc = _run_prune(database_url, retain=RETAIN)
    assert proc.returncode != 0
    assert "indexer_cursor singleton row is missing" in (proc.stdout + proc.stderr)
    async with session_maker() as s:
        assert await s.scalar(select(func.min(ProcessedBlock.block_number))) == FWD_START


@pytest.mark.asyncio
async def test_prune_serializes_concurrent_runs_via_dedicated_lock(
    session_maker, engine, database_url
):
    await _seed_production_like_state(session_maker)
    async with engine.connect() as holder:
        got = await holder.scalar(text("SELECT pg_try_advisory_lock(:k)"), {"k": PRUNE_LOCK_KEY})
        assert got is True
        try:
            proc_skipped = _run_prune(database_url, retain=RETAIN)
            assert proc_skipped.returncode == 0, proc_skipped.stdout + proc_skipped.stderr
            assert "PRUNE_SKIPPED" in (proc_skipped.stdout + proc_skipped.stderr)
            # Zero rows deleted while lock held
            async with session_maker() as s:
                assert await s.scalar(select(func.min(ProcessedBlock.block_number))) == FWD_START
        finally:
            await holder.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": PRUNE_LOCK_KEY})

    # After lock release, prune proceeds normally
    proc_ok = _run_prune(database_url, retain=RETAIN)
    assert proc_ok.returncode == 0, proc_ok.stdout + proc_ok.stderr
    assert "PRUNE_SUMMARY:" in (proc_ok.stdout + proc_ok.stderr)
    async with session_maker() as s:
        assert await s.scalar(select(func.min(ProcessedBlock.block_number))) == CUTOFF


@pytest.mark.asyncio
async def test_prune_does_not_interrupt_live_forward_indexing(session_maker, engine, database_url):
    await _seed_production_like_state(session_maker)
    # Live indexer holds its exclusive WriterLock continuously
    lock = WriterLock(engine)
    await lock.acquire()
    try:
        proc = _run_prune(database_url, retain=RETAIN)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "PRUNE_SUMMARY:" in (proc.stdout + proc.stderr)

        # Next contiguous block commits cleanly right after prune
        next_bn = FWD_TIP + 1
        next_h = f"0x{next_bn:064x}"
        async with session_maker() as s:
            s.add(Block(block_number=next_bn, block_hash=next_h, parent_hash=f"0x{FWD_TIP:064x}", events_count=1, extrinsics_count=1))
            s.add(ProcessedBlock(block_number=next_bn, block_hash=next_h))
            await advance_cursor(s, next_bn)
            await s.commit()

        async with session_maker() as s:
            cur = await s.get(IndexerCursor, 1)
            assert cur.range_start == FWD_START
            assert cur.contiguous_through == next_bn
            assert await s.scalar(select(func.max(ProcessedBlock.block_number))) == next_bn
    finally:
        await lock.release()


# ---------------------------------------------------------------------------
# 3. Deployment ordering & fail-closed tests for deploy/alibaba/remote-deploy.sh
# ---------------------------------------------------------------------------


def _make_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _build_deploy_harness(
    tmp_path: Path,
    database_url: str,
    *,
    alembic_rc: int = 0,
    indexer_health_rc: int = 0,
    indexer_health_body: str = '{"status": "healthy", "database": "connected"}',
    indexer_active_after_restart: bool = True,
    stop_never_exits: bool = False,
    acquire_writer_lock_on_restart: bool = True,
    inject_dlq_on_restart: bool = False,
):
    """Create an isolated fake host layout using real PostgreSQL + stubbed systemctl/curl/alembic."""
    install_dir = tmp_path / "opt_polkaudit"
    env_dir = tmp_path / "etc_polkaudit"
    systemd_dir = tmp_path / "systemd"
    bin_dir = tmp_path / "bin"
    state_dir = tmp_path / "state"
    for d in (
        install_dir / "deploy" / "alibaba",
        install_dir / "apps" / "indexer" / "venv" / "bin",
        install_dir / "apps" / "backend" / "venv" / "bin",
        env_dir,
        systemd_dir,
        bin_dir,
        state_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    shutil.copy2(DEPLOY_SCRIPT, install_dir / "deploy" / "alibaba" / "remote-deploy.sh")
    (install_dir / "deploy" / "alibaba" / "polkaudit-indexer.service").write_text(
        "[Service]\nUser=polkaudit\nGroup=polkaudit\n"
    )

    psql_url = _psql_url(database_url)
    (env_dir / "indexer.env").write_text(f"DATABASE_URL={database_url}\n")
    (env_dir / "backend.env").write_text(f"DATABASE_URL={database_url}\n")

    events_log = state_dir / "events.log"
    events_log.write_text("")
    idx_state_file = state_dir / "indexer.state"
    idx_state_file.write_text("active:12345")
    lock_pid_file = state_dir / "lock_holder.pid"

    # Stub pip (no-op)
    for app in ("indexer", "backend"):
        _make_executable(
            install_dir / "apps" / app / "venv" / "bin" / "pip",
            f"#!/usr/bin/env bash\necho 'pip:{app}' >> '{events_log}'\nexit 0\n",
        )

    # Stub alembic: records exact state of indexer when alembic runs
    _make_executable(
        install_dir / "apps" / "backend" / "venv" / "bin" / "alembic",
        f"""#!/usr/bin/env bash
echo "alembic:$* indexer_state=$(cat '{idx_state_file}')" >> '{events_log}'
exit {alembic_rc}
""",
    )

    # Stub git (sync no-op)
    _make_executable(
        bin_dir / "git",
        """#!/usr/bin/env bash
if [[ "$*" == *"rev-parse"* ]]; then echo "abc1a21"; fi
exit 0
""",
    )

    # Stub sudo (executes directly in current test user)
    _make_executable(
        bin_dir / "sudo",
        """#!/usr/bin/env bash
if [[ "${1:-}" == "-u" ]]; then shift 2; fi
exec "$@"
""",
    )

    # Stub journalctl
    _make_executable(bin_dir / "journalctl", "#!/usr/bin/env bash\necho 'stub journalctl'\nexit 0\n")

    # Helper script that holds PG advisory lock 5786927932296741961 in background while "indexer" runs
    lock_holder = state_dir / "hold_lock.py"
    lock_holder.write_text(
        f"""import signal, sys, time, subprocess
proc = subprocess.Popen(
    ["psql", {psql_url!r}, "-X", "-v", "ON_ERROR_STOP=1"],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
)
proc.stdin.write("SELECT pg_try_advisory_lock({ADVISORY_LOCK_KEY});\\n")
proc.stdin.flush()
stop = False
def _h(s, f):
    global stop
    stop = True
signal.signal(signal.SIGTERM, _h)
signal.signal(signal.SIGINT, _h)
while not stop:
    time.sleep(0.05)
proc.terminate()
proc.wait(timeout=5)
"""
    )

    # Stub systemctl
    _make_executable(
        bin_dir / "systemctl",
        f"""#!/usr/bin/env bash
cmd="${{1:-}}"
shift || true
case "$cmd" in
  cat)
    exit 0
    ;;
  stop)
    echo "systemctl:stop:$*" >> '{events_log}'
    if [[ "$*" == *"polkaudit-indexer"* && "{1 if stop_never_exits else 0}" == "0" ]]; then
      echo "inactive:0" > '{idx_state_file}'
      if [[ -f '{lock_pid_file}' ]]; then
        kill "$(cat '{lock_pid_file}')" 2>/dev/null || true
        rm -f '{lock_pid_file}'
      fi
    fi
    exit 0
    ;;
  show)
    unit="$1"; shift
    st="$(cat '{idx_state_file}')"
    act="${{st%%:*}}"
    pid="${{st##*:}}"
    if [[ "$*" == *"MainPID"* ]]; then echo "$pid";
    elif [[ "$*" == *"ActiveState"* ]]; then echo "$act";
    elif [[ "$*" == *"SubState"* ]]; then
      [[ "$act" == "active" ]] && echo "running" || echo "dead"
    fi
    exit 0
    ;;
  restart)
    echo "systemctl:restart:$*" >> '{events_log}'
    if [[ "$*" == *"polkaudit-indexer"* ]]; then
      if [[ "{1 if indexer_active_after_restart else 0}" == "1" ]]; then
        echo "active:22222" > '{idx_state_file}'
        if [[ "{1 if acquire_writer_lock_on_restart else 0}" == "1" ]]; then
          python3 '{lock_holder}' >/dev/null 2>&1 &
          echo $! > '{lock_pid_file}'
          sleep 0.3
        fi
        if [[ "{1 if inject_dlq_on_restart else 0}" == "1" ]]; then
          psql '{psql_url}' -X -v ON_ERROR_STOP=1 -c "INSERT INTO dead_letter_queue (block_number, error_message, retry_count) VALUES (33761201, 'Contiguity violation', 1);" >/dev/null
        fi
      else
        echo "failed:0" > '{idx_state_file}'
      fi
    fi
    exit 0
    ;;
  is-active)
    if [[ "$*" == *"polkaudit-indexer"* ]]; then
      st="$(cat '{idx_state_file}')"
      [[ "${{st%%:*}}" == "active" ]] && exit 0 || exit 3
    fi
    exit 0
    ;;
  daemon-reload|enable|disable|status|reload)
    exit 0
    ;;
  *)
    exit 0
    ;;
esac
""",
    )

    # Stub curl
    _make_executable(
        bin_dir / "curl",
        f"""#!/usr/bin/env bash
if [[ "$*" == *":8080/health"* ]]; then
  echo '{{"status":"ok","app":"PolkAudit Backend"}}'
  exit 0
elif [[ "$*" == *":8001/health"* ]]; then
  echo '{indexer_health_body}'
  exit {indexer_health_rc}
else
  echo "200"
  exit 0
fi
""",
    )

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "INSTALL_DIR": str(install_dir),
        "ENV_DIR": str(env_dir),
        "SYSTEMD_DIR": str(systemd_dir),
        "ARTIFACT_DIR": str(tmp_path / "artifacts"),
        "RUN_USER": os.environ.get("USER", "root"),
        "STOP_WAIT_SECONDS": "3",
        "HEALTH_RETRY_COUNT": "3",
        "HEALTH_RETRY_DELAY": "1",
    }

    def cleanup():
        if lock_pid_file.exists():
            try:
                os.kill(int(lock_pid_file.read_text().strip()), 15)
            except Exception:
                pass

    return install_dir / "deploy" / "alibaba" / "remote-deploy.sh", env, events_log, idx_state_file, cleanup


@pytest.mark.asyncio
async def test_deploy_stops_indexer_before_migrations_and_passes_checks(
    tmp_path, session_maker, database_url
):
    await _seed_production_like_state(session_maker)
    script, env, events_log, idx_state, cleanup = _build_deploy_harness(tmp_path, database_url)
    try:
        proc = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        events = events_log.read_text().splitlines()
        stop_i = next(i for i, e in enumerate(events) if e.startswith("systemctl:stop:polkaudit-indexer"))
        alembic_i = next(i for i, e in enumerate(events) if e.startswith("alembic:upgrade head"))
        restart_i = next(i for i, e in enumerate(events) if e.startswith("systemctl:restart:"))
        assert stop_i < alembic_i < restart_i
        assert "indexer_state=inactive:0" in events[alembic_i]
        assert "indexer_verify: active_writer_locks=1" in proc.stdout
        assert "Deploy OK" in proc.stdout
        assert idx_state.read_text().strip() == "active:22222"
    finally:
        cleanup()


@pytest.mark.asyncio
async def test_deploy_aborts_before_migrations_if_writer_lock_held(
    tmp_path, session_maker, engine, database_url
):
    await _seed_production_like_state(session_maker)
    script, env, events_log, _idx_state, cleanup = _build_deploy_harness(tmp_path, database_url)
    lock = WriterLock(engine)
    await lock.acquire()
    try:
        proc = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
        assert proc.returncode != 0
        assert "did not stop or release WriterLock" in (proc.stdout + proc.stderr)
        events = events_log.read_text().splitlines()
        assert not any(e.startswith("alembic:") for e in events)
        assert not any(e.startswith("systemctl:restart:") for e in events)
    finally:
        await lock.release()
        cleanup()


@pytest.mark.asyncio
async def test_deploy_failed_migration_leaves_indexer_stopped(
    tmp_path, session_maker, database_url
):
    await _seed_production_like_state(session_maker)
    script, env, events_log, idx_state, cleanup = _build_deploy_harness(
        tmp_path, database_url, alembic_rc=1
    )
    try:
        proc = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
        assert proc.returncode != 0
        events = events_log.read_text().splitlines()
        assert any(e.startswith("systemctl:stop:polkaudit-indexer") for e in events)
        assert any(e.startswith("alembic:upgrade head") for e in events)
        assert not any(e.startswith("systemctl:restart:") for e in events)
        # Indexer remains stopped (fail-closed)
        assert idx_state.read_text().strip() == "inactive:0"
    finally:
        cleanup()


@pytest.mark.asyncio
async def test_deploy_detects_unhealthy_indexer_endpoint(
    tmp_path, session_maker, database_url
):
    await _seed_production_like_state(session_maker)
    script, env, _events, _state, cleanup = _build_deploy_harness(
        tmp_path,
        database_url,
        indexer_health_rc=0,
        indexer_health_body='{"status": "unhealthy", "database": "disconnected"}',
    )
    try:
        proc = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
        assert proc.returncode != 0
        assert "non-healthy payload" in (proc.stdout + proc.stderr)
    finally:
        cleanup()


@pytest.mark.asyncio
async def test_deploy_detects_stalled_indexer_without_writer_lock(
    tmp_path, session_maker, database_url
):
    await _seed_production_like_state(session_maker)
    script, env, _events, _state, cleanup = _build_deploy_harness(
        tmp_path, database_url, acquire_writer_lock_on_restart=False
    )
    try:
        proc = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
        assert proc.returncode != 0
        assert "expected active_writer_locks=1" in (proc.stdout + proc.stderr)
    finally:
        cleanup()


@pytest.mark.asyncio
async def test_deploy_detects_cursor_inconsistency_after_restart(
    tmp_path, session_maker, database_url
):
    await _seed_production_like_state(session_maker)
    async with session_maker() as s:
        s.add(ProcessedBlock(block_number=FWD_TIP + 1, block_hash="0xdrift"))
        await s.commit()

    script, env, _events, _state, cleanup = _build_deploy_harness(tmp_path, database_url)
    try:
        proc = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
        assert proc.returncode != 0
        assert "cursor inconsistency" in (proc.stdout + proc.stderr)
    finally:
        cleanup()


@pytest.mark.asyncio
async def test_deploy_detects_startup_dlq_growth(
    tmp_path, session_maker, database_url
):
    await _seed_production_like_state(session_maker)
    script, env, _events, _state, cleanup = _build_deploy_harness(
        tmp_path, database_url, inject_dlq_on_restart=True
    )
    try:
        proc = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
        assert proc.returncode != 0
        assert "dead_letter_queue grew during startup" in (proc.stdout + proc.stderr)
    finally:
        cleanup()
