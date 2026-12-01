# P0–8A on P1-A — Local Integration Report

**Status:** LOCAL COMPLETE — awaiting separate owner authorization for production release  
**Integration branch:** `feat/p0-8a-island-on-p1a`  
**Production baseline:** `8a6eb94` (schema `h8i9j0k1l2m3`)  
**Worktree:** `/Users/vijayababubollavarapu/dev/polkaudit-p08a-on-p1a`  
**Restriction:** No push, PR, merge, GHA, production migrate, or production island ingest.

---

## 1. Integration branch and commit

Recorded after local commit on `feat/p0-8a-island-on-p1a` (see git log in worktree). Base: `8a6eb94e44a51e1dd082dd948787aea739fa6734`.

Local reference commits preserved on primary repo `main` (`c6613ee`, `a810b54`) — used as reference only; prune script was **not** cherry-picked.

---

## 2. Changed files

| Path | Change |
|------|--------|
| `apps/backend/migrations/versions/i9j0k1l2m3n4_historical_island_blocks.py` | Additive migration (`down_revision=h8i9j0k1l2m3`) |
| `apps/backend/src/models/indexer.py` | `HistoricalIslandBlock` model |
| `apps/indexer/src/models.py` | `HistoricalIslandBlock` model |
| `apps/indexer/src/island_ingest.py` | P1-A-adapted island ingestor |
| `apps/indexer/scripts/island_ingest.py` | CLI |
| `apps/indexer/tests/test_island_ingest.py` | Golden / cursor / lock / identity tests |
| `apps/indexer/tests/test_island_retention.py` | Hardened prune + island survival |
| `apps/indexer/tests/test_island_p1a_adaptation.py` | Direct Events / force-verify / negatives |
| `apps/indexer/tests/test_p0_safety_hotfix.py` | Adapt pre/post-i9 prune fixtures |
| `docs/analysis/P0-8A-ON-P1A-LOCAL-INTEGRATION.md` | This report |

**Unchanged (by design):** `deploy/alibaba/prune-old-blocks.sh`, WriterLock implementation, forward scanner `run`/`process_block` paths, `indexer_cursor` schema.

---

## 3. Historical decoder adaptation (P1-A)

Live island path:

1. `chain_getBlockHash(N)` + optional expected-hash check  
2. `chain_getBlock` → extrinsics + `parentHash`  
3. Verify `parentHash` vs `chain_getBlockHash(N-1)`  
4. `state_getStorage(SYSTEM_EVENTS_STORAGE_KEY, block_hash)` — never SI `get_events`  
5. `RuntimeMetadataCache.resolve_for_block(..., force_verify=True)` at **parent** hash  
6. `RuntimeBundle.decode_events` + `ChainParser.parse_block(..., runtime_bundle=..., summarize_parainherent=True)`  
7. Idempotent persist + `historical_island_blocks` row  
8. Abort if `indexer_cursor` mutates; never call `advance_cursor`, `process_block`, `run`, or `fetch_and_process_block_direct`  
9. Exclusive `WriterLock` (`POLKAUDI`) for the whole island job  

Fixture path (offline golden tests) skips runtime_bundle and uses pre-decoded `parser_events`.

---

## 4. Migration verification

- `down_revision = h8i9j0k1l2m3`  
- Additive table only; PK on `block_number`; index `ix_historical_island_blocks_block_number`  
- No `indexer_cursor` / application-table alterations  
- Disposable PG **16.15** (Docker `postgres:16-alpine`): upgrade → downgrade → re-upgrade; cursor + unrelated `proposals` row preserved (`PG16_MIG_REHEARSAL_OK`)  
- Local Homebrew PG 14 also rehearsed for DDL smoke  

**Alembic note:** version-gated upgrades are idempotent at the revision layer; raw DDL is not re-run when already at `i9`.

---

## 5. Historical governance golden-case results

Preset heights: `26863938`, `26863939` (optional), `26875641`, `26923064`, `28040602`  
Coverage: OpenGov #1674 Submitted+Confirmed, #1676 Submitted, vote evidence for #1666 (extrinsic index 3), Treasury AssetSpendApproved #201.

Offline fixture suite (`test_island_ingest`, `test_island_retention`) asserts:

- Correct proposals / votes / treasury entities and event keys  
- Idempotent re-ingest (zero unexpected duplicates)  
- Forward cursor unchanged  
- WriterLock mutual exclusion  
- Island rows survive hardened prune  

---

## 6. Forward cursor coexistence

- Cursor snapshot before/after every island job; commit aborted if mutated  
- Retention tests prove contiguous tip resume (`MAX(processed_blocks)` remains forward tip)  
- Island heights do not rewrite `range_start` / `contiguous_through` / gaps  

---

## 7. D1 summary verification

- Island live parse sets `summarize_parainherent=True`  
- Existing `test_p1a_optimization` D1 + SHA-256 verification + golden governance key parity remain green  
- Non-ParaInherent extrinsic args preserved  

---

## 8. Hardened pruning compatibility

- Production prune script retained byte-for-byte (no port from `c6613ee`)  
- `PRUNE_SUMMARY` + `dead_letter_queue=preserved` + `POLKPRUN` advisory lock  
- Heights in `historical_island_blocks` exempt from raw-block deletes  
- Logical coverage ≠ physical retention (summary fields separate)  

---

## 9. Regression results

Recorded locally in worktree after final suite run (indexer `tests/` including P1-A, island, retention, safety hotfix). See terminal evidence / commit message for exact pass counts.

Backend: migration DDL rehearsed; full FastAPI suite not required for island-only additive change beyond model registration.

---

## 10. Production deployment and ingestion proposal

**Requires separate owner authorization.** Suggested sequence after auth:

1. Open PR from `feat/p0-8a-island-on-p1a` → `main` (GHA auto-deploys merges, including Alembic `i9`).  
2. Confirm deploy health: P1-A forward indexer green; schema at `i9`; prune cron unchanged.  
3. **Do not** auto-run island ingest on deploy.  
4. Separate authorization for controlled island CLI against production with explicit `--preset p0-7` / block list, `--max-blocks`, disposable report path, and WriterLock awareness (pause or wait for tip quiet window).  
5. Post-ingest reconciliation: hashes, entity counts, cursor unchanged, `PRUNE_SUMMARY` after next prune cycle.  

---

## 11. Rollback and failure-containment

**Do not** restore an old full-database backup over production as routine rollback.

| Failure | Containment |
|---------|-------------|
| Migration `i9` issue | Alembic downgrade drops only `historical_island_blocks`; SaaS / tip tables untouched |
| Bad island rows | Delete specific island heights + related processed/block/extrinsic rows for those heights only; governance rows keyed by `event_key` remain idempotent |
| Island job conflict / missing events | Fail-closed stop; DLQ entry for failed height; cursor unchanged; tip continues |
| Prune / tip regression | Revert app deploy without dropping SaaS data; prune script already island-aware on baseline |

WriterLock prevents concurrent tip + island writers. Production island ingest remains a separately gated action.

---

## 12. Recommendation

**CONDITIONAL GO** for production code deploy (migration + island module) after owner PR authorization.

**NO-GO** for production island backfill until a second, explicit owner authorization covering:

- Maintenance window / WriterLock coordination  
- Exact block list and expected hashes  
- Success/failure reconciliation checklist  

Local implementation and testing are complete under the issued L0–L5 authorization.
