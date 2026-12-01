#!/usr/bin/env bash
# Prune heavy raw-block indexer tables to protect small SAS disks.
# Keeps the most recent RETAIN_BLOCKS (default 100000).
# Heights listed in historical_island_blocks (when present) are always retained.
#
# Coverage vs Retention Semantics:
#   - indexer_cursor (range_start, contiguous_through, historical_gaps, coverage_complete)
#     tracks logical historical indexing coverage and is NEVER modified by pruning.
#   - Governance tables (proposals, votes, treasury_spends) are NEVER pruned.
#   - dead_letter_queue is NEVER purged by this script (requires separate authorization).
#   - Only raw-block tables (extrinsics, blocks, processed_blocks) below the physical
#     retention cutoff are deleted.
#
# Usage (cron / root):
#   RETAIN_BLOCKS=100000 /opt/polkaudit/deploy/alibaba/prune-old-blocks.sh
#
# Requires: psql, DATABASE_URL in /etc/polkaudit/indexer.env (postgresql:// or +asyncpg)
set -euo pipefail

ENV_FILE="${ENV_FILE:-/etc/polkaudit/indexer.env}"
RETAIN_BLOCKS="${RETAIN_BLOCKS-100000}"
DISK_ALERT_PCT="${DISK_ALERT_PCT:-85}"
PRUNE_LOCK_TIMEOUT="${PRUNE_LOCK_TIMEOUT-10s}"
PRUNE_STATEMENT_TIMEOUT="${PRUNE_STATEMENT_TIMEOUT-10min}"
PRUNE_VACUUM="${PRUNE_VACUUM:-1}"

# Dedicated 64-bit advisory lock key for prune serialization:
#   0x504F4C4B5052554E = "POLKPRUN" = 5786927932548207950
#   PostgreSQL pg_locks: classid=1347374155, objid=1347573070, objsubid=1
# Distinct from indexer WriterLock:
#   0x504F4C4B41554449 = "POLKAUDI" = 5786927932296741961
PRUNE_LOCK_KEY=5786927932548207950

# Strictly validate RETAIN_BLOCKS as a positive integer (> 0) before touching DB.
if [[ ! "$RETAIN_BLOCKS" =~ ^[1-9][0-9]*$ ]]; then
  echo "ERROR: RETAIN_BLOCKS must be a positive integer (>= 1), got: '${RETAIN_BLOCKS}'" >&2
  exit 1
fi

if [[ ! "$PRUNE_LOCK_TIMEOUT" =~ ^[1-9][0-9]*(ms|s|min|h)$ ]]; then
  echo "ERROR: PRUNE_LOCK_TIMEOUT invalid: '${PRUNE_LOCK_TIMEOUT}'" >&2
  exit 1
fi

if [[ ! "$PRUNE_STATEMENT_TIMEOUT" =~ ^[1-9][0-9]*(ms|s|min|h)$ ]]; then
  echo "ERROR: PRUNE_STATEMENT_TIMEOUT invalid: '${PRUNE_STATEMENT_TIMEOUT}'" >&2
  exit 1
fi

