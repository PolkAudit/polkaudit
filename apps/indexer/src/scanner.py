import asyncio
import time
from collections import defaultdict
from dataclasses import dataclass, field

import structlog
from sqlalchemy import func
from sqlalchemy.future import select

from .config import settings
from .database import engine
from .integrity import IntegrityConflictError
from .models import Block, DeadLetterQueue, IndexerCursor, ProcessedBlock
from .parser import ChainParser
from .persistence import (
    advance_cursor,
    bootstrap_cursor_from_processed,
    insert_entities_idempotent,
    insert_extrinsics_idempotent,
    upsert_block,
)
from .runtime_cache import (
    SYSTEM_EVENTS_STORAGE_KEY,
    RuntimeBundle,
    RuntimeMetadataCache,
    normalize_http_rpc_url,
)
from .server import BLOCKS_FAILED, BLOCKS_PROCESSED, LAST_PROCESSED_BLOCK
from .writer_lock import ExclusiveLockError, WriterLock

logger = structlog.get_logger()

DEFAULT_RPC_HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "PolkAudit-Indexer/1.0",
}


class EventFetchError(RuntimeError):
    """Raised when System.Events cannot be fetched or decoded for a finalized block."""


def _is_full_chain_hash(value: str | None) -> bool:
    return isinstance(value, str) and len(value) == 66 and value.startswith("0x")


@dataclass
class ScannerTelemetry:
    """Lightweight per-method RPC & DB transaction telemetry for benchmarks/monitoring."""

    rpc_calls: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    rpc_latencies_ms: dict[str, list[float]] = field(
        default_factory=lambda: defaultdict(list)
    )
    db_tx_durations_ms: list[float] = field(default_factory=list)
    decode_durations_ms: list[float] = field(default_factory=list)
    retries: int = 0
    errors: int = 0

    def record_rpc(self, method: str, duration_ms: float) -> None:
        self.rpc_calls[method] += 1
        self.rpc_latencies_ms[method].append(duration_ms)


