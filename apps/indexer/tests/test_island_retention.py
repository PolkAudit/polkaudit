"""P0–8C: nightly prune vs historical-island evidence, re-ingest, event identity.

Runs the real deploy/alibaba/prune-old-blocks.sh through psql against the
disposable test database from conftest (never a shared/production URL).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select, func, text

from src.models import (
    Block,
    DeadLetterQueue,
    Extrinsic,
    HistoricalIslandBlock,
    IndexerCursor,
    ProcessedBlock,
    Proposal,
    TreasurySpend,
    Vote,
)
from src.parser import ChainParser
from src.scanner import FinalizedScanner
from src.writer_lock import WriterLock, ExclusiveLockError
from src.island_ingest import IslandIngestor, ForwardCursorSnapshot, read_forward_cursor
from src.identity import extrinsic_event_key, system_event_key

REPO = Path(__file__).resolve().parents[3]
PRUNE_SCRIPT = Path(
    os.environ.get("P08C_PRUNE_SCRIPT", REPO / "deploy" / "alibaba" / "prune-old-blocks.sh")
)
FIXTURES = Path(__file__).parent / "fixtures" / "golden"

FWD_START = 33761048
FWD_TIP = 33761200
RETAIN = 100
CUTOFF = FWD_TIP - RETAIN  # 33761100

VOTE_CHAIN_INDEX = 3
SIGNER = "11fx8xKPNd4zVSBxkpN8qhhaGEmNJvPgKqwhDATZQXs7dkM"

pytestmark = pytest.mark.skipif(shutil.which("psql") is None, reason="psql required")


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


class _Scale:
    def __init__(self, value):
        self.value = value


def _run_prune(database_url: str, retain: int = RETAIN) -> str:
    assert "localhost" in database_url or "127.0.0.1" in database_url
    env = {
        **os.environ,
        "ENV_FILE": "/nonexistent/polkaudit-indexer.env",
        "DATABASE_URL": database_url.replace("+asyncpg", ""),
        "RETAIN_BLOCKS": str(retain),
    }
    proc = subprocess.run(
        ["bash", str(PRUNE_SCRIPT)], env=env, capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout + proc.stderr


async def _seed_forward(session_maker):
    async with session_maker() as session:
        session.add(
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
            h = f"0xtip{bn}"
            session.add(ProcessedBlock(block_number=bn, block_hash=h))
            session.add(
                Block(block_number=bn, block_hash=h, parent_hash="0x0",
                      events_count=0, extrinsics_count=1)
            )
            session.add(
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
        session.add(DeadLetterQueue(block_number=FWD_START + 1, error_message="old forward failure"))
        session.add(DeadLetterQueue(block_number=FWD_TIP, error_message="recent forward failure"))
        await session.commit()


def _golden_islands():
    submit = _load("ref1674_submit_and_vote.json")
    r1676 = _load("ref1676_submitted.json")
    confirmed = _load("ref1674_confirmed.json")
    spend = _load("treasury_spend201_asset_approved.json")
    vote = _load("vote_extrinsic_poll1666.json")
    assert vote["block_number"] == submit["block_number"]
    assert vote["extrinsic_index"] == VOTE_CHAIN_INDEX
    return submit, r1676, confirmed, spend, vote


def _make_ingestor(session_maker, engine, vote_call):
    parser = ChainParser(substrate=MagicMock())

    def decode(_type, ext_hex, return_scale_obj=True):
        if ext_hex == "0xvotehex":
            return _Scale({"address": SIGNER, "extrinsic_hash": "0xvote", "call": vote_call})
        raise Exception("offline: non-governance extrinsic")

    parser.substrate.decode_scale.side_effect = decode
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    return IslandIngestor(session_maker, engine, scanner)


def _provider(fixtures: list[dict]):
    """Chain-shaped bodies: the vote sits at its real on-chain position (3)."""
    by_bn = {f["block_number"]: f for f in fixtures}
    submit_bn = 26863938

    def provider(bn: int):
        fx = by_bn[bn]
        extrinsics: list[str] = []
        if bn == submit_bn:
            extrinsics = ["0xtimestamp", "0xparachains", "0xother", "0xvotehex"]
        body = {"block": {"header": {"parentHash": "0xparent"}, "extrinsics": extrinsics}}
        return fx["block_hash"], body, fx.get("parser_events") or []

    return provider


async def _ingest_all(ingestor, fixtures):
    blocks = [f["block_number"] for f in fixtures]
    return await ingestor.ingest(
        blocks,
        max_blocks=5,
        expected_hashes={f["block_number"]: f["block_hash"] for f in fixtures},
        fixture_provider=_provider(fixtures),
    )


async def _counts(session_maker) -> dict:
    async with session_maker() as s:
        return {
            "proposals": await s.scalar(select(func.count(Proposal.id))),
            "votes": await s.scalar(select(func.count(Vote.id))),
            "treasury": await s.scalar(select(func.count(TreasurySpend.id))),
            "islands": await s.scalar(select(func.count(HistoricalIslandBlock.block_number))),
            "processed": await s.scalar(select(func.count(ProcessedBlock.block_number))),
            "blocks": await s.scalar(select(func.count(Block.id))),
            "extrinsics": await s.scalar(select(func.count(Extrinsic.id))),
            "dlq": await s.scalar(select(func.count(DeadLetterQueue.id))),
        }


async def _island_evidence(session_maker, heights) -> dict:
    async with session_maker() as s:
        out = {}
        for bn in heights:
            out[bn] = {
                "island": await s.get(HistoricalIslandBlock, bn) is not None,
                "processed": await s.get(ProcessedBlock, bn) is not None,
                "block": await s.scalar(select(func.count(Block.id)).where(Block.block_number == bn)),
            }
        return out


@pytest.mark.asyncio
async def test_prune_after_ingest_retains_island_evidence_and_prunes_forward(
    session_maker, engine, database_url
):
    await _seed_forward(session_maker)
    submit, r1676, confirmed, spend, vote = _golden_islands()
    fixtures = [submit, r1676, confirmed, spend]
    heights = [f["block_number"] for f in fixtures]
    ingestor = _make_ingestor(session_maker, engine, vote["call"])

    report = await _ingest_all(ingestor, fixtures)
    assert report.failed_blocks == [] and report.cursor_unchanged
    before = await _counts(session_maker)
    cursor_before = await read_forward_cursor(session_maker)

    out = _run_prune(database_url)
    # Hardened prune (production): PRUNE_SUMMARY + DLQ preserved; no legacy "Pruned below" line
    assert "PRUNE_SUMMARY:" in out
    assert "dead_letter_queue=preserved" in out
    assert f"physical_retention_cutoff={CUTOFF}" in out
    assert "islands_table=t" in out  # PostgreSQL boolean NOTICE renders as t/f

    after = await _counts(session_maker)
    cursor_after = await read_forward_cursor(session_maker)
    assert cursor_after == cursor_before

    # Governance / treasury untouched
    for k in ("proposals", "votes", "treasury", "islands"):
        assert after[k] == before[k], k

    # Island processing evidence durable
    ev = await _island_evidence(session_maker, heights)
    assert all(v["island"] and v["processed"] and v["block"] == 1 for v in ev.values()), ev
    async with session_maker() as s:
        vote_ext = (
            await s.execute(select(Extrinsic).where(Extrinsic.block_number == submit["block_number"]))
        ).scalars().all()
        assert [e.extrinsic_index for e in vote_ext] == [VOTE_CHAIN_INDEX]

        # Normal forward retention: below cutoff pruned, window retained
        fwd_below = await s.scalar(
            select(func.count(ProcessedBlock.block_number)).where(
                ProcessedBlock.block_number >= FWD_START, ProcessedBlock.block_number < CUTOFF
            )
        )
        fwd_kept = await s.scalar(
            select(func.count(ProcessedBlock.block_number)).where(
                ProcessedBlock.block_number >= CUTOFF
            )
        )
        assert fwd_below == 0
        assert fwd_kept == FWD_TIP - CUTOFF + 1
        blk_below = await s.scalar(
            select(func.count(Block.id)).where(
                Block.block_number >= FWD_START, Block.block_number < CUTOFF
            )
        )
        ext_below = await s.scalar(
            select(func.count(Extrinsic.id)).where(
                Extrinsic.block_number >= FWD_START, Extrinsic.block_number < CUTOFF
            )
        )
        assert blk_below == 0 and ext_below == 0
        # Hardened prune never deletes DLQ rows
        dlq = sorted((await s.execute(select(DeadLetterQueue.block_number))).scalars().all())
        assert dlq == [FWD_START + 1, FWD_TIP]

        # Scanner resume point (MAX processed_blocks) still the forward tip
        assert await s.scalar(select(func.max(ProcessedBlock.block_number))) == FWD_TIP

    expected_processed = (FWD_TIP - CUTOFF + 1) + len(heights)
    assert after["processed"] == expected_processed

    # Prune is stable on a second run
    _run_prune(database_url)
    assert await _counts(session_maker) == after


@pytest.mark.asyncio
async def test_reingest_after_prune_is_idempotent(session_maker, engine, database_url):
    await _seed_forward(session_maker)
    submit, r1676, confirmed, spend, vote = _golden_islands()
    fixtures = [submit, r1676, confirmed, spend]
    ingestor = _make_ingestor(session_maker, engine, vote["call"])

    await _ingest_all(ingestor, fixtures)
    _run_prune(database_url)
    after_prune = await _counts(session_maker)
    cursor_before = await read_forward_cursor(session_maker)

    r2 = await _ingest_all(ingestor, fixtures)
    assert r2.failed_blocks == [] and r2.integrity_conflicts == []
    assert r2.cursor_unchanged
    assert await read_forward_cursor(session_maker) == cursor_before
    assert await _counts(session_maker) == after_prune
    assert sum(
        r["inserted_proposals"] + r["inserted_votes"] + r["inserted_treasury"] + r["inserted_extrinsics"]
        for r in r2.results
    ) == 0


@pytest.mark.asyncio
async def test_reingest_restores_evidence_pruned_by_legacy_script(
    session_maker, engine, database_url
):
    """If islands were pruned by the pre-P0–8C script, re-ingest restores evidence without dup governance."""
    await _seed_forward(session_maker)
    submit, r1676, confirmed, spend, vote = _golden_islands()
    fixtures = [submit, r1676, confirmed, spend]
    heights = [f["block_number"] for f in fixtures]
    ingestor = _make_ingestor(session_maker, engine, vote["call"])
    await _ingest_all(ingestor, fixtures)
    gov_before = await _counts(session_maker)

    async with session_maker() as s:
        for tbl in ("extrinsics", "blocks", "processed_blocks"):
            await s.execute(text(f"DELETE FROM {tbl} WHERE block_number < :c"), {"c": CUTOFF})
        await s.commit()

    r2 = await _ingest_all(ingestor, fixtures)
    assert r2.failed_blocks == [] and r2.cursor_unchanged
    ev = await _island_evidence(session_maker, heights)
    assert all(v["island"] and v["processed"] and v["block"] == 1 for v in ev.values()), ev
    after = await _counts(session_maker)
    for k in ("proposals", "votes", "treasury", "islands"):
        assert after[k] == gov_before[k], k


@pytest.mark.asyncio
async def test_prune_without_island_table_keeps_legacy_behaviour(
    session_maker, engine, database_url
):
    """Pre-i9 schema (no historical_island_blocks): prune behaves exactly as before."""
    await _seed_forward(session_maker)
    async with engine.begin() as conn:
        await conn.execute(text("DROP TABLE historical_island_blocks"))
    try:
        out = _run_prune(database_url)
        assert "PRUNE_SUMMARY:" in out
        assert "dead_letter_queue=preserved" in out
        assert "islands_table=f" in out
        async with session_maker() as s:
            assert await s.scalar(
                select(func.min(ProcessedBlock.block_number))
            ) == CUTOFF
            assert await s.scalar(select(func.min(Block.block_number))) == CUTOFF
            assert await s.scalar(select(func.min(Extrinsic.block_number))) == CUTOFF
            cursor = await s.get(IndexerCursor, 1)
            assert (cursor.range_start, cursor.contiguous_through) == (FWD_START, FWD_TIP)
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(HistoricalIslandBlock.__table__.create, checkfirst=True)


@pytest.mark.asyncio
async def test_island_ingest_blocked_while_writer_holds_lock_after_prune(
    session_maker, engine, database_url
):
    await _seed_forward(session_maker)
    submit, r1676, confirmed, spend, vote = _golden_islands()
    ingestor = _make_ingestor(session_maker, engine, vote["call"])
    _run_prune(database_url)
    before = await _counts(session_maker)
    lock = WriterLock(engine)
    await lock.acquire()
    try:
        with pytest.raises(ExclusiveLockError):
            await _ingest_all(ingestor, [spend])
    finally:
        await lock.release()
    assert await _counts(session_maker) == before


@pytest.mark.asyncio
async def test_event_identities_are_chain_derived(session_maker, engine):
    """Reconciliation distinctions + vote keyed at real extrinsic index 3 (not fixture :x:0:)."""
    await _seed_forward(session_maker)
    submit, r1676, confirmed, spend, vote = _golden_islands()
    ingestor = _make_ingestor(session_maker, engine, vote["call"])
    await _ingest_all(ingestor, [submit, r1676, confirmed, spend])

    async with session_maker() as s:
        votes = (await s.execute(select(Vote))).scalars().all()
        assert len(votes) == 1
        v = votes[0]
        assert v.proposal_index == 1666 and v.vote == "Nay"
        assert v.event_key == extrinsic_event_key(
            submit["block_number"], VOTE_CHAIN_INDEX, "ConvictionVoting", "vote",
            block_hash=submit["block_hash"],
        )
        assert f":x:{VOTE_CHAIN_INDEX}:" in v.event_key and ":x:0:" not in v.event_key

        props = (await s.execute(select(Proposal))).scalars().all()
        lifecycle = sorted((p.proposal_index, p.method, p.block_number) for p in props)
        by_ref: dict[int, set[str]] = {}
        for idx, method, _bn in lifecycle:
            by_ref.setdefault(idx, set()).add(method)
        # 1674: two lifecycle rows (Submitted + Confirmed) — one referendum
        assert by_ref[1674] == {"Submitted", "Confirmed"}
        assert sum(1 for p in props if p.proposal_index == 1674) == 2
        # 1676: intended target, Submitted
        assert "Submitted" in by_ref[1676]
        # 1673: incidental event in the 1674 Confirmed block, not a target
        assert 1673 in by_ref
        assert {p.block_number for p in props if p.proposal_index == 1673} == {confirmed["block_number"]}
        # 4 lifecycle rows, 3 distinct referenda
        assert len(props) == 4 and len(by_ref) == 3
        for p in props:
            assert p.event_key.startswith("polkadot/0x")
            assert f"/{p.block_number}:e:" in p.event_key

        spends = (await s.execute(select(TreasurySpend))).scalars().all()
        assert len(spends) == 1
        sp = spends[0]
        assert sp.event_key.endswith(":e:0:Treasury.AssetSpendApproved")
        assert sp.event_key == system_event_key(
            spend["block_number"], 0, "Treasury", "AssetSpendApproved",
            block_hash=spend["block_hash"],
        )
        assert sp.value == "795500000000"
        assert "Paid" not in (sp.event_key or "")
