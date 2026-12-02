# Design A — P0 Safety Regression Correction

**Date:** 2026-12-02  
**Scope:** Local correction only (no push / deploy / production mutation)  
**Baseline recovered:** `1887bbb` `remote-deploy.sh` sha256 `74d5d781…`  
**Corrected script sha256:** `8e2a25cd4939fb46308bf4e8f74489dbec4abfb0d1798050058a9f883223ce4b`

## Final recommendation: **CONDITIONAL GO** (local correction complete)

Ready for a **separate** production-activation authorization after a focused PLATFORM-only PR review.  
**Marketing:** NO-GO.

---

## 1. Corrected implementation

Local commit will record Design A correction files only (see git log after commit).  
If commit not created in-session, treat tree hash of corrected files as the activation candidate once committed locally.

### Changed / authoritative files
- `deploy/alibaba/remote-deploy.sh` — **rewritten from 1887bbb**, then Design A modes added
- `deploy/alibaba/classify_release.py` — retained
- `.github/workflows/deploy-alibaba-sas.yml` — retained (classify + DEPLOY_MODE handoff)
- `deploy/alibaba/tests/test_classify_release.py`
- `deploy/alibaba/tests/test_remote_deploy_invariants.sh`
- `deploy/alibaba/tests/test_deploy_simulations.sh`
- `docs/analysis/DESIGN-A-P0-SAFETY-CORRECTION.md` (this file)
- `docs/analysis/DESIGN-A-PRODUCT-ONLY-DEPLOYMENT.md` / `docs/ALIBABA_SAS_DEPLOY.md` (prior Design A docs)

---

## 2. Safety-preservation matrix (1887bbb → corrected)

| Function / mechanism | 1887bbb | Corrected | Notes |
|----------------------|---------|-----------|-------|
| `as_user` / `as_root` | Yes | Yes | Unchanged |
| `resolve_psql_url` | Yes | Yes | Preserved |
| `query_writer_lock_count` | Yes | Yes | Preserved |
| `query_writer_lock_pid` | No | **Added** | PRODUCT session identity |
| `query_dlq_count` | Yes | Yes | Preserved |
| `query_cursor_state` | Yes | Yes | Preserved |
| `stop_indexer_before_migrations` | Yes | Yes | PLATFORM only |
| WriterLock release wait + timeout | Yes | Yes | `STOP_WAIT_SECONDS` |
| Indexer health URL check | Yes | Yes | PLATFORM post-start |
| Cursor ↔ MAX(processed_blocks) parity | Yes | Yes | Abort on mismatch |
| DLQ startup non-growth | Yes | Yes | Abort if DLQ increases |
| Fail-closed alembic while indexer stopped | Yes | Yes | PLATFORM |
| Git sync + safe.directory | Yes | Yes | Preserved |
| Re-exec after git reset | Yes | Yes | Now also exports `DEPLOY_MODE` |
| Unit refresh + nginx/certbot | Yes | Yes | PLATFORM only |
| Restart backend+indexer together | Yes | Yes | PLATFORM only |
| Critical `systemctl is-active` (no `\|\| true`) | Yes | Yes | Preserved |
| `require_deploy_mode` | No | **Added** | Fail closed |
| `fingerprint_indexer_runtime` | No | **Added** | PRODUCT shared-checkout |
| `deploy_product` | No | **Added** | No indexer/alembic |

---

## 3. PLATFORM functional-equivalence evidence

PLATFORM body retains the 1887bbb sequence:

1. `stop_indexer_before_migrations` (stop + WriterLock count→0)  
2. Record `DLQ_BEFORE`  
3. Indexer pip + backend pip + `alembic upgrade head`  
4. UI artifacts + unit refresh + nginx  
5. `systemctl restart polkaudit-backend polkaudit-indexer`  
6. Backend health retries  
7. Indexer health + lock=1 + DLQΔ≤0 + cursor parity  
8. Hard `is-active` checks  

Baseline marker equivalence test against `git show 1887bbb:deploy/alibaba/remote-deploy.sh`: **PASS**.

---

## 4. PRODUCT indexer-isolation evidence

PRODUCT refuses unless:

- Indexer PID unchanged  
- WriterLock count=1 and **same lock session pid**  
- `git diff pre_sync..HEAD -- apps/indexer` empty  
- `fingerprint_indexer_runtime` unchanged (sources + `requirements.txt` + unit template + host unit + `indexer.env` checksum/keys)  
- DLQ does not grow  
- Cursor/`max(processed_blocks)` does not regress and advances during observation  
- No alembic / no indexer pip / no indexer systemctl / no daemon-reload / no nginx  

PID alone is **not** sufficient — fingerprint blocks “future restart loads unapproved code”.

---

## 5. GitHub Actions classification

| Change set | Mode |
|------------|------|
| Design A deploy/workflow | **platform** |
| Product accuracy alone | **product** |
| Mixed + requested product | **reject** (fail closed) |

`DEPLOY_MODE` passed on SSH; re-exec exports `DEPLOY_MODE`; empty/invalid mode exits 1; concurrency group `deploy-alibaba-sas` unchanged.

---

## 6. Local regression results

| Suite | Result |
|-------|--------|
| `test_remote_deploy_invariants.sh` (+ baseline markers) | PASS (after regex fix) |
| `test_deploy_simulations.sh` | PASS |
| `test_classify_release.py` | 17/17 OK |
| Backend treasury/p03 | 12 passed |
| Indexer golden/parser/p03 | 25 passed |

---

## 7. Bootstrap compatibility

1. Host still on pre-Design-A script until first activation.  
2. Invoker sets `DEPLOY_MODE=platform`.  
3. Old/new script: git sync → `exec` re-exec → corrected script runs with inherited/`export`ed `DEPLOY_MODE`.  
4. Subsequent deploys start on corrected script directly.

---

## 8. Non-destructive failure recovery

1. Do **not** `alembic downgrade`.  
2. If PLATFORM fails after stop: confirm `alembic current` still `i9`; `systemctl start polkaudit-indexer`.  
3. If tree wrong: `git -C /opt/polkaudit reset --hard 1887bbb`.  
4. Verify WriterLock reacquired; cursor non-decreasing; DLQ unexplained Δ≈0.  
5. PRODUCT failure leaves indexer untouched by design — restart only product units if needed.

---

## 9. Remaining risks / next authorization

- First production activation still stops indexer briefly (PLATFORM) — expected.  
- PRODUCT cursor-advance observation can fail if chain tip is frozen (unlikely on current catch-up).  
- Do not combine Design A + product-accuracy in one PRODUCT request.

**Next authorization:** push/merge PLATFORM-only Design A correction PR and run production activation readiness again — then PRODUCT deploy for treasury terminology.