class FinalizedScanner:
    def __init__(
        self,
        session_maker,
        parser: ChainParser | None = None,
        engine_=None,
        *,
        runtime_cache: RuntimeMetadataCache | None = None,
    ):
        self.session_maker = session_maker
        self.engine = engine_ or engine
        self.rpc_url = settings.SUBSTRATE_RPC_URL
        self.http_rpc_url = normalize_http_rpc_url(self.rpc_url)
        self.parser = parser or ChainParser()
        self.runtime_cache = runtime_cache or RuntimeMetadataCache(
            verify_interval=settings.INDEXER_RUNTIME_VERIFY_INTERVAL,
            max_cached_runtimes=settings.INDEXER_MAX_CACHED_RUNTIMES,
        )
        self.telemetry = ScannerTelemetry()
        self._segment_start: int | None = None
        self._cached_finalized_number: int | None = None
        self._cached_finalized_at: float = 0.0
        self._rpc_id: int = 0

    async def _rpc_post(self, http_session, method: str, params: list):
        self._rpc_id += 1
        t0 = time.perf_counter()
        async with http_session.post(
            self.http_rpc_url,
            json={"jsonrpc": "2.0", "method": method, "params": params, "id": self._rpc_id},
            headers=DEFAULT_RPC_HEADERS,
        ) as response:
            if response.status >= 400:
                body_preview = (await response.text())[:200]
                raise RuntimeError(
                    f"RPC HTTP {response.status} on {method}: {body_preview}"
                )
            result = await response.json()
        self.telemetry.record_rpc(method, (time.perf_counter() - t0) * 1000.0)
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(f"RPC error on {method}: {result['error']}")
        return result.get("result") if isinstance(result, dict) else None

    async def get_finalized_head(self, http_session):
        return await self._rpc_post(http_session, "chain_getFinalizedHead", [])

    async def get_header(self, http_session, block_hash):
        return await self._rpc_post(http_session, "chain_getHeader", [block_hash])

    async def get_block(self, http_session, block_hash):
        return await self._rpc_post(http_session, "chain_getBlock", [block_hash])

    async def get_block_hash(self, http_session, block_number):
        return await self._rpc_post(http_session, "chain_getBlockHash", [block_number])

    async def get_raw_events(self, http_session, block_hash: str) -> str | None:
        return await self._rpc_post(
            http_session, "state_getStorage", [SYSTEM_EVENTS_STORAGE_KEY, block_hash]
        )

    async def get_finalized_number(
        self,
        http_session,
        *,
        min_needed: int | None = None,
        force: bool = False,
    ) -> int | None:
        """Return cached finalized height; refresh via chain_getHeader (792 B)."""
        ttl = float(settings.INDEXER_FINALIZED_HEAD_TTL_SECONDS)
        now = time.monotonic()
        cache_valid = (
            not force
            and ttl > 0
            and self._cached_finalized_number is not None
            and (now - self._cached_finalized_at) < ttl
            and (min_needed is None or min_needed <= self._cached_finalized_number)
        )
        if cache_valid:
            return self._cached_finalized_number

        finalized_hash = await self.get_finalized_head(http_session)
        if not finalized_hash:
            return None

        header = await self.get_header(http_session, finalized_hash)
        if not isinstance(header, dict) or not header.get("number"):
            return None

        finalized_number = int(header["number"], 16)
        self._cached_finalized_number = finalized_number
        self._cached_finalized_at = time.monotonic()
        return finalized_number

    def _fetch_events_sync(self, block_hash: str) -> list:
        """Legacy fallback: decode System.Events via substrate-interface."""
        try:
            events = self.parser.substrate.get_events(block_hash=block_hash)
            out = []
            for ev in events or []:
                if hasattr(ev, "value"):
                    out.append(ev.value if isinstance(ev.value, dict) else {"event": ev.value})
                elif isinstance(ev, dict):
                    out.append(ev)
            return out
        except Exception as exc:
            raise EventFetchError(f"Failed to fetch events for {block_hash}: {exc}") from exc

    async def get_last_processed_block(self):
        async with self.session_maker() as session:
            result = await session.execute(select(func.max(ProcessedBlock.block_number)))
            return result.scalar() or 0

    async def get_contiguous_through(self) -> int | None:
        async with self.session_maker() as session:
            cursor = await session.get(IndexerCursor, 1)
            return cursor.contiguous_through if cursor else None

    def _validate_bounds(self, start: int, end: int | None) -> None:
        if start < 0:
            raise ValueError(f"INDEXER_START_BLOCK must be >= 0, got {start}")
        if end is not None and end > 0 and start > 0 and end < start:
            raise ValueError(
                f"INDEXER_END_BLOCK ({end}) must be >= INDEXER_START_BLOCK ({start})"
            )

    def _validate_p1a_sequential_mode(self) -> None:
        if int(settings.INDEXER_FETCH_CONCURRENCY) != 1:
            raise ValueError(
                f"P1-A requires INDEXER_FETCH_CONCURRENCY=1, got {settings.INDEXER_FETCH_CONCURRENCY}"
            )
        if int(settings.INDEXER_COMMIT_BATCH_SIZE) != 1:
            raise ValueError(
                f"P1-A requires INDEXER_COMMIT_BATCH_SIZE=1, got {settings.INDEXER_COMMIT_BATCH_SIZE}"
            )

    def _resolve_next_block(self, last_processed: int, finalized_number: int) -> int | None:
        """Choose next block to index. Returns None when past END or up-to-date."""
        start_block = settings.INDEXER_START_BLOCK
        end_block = settings.INDEXER_END_BLOCK
        self._validate_bounds(start_block, end_block if end_block > 0 else None)

        if start_block > 0 and last_processed < start_block - 1:
            logger.info(
                "Skipping ahead to INDEXER_START_BLOCK",
                start_block=start_block,
                last_processed=last_processed,
            )
            next_block = start_block
            self._segment_start = start_block
        elif last_processed == 0:
            window_start = max(1, finalized_number - settings.INDEXER_CATCHUP_WINDOW)
            logger.info(
                "Fresh index: starting near chain head",
                start_block=window_start,
                window=settings.INDEXER_CATCHUP_WINDOW,
            )
            next_block = window_start
            self._segment_start = window_start
        else:
            next_block = last_processed + 1
            self._segment_start = None

        if end_block > 0 and next_block > end_block:
            logger.info(
                "Reached INDEXER_END_BLOCK",
                end_block=end_block,
                next_block=next_block,
            )
            return None

        if next_block > finalized_number:
            return None

        return next_block

    async def _dialect_name(self, session) -> str:
        return session.bind.dialect.name if session.bind is not None else "postgresql"

    async def _decode_direct_with_retry(
        self,
        http_session,
        *,
        block_number: int,
        block_hash: str,
        parent_hash: str | None,
        extrinsics: list,
        raw_events_hex: str | None,
    ) -> tuple[dict, list, RuntimeBundle]:
        """Decode block events & extrinsics using block-accurate cached metadata.

        If decoding fails on a cached (unverified) runtime bundle, force-checks
        `state_getRuntimeVersion(parent_hash)` and retries once against the exact
        historical runtime before failing closed.
        """
        if raw_events_hex is None:
            if settings.INDEXER_REQUIRE_EVENTS:
                raise EventFetchError(
                    f"Missing System.Events storage for block {block_number} ({block_hash})"
                )

        async def _rpc_call(method: str, params: list):
            return await self._rpc_post(http_session, method, params)

        bundle, verified = await self.runtime_cache.resolve_for_block(
            _rpc_call,
            block_hash=block_hash,
            parent_hash=parent_hash,
            force_verify=False,
        )

        loop = asyncio.get_running_loop()

        def _decode_with(b: RuntimeBundle, *, strict: bool) -> tuple[dict, list]:
            ev_list = b.decode_events(raw_events_hex) if raw_events_hex is not None else []
            parsed = self.parser.parse_block(
                block_number,
                extrinsics,
                ev_list,
                block_hash=block_hash,
                runtime_bundle=b,
                strict_decode=strict,
            )
            return parsed, ev_list

        t_dec = time.perf_counter()
        try:
            parsed_data, events = await asyncio.wait_for(
                loop.run_in_executor(None, lambda: _decode_with(bundle, strict=not verified)),
                timeout=120,
            )
        except Exception as exc:
            if verified:
                if raw_events_hex is not None:
                    raise EventFetchError(
                        f"Failed to decode block {block_number} with verified runtime {bundle.key}: {exc}"
                    ) from exc
                raise
            logger.warning(
                "Decode failed on cached runtime; force-verifying historical runtime",
                block=block_number,
                cached_runtime=str(bundle.key),
                error=str(exc),
            )
            bundle, _ = await self.runtime_cache.resolve_for_block(
                _rpc_call,
                block_hash=block_hash,
                parent_hash=parent_hash,
                force_verify=True,
            )
            parsed_data, events = await asyncio.wait_for(
                loop.run_in_executor(None, lambda: _decode_with(bundle, strict=True)),
                timeout=120,
            )

        self.telemetry.decode_durations_ms.append((time.perf_counter() - t_dec) * 1000.0)
        return parsed_data, events, bundle

    async def fetch_and_process_block_direct(
        self,
        http_session,
        block_number: int,
    ) -> str:
        """Fetch hash, body + raw System.Events, decode outside DB tx, then commit."""
        next_hash = await self.get_block_hash(http_session, block_number)
        if not next_hash:
            raise RuntimeError(f"Missing block hash for block {block_number}")

        # Single block in flight (CONCURRENCY=1): fetch body and System.Events in parallel
        block_data, raw_events_hex = await asyncio.gather(
            self.get_block(http_session, next_hash),
            self.get_raw_events(http_session, next_hash),
        )
        if not block_data or not isinstance(block_data, dict):
            raise RuntimeError(f"Missing block body for block {block_number} ({next_hash})")

        header = block_data.get("block", {}).get("header", {})
        parent_hash = header.get("parentHash", "0x")
        extrinsics = block_data.get("block", {}).get("extrinsics", [])

        try:
            parsed_data, events, bundle = await self._decode_direct_with_retry(
                http_session,
                block_number=block_number,
                block_hash=next_hash,
                parent_hash=parent_hash,
                extrinsics=extrinsics,
                raw_events_hex=raw_events_hex,
            )
        except Exception as exc:
            self.runtime_cache.invalidate()
            await self._record_dlq(block_number, exc)
            raise

        await self.process_block(
            block_data,
            block_number,
            next_hash,
            pre_parsed=parsed_data,
            pre_events_count=len(events),
        )

        self.runtime_cache.record_block_processed(
            block_hash=next_hash,
            header=header,
            events=events,
            runtime_key=bundle.key,
        )
        return next_hash

    async def _record_dlq(self, block_number: int, exc: Exception) -> None:
        self.telemetry.errors += 1
        logger.error("Failed to process block", block_number=block_number, error=str(exc))
        BLOCKS_FAILED.inc()
        async with self.session_maker() as session:
            import traceback

            dlq_entry = DeadLetterQueue(
                block_number=block_number,
                error_message=f"{str(exc)}\nTraceback:\n{traceback.format_exc()}",
            )
            session.add(dlq_entry)
            await session.commit()

    async def process_block(
        self,
        block_data,
        block_number: int,
        block_hash: str,
        *,
        pre_parsed: dict | None = None,
        pre_events_count: int | None = None,
    ):
        """Fetch/decode OUTSIDE any DB transaction, then commit in a short atomic tx."""
        try:
            extrinsics = block_data.get("block", {}).get("extrinsics", [])
            parent_hash = block_data.get("block", {}).get("header", {}).get("parentHash", "0x")

            # Stage 1: Fetch events & parse COMPLETELY OUTSIDE PostgreSQL transaction
            if pre_parsed is not None:
                parsed_data = pre_parsed
                events_count = int(pre_events_count or 0)
            else:
                loop = asyncio.get_running_loop()
                if settings.INDEXER_REQUIRE_EVENTS:
                    events = await loop.run_in_executor(
                        None, self._fetch_events_sync, block_hash
                    )
                else:
                    try:
                        events = await loop.run_in_executor(
                            None, self._fetch_events_sync, block_hash
                        )
                    except EventFetchError as exc:
                        logger.warning(
                            "Event fetch failed; continuing extrinsic-only", error=str(exc)
                        )
                        events = []

                t_dec = time.perf_counter()
                parsed_data = await asyncio.wait_for(
                    loop.run_in_executor(
                        None,
                        lambda: self.parser.parse_block(
                            block_number,
                            extrinsics,
                            events,
                            block_hash=block_hash,
                        ),
                    ),
                    timeout=120,
                )
                self.telemetry.decode_durations_ms.append(
                    (time.perf_counter() - t_dec) * 1000.0
                )
                events_count = len(events or [])

            p_count = len(parsed_data["proposals"])
            v_count = len(parsed_data["votes"])
            t_count = len(parsed_data["treasury_spends"])
            e_count = len(parsed_data["extrinsics"])

            if p_count > 0 or v_count > 0 or t_count > 0:
                logger.info(
                    "Found governance",
                    block=block_number,
                    proposals=p_count,
                    votes=v_count,
                    spends=t_count,
                    events=events_count,
                )

            # Stage 2: Short atomic DB transaction (milliseconds, zero RPC I/O)
            t_tx = time.perf_counter()
            async with self.session_maker() as session:
                existing = await session.get(ProcessedBlock, block_number)
                if existing:
                    return

                # Verify finalized parent-hash chain continuity when both hashes are real 32-byte hashes
                if block_number > 1 and self._segment_start != block_number:
                    prev_pb = await session.get(ProcessedBlock, block_number - 1)
                    if (
                        prev_pb is not None
                        and _is_full_chain_hash(prev_pb.block_hash)
                        and _is_full_chain_hash(parent_hash)
                        and prev_pb.block_hash != parent_hash
                    ):
                        raise IntegrityConflictError(
                            f"Parent hash mismatch at block {block_number}: "
                            f"expected {prev_pb.block_hash}, got {parent_hash}"
                        )

                dialect = await self._dialect_name(session)

                try:
                    block_entity = Block(
                        block_number=block_number,
                        block_hash=block_hash,
                        parent_hash=parent_hash,
                        extrinsics_count=len(extrinsics),
                        events_count=events_count,
                    )
                    await upsert_block(session, block_entity, dialect)

                    await insert_extrinsics_idempotent(
                        session, parsed_data["extrinsics"], dialect
                    )
                    await insert_entities_idempotent(
                        session, parsed_data["proposals"], dialect
                    )
                    await insert_entities_idempotent(session, parsed_data["votes"], dialect)
                    await insert_entities_idempotent(
                        session, parsed_data["treasury_spends"], dialect
                    )

                    processed_block = ProcessedBlock(
                        block_number=block_number,
                        block_hash=block_hash,
                    )
                    session.add(processed_block)

                    await advance_cursor(
                        session,
                        block_number,
                        range_start=self._segment_start,
                    )
                    self._segment_start = None

                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise

            self.telemetry.db_tx_durations_ms.append(
                (time.perf_counter() - t_tx) * 1000.0
            )
            logger.info(
                "Successfully committed block",
                block_number=block_number,
                blocks_added=1,
                extrinsics_added=e_count,
                governance_added=p_count + v_count + t_count,
            )

            BLOCKS_PROCESSED.inc()
            LAST_PROCESSED_BLOCK.set(block_number)

        except Exception as e:
            await self._record_dlq(block_number, e)
            raise

    async def run(self):
        import aiohttp

        self._validate_p1a_sequential_mode()

        logger.info(
            "Starting FinalizedScanner",
            direct_rpc=settings.INDEXER_USE_DIRECT_RPC,
            summarize_parainherent=settings.INDEXER_SUMMARIZE_PARAINHERENT,
            finalized_head_ttl=settings.INDEXER_FINALIZED_HEAD_TTL_SECONDS,
            concurrency=settings.INDEXER_FETCH_CONCURRENCY,
            commit_batch_size=settings.INDEXER_COMMIT_BATCH_SIZE,
        )
        lock = WriterLock(self.engine)
        try:
            await lock.acquire()
        except ExclusiveLockError:
            logger.error("Exclusive writer lock unavailable — refusing to start")
            raise

        async with self.session_maker() as session:
            await bootstrap_cursor_from_processed(session)
            await session.commit()

        rpc_timeout = float(settings.INDEXER_RPC_TIMEOUT_SECONDS)
        timeout = aiohttp.ClientTimeout(total=max(rpc_timeout, 30.0), connect=15.0)
        connector = aiohttp.TCPConnector(limit=4, keepalive_timeout=60)
        last_processed = await self.get_last_processed_block()

        try:
            async with aiohttp.ClientSession(
                timeout=timeout, connector=connector
            ) as http_session:
                while True:
                    try:
                        finalized_number = await self.get_finalized_number(
                            http_session,
                            min_needed=last_processed + 1 if last_processed > 0 else None,
                        )
                        if finalized_number is None:
                            self.telemetry.retries += 1
                            await asyncio.sleep(settings.RETRY_DELAY_SECONDS)
                            continue

                        next_block = self._resolve_next_block(
                            last_processed, finalized_number
                        )

                        if next_block is None:
                            # Caught up to finalized tip or reached INDEXER_END_BLOCK
                            end_block = settings.INDEXER_END_BLOCK
                            if end_block > 0 and last_processed >= end_block:
                                break
                            # Force head refresh on next wake when caught up
                            self._cached_finalized_at = 0.0
                            await asyncio.sleep(settings.RETRY_DELAY_SECONDS)
                            continue

                        logger.info(
                            "Catching up",
                            next_block=next_block,
                            target=finalized_number,
                            last_processed=last_processed,
                        )

                        if settings.INDEXER_USE_DIRECT_RPC:
                            try:
                                await self.fetch_and_process_block_direct(
                                    http_session, next_block
                                )
                                last_processed = next_block
                            except Exception:
                                self.telemetry.retries += 1
                                self.runtime_cache.invalidate()
                                last_processed = await self.get_last_processed_block()
                                await asyncio.sleep(settings.RETRY_DELAY_SECONDS)
                                continue
                        else:
                            next_hash = await self.get_block_hash(http_session, next_block)
                            if not next_hash:
                                logger.error(
                                    "Missing block hash — not advancing cursor",
                                    block=next_block,
                                )
                                self.telemetry.retries += 1
                                await asyncio.sleep(settings.RETRY_DELAY_SECONDS)
                                continue

                            block_data = await self.get_block(http_session, next_hash)
                            if not block_data:
                                logger.error(
                                    "Missing block body — not advancing cursor",
                                    block=next_block,
                                )
                                self.telemetry.retries += 1
                                await asyncio.sleep(settings.RETRY_DELAY_SECONDS)
                                continue

                            try:
                                await self.process_block(block_data, next_block, next_hash)
                                last_processed = next_block
                            except Exception:
                                self.telemetry.retries += 1
                                last_processed = await self.get_last_processed_block()
                                await asyncio.sleep(settings.RETRY_DELAY_SECONDS)
                                continue

                    except asyncio.CancelledError:
                        logger.info("Scanner task cancelled")
                        break
                    except Exception as e:
                        self.telemetry.retries += 1
                        self.runtime_cache.invalidate()
                        logger.error("Error in scanner loop", error=str(e))
                        last_processed = await self.get_last_processed_block()
                        await asyncio.sleep(settings.RETRY_DELAY_SECONDS)
        finally:
            await lock.release()
