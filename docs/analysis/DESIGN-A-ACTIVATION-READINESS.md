# Design A — Final Production Activation Readiness (READ-ONLY)

**Date:** 2026-12-02  
**Assessment type:** Read-only preflight — no push / merge / deploy / restart  
**Marketing:** NO-GO (unchanged)

## Final recommendation: **NO-GO** (activation)

Local Design A is **not safe to activate as currently written** because it would **regress** the production-hardened `remote-deploy.sh` already shipped in `1887bbb`.

---

## 1. Proposed activation commit (must not be the current dirty tree)

| Item | Value |
|------|-------|
| Required base | `1887bbb` (matches production) |
| Must include | PRODUCT/PLATFORM classification + workflow wiring |
| Must **not** replace | Production PLATFORM helpers already in `1887bbb` |
| Blocking defect | Local `deploy/alibaba/remote-deploy.sh` SHA `96f83a65…` ≠ prod/git `74d5d781…` |

**Exact activation commit:** *not ready* — no approved SHA.  
**Required shape:** a new commit **on top of `1887bbb`** that:

1. Keeps `stop_indexer_before_migrations`, `query_writer_lock_count`, `query_dlq_count`, `query_cursor_state`, fail-closed alembic-while-stopped behavior from `1887bbb`.
2. Adds `DEPLOY_MODE=product|platform`, classifier, GHA classify job, PRODUCT path (no indexer restart / no alembic).
3. Does **not** include product-accuracy UI/API files in the same PLATFORM activation PR (classify separately).

---

## 2. Bootstrap mechanism and evidence

### How Design A would load on first activation

Production today runs the **`1887bbb` hardened script** (no `DEPLOY_MODE`):

1. GHA/SSH invokes `/opt/polkaudit/deploy/alibaba/remote-deploy.sh` (on-disk = pre-Design-A).
2. Script `git fetch` + `git reset --hard origin/<branch>` to the activation commit.
3. Script **re-execs** once:
   ```bash
   exec bash "$INSTALL_DIR/deploy/alibaba/remote-deploy.sh"
   ```
   so the **new** file from the synced tree becomes the running script.
4. Environment variables from the SSH command line (**including `DEPLOY_MODE`**) survive `exec` even if the old script does not export them.

**Evidence (prod script):** re-exec block present; exports `INSTALL_DIR BRANCH ARTIFACT_DIR RUN_USER …` but not `DEPLOY_MODE` — handoff still works if the invoker sets `DEPLOY_MODE=platform` in the environment.

**Evidence (local Design A):** re-exec explicitly exports `DEPLOY_MODE`, `TARGET_SHA`, `CLASSIFICATION_JSON`.

### Chicken/egg

| Step | Mechanism |
|------|-----------|
| First Design A activation | Old script syncs tree → re-exec new script |
| First invocation **must** pass `DEPLOY_MODE=platform` | New script fail-closes if unset; old script ignores the var until re-exec |
| Subsequent deploys | New script is already on disk at process start |

---

## 3. Production preflight results

| Check | Result |
|-------|--------|
| HEAD | **`1887bbb`** (`1887bbb6d3cdbbcfc07f8f383e18ac03fc8efbec`) — unchanged |
| Working tree | Clean (`git status` clean on host) |
| Alembic | **`i9j0k1l2m3n4`** |
| Indexer PID | **293466** active |
| Backend PID | **281940** active |
| Services | backend/indexer/frontend/console/nginx **active** |
| `/health` | `{"status":"ok","app":"PolkAudit Backend"}` |
| Frontend / console | **200** / **200** |
| Cursor / tip | **33838193** (= contiguous_through) |
| Finalized head | **34129332** |
| Backlog | **≈ 291,139** blocks |
| WriterLock | **held** (advisory POLKAUDI; lock backend pid observed) |
| DLQ | **268,108** (legacy preserved total) |
| Islands | **4** |
| On-host Design A | **Absent** (`DEPLOY_MODE` count 0; no `classify_release.py`) |
| Prod `remote-deploy.sh` SHA | **`74d5d781…`** (= `git show 1887bbb:…`) |

---

## 4. DEPLOY_MODE handoff & PLATFORM sequence

