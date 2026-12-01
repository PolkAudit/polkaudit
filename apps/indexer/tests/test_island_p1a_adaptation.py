"""P0–8A / P1-A adaptation negatives: direct events, runtime force-verify, D1, cursor safety."""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock

import pytest

from src.island_ingest import IslandIngestor, P07_EXPECTED_HASHES
from src.models import IndexerCursor, ProcessedBlock, Block
from src.parser import ChainParser, summarize_parainherent_args, verify_parainherent_summary
from src.runtime_cache import (
    SYSTEM_EVENTS_STORAGE_KEY,
    RuntimeBundle,
    RuntimeKey,
    RuntimeMetadataCache,
)
from src.scanner import EventFetchError, FinalizedScanner


async def _seed(session_maker, start=33761048, through=33761050):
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


def _fake_bundle(spec_version: int = 1000) -> RuntimeBundle:
    key = RuntimeKey(
        spec_name="polkadot",
        spec_version=spec_version,
        impl_version=0,
        transaction_version=0,
    )
    b = MagicMock(spec=RuntimeBundle)
    b.key = key
    b.metadata_sha256 = hashlib.sha256(f"meta-{spec_version}".encode()).hexdigest()
    b.decode_events = MagicMock(return_value=[])
    b.decode_extrinsic = MagicMock(side_effect=Exception("no ext"))
    return b


@pytest.mark.asyncio
async def test_live_fetch_uses_direct_storage_and_force_verify(session_maker, engine):
    await _seed(session_maker)
    bn = 26863938
    expected = P07_EXPECTED_HASHES[bn]
    parent = "0x" + "ab" * 32
    calls: list[tuple[str, list]] = []

    async def http_rpc(method, params):
        calls.append((method, params))
        if method == "chain_getBlockHash":
            if params == [bn]:
                return expected
            if params == [bn - 1]:
                return parent
            return None
        if method == "chain_getBlock":
            return {
                "block": {
                    "header": {"parentHash": parent, "number": hex(bn)},
                    "extrinsics": [],
                }
            }
        if method == "state_getStorage":
            assert params[0] == SYSTEM_EVENTS_STORAGE_KEY
            assert params[1] == expected
            return "0x00"
        if method == "state_getRuntimeVersion":
            assert params[0] == parent  # historical parent hash
            return {
                "specName": "polkadot",
                "specVersion": 1000,
                "implVersion": 0,
                "transactionVersion": 0,
            }
        if method == "state_getMetadata":
            raise RuntimeError("should be stubbed via cache")
        raise AssertionError(f"unexpected RPC {method}")

    cache = RuntimeMetadataCache()
    bundle = _fake_bundle(1000)

    async def resolve_for_block(rpc_call, *, block_hash, parent_hash, force_verify=False):
        assert force_verify is True
        assert block_hash == expected
        assert parent_hash == parent
        # Prove parent-hash runtime resolution path is consulted
        rv = await rpc_call("state_getRuntimeVersion", [parent_hash])
        assert rv["specVersion"] == 1000
        return bundle, True

    cache.resolve_for_block = resolve_for_block  # type: ignore[method-assign]

    parser = ChainParser(substrate=MagicMock())
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine, runtime_cache=cache)
    ingestor = IslandIngestor(
        session_maker, engine, scanner, http_rpc=http_rpc, runtime_cache=cache
    )

    block_hash, block_data, events, rb = await ingestor.fetch_finalized_block(bn, expected)
    assert block_hash == expected
    assert rb is bundle
    assert events == []
    methods = [m for m, _ in calls]
    assert "state_getStorage" in methods
    assert "state_getRuntimeVersion" in methods
    assert methods.count("chain_getBlockHash") >= 2  # N and N-1


@pytest.mark.asyncio
async def test_missing_events_storage_fails_closed(session_maker, engine):
    await _seed(session_maker)
    bn = 26863938
    expected = P07_EXPECTED_HASHES[bn]
    parent = "0x" + "cd" * 32

    async def http_rpc(method, params):
        if method == "chain_getBlockHash":
            return expected if params == [bn] else parent
        if method == "chain_getBlock":
            return {"block": {"header": {"parentHash": parent}, "extrinsics": []}}
        if method == "state_getStorage":
            return None
        raise AssertionError(method)

    parser = ChainParser(substrate=MagicMock())
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    ingestor = IslandIngestor(session_maker, engine, scanner, http_rpc=http_rpc)

    with pytest.raises(EventFetchError, match="Missing System.Events"):
        await ingestor.fetch_finalized_block(bn, expected)


@pytest.mark.asyncio
async def test_parent_hash_mismatch_fails_closed(session_maker, engine):
    await _seed(session_maker)
    bn = 26863938
    expected = P07_EXPECTED_HASHES[bn]

    async def http_rpc(method, params):
        if method == "chain_getBlockHash":
            if params == [bn]:
                return expected
            return "0x" + "11" * 32
        if method == "chain_getBlock":
            return {
                "block": {
                    "header": {"parentHash": "0x" + "22" * 32},
                    "extrinsics": [],
                }
            }
        raise AssertionError(method)

    from src.integrity import IntegrityConflictError

    parser = ChainParser(substrate=MagicMock())
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    ingestor = IslandIngestor(session_maker, engine, scanner, http_rpc=http_rpc)

    with pytest.raises(IntegrityConflictError, match="Parent hash mismatch"):
        await ingestor.fetch_finalized_block(bn, expected)


@pytest.mark.asyncio
async def test_rpc_failure_does_not_advance_cursor(session_maker, engine):
    await _seed(session_maker)
    parser = ChainParser(substrate=MagicMock())
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)

    async def boom(method, params):
        raise EventFetchError("rpc down")

    ingestor = IslandIngestor(session_maker, engine, scanner, http_rpc=boom)
    report = await ingestor.ingest([26863938], 1)
    assert report.failed_blocks == [26863938]
    assert report.cursor_unchanged
    assert report.cursor_after["contiguous_through"] == 33761050


def test_d1_summary_enabled_for_parainherent_only():
    raw = "0x" + "ab" * 64
    args = {
        "bitfields": list(range(10)),
        "backed_candidates": list(range(3)),
        "disputes": [],
    }
    summary = summarize_parainherent_args(args, raw_extrinsic_hex=raw)
    assert summary["_summarized"] is True
    assert verify_parainherent_summary(summary, raw_extrinsic_hex=raw, decoded_args=args)


@pytest.mark.asyncio
async def test_island_never_calls_forward_scanner_process_or_run(session_maker, engine):
    await _seed(session_maker)
    parser = ChainParser(substrate=MagicMock())
    parser.substrate.decode_scale.side_effect = Exception("offline")
    scanner = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    scanner.process_block = MagicMock(side_effect=AssertionError("process_block called"))
    scanner.run = MagicMock(side_effect=AssertionError("run called"))
    scanner.fetch_and_process_block_direct = MagicMock(
        side_effect=AssertionError("fetch_and_process_block_direct called")
    )
    ingestor = IslandIngestor(session_maker, engine, scanner)

    def provider(bn):
        return (
            "0x" + "aa" * 32,
            {"block": {"header": {"parentHash": "0xparent"}, "extrinsics": []}},
            [],
        )

    report = await ingestor.ingest([1], 1, fixture_provider=provider)
    assert report.cursor_unchanged
    scanner.process_block.assert_not_called()
    scanner.run.assert_not_called()
    scanner.fetch_and_process_block_direct.assert_not_called()
