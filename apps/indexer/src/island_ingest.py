"""Non-destructive historical island ingestion (P0–8A on P1-A).

Processes an explicit list of finalized block heights using the P1-A
RuntimeMetadataCache + direct System.Events storage path and ChainParser
persistence helpers — without calling the forward scanner catch-up loop and
without advancing indexer_cursor.

Production use requires separate authorization. Prefer disposable DBs for tests.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import asdict, dataclass, field
from typing import Any, Awaitable, Callable

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from .integrity import IntegrityConflictError
from .models import (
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
from .persistence import (
    coverage_status,
    insert_entities_idempotent,
    insert_extrinsics_idempotent,
    upsert_block,
)
from .runtime_cache import (
    SYSTEM_EVENTS_STORAGE_KEY,
    RuntimeBundle,
    RuntimeMetadataCache,
)
from .scanner import EventFetchError, FinalizedScanner
from .writer_lock import ExclusiveLockError, WriterLock

logger = structlog.get_logger()

# Verified P0–7 / P0–2B golden islands (approval only for treasury #201)
P07_GOLDEN_ISLANDS: tuple[int, ...] = (
    26863938,
    26863939,  # optional contiguous +1
    26875641,
    26923064,
    28040602,
)

P07_EXPECTED_HASHES: dict[int, str] = {
    26863938: "0xea695b0bd31b6870c3be90771659b21cd5e4eb3ede83ddd30604fcf3d8bb74e3",
    26875641: "0xe8fc63304ceafc304d7d7dd856cf9336417b278a3490a911baeff817711cab98",
    26923064: "0xe70fffc3ed0839eacd222a840a34d7cdf0a016545174dc2856a83716460c0ee5",
    28040602: "0xfa153a7c465c12e241d804ffc52af1e82be6b83d177e4bbbf3d578ec05a03801",
}


class IslandValidationError(ValueError):
    """Invalid block-list / limit configuration."""


@dataclass
class ForwardCursorSnapshot:
    range_start: int | None
    contiguous_through: int | None
    historical_gaps: list | None
    coverage_complete: int | None

    @classmethod
    def from_cursor(cls, cursor: IndexerCursor | None) -> "ForwardCursorSnapshot":
        if cursor is None:
            return cls(None, None, None, None)
        return cls(
            range_start=int(cursor.range_start),
            contiguous_through=int(cursor.contiguous_through),
            historical_gaps=list(cursor.historical_gaps or []),
            coverage_complete=int(cursor.coverage_complete or 0),
        )

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class BlockIngestResult:
    block_number: int
    status: str  # ok | skipped_duplicate | failed | conflict
    block_hash: str | None = None
    proposals: int = 0
    votes: int = 0
    treasury_spends: int = 0
    extrinsics: int = 0
    inserted_proposals: int = 0
    inserted_votes: int = 0
    inserted_treasury: int = 0
    inserted_extrinsics: int = 0
    skipped_duplicates: int = 0
    error: str | None = None
    parsed_event_keys: list[str] = field(default_factory=list)
    runtime_spec_version: int | None = None
    metadata_sha256: str | None = None


@dataclass
class IslandIngestReport:
    requested_blocks: list[int]
    max_blocks: int
    cursor_before: dict
    cursor_after: dict
    cursor_unchanged: bool
    results: list[dict] = field(default_factory=list)
    island_coverage: list[dict] = field(default_factory=list)
    failed_blocks: list[int] = field(default_factory=list)
    integrity_conflicts: list[str] = field(default_factory=list)
    totals: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)


def validate_block_list(blocks: list[int], max_blocks: int) -> list[int]:
    """Accept only an explicit, bounded list of heights. Reject ranges / empties."""
    if max_blocks is None or int(max_blocks) < 1:
        raise IslandValidationError("max_blocks must be a positive integer")
    if not blocks:
        raise IslandValidationError("block list must be non-empty")
    if len(blocks) > int(max_blocks):
        raise IslandValidationError(
            f"requested {len(blocks)} blocks exceeds max_blocks={max_blocks}"
        )
    out: list[int] = []
    seen: set[int] = set()
    for b in blocks:
        if not isinstance(b, int) or isinstance(b, bool):
            raise IslandValidationError(f"block height must be int, got {b!r}")
        if b < 1:
            raise IslandValidationError(f"block height must be >= 1, got {b}")
        if b in seen:
            raise IslandValidationError(f"duplicate block height {b}")
        seen.add(b)
        out.append(b)
    return out


def parse_block_list_arg(raw: str) -> list[int]:
    """Parse comma-separated heights only. Reject '..' / '-' range syntax."""
    if not raw or not raw.strip():
        raise IslandValidationError("empty block list")
    if ".." in raw or ":" in raw:
        raise IslandValidationError(
            "range syntax is not allowed; pass explicit comma-separated heights"
        )
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    try:
        return [int(p) for p in parts]
    except ValueError as exc:
        raise IslandValidationError(f"invalid block list: {raw}") from exc


async def read_forward_cursor(session_maker) -> ForwardCursorSnapshot:
    async with session_maker() as session:
        cursor = await session.get(IndexerCursor, 1)
        return ForwardCursorSnapshot.from_cursor(cursor)


async def record_island_block(
    session, block_number: int, block_hash: str, source: str = "island_ingest"
) -> None:
    existing = await session.get(HistoricalIslandBlock, block_number)
    if existing is not None:
        if existing.block_hash != block_hash:
            raise IntegrityConflictError(
                f"historical_island_blocks hash conflict at {block_number}: "
                f"stored={existing.block_hash} incoming={block_hash}"
            )
        existing.status = "ok"
        existing.source = source
        return
    session.add(
        HistoricalIslandBlock(
            block_number=block_number,
            block_hash=block_hash,
            source=source,
            status="ok",
        )
    )


class IslandIngestor:
    """Exclusive-writer island ingestion adapted to the P1-A decode path.

    Live mode uses RuntimeMetadataCache with force_verify=True (islands are
    discontinuous), fetches System.Events via state_getStorage, and passes
    runtime_bundle + summarize_parainherent=True into ChainParser.

    Never calls FinalizedScanner.process_block / run / fetch_and_process_block_direct.
    Never advances indexer_cursor.
    """

    def __init__(
        self,
        session_maker: async_sessionmaker,
        engine: AsyncEngine,
        scanner: FinalizedScanner,
        *,
        http_rpc: Callable[[str, list], Awaitable[Any]] | None = None,
        runtime_cache: RuntimeMetadataCache | None = None,
        require_events: bool = True,
        source: str = "island_ingest",
        summarize_parainherent: bool = True,
    ):
        self.session_maker = session_maker
        self.engine = engine
        self.scanner = scanner
        self.http_rpc = http_rpc
        self.runtime_cache = runtime_cache or getattr(
            scanner, "runtime_cache", None
        ) or RuntimeMetadataCache()
        self.require_events = require_events
        self.source = source
        self.summarize_parainherent = summarize_parainherent

    async def _rpc(self, method: str, params: list) -> Any:
        if self.http_rpc is None:
            raise IslandValidationError("http_rpc callback required for live ingestion")
        return await self.http_rpc(method, params)

    async def fetch_finalized_block(
        self, block_number: int, expected_hash: str | None = None
    ) -> tuple[str, dict, list, RuntimeBundle]:
        """Return (hash, block_json, decoded_events, runtime_bundle).

        Fail closed on incomplete RPC data, missing events, or metadata mismatch.
        """
        block_hash = await self._rpc("chain_getBlockHash", [block_number])
        if not block_hash:
            raise EventFetchError(f"Missing block hash for {block_number}")
        if expected_hash and block_hash.lower() != expected_hash.lower():
            raise IntegrityConflictError(
                f"Hash mismatch for {block_number}: got {block_hash} expected {expected_hash}"
            )

        block_data = await self._rpc("chain_getBlock", [block_hash])
        if not block_data or "block" not in block_data:
            raise EventFetchError(f"Missing block body for {block_number}")

        header = block_data.get("block", {}).get("header", {}) or {}
        parent_hash = header.get("parentHash")
        if not parent_hash:
            raise EventFetchError(f"Missing parentHash for {block_number}")

        # Verify parent linkage against prior height when available
        if block_number > 1:
            parent_by_number = await self._rpc("chain_getBlockHash", [block_number - 1])
            if parent_by_number and parent_by_number.lower() != parent_hash.lower():
                raise IntegrityConflictError(
                    f"Parent hash mismatch for {block_number}: "
                    f"header.parentHash={parent_hash} chain_getBlockHash(N-1)={parent_by_number}"
                )

        raw_events_hex = await self._rpc(
            "state_getStorage", [SYSTEM_EVENTS_STORAGE_KEY, block_hash]
        )
        if raw_events_hex is None:
            if self.require_events:
                raise EventFetchError(
                    f"Missing System.Events storage for block {block_number} ({block_hash})"
                )
            raw_events_hex = None

        # Islands are discontinuous — always force-verify runtime at parent hash
        bundle, _verified = await self.runtime_cache.resolve_for_block(
            self._rpc,
            block_hash=block_hash,
            parent_hash=parent_hash,
            force_verify=True,
        )

        loop = asyncio.get_running_loop()
        try:
            events = await asyncio.wait_for(
                loop.run_in_executor(
                    None,
                    lambda: bundle.decode_events(raw_events_hex)
                    if raw_events_hex is not None
                    else [],
                ),
                timeout=120,
            )
        except Exception as exc:
            raise EventFetchError(
                f"Failed to decode System.Events for {block_number} "
                f"with runtime {bundle.key}: {exc}"
            ) from exc

        if self.require_events and not events and raw_events_hex is None:
            raise EventFetchError(f"Events required but missing for {block_number}")

        return block_hash, block_data, events, bundle

    async def persist_island_block(
        self,
        block_number: int,
        block_hash: str,
        block_data: dict,
        events: list,
        *,
        runtime_bundle: RuntimeBundle | None = None,
    ) -> BlockIngestResult:
        """Parse + idempotent persist without advancing indexer_cursor."""
        extrinsics = block_data.get("block", {}).get("extrinsics", [])
        loop = asyncio.get_running_loop()

        def _parse():
            kwargs: dict[str, Any] = {
                "block_hash": block_hash,
                "summarize_parainherent": self.summarize_parainherent,
            }
            if runtime_bundle is not None:
                kwargs["runtime_bundle"] = runtime_bundle
                kwargs["strict_decode"] = True
            return self.scanner.parser.parse_block(
                block_number,
                extrinsics,
                events,
                **kwargs,
            )

        parsed = await asyncio.wait_for(loop.run_in_executor(None, _parse), timeout=120)

        result = BlockIngestResult(
            block_number=block_number,
            status="ok",
            block_hash=block_hash,
            proposals=len(parsed["proposals"]),
            votes=len(parsed["votes"]),
            treasury_spends=len(parsed["treasury_spends"]),
            extrinsics=len(parsed["extrinsics"]),
            parsed_event_keys=[
                *[p.event_key for p in parsed["proposals"] if p.event_key],
                *[v.event_key for v in parsed["votes"] if v.event_key],
                *[t.event_key for t in parsed["treasury_spends"] if t.event_key],
            ],
            runtime_spec_version=(
                runtime_bundle.key.spec_version if runtime_bundle is not None else None
            ),
            metadata_sha256=(
                runtime_bundle.metadata_sha256 if runtime_bundle is not None else None
            ),
        )

        async with self.session_maker() as session:
            dialect = session.bind.dialect.name if session.bind is not None else "postgresql"

            cursor_before = await session.get(IndexerCursor, 1)
            snap_before = ForwardCursorSnapshot.from_cursor(cursor_before)

            existing_processed = await session.get(ProcessedBlock, block_number)
            if existing_processed is not None and existing_processed.block_hash != block_hash:
                raise IntegrityConflictError(
                    f"ProcessedBlock hash conflict at {block_number}: "
                    f"stored={existing_processed.block_hash} incoming={block_hash}"
                )

            block_entity = Block(
                block_number=block_number,
                block_hash=block_hash,
                parent_hash=block_data.get("block", {}).get("header", {}).get(
                    "parentHash", "0x"
                ),
                extrinsics_count=len(extrinsics),
                events_count=len(events),
            )
            await upsert_block(session, block_entity, dialect)

            ins_e = await insert_extrinsics_idempotent(session, parsed["extrinsics"], dialect)
            ins_p = await insert_entities_idempotent(session, parsed["proposals"], dialect)
            ins_v = await insert_entities_idempotent(session, parsed["votes"], dialect)
            ins_t = await insert_entities_idempotent(session, parsed["treasury_spends"], dialect)

            result.inserted_extrinsics = ins_e
            result.inserted_proposals = ins_p
            result.inserted_votes = ins_v
            result.inserted_treasury = ins_t
            result.skipped_duplicates = (
                (result.extrinsics - ins_e)
                + (result.proposals - ins_p)
                + (result.votes - ins_v)
                + (result.treasury_spends - ins_t)
            )
            if existing_processed is not None and result.skipped_duplicates > 0 and (
                ins_e + ins_p + ins_v + ins_t
            ) == 0:
                result.status = "skipped_duplicate"

            if existing_processed is None:
                session.add(ProcessedBlock(block_number=block_number, block_hash=block_hash))

            await record_island_block(session, block_number, block_hash, source=self.source)

            # CRITICAL: do not call advance_cursor / process_block / run
            cursor_mid = await session.get(IndexerCursor, 1)
            snap_mid = ForwardCursorSnapshot.from_cursor(cursor_mid)
            if snap_mid != snap_before:
                raise RuntimeError(
                    "Forward indexer_cursor mutated during island persist — aborting commit"
                )

            await session.commit()

        return result

    async def ingest(
        self,
        blocks: list[int],
        max_blocks: int,
        *,
        expected_hashes: dict[int, str] | None = None,
        fixture_provider: Callable[[int], tuple[str, dict, list]] | None = None,
    ) -> IslandIngestReport:
        validated = validate_block_list(blocks, max_blocks)
        expected_hashes = expected_hashes or {}

        cursor_before = await read_forward_cursor(self.session_maker)
        report = IslandIngestReport(
            requested_blocks=validated,
            max_blocks=max_blocks,
            cursor_before=cursor_before.as_dict(),
            cursor_after={},
            cursor_unchanged=False,
        )

        lock = WriterLock(self.engine)
        try:
            await lock.acquire()
        except ExclusiveLockError:
            report.integrity_conflicts.append("exclusive_lock_unavailable")
            report.cursor_after = cursor_before.as_dict()
            report.cursor_unchanged = True
            raise

        try:
            for bn in validated:
                try:
                    runtime_bundle: RuntimeBundle | None = None
                    if fixture_provider is not None:
                        block_hash, block_data, events = fixture_provider(bn)
                        if (
                            bn in expected_hashes
                            and block_hash.lower() != expected_hashes[bn].lower()
                        ):
                            raise IntegrityConflictError(f"Fixture hash mismatch for {bn}")
                    else:
                        (
                            block_hash,
                            block_data,
                            events,
                            runtime_bundle,
                        ) = await self.fetch_finalized_block(bn, expected_hashes.get(bn))
                    result = await self.persist_island_block(
                        bn,
                        block_hash,
                        block_data,
                        events,
                        runtime_bundle=runtime_bundle,
                    )
                    report.results.append(asdict(result))
                except IntegrityConflictError as exc:
                    report.integrity_conflicts.append(str(exc))
                    report.failed_blocks.append(bn)
                    report.results.append(
                        asdict(
                            BlockIngestResult(
                                block_number=bn, status="conflict", error=str(exc)
                            )
                        )
                    )
                    break
                except Exception as exc:
                    logger.error("island_block_failed", block=bn, error=str(exc))
                    report.failed_blocks.append(bn)
                    report.results.append(
                        asdict(
                            BlockIngestResult(
                                block_number=bn, status="failed", error=str(exc)
                            )
                        )
                    )
                    async with self.session_maker() as session:
                        session.add(
                            DeadLetterQueue(
                                block_number=bn, error_message=str(exc)[:4000]
                            )
                        )
                        await session.commit()
                    break
        finally:
            await lock.release()

        cursor_after = await read_forward_cursor(self.session_maker)
        report.cursor_after = cursor_after.as_dict()
        report.cursor_unchanged = cursor_after == cursor_before

        async with self.session_maker() as session:
            islands = (
                await session.execute(
                    select(HistoricalIslandBlock).order_by(
                        HistoricalIslandBlock.block_number
                    )
                )
            ).scalars().all()
            report.island_coverage = [
                {
                    "block_number": i.block_number,
                    "block_hash": i.block_hash,
                    "status": i.status,
                    "source": i.source,
                }
                for i in islands
            ]
            report.totals = {
                "proposals": await session.scalar(select(func.count(Proposal.id))) or 0,
                "votes": await session.scalar(select(func.count(Vote.id))) or 0,
                "treasury_spends": await session.scalar(select(func.count(TreasurySpend.id)))
                or 0,
                "blocks": await session.scalar(select(func.count(Block.id))) or 0,
                "processed": await session.scalar(
                    select(func.count(ProcessedBlock.block_number))
                )
                or 0,
                "extrinsics": await session.scalar(select(func.count(Extrinsic.id))) or 0,
                "coverage": coverage_status(await session.get(IndexerCursor, 1)),
            }

        if not report.cursor_unchanged:
            raise RuntimeError(
                "Forward indexer_cursor changed during island ingest: "
                f"before={report.cursor_before} after={report.cursor_after}"
            )
        return report


async def run_island_ingest_cli(
    *,
    database_url: str,
    blocks: list[int],
    max_blocks: int,
    http_rpc_url: str,
    ws_rpc_url: str,
    report_path: str | None,
    expected_hashes: dict[int, str] | None = None,
) -> IslandIngestReport:
    import os

    import aiohttp
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from substrateinterface import SubstrateInterface

    os.environ["DATABASE_URL"] = database_url
    os.environ.setdefault("SUBSTRATE_RPC_URL", ws_rpc_url)
    os.environ.setdefault("INDEXER_REQUIRE_EVENTS", "true")

    from .parser import ChainParser

    engine = create_async_engine(database_url, future=True)
    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    # SubstrateInterface is retained only for type-registry bootstrap; live island
    # decode uses RuntimeMetadataCache + direct storage (no SI get_events).
    parser = ChainParser(substrate=SubstrateInterface(url=ws_rpc_url))
    runtime_cache = RuntimeMetadataCache()
    scanner = FinalizedScanner(
        session_maker, parser=parser, engine_=engine, runtime_cache=runtime_cache
    )

    timeout = aiohttp.ClientTimeout(total=120, connect=30)

    async with aiohttp.ClientSession(timeout=timeout) as http:

        async def http_rpc(method: str, params: list):
            async with http.post(
                http_rpc_url,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            ) as resp:
                body = await resp.json()
                if body.get("error"):
                    raise EventFetchError(f"RPC {method} error: {body['error']}")
                return body.get("result")

        ingestor = IslandIngestor(
            session_maker,
            engine,
            scanner,
            http_rpc=http_rpc,
            runtime_cache=runtime_cache,
            require_events=True,
            summarize_parainherent=True,
        )
        try:
            report = await ingestor.ingest(
                blocks, max_blocks, expected_hashes=expected_hashes
            )
        finally:
            await engine.dispose()

    if report_path:
        with open(report_path, "w", encoding="utf-8") as fh:
            json.dump(report.to_dict(), fh, indent=2, default=str)
    return report