| Requirement | Status |
|-------------|--------|
| GHA passes `DEPLOY_MODE` on SSH | Implemented locally in workflow |
| Survives re-exec | Yes (process environ + Design A export) |
| Concurrency single-flight | `concurrency.group: deploy-alibaba-sas`, `cancel-in-progress: false` |
| Prod today stop-before-migrate | **Yes** (`stop_indexer_before_migrations` + WriterLock wait) |
| Local Design A PLATFORM stop-before-migrate | Present but **weaker / different** than prod helpers |
| Activation of current local script | **Would drop** prod helpers (`query_*`, `STOP_WAIT_SECONDS`, read-only psql, indexer health URL, etc.) → **blocker** |

---

## 5. Classification of proposed diffs

| Diff set | Requested | Result |
|----------|-----------|--------|
| Design A deploy/docs/workflow only | auto | **`platform`** (expected) |
| Product accuracy / treasury remediation only | product | **`product`** OK; services backend+frontend+console+vercel-landing |
| Combined Design A + product accuracy | product | **`reject`** fail-closed |
| Combined | auto | **`platform`** (must not be used to sneak PRODUCT semantics into a mixed ship without isolation review) |

**Implication:** Activate Design A **alone** via PLATFORM (after script rebase). Ship product accuracy later via PRODUCT.

---

## 6. Product-only isolation evidence (design intent)

When PRODUCT mode is correctly based on prod script:

- Never `systemctl stop/start/restart polkaudit-indexer`
- Never `alembic upgrade`
- Never indexer `pip` / indexer unit rewrite
- Assert indexer PID unchanged
- Assert `git diff pre_sync..HEAD -- apps/indexer` empty → on-disk indexer code/deps unchanged for future `Restart=always`
- Separate venvs on host (distinct inodes) — verified

Local invariant tests pass for the **current** Design A script body, but that script is **not** the activation candidate until rebased.

---

## 7. Local test results (this assessment)

| Suite | Result |
|-------|--------|
| `deploy/alibaba/tests/test_classify_release.py` | **17/17 OK** |
| `deploy/alibaba/tests/test_remote_deploy_invariants.sh` | **OK** |
| Backend `test_treasury_semantics` | **7 passed** |

---

## 8. First-activation operational risks

1. **Regression risk (critical):** replacing prod `74d5d781` script with current local Design A loses hardened PLATFORM controls.  
2. Missing `DEPLOY_MODE` on first SSH → new script fail-closed after re-exec (indexer should still be running if failure is before stop — verify on revised script).  
3. PLATFORM activation **will** stop indexer briefly (expected) — catch-up pauses; backlog ~291k.  
4. No migrations expected if activation commit has no migration files — still runs `alembic upgrade head` (no-op at `i9`).  
5. Mixed PR with product UI would force PLATFORM and restart indexer unnecessarily.

---

## 9. Non-destructive recovery if first PLATFORM deploy fails

1. **Do not** run `alembic downgrade`.  
2. If indexer left stopped: `systemctl start polkaudit-indexer` only after confirming no migration half-apply (`alembic current` still `i9j0k1l2m3n4`).  
3. If git tree partially updated: `git -C /opt/polkaudit reset --hard 1887bbb` (restores known script + code).  
4. Restore prior UI artifacts only if frontend/console were unpacked (`/tmp/polkaudit-artifacts` previous tarballs if retained).  
5. Confirm WriterLock re-acquired by indexer; cursor non-decreasing; DLQ total unexplained Δ ≈ 0.  
6. Backend `/health` 200; product services active.  
7. Re-attempt only after Design A is **rebased onto hardened prod script**.

---

## 10. Exact next authorization required

Authorize a **Design A revision** that:

1. Starts from production script at **`1887bbb`** (`deploy/alibaba/remote-deploy.sh` SHA `74d5d781…`).  
2. Adds PRODUCT mode + `DEPLOY_MODE` gate + classifier/workflow **without removing** existing PLATFORM stop/WriterLock/DLQ/cursor safeguards.  
3. Ships as a **PLATFORM-only** activation PR (no product-accuracy UI/API files).  
4. Then, separately, authorize the **product accuracy PRODUCT deploy**.

Until that revision exists and passes the same read-only readiness gate: **do not push, merge, or deploy.**

---

## Summary scorecard

| Gate | Status |
|------|--------|
| Prod baseline stable at 1887bbb / i9 | PASS |
| Indexer healthy, lock held, catching up | PASS |
| Bootstrap via git sync + re-exec | PASS (mechanism) |
| Current local Design A safe to activate | **FAIL** (PLATFORM regression) |
| PRODUCT classification split | PASS |
| Marketing | NO-GO |

### **NO-GO** for production activation of Design A as currently implemented locally.