if [[ -f "$ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  set -a
  # strip asyncpg driver for psql
  # shellcheck disable=SC1090
  source <(grep -E '^(DATABASE_URL)=' "$ENV_FILE" | sed 's/+asyncpg//')
  set +a
fi

if [[ -z "${DATABASE_URL:-}" ]]; then
  echo "ERROR: DATABASE_URL not set" >&2
  exit 1
fi

# Optional: warn if data disk is nearly full
if command -v df >/dev/null; then
  USAGE=$(df -P /data 2>/dev/null | awk 'NR==2 {gsub(/%/,"",$5); print $5}' || df -P / | awk 'NR==2 {gsub(/%/,"",$5); print $5}')
  if [[ -n "$USAGE" && "$USAGE" -ge "$DISK_ALERT_PCT" ]]; then
    echo "WARNING: disk usage ${USAGE}% >= ${DISK_ALERT_PCT}%"
  fi
fi

echo "Pruning raw-block indexer tables; retaining last ${RETAIN_BLOCKS} blocks (lock_timeout=${PRUNE_LOCK_TIMEOUT}, statement_timeout=${PRUNE_STATEMENT_TIMEOUT})..."

PRUNE_RC=0
PRUNE_OUTPUT="$(psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 2>&1 <<SQL
BEGIN ISOLATION LEVEL REPEATABLE READ;
SET LOCAL lock_timeout = '${PRUNE_LOCK_TIMEOUT}';
SET LOCAL statement_timeout = '${PRUNE_STATEMENT_TIMEOUT}';

DO \$\$
DECLARE
  v_has_cursor    BOOLEAN;
  v_has_islands   BOOLEAN;
  v_cursor_rows   INT := 0;
  v_range_start   BIGINT := NULL;
  v_contig        BIGINT := NULL;
  v_gaps_before   TEXT := NULL;
  v_comp_before   INT := NULL;
  v_max_pb        BIGINT := NULL;
  v_tip           BIGINT := 0;
  v_cutoff        BIGINT := 0;
  v_del_ext       BIGINT := 0;
  v_del_blk       BIGINT := 0;
  v_del_pb        BIGINT := 0;
  v_max_pb_after  BIGINT := NULL;
  v_min_retained  BIGINT := NULL;
  v_range_after   BIGINT := NULL;
  v_contig_after  BIGINT := NULL;
  v_gaps_after    TEXT := NULL;
  v_comp_after    INT := NULL;
BEGIN
  -- 1. Serialize concurrent prune executions without blocking the live indexer WriterLock.
  IF NOT pg_try_advisory_xact_lock(${PRUNE_LOCK_KEY}) THEN
    RAISE NOTICE 'PRUNE_SKIPPED: prune advisory lock % is already held by another prune session', ${PRUNE_LOCK_KEY};
    RETURN;
  END IF;

  v_has_cursor  := (to_regclass('public.indexer_cursor') IS NOT NULL);
  v_has_islands := (to_regclass('public.historical_island_blocks') IS NOT NULL);

  SELECT MAX(block_number) INTO v_max_pb FROM processed_blocks;

  -- 2. Cursor-consistency guard before any deletion.
  IF v_has_cursor THEN
    SELECT COUNT(*) INTO v_cursor_rows FROM indexer_cursor WHERE id = 1;
    IF v_cursor_rows = 1 THEN
      SELECT range_start, contiguous_through, COALESCE(historical_gaps::text, 'null'), coverage_complete
        INTO v_range_start, v_contig, v_gaps_before, v_comp_before
        FROM indexer_cursor
       WHERE id = 1;

      IF v_contig < v_range_start THEN
        RAISE EXCEPTION 'ABORT: invalid indexer_cursor (contiguous_through=% < range_start=%)',
          v_contig, v_range_start;
      END IF;

      IF v_max_pb IS NULL THEN
        RAISE EXCEPTION 'ABORT: cursor inconsistency — indexer_cursor contiguous_through=% exists but processed_blocks is empty',
          v_contig;
      END IF;

      IF v_max_pb <> v_contig THEN
        RAISE EXCEPTION 'ABORT: cursor inconsistency — MAX(processed_blocks)=% != indexer_cursor.contiguous_through=% (refusing to prune)',
          v_max_pb, v_contig;
      END IF;

      v_tip := LEAST(v_max_pb, v_contig);
    ELSE
      IF v_max_pb IS NOT NULL THEN
        RAISE EXCEPTION 'ABORT: processed_blocks is non-empty (max=%) but indexer_cursor singleton row is missing',
          v_max_pb;
      END IF;
      RAISE NOTICE 'PRUNE_NOOP: processed_blocks and indexer_cursor are empty (tip=0)';
      RETURN;
    END IF;
  ELSE
    v_tip := COALESCE(v_max_pb, 0);
  END IF;

  IF v_tip <= 0 THEN
    RAISE NOTICE 'PRUNE_NOOP: nothing to prune (tip=%)', v_tip;
    RETURN;
  END IF;

  v_cutoff := GREATEST(v_tip - ${RETAIN_BLOCKS}::bigint, 0);
  IF v_cutoff <= 0 THEN
    RAISE NOTICE 'PRUNE_NOOP: tip=% within retain_blocks=% (cutoff=0)', v_tip, ${RETAIN_BLOCKS};
    RETURN;
  END IF;

  IF v_cutoff >= v_tip THEN
    RAISE EXCEPTION 'ABORT: unsafe cutoff=% >= tip=%', v_cutoff, v_tip;
  END IF;

  -- 3. Delete raw-block rows strictly below physical retention cutoff.
  --    - Heights in historical_island_blocks (when present) are always retained.
  --    - Governance tables (proposals, votes, treasury_spends) are NEVER touched.
  --    - dead_letter_queue is NEVER purged without separate authorization.
  --    - indexer_cursor is NEVER modified.
  IF v_has_islands THEN
    DELETE FROM extrinsics t
     WHERE t.block_number < v_cutoff
       AND NOT EXISTS (SELECT 1 FROM historical_island_blocks h WHERE h.block_number = t.block_number);
    GET DIAGNOSTICS v_del_ext = ROW_COUNT;

    DELETE FROM blocks t
     WHERE t.block_number < v_cutoff
       AND NOT EXISTS (SELECT 1 FROM historical_island_blocks h WHERE h.block_number = t.block_number);
    GET DIAGNOSTICS v_del_blk = ROW_COUNT;

    DELETE FROM processed_blocks t
     WHERE t.block_number < v_cutoff
       AND NOT EXISTS (SELECT 1 FROM historical_island_blocks h WHERE h.block_number = t.block_number);
    GET DIAGNOSTICS v_del_pb = ROW_COUNT;
  ELSE
    DELETE FROM extrinsics WHERE block_number < v_cutoff;
    GET DIAGNOSTICS v_del_ext = ROW_COUNT;

    DELETE FROM blocks WHERE block_number < v_cutoff;
    GET DIAGNOSTICS v_del_blk = ROW_COUNT;

    DELETE FROM processed_blocks WHERE block_number < v_cutoff;
    GET DIAGNOSTICS v_del_pb = ROW_COUNT;
  END IF;

  -- 4. Post-delete safety assertions before COMMIT.
  SELECT MAX(block_number) INTO v_max_pb_after FROM processed_blocks;
  IF v_max_pb_after IS DISTINCT FROM v_tip THEN
    RAISE EXCEPTION 'ABORT: active resume tip mutated during prune (before=%, after=%)', v_tip, v_max_pb_after;
  END IF;

  IF v_has_cursor AND v_cursor_rows = 1 THEN
    SELECT range_start, contiguous_through, COALESCE(historical_gaps::text, 'null'), coverage_complete
      INTO v_range_after, v_contig_after, v_gaps_after, v_comp_after
      FROM indexer_cursor
     WHERE id = 1;
    IF v_range_after IS DISTINCT FROM v_range_start
       OR v_contig_after IS DISTINCT FROM v_contig
       OR v_gaps_after IS DISTINCT FROM v_gaps_before
       OR v_comp_after IS DISTINCT FROM v_comp_before THEN
      RAISE EXCEPTION 'ABORT: indexer_cursor mutated during prune';
    END IF;
  END IF;

  SELECT MIN(block_number) INTO v_min_retained
    FROM processed_blocks
   WHERE block_number >= v_cutoff;

  RAISE NOTICE 'PRUNE_SUMMARY: logical_coverage=[%..%] physical_retention_cutoff=% physical_min_retained=% tip=% retain_blocks=% islands_table=% deleted_extrinsics=% deleted_blocks=% deleted_processed_blocks=% dead_letter_queue=preserved',
    COALESCE(v_range_start::text, 'none'),
    COALESCE(v_contig::text, v_tip::text),
    v_cutoff,
    COALESCE(v_min_retained::text, 'none'),
    v_tip,
    ${RETAIN_BLOCKS},
    v_has_islands,
    v_del_ext,
    v_del_blk,
    v_del_pb;
END
\$\$;

COMMIT;
SQL
)" || PRUNE_RC=$?
printf '%s\n' "$PRUNE_OUTPUT"
if (( PRUNE_RC != 0 )); then
  exit "$PRUNE_RC"
fi

# Conditional plain VACUUM (ANALYZE):
# - Never runs VACUUM FULL (which takes ACCESS EXCLUSIVE and doubles disk usage).
# - Plain VACUUM (ANALYZE) uses SHARE UPDATE EXCLUSIVE (non-blocking for indexer writes)
#   and bounded maintenance_work_mem (PG default 64MB), and ONLY runs on raw-block tables
#   where rows were actually deleted (skipping no-op and lock-skipped runs).
# - Never touches dead_letter_queue.
if [[ "$PRUNE_VACUUM" == "1" ]] && grep -q 'PRUNE_SUMMARY:' <<<"$PRUNE_OUTPUT"; then
  del_ext="$(sed -n 's/.*deleted_extrinsics=\([0-9][0-9]*\).*/\1/p' <<<"$PRUNE_OUTPUT" | tail -n 1)"
  del_blk="$(sed -n 's/.*deleted_blocks=\([0-9][0-9]*\).*/\1/p' <<<"$PRUNE_OUTPUT" | tail -n 1)"
  del_pb="$(sed -n 's/.*deleted_processed_blocks=\([0-9][0-9]*\).*/\1/p' <<<"$PRUNE_OUTPUT" | tail -n 1)"
  del_ext="${del_ext:-0}"
  del_blk="${del_blk:-0}"
  del_pb="${del_pb:-0}"

  VAC_STMTS=("SET lock_timeout = '${PRUNE_LOCK_TIMEOUT}';")
  RUN_VAC=0
  if (( del_ext > 0 )); then
    VAC_STMTS+=("VACUUM (ANALYZE) extrinsics;")
    RUN_VAC=1
  fi
  if (( del_blk > 0 )); then
    VAC_STMTS+=("VACUUM (ANALYZE) blocks;")
    RUN_VAC=1
  fi
  if (( del_pb > 0 )); then
    VAC_STMTS+=("VACUUM (ANALYZE) processed_blocks;")
    RUN_VAC=1
  fi

  if [[ "$RUN_VAC" -eq 1 ]]; then
    echo "Running non-blocking VACUUM (ANALYZE) for pruned raw-block tables..."
    printf '%s\n' "${VAC_STMTS[@]}" | psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1
  else
    echo "Skipping VACUUM (ANALYZE): 0 raw-block rows deleted."
  fi
fi

echo "Prune complete."
