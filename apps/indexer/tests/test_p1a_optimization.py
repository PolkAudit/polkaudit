"""P1-A unit, integration, failure-recovery, and rollback compatibility tests.

Runs against disposable local PostgreSQL 16 (never production).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import func, select

from src.integrity import IntegrityConflictError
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
from src.parser import (
    ChainParser,
    summarize_parainherent_args,
    verify_parainherent_summary,
)
from src.persistence import advance_cursor
from src.runtime_cache import (
    RUNTIME_ENV_UPDATED_DIGEST,
    SYSTEM_EVENTS_STORAGE_KEY,
    RuntimeBundle,
    RuntimeKey,
    RuntimeMetadataCache,
    has_code_updated_event,
    has_runtime_upgrade_digest,
    normalize_http_rpc_url,
    runtime_block_hash_for,
)
from src.scanner import EventFetchError, FinalizedScanner

FIXTURES = Path(__file__).parent / "fixtures" / "golden"


def _h(n: int) -> str:
    return f"0x{n:064x}"


def _mock_scale(value: dict) -> MagicMock:
    obj = MagicMock()
    obj.value = value
    return obj


# ---------------------------------------------------------------------------
# 1. D1 ParaInherent.enter storage summary & independent verification
# ---------------------------------------------------------------------------


def test_parainherent_d1_summary_and_independent_verification():
    raw_hex = "0x" + "ab" * 4096  # 4 KiB raw extrinsic stand-in
    big_args = {
        "data": {
            "bitfields": [{"payload": "0x" + "ff" * 64} for _ in range(40)],
            "backed_candidates": [{"candidate": "0x" + "ee" * 256} for _ in range(5)],
            "disputes": [],
            "parent_header": {"number": 33781904},
        }
    }

    summary = summarize_parainherent_args(big_args, raw_extrinsic_hex=raw_hex)
    assert summary["_summarized"] is True
    assert summary["schema_version"] == 1
    assert summary["reason"] == "parachain_inherent"
    assert summary["raw_extrinsic_bytes"] == 4096
    assert summary["bitfields_count"] == 40
    assert summary["backed_candidates_count"] == 5
    assert summary["disputes_count"] == 0
    assert len(json.dumps(summary)) < 400

    # Independent verification succeeds on exact inputs
    assert verify_parainherent_summary(summary, raw_extrinsic_hex=raw_hex, decoded_args=big_args)

    # Tampering a single byte of raw hex fails verification
    tampered_hex = "0xcd" + raw_hex[4:]
    assert not verify_parainherent_summary(summary, raw_extrinsic_hex=tampered_hex)

    # Tampering a single field of decoded args fails verification
    tampered_args = json.loads(json.dumps(big_args))
    tampered_args["data"]["parent_header"]["number"] = 33781905
    assert not verify_parainherent_summary(summary, decoded_args=tampered_args)


def test_parser_summarizes_only_parainherent_and_preserves_governance_args():
    mock_sub = MagicMock()
    para_args = {
        "data": {
            "bitfields": [{"x": 1}, {"x": 2}],
            "backed_candidates": [{"c": 1}],
            "disputes": [],
        }
    }
    decoded_by_hex = {
        "0x0102": {
            "address": None,
            "extrinsic_hash": "0xts",
            "call": {
                "call_module": "Timestamp",
                "call_function": "set",
                "call_args": [{"name": "now", "value": 1762800000000}],
            },
        },
        "0xdeadbeef": {
            "address": None,
            "extrinsic_hash": "0xpara",
            "call": {
                "call_module": "ParaInherent",
                "call_function": "enter",
                "call_args": [{"name": "data", "value": para_args["data"]}],
            },
        },
        "0x0304": {
            "address": "1voter",
            "extrinsic_hash": "0xvote",
            "call": {
                "call_module": "ConvictionVoting",
                "call_function": "vote",
                "call_args": [
                    {"name": "poll_index", "value": 1666},
                    {"name": "vote", "value": {"Standard": {"vote": 0x01, "balance": 1000}}},
                ],
            },
        },
    }
    mock_sub.decode_scale.side_effect = lambda _t, h, **_kw: _mock_scale(decoded_by_hex[h])

    parser = ChainParser(substrate=mock_sub)
    bh = _h(33781904)
    res_d1 = parser.parse_block(
        33781904, ["0x0102", "0xdeadbeef", "0x0304"], [], block_hash=bh, summarize_parainherent=True
    )
    res_full = parser.parse_block(
        33781904, ["0x0102", "0xdeadbeef", "0x0304"], [], block_hash=bh, summarize_parainherent=False
    )

    assert len(res_d1["extrinsics"]) == 3
    ts_ext, para_ext, vote_ext = res_d1["extrinsics"]
    # Timestamp & ConvictionVoting args preserved verbatim
    assert ts_ext.args == {"now": 1762800000000}
    assert vote_ext.args == res_full["extrinsics"][2].args
    # ParaInherent.enter row & identity preserved, args summarized & verifiable
    assert para_ext.module == "ParaInherent" and para_ext.call == "enter"
    assert para_ext.event_key == res_full["extrinsics"][1].event_key
    assert para_ext.extrinsic_hash == "0xpara"
    assert para_ext.extrinsic_index == 1
    assert verify_parainherent_summary(
        para_ext.args, raw_extrinsic_hex="0xdeadbeef", decoded_args=para_args
    )
    # Votes identical
    assert len(res_d1["votes"]) == 1 and res_d1["votes"][0].event_key == res_full["votes"][0].event_key


@pytest.mark.asyncio
async def test_d1_bidirectional_rollback_compatibility_with_old_scanner(
    session_maker, engine, monkeypatch
):
    """D1-written records replay cleanly under old full-args scanner, and vice versa."""
    from src import config as cfg

    monkeypatch.setattr(cfg.settings, "INDEXER_REQUIRE_EVENTS", False)

    para_val = {
        "address": None,
        "extrinsic_hash": "0xpara1",
        "call": {
            "call_module": "ParaInherent",
            "call_function": "enter",
            "call_args": [{"name": "data", "value": {"bitfields": [1, 2], "backed_candidates": []}}],
        },
    }
    mock_sub = MagicMock()
    mock_sub.decode_scale.return_value = _mock_scale(para_val)
    parser = ChainParser(substrate=mock_sub)

    bn1, bn2 = 33781904, 33781905
    h0, h1, h2 = _h(bn1 - 1), _h(bn1), _h(bn2)

    # 1. Write bn1 with D1 enabled
    monkeypatch.setattr(cfg.settings, "INDEXER_SUMMARIZE_PARAINHERENT", True)
    s_new = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    s_new._fetch_events_sync = MagicMock(return_value=[])
    s_new._segment_start = bn1
    await s_new.process_block(
        {"block": {"header": {"parentHash": h0}, "extrinsics": ["0xaabb"]}}, bn1, h1
    )

    # 2. Write bn2 with old full-args mode (simulating pre-existing production row)
    monkeypatch.setattr(cfg.settings, "INDEXER_SUMMARIZE_PARAINHERENT", False)
    s_old = FinalizedScanner(session_maker, parser=parser, engine_=engine)
    s_old._fetch_events_sync = MagicMock(return_value=[])
    await s_old.process_block(
        {"block": {"header": {"parentHash": h1}, "extrinsics": ["0xccdd"]}}, bn2, h2
    )

    # 3. Replay bn1 using old full-args persistence (rollback path) & bn2 using D1 persistence
    from src.persistence import insert_extrinsics_idempotent

    parsed_bn1_old = parser.parse_block(
        bn1, ["0xaabb"], [], block_hash=h1, summarize_parainherent=False
    )
    parsed_bn2_d1 = parser.parse_block(
        bn2, ["0xccdd"], [], block_hash=h2, summarize_parainherent=True
    )
    async with session_maker() as s:
        ins1 = await insert_extrinsics_idempotent(s, parsed_bn1_old["extrinsics"], "postgresql")
        ins2 = await insert_extrinsics_idempotent(s, parsed_bn2_d1["extrinsics"], "postgresql")
        assert ins1 == 0 and ins2 == 0
        # Existing rows untouched (historical full-args row at bn2 is NOT rewritten)
        e1 = await s.scalar(select(Extrinsic).where(Extrinsic.block_number == bn1))
        e2 = await s.scalar(select(Extrinsic).where(Extrinsic.block_number == bn2))
        assert e1.args["_summarized"] is True
        assert "_summarized" not in e2.args


def test_d1_compatible_with_golden_governance_island_fixtures():
    """Pending P0-8A golden fixtures produce identical governance entities under D1."""
    submit = json.loads((FIXTURES / "ref1674_submit_and_vote.json").read_text())
    spend = json.loads((FIXTURES / "treasury_spend201_asset_approved.json").read_text())
    parser = ChainParser(substrate=MagicMock())

    for fx in (submit, spend):
        r_d1 = parser.parse_block(
            fx["block_number"], [], fx["parser_events"], block_hash=fx["block_hash"], summarize_parainherent=True
        )
        r_full = parser.parse_block(
            fx["block_number"], [], fx["parser_events"], block_hash=fx["block_hash"], summarize_parainherent=False
        )
        assert [p.event_key for p in r_d1["proposals"]] == [p.event_key for p in r_full["proposals"]]
        assert [v.event_key for v in r_d1["votes"]] == [v.event_key for v in r_full["votes"]]
        assert [t.event_key for t in r_d1["treasury_spends"]] == [
            t.event_key for t in r_full["treasury_spends"]
        ]


# ---------------------------------------------------------------------------
# 2. RuntimeMetadataCache upgrade-boundary & full 4-tuple key verification
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_runtime_cache_skips_rpc_when_contiguous_and_refreshes_on_0x08(monkeypatch):
    cache = RuntimeMetadataCache(verify_interval=500)
    fake_bundles: dict[RuntimeKey, MagicMock] = {}

    def _fake_build(cls, key, meta_hex, type_registry_preset="polkadot"):
        b = MagicMock(spec=RuntimeBundle)
        b.key = key
        b.metadata_sha256 = f"sha_{key.spec_version}_{key.impl_version}"
        b.events_type_string = "Vec<EventRecord>"
        fake_bundles[key] = b
        return b

    monkeypatch.setattr(RuntimeBundle, "build", classmethod(_fake_build))

    rv_by_hash = {
        _h(100): {"specName": "polkadot", "specVersion": 2005002, "implVersion": 0, "transactionVersion": 26},
        _h(101): {"specName": "polkadot", "specVersion": 2005002, "implVersion": 0, "transactionVersion": 26},
        _h(102): {"specName": "polkadot", "specVersion": 2005003, "implVersion": 0, "transactionVersion": 26},
    }

    async def fake_rpc(method: str, params: list):
        if method == "state_getRuntimeVersion":
            return rv_by_hash[params[0]]
        if method == "state_getMetadata":
            return "0x6d657461"
        raise AssertionError(method)

    # Block 101 (parent 100): cold lookup -> 1 rv RPC + 1 metadata RPC
    b101, v101 = await cache.resolve_for_block(fake_rpc, block_hash=_h(101), parent_hash=_h(100))
    assert v101 is True and b101.key.spec_version == 2005002
    assert cache.runtime_version_rpcs == 1 and cache.metadata_rpcs == 1
    cache.record_block_processed(
        block_hash=_h(101), header={"digest": {"logs": ["0x06dead"]}}, events=[], runtime_key=b101.key
    )

    # Block 102 (parent 101): contiguous, no 0x08 -> 0 RPCs!
    b102, v102 = await cache.resolve_for_block(fake_rpc, block_hash=_h(102), parent_hash=_h(101))
    assert v102 is False and b102.key.spec_version == 2005002
    assert cache.runtime_version_rpcs == 1 and cache.metadata_rpcs == 1
    # Block 102 upgrades runtime (0x08 digest!)
    cache.record_block_processed(
        block_hash=_h(102),
        header={"digest": {"logs": ["0x06beef", RUNTIME_ENV_UPDATED_DIGEST]}},
        events=[],
        runtime_key=b102.key,
    )

    # Block 103 (parent 102): MUST refresh runtime version -> loads spec 2005003!
    b103, v103 = await cache.resolve_for_block(fake_rpc, block_hash=_h(103), parent_hash=_h(102))
    assert v103 is True and b103.key.spec_version == 2005003
    assert cache.runtime_version_rpcs == 2 and cache.metadata_rpcs == 2

    # LRU eviction keeps at most max_cached_runtimes bundles in RAM
    cache_small = RuntimeMetadataCache(verify_interval=500, max_cached_runtimes=1)
    await cache_small.resolve_for_block(fake_rpc, block_hash=_h(101), parent_hash=_h(100))
    await cache_small.resolve_for_block(fake_rpc, block_hash=_h(103), parent_hash=_h(102))
    assert len(cache_small.cached_keys) == 1
    assert cache_small.cached_keys[0].spec_version == 2005003


def test_runtime_helpers():
    assert normalize_http_rpc_url("wss://rpc.polkadot.io") == "https://rpc.polkadot.io"
    assert normalize_http_rpc_url("ws://127.0.0.1:9944") == "http://127.0.0.1:9944"
    assert runtime_block_hash_for(_h(1), "0x" + "0" * 64) == _h(1)
    assert runtime_block_hash_for(_h(2), _h(1)) == _h(1)
    assert has_runtime_upgrade_digest({"digest": {"logs": ["0x08"]}}) is True
    assert has_code_updated_event([{"event": {"module_id": "System", "event_id": "CodeUpdated"}}]) is True
    assert RuntimeKey("polkadot", 1, 0, 26) != RuntimeKey("polkadot", 1, 1, 26)


# ---------------------------------------------------------------------------
# 3. Cached finalized head (chain_getHeader) & P1-A sequential guardrails
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cached_finalized_head_uses_get_header_not_get_block(session_maker, engine, monkeypatch):
    from src import config as cfg

    monkeypatch.setattr(cfg.settings, "INDEXER_FINALIZED_HEAD_TTL_SECONDS", 60.0)
    scanner = FinalizedScanner(session_maker, parser=ChainParser(substrate=MagicMock()), engine_=engine)
    calls: list[str] = []

    async def fake_post(_sess, method, params):
        calls.append(method)
        if method == "chain_getFinalizedHead":
            return _h(500)
        if method == "chain_getHeader":
            return {"number": hex(500), "parentHash": _h(499)}
        raise AssertionError(f"Unexpected RPC {method}")

    scanner._rpc_post = fake_post

    n1 = await scanner.get_finalized_number(None, min_needed=100)
    n2 = await scanner.get_finalized_number(None, min_needed=101)
    n3 = await scanner.get_finalized_number(None, min_needed=501)  # forces refresh
    assert n1 == 500 and n2 == 500 and n3 == 500
    assert "chain_getBlock" not in calls
    assert calls == [
        "chain_getFinalizedHead",
        "chain_getHeader",
        "chain_getFinalizedHead",
        "chain_getHeader",
    ]


def test_p1a_rejects_non_sequential_concurrency_or_batch_size(session_maker, engine, monkeypatch):
    from src import config as cfg

    scanner = FinalizedScanner(session_maker, parser=ChainParser(substrate=MagicMock()), engine_=engine)
    monkeypatch.setattr(cfg.settings, "INDEXER_FETCH_CONCURRENCY", 2)
    with pytest.raises(ValueError, match="INDEXER_FETCH_CONCURRENCY=1"):
        scanner._validate_p1a_sequential_mode()

    monkeypatch.setattr(cfg.settings, "INDEXER_FETCH_CONCURRENCY", 1)
    monkeypatch.setattr(cfg.settings, "INDEXER_COMMIT_BATCH_SIZE", 5)
    with pytest.raises(ValueError, match="INDEXER_COMMIT_BATCH_SIZE=1"):
        scanner._validate_p1a_sequential_mode()


# ---------------------------------------------------------------------------
# 4. Phase 6 Failure & Rollback Verification (cursor MUST NOT advance!)
# ---------------------------------------------------------------------------


async def _seed_block_100(session_maker):
    async with session_maker() as s:
        s.add(Block(block_number=100, block_hash=_h(100), parent_hash=_h(99), events_count=1, extrinsics_count=0))
        s.add(ProcessedBlock(block_number=100, block_hash=_h(100)))
        await advance_cursor(s, 100, range_start=100)
        await s.commit()


@pytest.mark.asyncio
async def test_fetch_and_decode_execute_outside_db_transaction(session_maker, engine, monkeypatch):
    """Prove session_maker is NOT opened until after RPC fetch and parse complete."""
    from src import config as cfg

    monkeypatch.setattr(cfg.settings, "INDEXER_REQUIRE_EVENTS", True)
    await _seed_block_100(session_maker)

    order: list[str] = []

    def tracking_session_maker():
        order.append("open_db_session")
        return session_maker()

    parser = ChainParser(substrate=MagicMock())
    orig_parse = parser.parse_block

    def tracked_parse(*args, **kwargs):
        order.append("parse_block")
        return orig_parse(*args, **kwargs)

    parser.parse_block = tracked_parse
    scanner = FinalizedScanner(tracking_session_maker, parser=parser, engine_=engine)

    def tracked_fetch(bh):
        order.append("fetch_events")
        return []

    scanner._fetch_events_sync = tracked_fetch
    await scanner.process_block(
        {"block": {"header": {"parentHash": _h(100)}, "extrinsics": []}}, 101, _h(101)
    )
    assert order == ["fetch_events", "parse_block", "open_db_session"]


@pytest.mark.asyncio
async def test_failure_rpc_timeout_does_not_advance_cursor(session_maker, engine):
    await _seed_block_100(session_maker)
    scanner = FinalizedScanner(session_maker, parser=ChainParser(substrate=MagicMock()), engine_=engine)

    async def timeout_rpc(_sess, method, params):
        raise asyncio.TimeoutError("simulated RPC timeout")

    scanner._rpc_post = timeout_rpc
    with pytest.raises(asyncio.TimeoutError):
        await scanner.fetch_and_process_block_direct(None, 101)

    async with session_maker() as s:
        assert (await s.get(IndexerCursor, 1)).contiguous_through == 100
        assert await s.get(ProcessedBlock, 101) is None


@pytest.mark.asyncio
async def test_failure_missing_system_events_records_dlq_and_halts_cursor(
    session_maker, engine, monkeypatch
):
    from src import config as cfg

    monkeypatch.setattr(cfg.settings, "INDEXER_REQUIRE_EVENTS", True)
    await _seed_block_100(session_maker)
    scanner = FinalizedScanner(session_maker, parser=ChainParser(substrate=MagicMock()), engine_=engine)

    async def missing_events_rpc(_sess, method, params):
        if method == "chain_getBlockHash":
            return _h(101)
        if method == "chain_getBlock":
            return {"block": {"header": {"parentHash": _h(100)}, "extrinsics": []}}
        if method == "state_getStorage":
            assert params[0] == SYSTEM_EVENTS_STORAGE_KEY
            return None  # Missing System.Events!
        raise AssertionError(method)

    scanner._rpc_post = missing_events_rpc
    with pytest.raises(EventFetchError, match="Missing System.Events"):
        await scanner.fetch_and_process_block_direct(None, 101)

    async with session_maker() as s:
        assert (await s.get(IndexerCursor, 1)).contiguous_through == 100
        assert await s.get(ProcessedBlock, 101) is None
        assert await s.scalar(select(func.count(DeadLetterQueue.id))) == 1


@pytest.mark.asyncio
async def test_failure_historical_runtime_mismatch_retries_then_fails_closed(
    session_maker, engine
):
    await _seed_block_100(session_maker)
    bad_bundle = MagicMock(spec=RuntimeBundle)
    bad_bundle.key = RuntimeKey("polkadot", 2005002, 0, 26)
    bad_bundle.decode_events.side_effect = RuntimeError("corrupt SCALE payload")

    good_bundle = MagicMock(spec=RuntimeBundle)
    good_bundle.key = RuntimeKey("polkadot", 2005003, 0, 26)
    good_bundle.decode_events.return_value = []

    cache = RuntimeMetadataCache()
    resolve_calls = []

    async def fake_resolve(_rpc, *, block_hash, parent_hash, force_verify=False):
        resolve_calls.append(force_verify)
        if not force_verify:
            return bad_bundle, False  # unverified stale cache
        return good_bundle, True  # verified runtime fixes decode!

    cache.resolve_for_block = fake_resolve
    scanner = FinalizedScanner(
        session_maker, parser=ChainParser(substrate=MagicMock()), engine_=engine, runtime_cache=cache
    )

    async def rpc(_sess, method, params):
        if method == "chain_getBlockHash":
            return _h(101)
        if method == "chain_getBlock":
            return {"block": {"header": {"parentHash": _h(100)}, "extrinsics": []}}
        if method == "state_getStorage":
            return "0x00"
        raise AssertionError(method)

    scanner._rpc_post = rpc
    await scanner.fetch_and_process_block_direct(None, 101)
    assert resolve_calls == [False, True]
    async with session_maker() as s:
        assert (await s.get(IndexerCursor, 1)).contiguous_through == 101

    # Now if verified runtime ALSO fails decode -> fail closed, DLQ recorded, cursor stays 101!
    async def still_bad_resolve(_rpc, *, block_hash, parent_hash, force_verify=False):
        return bad_bundle, True

    cache.resolve_for_block = still_bad_resolve
    with pytest.raises(EventFetchError, match="Failed to decode block 102"):
        await scanner.fetch_and_process_block_direct(None, 102)
    async with session_maker() as s:
        assert (await s.get(IndexerCursor, 1)).contiguous_through == 101
        assert await s.get(ProcessedBlock, 102) is None
        assert await s.scalar(select(func.count(DeadLetterQueue.id))) == 1


@pytest.mark.asyncio
async def test_failure_parent_hash_mismatch_halts_cursor(session_maker, engine, monkeypatch):
    from src import config as cfg

    monkeypatch.setattr(cfg.settings, "INDEXER_REQUIRE_EVENTS", False)
    await _seed_block_100(session_maker)
    scanner = FinalizedScanner(session_maker, parser=ChainParser(substrate=MagicMock()), engine_=engine)
    scanner._fetch_events_sync = MagicMock(return_value=[])

    # Block 101 claims parentHash = _h(999) instead of _h(100)!
    with pytest.raises(IntegrityConflictError, match="Parent hash mismatch"):
        await scanner.process_block(
            {"block": {"header": {"parentHash": _h(999)}, "extrinsics": []}}, 101, _h(101)
        )

    async with session_maker() as s:
        assert (await s.get(IndexerCursor, 1)).contiguous_through == 100
        assert await s.get(ProcessedBlock, 101) is None
        assert await s.scalar(select(func.count(Block.id)).where(Block.block_number == 101)) == 0
        assert await s.scalar(select(func.count(DeadLetterQueue.id))) == 1


@pytest.mark.asyncio
async def test_failure_db_transaction_rolls_back_atomically(session_maker, engine, monkeypatch):
    from src import config as cfg
    import src.scanner as scanner_mod

    monkeypatch.setattr(cfg.settings, "INDEXER_REQUIRE_EVENTS", False)
    await _seed_block_100(session_maker)
    scanner = FinalizedScanner(session_maker, parser=ChainParser(substrate=MagicMock()), engine_=engine)
    scanner._fetch_events_sync = MagicMock(return_value=[])

    async def boom_advance(*args, **kwargs):
        raise RuntimeError("simulated DB commit failure")

    monkeypatch.setattr(scanner_mod, "advance_cursor", boom_advance)
    with pytest.raises(RuntimeError, match="simulated DB commit failure"):
        await scanner.process_block(
            {"block": {"header": {"parentHash": _h(100)}, "extrinsics": []}}, 101, _h(101)
        )

    async with session_maker() as s:
        assert (await s.get(IndexerCursor, 1)).contiguous_through == 100
        assert await s.get(ProcessedBlock, 101) is None
        assert await s.scalar(select(func.count(Block.id)).where(Block.block_number == 101)) == 0
        assert await s.scalar(select(func.count(DeadLetterQueue.id))) == 1


@pytest.mark.asyncio
async def test_interrupted_process_restart_and_duplicate_replay(session_maker, engine, monkeypatch):
    from src import config as cfg

    monkeypatch.setattr(cfg.settings, "INDEXER_REQUIRE_EVENTS", False)
    await _seed_block_100(session_maker)
    scanner = FinalizedScanner(session_maker, parser=ChainParser(substrate=MagicMock()), engine_=engine)
    scanner._fetch_events_sync = MagicMock(return_value=[])

    await scanner.process_block({"block": {"header": {"parentHash": _h(100)}, "extrinsics": []}}, 101, _h(101))

    # Simulate interrupt during block 102 fetch before DB commit
    def interrupted(_bh):
        raise asyncio.CancelledError("SIGTERM")

    scanner._fetch_events_sync = interrupted
    with pytest.raises(asyncio.CancelledError):
        await scanner.process_block({"block": {"header": {"parentHash": _h(101)}, "extrinsics": []}}, 102, _h(102))

    # Restart fresh scanner instance: resumes at 102, duplicate replay of 101 is no-op
    scanner2 = FinalizedScanner(session_maker, parser=ChainParser(substrate=MagicMock()), engine_=engine)
    scanner2._fetch_events_sync = MagicMock(return_value=[])
    assert await scanner2.get_last_processed_block() == 101

    # Duplicate replay of 101 -> idempotent no-op
    await scanner2.process_block({"block": {"header": {"parentHash": _h(100)}, "extrinsics": []}}, 101, _h(101))
    # Resume 102 -> 103
    await scanner2.process_block({"block": {"header": {"parentHash": _h(101)}, "extrinsics": []}}, 102, _h(102))
    await scanner2.process_block({"block": {"header": {"parentHash": _h(102)}, "extrinsics": []}}, 103, _h(103))

    async with session_maker() as s:
        assert (await s.get(IndexerCursor, 1)).contiguous_through == 103
        assert await s.scalar(select(func.count(ProcessedBlock.block_number))) == 4
        assert await s.scalar(select(func.count(Block.id))) == 4
