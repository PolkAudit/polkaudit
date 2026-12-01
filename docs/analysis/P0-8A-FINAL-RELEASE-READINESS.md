# P0–8A — Final Production Release Readiness Package

**Authorization used:** Final release preparation and verification only  
**Date:** 2026-12-02  
**Decision:** **CONDITIONAL GO** for Package A (code + migration deploy) after host re-confirm; **NO-GO** for Package B (island ingest) until separate owner authorization  
**No production changes were made under this gate.**

---

## 1. Exact proposed release diff and commit SHA

| Item | Value |
|------|--------|
| Branch | `feat/p0-8a-island-on-p1a` |
| Tip SHA | `cd27e4904bb806fc683142d05b4a1cb9e6e90aad` |
| Integration SHA | `1f8c1cc8fbc5a784f4b1751ed30a7c87a7f2a4b3` |
| Production baseline | `8a6eb94e44a51e1dd082dd948787aea739fa6734` |
| Diff vs baseline | 10 files, +2069 / −45 |
| Push / PR / merge | **Not done** (branch ahead of `origin/main` by 2) |

**Files in release:**

- `apps/backend/migrations/versions/i9j0k1l2m3n4_historical_island_blocks.py`
- `apps/backend/src/models/indexer.py`
- `apps/indexer/src/island_ingest.py`
- `apps/indexer/scripts/island_ingest.py`
- `apps/indexer/src/models.py`
- `apps/indexer/tests/test_island_*.py` (+ safety-hotfix fixture adapt)
- `docs/analysis/P0-8A-ON-P1A-LOCAL-INTEGRATION.md`

**Isolation checks:**

| Check | Result |
|-------|--------|
| Based on `8a6eb94` | YES (`merge-base == 8a6eb94`) |
| P1-A / WriterLock / runtime cache preserved | YES |
| `prune-old-blocks.sh` byte-identical to `8a6eb94` | YES (`cmp` / 0-byte diff) |
| Unrelated features | NONE |
| Local `main` commits `c6613ee`, `a810b54` | Intact on primary repo |

---

## 2. Complete migration readiness results

| Check | Result |
|-------|--------|
| `revision` | `i9j0k1l2m3n4` |
| `down_revision` | `h8i9j0k1l2m3` |
| Scope | Create `historical_island_blocks` + index only |
| Alters `indexer_cursor` / app tables | NO |
| Disposable PG **16.15** prod-like schema upgrade | PASS — cursor `33850000`, SaaS `users`/`api_keys`, DLQ, proposals unchanged; islands=0 |
| Empty-table downgrade | PASS — table gone; cursor/SaaS intact |
| Populated-table automatic downgrade | **PROHIBITED** without separate evidence-preserving authorization |

Note: GitHub Actions deploy runs `alembic upgrade head` on merge to `main`. Package A therefore applies `i9` as part of deploy. That is intentional and must be called out in owner auth — it still does **not** run island ingest.

---

## 3. All test results

| Suite | Result |
|-------|--------|
| Full indexer `pytest tests/` (this verification) | **113 passed** |
| Prior local integration report | 113 passed |
| Live RPC hash/parent/events for 4 golden heights | **ALL_HASHES_OK** |
| Live disposable-DB island ingest (public Polkadot RPC) | PASS (see §4) |
| Host production SQL / service checks | **PENDING** (no SAS SSH from this workstation) |

---

## 4. Historical governance correctness evidence

Public chain tip at verification: finalized ≈ `34123231+` (upgrade block `33844576` has passed **on-chain**).

### Live RPC (canonical)

| Block | Hash match | Parent match | Events | Runtime @ parent |
|------:|:----------:|:------------:|-------:|------------------|
| 26863938 | YES | YES | 34881 B | polkadot / 1005001 |
| 26875641 | YES | YES | 36638 B | polkadot / 1005001 |
| 26923064 | YES | YES | 32400 B | polkadot / 1006001 |
| 28040602 | YES | YES | 33453 B | polkadot / 1007001 |

### Live island ingest (disposable DB `polkaudit_p08a_live_island`)

Pass 1: `failed=[]`, `cursor_unchanged=true`, cursor stayed `33761048..33850000`.  
Pass 2: `inserted_total=0` (idempotent).  
WriterLock exclusion: `LOCK_EXCLUSION_OK`.

| Entity | Evidence |
|--------|----------|
| #1674 Submitted | block 26863938 |
| #1674 Confirmed | block 26923064 |
| #1673 Confirmed | same block as 1674 Confirmed (incidental, preserved) |
| #1676 Submitted | block 26875641 |
| #1666 Nay vote | block 26863938 |
| Treasury #201 approval value | `795500000000` at 28040602 |
| D1 ParaInherent summaries | schema_version=1 on all 4 islands (idx 1) |
| Islands recorded | 26863938, 26875641, 26923064, 28040602 |

Forward scanner resume: after island job, `MAX(processed)` / cursor tip semantics remain tip-based (`contiguous_through=33850000`); island heights do not rewrite forward coverage.

---

## 5. Package A — Deployment-only authorization plan

**Scope:** Merge `feat/p0-8a-island-on-p1a` → `main` so GHA Deploy Alibaba SAS:

