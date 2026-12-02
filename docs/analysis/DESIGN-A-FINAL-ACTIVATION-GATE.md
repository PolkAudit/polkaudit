# Design A — Final Activation Gate (Read-Only)

**Date:** 2026-12-02  
**Verdict:** **CONDITIONAL GO** (authorize push/merge + PLATFORM activation separately)  
**Marketing:** NO-GO  

No push, merge, deploy, or production restart was performed in this gate.

---

## 1. Final isolated release commit

| Item | Value |
|------|-------|
| Branch | `release/design-a-platform-1887bbb` |
| Worktree | `/Users/vijayababubollavarapu/dev/polkaudit-design-a-release` |
| Base | `1887bbb6d3cdbbcfc07f8f383e18ac03fc8efbec` |
| **Release SHA** | **`c6717b753de11f6fc08ed4376a369dbd01f372fe`** (`c6717b7`) |
| Parent | exactly one commit atop `1887bbb` |
| Corrected script sha256 | `8e2a25cd4939fb46308bf4e8f74489dbec4abfb0d1798050058a9f883223ce4b` |
| Prod script sha256 (still) | `74d5d7817961c0a9a1edca88910c4d5efdc08def961a02905e5e673f1ca21360` |

### Exact changed files (10)

1. `.github/workflows/deploy-alibaba-sas.yml`  
2. `deploy/alibaba/classify_release.py`  
3. `deploy/alibaba/remote-deploy.sh`  
4. `deploy/alibaba/tests/test_classify_release.py`  
5. `deploy/alibaba/tests/test_deploy_simulations.sh`  
6. `deploy/alibaba/tests/test_remote_deploy_invariants.sh`  
7. `docs/ALIBABA_SAS_DEPLOY.md`  
8. `docs/analysis/DESIGN-A-ACTIVATION-READINESS.md`  
9. `docs/analysis/DESIGN-A-P0-SAFETY-CORRECTION.md`  
10. `docs/analysis/DESIGN-A-PRODUCT-ONLY-DEPLOYMENT.md`  

### Isolation confirmations

| Check | Result |
|-------|--------|
| No regressive unsafe Design A-only rewrite without 1887bbb helpers | PASS (helpers present; baseline markers match) |
| Hardened PLATFORM protections intact | PASS |
| No `apps/indexer/**` | PASS |
| No Alembic migrations | PASS |
| No prune changes | PASS |
| No product-accuracy UI/API remediation | PASS |
| Original `main` / `0fa14e3` untouched | PASS (`main` still at `0fa14e3` with local dirty product files) |

---

## 2. Hardened PLATFORM preservation evidence

Compared `c6717b7` script vs `git show 1887bbb:deploy/alibaba/remote-deploy.sh`:

All required markers present in both: `stop_indexer_before_migrations`, WriterLock key/classid/objid, `query_*`, `STOP_WAIT_SECONDS`, indexer health URL, DLQ non-growth abort, cursor↔MAX parity abort, fail-closed alembic-while-stopped, re-exec, combined backend+indexer restart.

**Functional PLATFORM order (verified):**  
`stop_indexer_before_migrations "$PSQL_URL"` → `DLQ_BEFORE=…` → `alembic upgrade head` → `systemctl restart polkaudit-backend polkaudit-indexer` → DLQ/cursor/lock health gates.

---

## 3. PRODUCT isolation evidence

| Control | Evidence |
|---------|----------|
| Classifier rejects indexer/migration/deps/infra/unknown | `test_classify_release` + simulations PASS |
| No indexer stop/restart/start in PRODUCT body | Static grep PASS |
| No Alembic in PRODUCT | PASS |
| Runtime fingerprint (sources+requirements+unit+indexer.env) | Required before pip/restart; mismatch aborts |
| PID + WriterLock session pid stable | Abort strings + checks present |
| Later independent restart cannot load unapproved code | Fingerprint must match pre-sync baseline |
| Fingerprint before product-service mutation | `fp_before_mutation=True` |

---

## 4. Bootstrap rehearsal

| Step | Result |
|------|--------|
| Empty `DEPLOY_MODE` | exit 1, “Fail closed” |
| Invalid mode | rejected |
| `export DEPLOY_MODE` on re-exec | present |
| Workflow passes `DEPLOY_MODE` on SSH | present |
| Concurrency `deploy-alibaba-sas`, `cancel-in-progress: false` | present |
| Order: require → cd → git sync → re-exec → dispatch | PASS |
| Env `DEPLOY_MODE=platform` survives export semantics | PASS |

First production activation path: host still runs `74d5d781` script → git sync to `c6717b7` → re-exec corrected script with SSH-provided `DEPLOY_MODE=platform`.

---

## 5. Local test results

| Suite | Result |
|-------|--------|
| `test_remote_deploy_invariants.sh` (+ 1887bbb baseline markers) | PASS (exit 0) |
| `test_deploy_simulations.sh` | PASS (exit 0) |
| `test_classify_release.py` | 17/17 OK |
| Backend `test_p03_correctness` (on 1887bbb tree) | 5 passed |
| Indexer golden/parser/p03 | 25 passed |

---

## 6. Production preflight (read-only)

| Metric | Value |
|--------|------:|
| HEAD | **`1887bbb`** (clean) |
| Schema | **`i9j0k1l2m3n4`** |
| Indexer PID | **293466** active |
| Backend PID | **281940** |
| WriterLock | held (pid **293470**) |
| Tip / cursor | **33838629** (equal) |
| Finalized | **34129401** |
| Backlog | **≈290,772** |
| DLQ | **268108** (legacy; max block 33801038) |
| Islands | **4 × ok** |
| Upgrade **33844576** | **PENDING** (~5.9k ahead) |
| Host deploy script | still **`74d5d781`** (no Design A yet) |
| `/health` | OK |
| Mem available | ~665 MiB of 1613 (tight) |
| Disk `/` | 14G/40G (37%) |
| Journal | healthy catch-up commits; no error burst in last samples |

---

## 7. Production activation procedure (after authorization)

1. Push `release/design-a-platform-1887bbb` (`c6717b7`) and open PR → `main` **or** merge strategy that lands this commit for SAS `SAS_BRANCH`.  
2. Ensure Actions classify as **platform** (Design A paths).  
3. Confirm SSH invokes `DEPLOY_MODE=platform`.  
4. Watch: indexer stop → WriterLock release → alembic no-op at i9 → indexer start → lock=1, DLQΔ=0, cursor parity.  
5. Record post PID; confirm services active; `/health` 200.  
6. Do **not** include product-accuracy files in this deploy.

---

## 8. Non-destructive rollback

1. No `alembic downgrade`.  
2. If indexer left stopped: verify `alembic current=i9`, then `systemctl start polkaudit-indexer`.  
3. `git -C /opt/polkaudit reset --hard 1887bbb` restores prior script/code.  
4. Re-check WriterLock, cursor non-decreasing, DLQ unexplained Δ≈0.

---

## 9. Recommendation

### **CONDITIONAL GO**

Isolated release **`c6717b7`** is ready for owner-authorized push/PR and PLATFORM activation.

Conditions / watch items:
- Host RAM is tight (~0.65 GiB available) during indexer stop/restart — monitor OOM.  
- Runtime upgrade block **33844576** still unprocessed (informational; not a Design A blocker).  
- Marketing remains **NO-GO**.

**Next authorization required:** push/merge `c6717b7` and execute PLATFORM production activation.
