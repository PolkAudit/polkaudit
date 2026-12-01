"""P0–8A local island ingestion tests — cursor preservation, idempotency, locks."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import select, func, text

from src.models import (
    IndexerCursor,
    ProcessedBlock,
    Proposal,
    Vote,
    TreasurySpend,
    HistoricalIslandBlock,
    Block,
)
from src.parser import ChainParser
from src.scanner import FinalizedScanner, EventFetchError
from src.writer_lock import WriterLock, ExclusiveLockError
from src.island_ingest import (
    IslandIngestor,
    IslandValidationError,
    validate_block_list,
    parse_block_list_arg,
    P07_EXPECTED_HASHES,
)
from src.integrity import IntegrityConflictError
from src.identity import system_event_key

FIXTURES = Path(__file__).parent / "fixtures" / "golden"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text())


def _fixture_provider_from_golden(mapping: dict[int, dict]):
    def provider(block_number: int):
        fx = mapping[block_number]
        # Minimal block body — extrinsics empty; events from golden parser_events
        block_data = {
            "block": {
                "header": {"parentHash": "0xparent", "number": hex(block_number)},
                "extrinsics": [],
            }
        }
        # Optional extrinsic payload for vote fixture
        if "extrinsics_scale" in fx:
            # not used — vote comes from vote_extrinsic fixture separately
            pass
        return fx["block_hash"], block_data, fx.get("parser_events") or []

    return provider


@pytest.mark.asyncio
async def test_validate_block_list_rejects_unbounded_and_ranges():
    with pytest.raises(IslandValidationError):
        validate_block_list([], 5)
    with pytest.raises(IslandValidationError):
        validate_block_list([1, 2, 3], 2)
    with pytest.raises(IslandValidationError):
        parse_block_list_arg("100..200")
    with pytest.raises(IslandValidationError):
        parse_block_list_arg("1:10")
    assert validate_block_list([26863938, 28040602], 5) == [26863938, 28040602]


@pytest.mark.asyncio
async def _seed_forward_cursor(session_maker, start=33761048, through=33761050):
    async with session_maker() as session:
        session.add(
            IndexerCursor(
                id=1,
                range_start=start,
                contiguous_through=through,
                historical_gaps=[{"start": 1, "end": start - 1, "reason": "below_verified_range"}],
                coverage_complete=0,
            )
        )
        # Tip-like processed blocks (forward coverage)
        for bn in range(start, through + 1):
            session.add(ProcessedBlock(block_number=bn, block_hash=f"0xtip{bn}"))
            session.add(
                Block(
                    block_number=bn,
                    block_hash=f"0xtip{bn}",
                    parent_hash="0x0",
                    events_count=0,
                    extrinsics_count=0,
                )
            )
        await session.commit()


@pytest.mark.asyncio
async def test_01_ingest_one_historical_block(session_maker, engine):
    await _seed_forward_cursor(session_maker)
    fx = _load("ref1674_submit_and_vote.json")
    parser = ChainParser(substrate=MagicMock())
    parser.substrate.decode_scale.side_effect = Exception("offline")
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    ingestor = IslandIngestor(session_maker, engine, scanner, require_events=True)
    provider = _fixture_provider_from_golden({fx["block_number"]: fx})

    report = await ingestor.ingest(
        [fx["block_number"]],
        max_blocks=1,
        expected_hashes={fx["block_number"]: fx["block_hash"]},
        fixture_provider=provider,
    )
    assert report.cursor_unchanged
    assert report.cursor_before == report.cursor_after
    assert report.cursor_after["contiguous_through"] == 33761050
    assert report.failed_blocks == []
    async with session_maker() as session:
        props = (
            await session.execute(select(Proposal).where(Proposal.proposal_index == 1674))
        ).scalars().all()
        assert len(props) == 1
        assert props[0].method == "Submitted"
        assert props[0].event_key == system_event_key(
            fx["block_number"], 61, "Referenda", "Submitted", block_hash=fx["block_hash"]
        )
        island = await session.get(HistoricalIslandBlock, fx["block_number"])
        assert island is not None
        assert island.block_hash == fx["block_hash"]


@pytest.mark.asyncio
async def test_02_ingest_multiple_noncontiguous_blocks(session_maker, engine):
    await _seed_forward_cursor(session_maker)
    f1 = _load("ref1674_submit_and_vote.json")
    f2 = _load("ref1676_submitted.json")
    f3 = _load("treasury_spend201_asset_approved.json")
    mapping = {f["block_number"]: f for f in (f1, f2, f3)}
    parser = ChainParser(substrate=MagicMock())
    parser.substrate.decode_scale.side_effect = Exception("offline")
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    ingestor = IslandIngestor(session_maker, engine, scanner)
    report = await ingestor.ingest(
        [f1["block_number"], f2["block_number"], f3["block_number"]],
        max_blocks=5,
        expected_hashes={b: mapping[b]["block_hash"] for b in mapping},
        fixture_provider=_fixture_provider_from_golden(mapping),
    )
    assert report.cursor_unchanged
    assert set(report.requested_blocks) == set(mapping)
    async with session_maker() as session:
        assert await session.scalar(select(func.count(Proposal.id))) >= 2
        assert await session.scalar(select(func.count(TreasurySpend.id))) == 1
        islands = (
            await session.execute(select(HistoricalIslandBlock))
        ).scalars().all()
        assert {i.block_number for i in islands} == set(mapping)
        # Forward tip processed still present
        assert await session.get(ProcessedBlock, 33761050) is not None


@pytest.mark.asyncio
async def test_03_04_replay_idempotent_same_identities(session_maker, engine):
    await _seed_forward_cursor(session_maker)
    fx = _load("treasury_spend201_asset_approved.json")
    mapping = {fx["block_number"]: fx}
    parser = ChainParser(substrate=MagicMock())
    parser.substrate.decode_scale.side_effect = Exception("offline")
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    ingestor = IslandIngestor(session_maker, engine, scanner)
    provider = _fixture_provider_from_golden(mapping)
    hashes = {fx["block_number"]: fx["block_hash"]}

    r1 = await ingestor.ingest([fx["block_number"]], 1, expected_hashes=hashes, fixture_provider=provider)
    r2 = await ingestor.ingest([fx["block_number"]], 1, expected_hashes=hashes, fixture_provider=provider)
    assert r1.cursor_unchanged and r2.cursor_unchanged
    async with session_maker() as session:
        spends = (await session.execute(select(TreasurySpend))).scalars().all()
        assert len(spends) == 1
        assert spends[0].value == "795500000000"
        assert spends[0].event_key.endswith(":e:0:Treasury.AssetSpendApproved")
        assert await session.scalar(select(func.count(HistoricalIslandBlock.block_number))) == 1


@pytest.mark.asyncio
async def test_05_preserve_distinct_events_same_block(session_maker, engine):
    """Confirmed fixture includes 1674 and 1673 — both must persist."""
    await _seed_forward_cursor(session_maker)
    fx = _load("ref1674_confirmed.json")
    parser = ChainParser(substrate=MagicMock())
    parser.substrate.decode_scale.side_effect = Exception("offline")
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    ingestor = IslandIngestor(session_maker, engine, scanner)
    await ingestor.ingest(
        [fx["block_number"]],
        1,
        expected_hashes={fx["block_number"]: fx["block_hash"]},
        fixture_provider=_fixture_provider_from_golden({fx["block_number"]: fx}),
    )
    async with session_maker() as session:
        idxs = {
            p.proposal_index
            for p in (await session.execute(select(Proposal))).scalars().all()
        }
        assert 1674 in idxs and 1673 in idxs


@pytest.mark.asyncio
async def test_06_reject_identity_conflicts(session_maker, engine):
    await _seed_forward_cursor(session_maker)
    fx = _load("treasury_spend201_asset_approved.json")
    parser = ChainParser(substrate=MagicMock())
    parser.substrate.decode_scale.side_effect = Exception("offline")
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    ingestor = IslandIngestor(session_maker, engine, scanner)
    provider = _fixture_provider_from_golden({fx["block_number"]: fx})
    await ingestor.ingest(
        [fx["block_number"]], 1, expected_hashes={fx["block_number"]: fx["block_hash"]}, fixture_provider=provider
    )

    # Mutate stored value then re-ingest same key → conflict
    async with session_maker() as session:
        spend = (await session.execute(select(TreasurySpend))).scalars().one()
        spend.value = "1"
        await session.commit()

    report = await ingestor.ingest(
        [fx["block_number"]],
        1,
        expected_hashes={fx["block_number"]: fx["block_hash"]},
        fixture_provider=provider,
    )
    assert report.failed_blocks == [fx["block_number"]]
    assert report.integrity_conflicts
    assert report.cursor_unchanged


@pytest.mark.asyncio
async def test_07_missing_rpc_data_fails_closed(session_maker, engine):
    await _seed_forward_cursor(session_maker)
    parser = ChainParser(substrate=MagicMock())
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)

    async def bad_rpc(method, params):
        if method == "chain_getBlockHash":
            return None
        return {}

    ingestor = IslandIngestor(
        session_maker, engine, scanner, http_rpc=bad_rpc, require_events=True
    )
    report = await ingestor.ingest([26863938], 1)
    assert report.failed_blocks == [26863938]
    assert report.cursor_unchanged
    async with session_maker() as session:
        assert await session.scalar(select(func.count(Proposal.id))) == 0


@pytest.mark.asyncio
async def test_08_interrupt_no_partial_commit(session_maker, engine):
    """If parse/persist raises mid-block, no ProcessedBlock / island row for that height."""
    await _seed_forward_cursor(session_maker)
    fx = _load("ref1676_submitted.json")
    parser = ChainParser(substrate=MagicMock())
    parser.substrate.decode_scale.side_effect = Exception("offline")
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)

    # Force failure after parse by breaking upsert via conflict on hash with tip? 
    # Simpler: fixture provider returns events but scanner.parser raises
    def boom_provider(bn):
        raise RuntimeError("simulated_interrupt")

    ingestor = IslandIngestor(session_maker, engine, scanner)
    report = await ingestor.ingest([fx["block_number"]], 1, fixture_provider=boom_provider)
    assert report.failed_blocks == [fx["block_number"]]
    assert report.cursor_unchanged
    async with session_maker() as session:
        assert await session.get(ProcessedBlock, fx["block_number"]) is None
        assert await session.get(HistoricalIslandBlock, fx["block_number"]) is None
        cursor = await session.get(IndexerCursor, 1)
        assert cursor.contiguous_through == 33761050


@pytest.mark.asyncio
async def test_09_reject_concurrent_writer(session_maker, engine):
    await _seed_forward_cursor(session_maker)
    lock = WriterLock(engine)
    await lock.acquire()
    try:
        parser = ChainParser(substrate=MagicMock())
        scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
        ingestor = IslandIngestor(session_maker, engine, scanner)

        def provider(bn):
            return ("0xabc", {"block": {"header": {}, "extrinsics": []}}, [])

        with pytest.raises(ExclusiveLockError):
            await ingestor.ingest([1], 1, fixture_provider=provider)
    finally:
        await lock.release()


@pytest.mark.asyncio
async def test_10_11_preserve_cursor_and_island_coverage_report(session_maker, engine):
    await _seed_forward_cursor(session_maker, start=33761048, through=33761200)
    fx = _load("ref1674_confirmed.json")
    parser = ChainParser(substrate=MagicMock())
    parser.substrate.decode_scale.side_effect = Exception("offline")
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    ingestor = IslandIngestor(session_maker, engine, scanner)
    report = await ingestor.ingest(
        [fx["block_number"]],
        3,
        expected_hashes={fx["block_number"]: fx["block_hash"]},
        fixture_provider=_fixture_provider_from_golden({fx["block_number"]: fx}),
    )
    assert report.cursor_before["range_start"] == 33761048
    assert report.cursor_before["contiguous_through"] == 33761200
    assert report.cursor_after == report.cursor_before
    assert report.island_coverage
    assert report.island_coverage[0]["block_number"] == fx["block_number"]
    # Must not claim full history via forward coverage
    assert report.totals["coverage"]["claims_full_history"] is False


@pytest.mark.asyncio
async def test_12_backend_api_compatibility_shapes(session_maker, engine):
    """Persisted rows remain readable via backend-compatible field shapes."""
    await _seed_forward_cursor(session_maker)
    vote_fx = _load("vote_extrinsic_poll1666.json")
    bn = vote_fx["block_number"]
    bh = vote_fx["block_hash"]

    class Scale:
        def __init__(self, value):
            self.value = value

    parser = ChainParser(substrate=MagicMock())
    parser.substrate.decode_scale.return_value = Scale(
        {
            "address": "11fx8xKPNd4zVSBxkpN8qhhaGEmNJvPgKqwhDATZQXs7dkM",
            "extrinsic_hash": "0xvote",
            "call": vote_fx["call"],
        }
    )
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    ingestor = IslandIngestor(session_maker, engine, scanner)

    def provider(block_number):
        return bh, {"block": {"header": {"parentHash": "0x0"}, "extrinsics": ["0xvotehex"]}}, []

    report = await ingestor.ingest(
        [bn], 1, expected_hashes={bn: bh}, fixture_provider=provider
    )
    assert report.cursor_unchanged
    async with session_maker() as session:
        cursor = await session.get(IndexerCursor, 1)
        assert cursor.contiguous_through == 33761050
        votes = (await session.execute(select(Vote))).scalars().all()
        assert len(votes) == 1
        assert votes[0].proposal_index == 1666
        assert votes[0].vote == "Nay"
        assert votes[0].balance == "100000000000"
        assert await session.get(HistoricalIslandBlock, bn) is not None


@pytest.mark.asyncio
async def test_vote_golden_via_island_persist(session_maker, engine):
    """End-to-end island persist for conviction vote + Submitted event."""
    await _seed_forward_cursor(session_maker)
    submit = _load("ref1674_submit_and_vote.json")
    vote = _load("vote_extrinsic_poll1666.json")

    class Scale:
        def __init__(self, value):
            self.value = value

    parser = ChainParser(substrate=MagicMock())
    parser.substrate.decode_scale.return_value = Scale(
        {
            "address": "11fx8xKPNd4zVSBxkpN8qhhaGEmNJvPgKqwhDATZQXs7dkM",
            "extrinsic_hash": "0xvote",
            "call": vote["call"],
        }
    )
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    ingestor = IslandIngestor(session_maker, engine, scanner)

    def provider(bn):
        # One extrinsic (vote) + Submitted events from golden
        return (
            submit["block_hash"],
            {"block": {"header": {"parentHash": "0x0"}, "extrinsics": ["0xvotehex"]}},
            submit["parser_events"],
        )

    report = await ingestor.ingest(
        [submit["block_number"]],
        1,
        expected_hashes={submit["block_number"]: submit["block_hash"]},
        fixture_provider=provider,
    )
    assert report.cursor_unchanged
    async with session_maker() as session:
        votes = (await session.execute(select(Vote))).scalars().all()
        assert len(votes) >= 1
        assert any(v.proposal_index == 1666 and v.vote == "Nay" for v in votes)
        props = (
            await session.execute(select(Proposal).where(Proposal.proposal_index == 1674))
        ).scalars().all()
        assert props