1. Stops indexer, runs `alembic upgrade head` (**applies `i9`**), restarts backend/indexer/UI.  
2. Does **not** invoke `island_ingest` (confirmed: no `island_ingest` in `remote-deploy.sh`).

**Pre-merge owner checklist (read-only on SAS host):**

```bash
# On SAS — prints no secrets
cd /opt/polkaudit && git rev-parse HEAD   # expect 8a6eb94…
sudo -u postgres psql -d polkaudit -c "SELECT version_num FROM alembic_version;"  # expect h8i9j0k1l2m3
psql "$IDX_URL" -c "SELECT range_start, contiguous_through, coverage_complete FROM indexer_cursor;"
psql "$IDX_URL" -c "SELECT COUNT(*) FROM dead_letter_queue;"
psql "$IDX_URL" -c "SELECT MAX(block_number) FROM processed_blocks;"
systemctl is-active polkaudit-indexer
df -h / ; free -m
journalctl -u polkaudit-indexer --since '24 hours ago' | grep -E '33844576|runtime|error' | tail -50
# Latest prune NOTICE if cron logged:
grep PRUNE_SUMMARY /var/log/… || journalctl | grep PRUNE_SUMMARY | tail -5
```

**Post-deploy verify:**

- `alembic_version = i9j0k1l2m3n4`
- `to_regclass('historical_island_blocks')` present and empty
- Indexer active; `contiguous_through` advancing
- Prune script still contains island exemption; next cron emits `PRUNE_SUMMARY` with `islands_table=t`
- **No** island rows yet

**Explicitly out of Package A:** any `apps/indexer/scripts/island_ingest.py` execution.

---

## 6. Package B — Separate island-ingestion authorization plan

**Requires Package A healthy + new owner auth.** Suggested window:

1. Confirm tip quiet / backlog acceptable.  
2. `systemctl stop polkaudit-indexer` and wait until WriterLock / MainPID clear.  
3. Run controlled CLI against production DB (exact command in auth ticket):

```bash
cd /opt/polkaudit/apps/indexer
./venv/bin/python scripts/island_ingest.py \
  --database-url "$DATABASE_URL" \
  --preset p0-7 --skip-optional-contiguous \
  --max-blocks 5 \
  --http-rpc "$HTTP_RPC" --ws-rpc "$WS_RPC" \
  --report /tmp/p08a-island-report.json
```

4. Verify report: `cursor_unchanged`, expected hashes, entity counts, zero conflicts.  
5. `systemctl start polkaudit-indexer`; confirm tip resumes contiguously from pre-stop cursor.  
6. After next prune: island heights still present; `dead_letter_queue=preserved`.

Fail closed on missing events, metadata mismatch, hash conflict, or lock contention — do not force past.

---

## 7. Fail-closed procedures

| Condition | Action |
|-----------|--------|
| Alembic upgrade fails mid-deploy | Deploy script exits with indexer stopped — fix migration before restart; do not invent partial schema |
| Island height RPC missing events | Stop island job; DLQ row for height; cursor unchanged; tip restart OK |
| Integrity / identity conflict | Stop further islands; leave prior successful islands; investigate |
| WriterLock held | Island CLI raises; do not kill tip writer mid-tx — stop tip cleanly first |
| Unexpected cursor mutation | Persist aborts commit; treat as P0 incident |

---

## 8. Non-destructive rollback strategy

**Never automatically:** delete island evidence; downgrade a populated `historical_island_blocks`; reset `indexer_cursor`; restore an older full DB over live SaaS data.

| Stage | Safe rollback |
|-------|----------------|
| Pre-ingest (empty `i9` table) | App rollback to prior build **or** Alembic downgrade of empty table only |
| Post-ingest | Keep `i9`; optionally stop offering island CLI; height-scoped deletes only under separate auth with export first |
| Tip regression unrelated to islands | Redeploy prior indexer build; do not touch island / SaaS tables |

---

## 9. Remaining operational risks

1. **Host facts PENDING** — cursor, DLQ, disk, prune, and indexer progress past `33844576` not re-attested from SAS in this session.  
2. Merge to `main` **will** apply `i9` via GHA — owners must intend that when approving Package A.  
3. Public RPC worked for local live ingest; production host RPC endpoint must still serve archive heights.  
4. Island job holds WriterLock — tip stalls for the maintenance window.  
5. Logical island coverage ≠ physical raw-block retention; operators must not treat island rows as full history.  
6. Prior CONDITIONAL PASS on upgrade-boundary monitoring remains an ops attention item until host logs confirm tip crossed `33844576` cleanly.

---

## 10. Final decision

| Gate | Verdict |
|------|---------|
| Local engineering / isolation / prune identity | **GO** |
| Migration design + disposable PG16 rehearsal | **GO** |
| Live historical correctness (public RPC + disposable DB) | **GO** |
| Package A — deploy + additive `i9` | **CONDITIONAL GO** (after SAS read-only re-confirm in §5) |
| Package B — production island ingest | **NO-GO** until separate owner authorization |
| This verification gate — push/merge/deploy/migrate/ingest | **NO-GO** (not authorized) |

**Overall:** **CONDITIONAL GO** to request Package A owner authorization after host checklist. Stopped here with no production changes.
