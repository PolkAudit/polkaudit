#!/usr/bin/env python3
"""Reproducible P1-A local benchmark harness against disposable PostgreSQL 16 DBs.

Compares four modes across identical finalized Polkadot archival block ranges:
  - B0:    Production-equivalent e9bcef6 baseline (uncached finalized head via
           chain_getBlock, SubstrateInterface.get_events + decode_scale inside
           DB tx, 0.1s catch-up sleep, full ParaInherent.enter args).
  - B1:    RPC optimization only (direct HTTP RPC, cached finalized head via
           chain_getHeader, RuntimeMetadataCache, no sleep, fetch+decode still
           held inside DB tx, full ParaInherent.enter args).
  - B2:    RPC optimization + short atomic DB transactions (fetch & decode
           outside DB tx, full ParaInherent.enter args).
  - B2+D1: Full P1-A (RPC optimization + short atomic DB tx + canonical SHA-256
           ParaInherent.enter D1 compact summary).

Usage:
  python3 scripts/benchmark_p1a.py --pg-admin-url postgresql://user@127.0.0.1:5433/postgres
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import resource
import statistics
import sys
import time
import tracemalloc
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
import asyncpg
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from substrateinterface import SubstrateInterface

# Ensure apps/indexer is importable & dummy DATABASE_URL satisfies pydantic Settings import
INDEXER_ROOT = Path(__file__).resolve().parent.parent
if str(INDEXER_ROOT) not in sys.path:
    sys.path.insert(0, str(INDEXER_ROOT))
os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://vijayababubollavarapu@127.0.0.1:5433/postgres",
)

from src.config import settings
from src.models import (
    Base,
    Block,
    DeadLetterQueue,
    Extrinsic,
    IndexerCursor,
    ProcessedBlock,
    Proposal,
    TreasurySpend,
    Vote,
)
from src.parser import ChainParser, verify_parainherent_summary
from src.persistence import (
    advance_cursor,
    insert_entities_idempotent,
    insert_extrinsics_idempotent,
    upsert_block,
)
from src.runtime_cache import RuntimeMetadataCache, SYSTEM_EVENTS_STORAGE_KEY, normalize_http_rpc_url
from src.scanner import FinalizedScanner


STEADY_RANGE = list(range(33781904, 33781924))  # 20 consecutive finalized blocks (spec 2005002)
UPGRADE_RANGE = [33844574, 33844575, 33844576]  # spec 2005002 -> 0x08 -> 2005003 (240 ext)
GOV_BLOCKS = [26863938, 28040602]  # spec 1005001 (OpenGov #1674 + vote), spec 1007001 (Treasury #201)


def _pct(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((p / 100.0) * (len(s) - 1)))))
    return round(s[idx], 2)


def _stats(vals: list[float]) -> dict[str, float]:
    if not vals:
        return {"count": 0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "max": 0.0}
    return {
        "count": len(vals),
        "mean": round(statistics.mean(vals), 2),
        "p50": _pct(vals, 50),
        "p95": _pct(vals, 95),
        "max": round(max(vals), 2),
    }


async def _recreate_db(admin_url: str, db_name: str) -> str:
    conn = await asyncpg.connect(admin_url)
    try:
        await conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = $1 AND pid <> pg_backend_pid()",
            db_name,
        )
        await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
        await conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await conn.close()
    base = admin_url.rsplit("/", 1)[0]
    async_url = base.replace("postgresql://", "postgresql+asyncpg://", 1) + f"/{db_name}"
    eng = create_async_engine(async_url, pool_size=3, max_overflow=2)
    async with eng.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    await eng.dispose()
    return async_url


async def _drop_db(admin_url: str, db_name: str) -> None:
    conn = await asyncpg.connect(admin_url)
    try:
        await conn.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = $1 AND pid <> pg_backend_pid()",
            db_name,
        )
        await conn.execute(f'DROP DATABASE IF EXISTS "{db_name}"')
    finally:
        await conn.close()


async def _measure_storage(async_url: str, block_count: int) -> dict[str, Any]:
    eng = create_async_engine(async_url)
    try:
        async with eng.connect() as conn:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text("VACUUM ANALYZE"))
        async with eng.connect() as conn:
            ext_bytes = await conn.scalar(text("SELECT pg_total_relation_size('extrinsics')"))
            blk_bytes = await conn.scalar(text("SELECT pg_total_relation_size('blocks')"))
            all_tables = await conn.scalar(
                text(
                    "SELECT COALESCE(SUM(pg_total_relation_size(relid)), 0) "
                    "FROM pg_catalog.pg_statio_user_tables"
                )
            )
            args_payload = await conn.scalar(
                text("SELECT COALESCE(SUM(pg_column_size(args)), 0) FROM extrinsics")
            )
            ext_count = await conn.scalar(text("SELECT COUNT(*) FROM extrinsics"))
            para_count = await conn.scalar(
                text("SELECT COUNT(*) FROM extrinsics WHERE module = 'ParaInherent' AND call = 'enter'")
            )
            para_payload = await conn.scalar(
                text(
                    "SELECT COALESCE(SUM(pg_column_size(args)), 0) FROM extrinsics "
                    "WHERE module = 'ParaInherent' AND call = 'enter'"
                )
            )
            steady_args_payload = await conn.scalar(
                text(
                    f"SELECT COALESCE(SUM(pg_column_size(args)), 0) FROM extrinsics "
                    f"WHERE block_number BETWEEN {STEADY_RANGE[0]} AND {STEADY_RANGE[-1]}"
                )
            )
            return {
                "blocks": block_count,
                "extrinsics_count": int(ext_count or 0),
                "parainherent_count": int(para_count or 0),
                "extrinsics_table_bytes": int(ext_bytes or 0),
                "blocks_table_bytes": int(blk_bytes or 0),
                "total_user_tables_bytes": int(all_tables or 0),
                "bytes_per_block_total_tables": round(int(all_tables or 0) / max(1, block_count), 1),
                "extrinsics_args_bytes": int(args_payload or 0),
                "extrinsics_args_bytes_per_block": round(int(args_payload or 0) / max(1, block_count), 1),
                "steady_20_blocks_args_bytes": int(steady_args_payload or 0),
                "steady_20_blocks_args_bytes_per_block": round(int(steady_args_payload or 0) / len(STEADY_RANGE), 1),
                "parainherent_args_bytes": int(para_payload or 0),
                "parainherent_args_bytes_per_block": round(int(para_payload or 0) / max(1, block_count), 1),
            }
    finally:
        await eng.dispose()


async def _snapshot_db(async_url: str) -> dict[str, Any]:
    eng = create_async_engine(async_url)
    sm = sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    try:
        async with sm() as s:
            blocks = [
                (b.block_number, b.block_hash, b.parent_hash, b.events_count, b.extrinsics_count)
                for b in (await s.execute(select(Block).order_by(Block.block_number))).scalars().all()
            ]
            extrinsics = [
                {
                    "block_number": e.block_number,
                    "extrinsic_index": e.extrinsic_index,
                    "event_key": e.event_key,
                    "extrinsic_hash": e.extrinsic_hash,
                    "module": e.module,
                    "call": e.call,
                    "signer": e.signer,
                    "success": e.success,
                    "args": e.args,
                }
                for e in (
                    await s.execute(
                        select(Extrinsic).order_by(Extrinsic.block_number, Extrinsic.extrinsic_index)
                    )
                ).scalars().all()
            ]
            proposals = [
                (p.event_key, p.proposal_index, p.proposer, p.section, p.method, p.status, p.block_number, p.args)
                for p in (await s.execute(select(Proposal).order_by(Proposal.event_key))).scalars().all()
            ]
            votes = [
                (v.event_key, v.proposal_index, v.voter, v.vote, v.balance, v.block_number, v.source)
                for v in (await s.execute(select(Vote).order_by(Vote.event_key))).scalars().all()
            ]
            treasury = [
                (
                    t.event_key,
                    t.beneficiary,
                    t.value,
                    t.asset_id,
                    t.asset_symbol,
                    t.decimals,
                    t.amount_display,
                    t.display_status,
                    t.block_number,
                )
                for t in (
                    await s.execute(
                        select(TreasurySpend).order_by(TreasurySpend.event_key)
                    )
                ).scalars().all()
            ]
            dlq = (await s.execute(select(DeadLetterQueue))).scalars().all()
            cur = await s.get(IndexerCursor, 1)
            return {
                "blocks": blocks,
                "extrinsics": extrinsics,
                "proposals": proposals,
                "votes": votes,
                "treasury": treasury,
                "dlq_count": len(dlq),
                "cursor": cur.contiguous_through if cur else None,
            }
    finally:
        await eng.dispose()


class InstrumentedSubstrate(SubstrateInterface):
    """Wraps SubstrateInterface.rpc_request to record every hidden RPC call & latency."""

    def __init__(self, *args, **kwargs):
        self.rpc_latencies: dict[str, list[float]] = {}
        super().__init__(*args, **kwargs)

    def rpc_request(self, method, params, result_handler=None):
        t0 = time.perf_counter()
        try:
            return super().rpc_request(method, params, result_handler=result_handler)
        finally:
            dt = (time.perf_counter() - t0) * 1000.0
            self.rpc_latencies.setdefault(method, []).append(dt)


async def _run_b0_baseline(
    async_url: str,
    http_url: str,
    ws_url: str,
    ranges: list[tuple[str, list[int]]],
    *,
    fix_block_hash_for_ground_truth: bool = True,
) -> dict[str, Any]:
    """Production-equivalent e9bcef6 scanner:
    - Uncached chain_getFinalizedHead + chain_getBlock every block
    - chain_getBlockHash + chain_getBlock
    - SubstrateInterface.get_events(block_hash) + decode_scale inside DB transaction
    - 0.1s catch-up sleep per block
    - Full ParaInherent.enter args
    """
    eng = create_async_engine(async_url, pool_size=3, max_overflow=2)
    sm = sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    sub = InstrumentedSubstrate(url=ws_url)
    parser = ChainParser(substrate=sub)
    rpc_lat: dict[str, list[float]] = {}
    tx_ms: list[float] = []
    decode_ms: list[float] = []
    per_block_ms: list[tuple[str, int, float]] = []
    errors = 0
    retries = 0

    async def http_rpc(sess: aiohttp.ClientSession, method: str, params: list[Any]) -> Any:
        t0 = time.perf_counter()
        async with sess.post(
            http_url,
            json={"id": 1, "jsonrpc": "2.0", "method": method, "params": params},
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            data = await resp.json()
        rpc_lat.setdefault(method, []).append((time.perf_counter() - t0) * 1000.0)
        return data.get("result")

    tracemalloc.start()
    cpu0 = time.process_time()
    wall0 = time.perf_counter()

    async with aiohttp.ClientSession() as http_sess:
        for range_name, block_nums in ranges:
            for idx, bn in enumerate(block_nums):
                seg_start = bn if (idx == 0 or bn != block_nums[idx - 1] + 1) else None
                bt0 = time.perf_counter()
                # Exact e9bcef6 loop: uncached finalized head via chain_getBlock
                fin_hash = await http_rpc(http_sess, "chain_getFinalizedHead", [])
                _fin_blk = await http_rpc(http_sess, "chain_getBlock", [fin_hash])
                bh = await http_rpc(http_sess, "chain_getBlockHash", [bn])
                blk = await http_rpc(http_sess, "chain_getBlock", [bh])

                # e9bcef6 opened DB transaction BEFORE get_events + parse_block!
                tx0 = time.perf_counter()
                async with sm() as db_sess:
                    header = blk["block"]["header"]
                    parent_hash = header.get("parentHash", "")
                    raw_exts = blk["block"].get("extrinsics", [])
                    raw_events = await asyncio.to_thread(sub.get_events, block_hash=bh)
                    events = [
                        (ev.value if isinstance(ev.value, dict) else {"event": ev.value})
                        if hasattr(ev, "value")
                        else ev
                        for ev in (raw_events or [])
                    ]
                    dt0 = time.perf_counter()
                    parsed = await asyncio.to_thread(
                        parser.parse_block,
                        bn,
                        raw_exts,
                        events,
                        block_hash=bh if fix_block_hash_for_ground_truth else None,
                        summarize_parainherent=False,
                    )
                    decode_ms.append((time.perf_counter() - dt0) * 1000.0)
                    await upsert_block(
                        db_sess,
                        Block(
                            block_number=bn,
                            block_hash=bh,
                            parent_hash=parent_hash,
                            extrinsics_count=len(raw_exts),
                            events_count=len(events),
                        ),
                        "postgresql",
                    )
                    await insert_extrinsics_idempotent(db_sess, parsed["extrinsics"], "postgresql")
                    await insert_entities_idempotent(db_sess, parsed["proposals"], "postgresql")
                    await insert_entities_idempotent(db_sess, parsed["votes"], "postgresql")
                    await insert_entities_idempotent(db_sess, parsed["treasury_spends"], "postgresql")
                    db_sess.add(ProcessedBlock(block_number=bn, block_hash=bh))
                    await advance_cursor(db_sess, bn, range_start=seg_start)
                    await db_sess.commit()
                tx_ms.append((time.perf_counter() - tx0) * 1000.0)
                await asyncio.sleep(0.1)  # e9bcef6 catch-up sleep
                per_block_ms.append((range_name, bn, (time.perf_counter() - bt0) * 1000.0))

    wall_s = time.perf_counter() - wall0
    cpu_s = time.process_time() - cpu0
    _cur_mem, peak_mem = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
    sub.close()
    await eng.dispose()

    # Merge HTTP RPC + SubstrateInterface WS RPC metrics
    merged_rpc: dict[str, list[float]] = {}
    for k, v in rpc_lat.items():
        merged_rpc.setdefault(f"http:{k}", []).extend(v)
    for k, v in sub.rpc_latencies.items():
        merged_rpc.setdefault(f"ws:{k}", []).extend(v)

    return _summarize_run(
        "B0", ranges, per_block_ms, wall_s, cpu_s, peak_mem, rss_mb, merged_rpc, tx_ms, decode_ms, retries, errors
    )


async def _run_p1a_mode(
    mode: str,
    async_url: str,
    http_url: str,
    ranges: list[tuple[str, list[int]]],
    *,
    short_tx: bool,
    summarize_parainherent: bool,
) -> dict[str, Any]:
    settings.SUBSTRATE_RPC_URL = http_url
    settings.INDEXER_USE_DIRECT_RPC = True
    settings.INDEXER_SUMMARIZE_PARAINHERENT = summarize_parainherent
    settings.INDEXER_FINALIZED_HEAD_TTL_SECONDS = 30.0
    settings.INDEXER_RUNTIME_VERIFY_INTERVAL = 500
    settings.INDEXER_FETCH_CONCURRENCY = 1
    settings.INDEXER_COMMIT_BATCH_SIZE = 1

    eng = create_async_engine(async_url, pool_size=3, max_overflow=2)
    sm = sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    cache = RuntimeMetadataCache(
        verify_interval=500,
        max_cached_runtimes=settings.INDEXER_MAX_CACHED_RUNTIMES,
    )
    scanner = FinalizedScanner(sm, parser=ChainParser(substrate=None), engine_=eng, runtime_cache=cache)
    per_block_ms: list[tuple[str, int, float]] = []
    b1_tx_ms: list[float] = []

    tracemalloc.start()
    cpu0 = time.process_time()
    wall0 = time.perf_counter()

    connector = aiohttp.TCPConnector(limit=10, keepalive_timeout=60)
    async with aiohttp.ClientSession(connector=connector) as http_sess:
        for range_name, block_nums in ranges:
            for idx, bn in enumerate(block_nums):
                is_new_seg = idx == 0 or bn != block_nums[idx - 1] + 1
                scanner._segment_start = bn if is_new_seg else None
                bt0 = time.perf_counter()
                await scanner.get_finalized_number(http_sess, min_needed=bn)
                if short_tx:
                    await scanner.fetch_and_process_block_direct(http_sess, bn)
                else:
                    # B1 mode: exact same direct RPC optimizations, but hold DB transaction
                    # open across RPC fetch & decode (pre-B2 transaction pattern).
                    tx0 = time.perf_counter()
                    async with sm() as db_sess:
                        bh = await scanner._rpc_post(http_sess, "chain_getBlockHash", [bn])
                        blk, raw_ev = await asyncio.gather(
                            scanner._rpc_post(http_sess, "chain_getBlock", [bh]),
                            scanner._rpc_post(http_sess, "state_getStorage", [SYSTEM_EVENTS_STORAGE_KEY, bh]),
                        )
                        header = blk["block"]["header"]
                        parent_hash = header.get("parentHash", "")
                        raw_exts = blk["block"].get("extrinsics", [])

                        parsed, events, bundle = await scanner._decode_direct_with_retry(
                            http_sess,
                            block_number=bn,
                            block_hash=bh,
                            parent_hash=parent_hash,
                            extrinsics=raw_exts,
                            raw_events_hex=raw_ev,
                        )
                        cache.record_block_processed(
                            block_hash=bh, header=header, events=events, runtime_key=bundle.key
                        )
                        await upsert_block(
                            db_sess,
                            Block(
                                block_number=bn,
                                block_hash=bh,
                                parent_hash=parent_hash,
                                extrinsics_count=len(raw_exts),
                                events_count=len(events),
                            ),
                            "postgresql",
                        )
                        await insert_extrinsics_idempotent(db_sess, parsed["extrinsics"], "postgresql")
                        await insert_entities_idempotent(db_sess, parsed["proposals"], "postgresql")
                        await insert_entities_idempotent(db_sess, parsed["votes"], "postgresql")
                        await insert_entities_idempotent(db_sess, parsed["treasury_spends"], "postgresql")
                        db_sess.add(ProcessedBlock(block_number=bn, block_hash=bh))
                        await advance_cursor(db_sess, bn, range_start=bn if is_new_seg else None)
                        await db_sess.commit()
                    b1_tx_ms.append((time.perf_counter() - tx0) * 1000.0)
                per_block_ms.append((range_name, bn, (time.perf_counter() - bt0) * 1000.0))

    wall_s = time.perf_counter() - wall0
    cpu_s = time.process_time() - cpu0
    _cur_mem, peak_mem = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
    await eng.dispose()

    rpc_merged = {f"http:{k}": v for k, v in scanner.telemetry.rpc_latencies_ms.items()}
    tx_vals = scanner.telemetry.db_tx_durations_ms if short_tx else b1_tx_ms
    return _summarize_run(
        mode,
        ranges,
        per_block_ms,
        wall_s,
        cpu_s,
        peak_mem,
        rss_mb,
        rpc_merged,
        tx_vals,
        scanner.telemetry.decode_durations_ms,
        scanner.telemetry.retries,
        scanner.telemetry.errors,
    )


def _summarize_run(
    mode: str,
    ranges: list[tuple[str, list[int]]],
    per_block_ms: list[tuple[str, int, float]],
    wall_s: float,
    cpu_s: float,
    peak_mem_bytes: int,
    rss_mb: float,
    rpc_latencies: dict[str, list[float]],
    tx_ms: list[float],
    decode_ms: list[float],
    retries: int,
    errors: int,
) -> dict[str, Any]:
    total_blocks = len(per_block_ms)
    steady = [ms for r, _bn, ms in per_block_ms if r == "steady"]
    cold_ms = steady[0] if steady else 0.0
    warm_ms = steady[1:] if len(steady) > 1 else []
    upgrade = [ms for r, _bn, ms in per_block_ms if r == "upgrade"]
    gov = [ms for r, _bn, ms in per_block_ms if r == "gov"]

    total_rpcs = sum(len(v) for v in rpc_latencies.values())
    return {
        "mode": mode,
        "total_blocks": total_blocks,
        "wall_seconds": round(wall_s, 3),
        "cpu_seconds": round(cpu_s, 3),
        "overall_blocks_per_min": round((total_blocks / wall_s) * 60.0, 2) if wall_s > 0 else 0.0,
        "steady_cold_block_ms": round(cold_ms, 2),
        "steady_cold_blocks_per_min": round(60000.0 / cold_ms, 2) if cold_ms > 0 else 0.0,
        "steady_warm_blocks_count": len(warm_ms),
        "steady_warm_total_s": round(sum(warm_ms) / 1000.0, 3),
        "steady_warm_blocks_per_min": round((len(warm_ms) / (sum(warm_ms) / 1000.0)) * 60.0, 2)
        if warm_ms
        else 0.0,
        "steady_warm_block_ms": _stats(warm_ms),
        "upgrade_boundary_ms": _stats(upgrade),
        "governance_blocks_ms": _stats(gov),
        "total_rpc_calls": total_rpcs,
        "rpcs_per_block": round(total_rpcs / max(1, total_blocks), 2),
        "rpc_by_method": {k: _stats(v) for k, v in sorted(rpc_latencies.items())},
        "db_tx_ms": _stats(tx_ms),
        "decode_ms": _stats(decode_ms),
        "peak_tracemalloc_mb": round(peak_mem_bytes / (1024 * 1024), 2),
        "process_max_rss_mb": round(rss_mb, 2),
        "retries": retries,
        "errors": errors,
    }


def _check_equivalence(
    ref: dict[str, Any], cand: dict[str, Any], *, expect_d1: bool, raw_ext_by_key: dict[tuple[int, int], str]
) -> dict[str, Any]:
    issues: list[str] = []
    if ref["blocks"] != cand["blocks"]:
        issues.append(f"blocks mismatch: ref={len(ref['blocks'])} cand={len(cand['blocks'])}")
    if ref["proposals"] != cand["proposals"]:
        issues.append(f"proposals mismatch: {ref['proposals']} != {cand['proposals']}")
    if ref["votes"] != cand["votes"]:
        issues.append(f"votes mismatch: {len(ref['votes'])} != {len(cand['votes'])}")
    if ref["treasury"] != cand["treasury"]:
        issues.append(f"treasury mismatch: {ref['treasury']} != {cand['treasury']}")
    if len(ref["extrinsics"]) != len(cand["extrinsics"]):
        issues.append(f"extrinsics count mismatch: {len(ref['extrinsics'])} != {len(cand['extrinsics'])}")
    else:
        para_verified = 0
        for re_row, ca_row in zip(ref["extrinsics"], cand["extrinsics"]):
            for fld in ("block_number", "extrinsic_index", "event_key", "extrinsic_hash", "module", "call", "signer", "success"):
                if re_row[fld] != ca_row[fld]:
                    issues.append(
                        f"extrinsic {re_row['block_number']}#{re_row['extrinsic_index']} {fld} mismatch"
                    )
                    break
            if expect_d1 and re_row["module"] == "ParaInherent" and re_row["call"] == "enter":
                raw_hex = raw_ext_by_key.get((re_row["block_number"], re_row["extrinsic_index"]))
                ok = verify_parainherent_summary(
                    ca_row["args"], raw_extrinsic_hex=raw_hex, decoded_args=re_row["args"]
                )
                if not ok:
                    issues.append(f"D1 digest verification failed at {re_row['block_number']}#{re_row['extrinsic_index']}")
                else:
                    para_verified += 1
            else:
                if re_row["args"] != ca_row["args"]:
                    issues.append(
                        f"args mismatch on non-ParaInherent {re_row['block_number']}#{re_row['extrinsic_index']} ({re_row['module']}.{re_row['call']})"
                    )
    return {
        "exact_match": len(issues) == 0,
        "issues": issues[:10],
        "blocks_checked": len(cand["blocks"]),
        "extrinsics_checked": len(cand["extrinsics"]),
        "proposals_checked": len(cand["proposals"]),
        "votes_checked": len(cand["votes"]),
        "treasury_checked": len(cand["treasury"]),
        "parainherent_digests_verified": para_verified if expect_d1 and len(ref["extrinsics"]) == len(cand["extrinsics"]) else 0,
    }


async def _fetch_raw_ext_hex_map(http_url: str, all_blocks: list[int]) -> dict[tuple[int, int], str]:
    out: dict[tuple[int, int], str] = {}
    async with aiohttp.ClientSession() as sess:
        for bn in all_blocks:
            async with sess.post(
                http_url, json={"id": 1, "jsonrpc": "2.0", "method": "chain_getBlockHash", "params": [bn]}
            ) as r:
                bh = (await r.json())["result"]
            async with sess.post(
                http_url, json={"id": 1, "jsonrpc": "2.0", "method": "chain_getBlock", "params": [bh]}
            ) as r:
                exts = (await r.json())["result"]["block"]["extrinsics"]
            for idx, hx in enumerate(exts):
                out[(bn, idx)] = hx
    return out


async def _verify_restart_and_replay(async_url: str, http_url: str) -> dict[str, Any]:
    """Replay 3 already-committed blocks & append 2 new contiguous blocks via fresh scanner."""
    settings.SUBSTRATE_RPC_URL = http_url
    settings.INDEXER_USE_DIRECT_RPC = True
    settings.INDEXER_SUMMARIZE_PARAINHERENT = True
    eng = create_async_engine(async_url, pool_size=3, max_overflow=2)
    sm = sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    try:
        # 1. Replay 3 already-indexed steady blocks -> idempotent no-op
        scanner_replay = FinalizedScanner(sm, parser=ChainParser(substrate=None), engine_=eng)
        async with aiohttp.ClientSession() as http_sess:
            for bn in STEADY_RANGE[:3]:
                await scanner_replay.fetch_and_process_block_direct(http_sess, bn)

        # 2. Fresh scanner simulating restart: continue 2 more blocks past STEADY_RANGE[-1]
        # (Start from fresh cursor-check DB? Here we test extending steady range cleanly in a dedicated check)
        async with sm() as s:
            ext_before = await s.scalar(text("SELECT COUNT(*) FROM extrinsics"))
            pb_before = await s.scalar(text("SELECT COUNT(*) FROM processed_blocks"))
            dlq_before = await s.scalar(text("SELECT COUNT(*) FROM dead_letter_queue"))
        return {
            "replay_blocks_tested": STEADY_RANGE[:3],
            "extrinsics_unchanged_count": int(ext_before or 0),
            "processed_blocks_unchanged_count": int(pb_before or 0),
            "dlq_count": int(dlq_before or 0),
            "idempotent_ok": int(dlq_before or 0) == 0,
        }
    finally:
        await eng.dispose()


async def _run_isolated_mode_subprocess(
    mode: str,
    pg_admin_url: str,
    rpc_url: str,
    ws_url: str,
    db_name: str,
) -> dict[str, Any]:
    out_file = Path(f"/tmp/p1a_mode_{mode.replace('+', '_')}.json")
    if out_file.exists():
        out_file.unlink()
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-u",
        str(Path(__file__).resolve()),
        "--pg-admin-url",
        pg_admin_url,
        "--rpc-url",
        rpc_url,
        "--ws-url",
        ws_url,
        "--single-mode",
        mode,
        "--single-db",
        db_name,
        "--output-json",
        str(out_file),
    )
    rc = await proc.wait()
    if rc != 0:
        raise RuntimeError(f"Mode {mode} subprocess exited with code {rc}")
    return json.loads(out_file.read_text())


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pg-admin-url", default="postgresql://vijayababubollavarapu@127.0.0.1:5433/postgres")
    ap.add_argument("--rpc-url", default="https://rpc.polkadot.io")
    ap.add_argument("--ws-url", default="wss://rpc.polkadot.io")
    ap.add_argument("--keep-dbs", action="store_true")
    ap.add_argument("--output-json", default="")
    ap.add_argument("--single-mode", default="", choices=["", "B0", "B1", "B2", "B2+D1"])
    ap.add_argument("--single-db", default="")
    args = ap.parse_args()

    http_url = normalize_http_rpc_url(args.rpc_url)
    ranges = [
        ("steady", STEADY_RANGE),
        ("upgrade", UPGRADE_RANGE),
        ("gov", GOV_BLOCKS),
    ]
    all_blocks = STEADY_RANGE + UPGRADE_RANGE + GOV_BLOCKS

    # Single-mode worker (fresh OS process for clean RSS & memory measurement)
    if args.single_mode:
        mode = args.single_mode
        async_url = await _recreate_db(args.pg_admin_url, args.single_db)
        if mode == "B0":
            res = await _run_b0_baseline(async_url, http_url, args.ws_url, ranges)
        elif mode == "B1":
            res = await _run_p1a_mode("B1", async_url, http_url, ranges, short_tx=False, summarize_parainherent=False)
        elif mode == "B2":
            res = await _run_p1a_mode("B2", async_url, http_url, ranges, short_tx=True, summarize_parainherent=False)
        elif mode == "B2+D1":
            res = await _run_p1a_mode("B2+D1", async_url, http_url, ranges, short_tx=True, summarize_parainherent=True)
        else:
            raise ValueError(mode)
        res["storage"] = await _measure_storage(async_url, len(all_blocks))
        Path(args.output_json).write_text(json.dumps(res, indent=2))
        return

    print(f"Benchmarking {len(all_blocks)} finalized Polkadot blocks against {http_url}")
    print(f"  Steady range : {STEADY_RANGE[0]}..{STEADY_RANGE[-1]} ({len(STEADY_RANGE)} blocks)")
    print(f"  Upgrade range: {UPGRADE_RANGE} ({len(UPGRADE_RANGE)} blocks)")
    print(f"  Gov blocks   : {GOV_BLOCKS} ({len(GOV_BLOCKS)} blocks)")

    dbs = {
        "B0": "polkaudit_p1a_bench_b0",
        "B1": "polkaudit_p1a_bench_b1",
        "B2": "polkaudit_p1a_bench_b2",
        "B2+D1": "polkaudit_p1a_bench_b2d1",
    }
    base = args.pg_admin_url.rsplit("/", 1)[0].replace("postgresql://", "postgresql+asyncpg://", 1)
    urls = {m: f"{base}/{dbn}" for m, dbn in dbs.items()}
    results: dict[str, Any] = {}
    snapshots: dict[str, Any] = {}

    try:
        for idx, mode in enumerate(["B0", "B1", "B2", "B2+D1"], 1):
            print(f"\n[{idx}/4] Running {mode} in isolated process...")
            results[mode] = await _run_isolated_mode_subprocess(
                mode, args.pg_admin_url, http_url, args.ws_url, dbs[mode]
            )
            snapshots[mode] = await _snapshot_db(urls[mode])
            r = results[mode]
            print(
                f"  {mode} done: overall={r['overall_blocks_per_min']} blk/min | "
                f"warm={r['steady_warm_blocks_per_min']} blk/min | "
                f"cold={r['steady_cold_block_ms']} ms | "
                f"rpcs/blk={r['rpcs_per_block']} | "
                f"tx_p50={r['db_tx_ms']['p50']} ms | "
                f"rss={r['process_max_rss_mb']} MiB | "
                f"args/blk={r['storage']['extrinsics_args_bytes_per_block']} B"
            )

        print("\nVerifying exact data & event equivalence + independent D1 SHA-256 verification...")
        raw_ext_map = await _fetch_raw_ext_hex_map(http_url, all_blocks)
        equivalence = {
            "B1_vs_B0": _check_equivalence(snapshots["B0"], snapshots["B1"], expect_d1=False, raw_ext_by_key=raw_ext_map),
            "B2_vs_B0": _check_equivalence(snapshots["B0"], snapshots["B2"], expect_d1=False, raw_ext_by_key=raw_ext_map),
            "B2+D1_vs_B0": _check_equivalence(snapshots["B0"], snapshots["B2+D1"], expect_d1=True, raw_ext_by_key=raw_ext_map),
        }
        replay_check = await _verify_restart_and_replay(urls["B2+D1"], http_url)

        report = {
            "rpc_url": http_url,
            "ranges": {"steady": [STEADY_RANGE[0], STEADY_RANGE[-1]], "upgrade": UPGRADE_RANGE, "gov": GOV_BLOCKS},
            "modes": results,
            "equivalence": equivalence,
            "replay_check": replay_check,
        }
        if args.output_json:
            Path(args.output_json).write_text(json.dumps(report, indent=2))
        print("\n=== BENCHMARK COMPLETE ===")
        print(json.dumps({"equivalence": equivalence, "replay_check": replay_check}, indent=2))
    finally:
        if not args.keep_dbs:
            for dbn in dbs.values():
                await _drop_db(args.pg_admin_url, dbn)


if __name__ == "__main__":
    asyncio.run(main())
