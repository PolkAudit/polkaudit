# Design A — Product-Only Deployment Isolation

**Status:** Local implementation complete — **not production-activated**  
**Date:** 2026-12-02  
**Recommendation:** **CONDITIONAL GO** for activation (separate authorization required)

Marketing launch remains **NO-GO**.

---

## 1. Architecture

```text
GitHub Actions (classify fail-closed)
        │
        ├─ mode=product ──► remote-deploy.sh DEPLOY_MODE=product
        │                     • git sync
        │                     • verify apps/indexer diff empty vs pre-sync SHA
        │                     • backend pip only (separate venv)
        │                     • install frontend/console artifacts
        │                     • restart backend/frontend/console ONLY
        │                     • assert indexer PID unchanged
        │                     • NO alembic / NO indexer pip / NO unit+nginx refresh
        │
        └─ mode=platform ─► remote-deploy.sh DEPLOY_MODE=platform
                              • git sync
                              • stop indexer
                              • wait WriterLock (POLKAUDI advisory) release
                              • indexer pip + backend pip + alembic upgrade
                              • refresh units + nginx
                              • restart backend; start indexer; restart UIs
```

Landing (`apps/landing/**`) is classified as PRODUCT content but published via **Vercel**, not SAS.

### Shared-runtime isolation evidence (production host)

| Risk | Finding | PRODUCT mitigation |
|------|---------|-------------------|
| Shared git checkout `/opt/polkaudit` | Single tree | Reject if `apps/indexer` differs pre→post sync; fingerprint check |
| Shared Python venv | **No** — distinct inodes for `apps/backend/venv` and `apps/indexer/venv` | Backend pip only |
| Symlinked artifacts | Next standalone under each app | PRODUCT installs frontend/console tarballs only |
| Systemd restart hooks | Indexer `Restart=always` | PRODUCT never stop/restart indexer; PID asserted |
| Unit file rewrite | Old deploy rewrote indexer unit | PRODUCT skips all unit/nginx/daemon-reload |

If a future change merges indexer + product files, classification **rejects PRODUCT** (fail closed).

---

## 2. Changed files (this implementation)

- `deploy/alibaba/classify_release.py` — deterministic classifier + audit JSON
- `deploy/alibaba/remote-deploy.sh` — `DEPLOY_MODE=product|platform` (required)
- `.github/workflows/deploy-alibaba-sas.yml` — classify job, mode wiring, artifacts
- `deploy/alibaba/tests/test_classify_release.py`
- `deploy/alibaba/tests/test_remote_deploy_invariants.sh`
- `docs/analysis/DESIGN-A-PRODUCT-ONLY-DEPLOYMENT.md` (this file)

No commits pushed (local only).

---

## 3. Workflow classification rules

| Path class | Examples | Auto mode |
|------------|----------|-----------|
| PRODUCT | `apps/backend/src/**`, `apps/backend/tests/**`, `apps/{frontend,console,dashboard,landing}/**` | `product` |
| DOCS | `docs/**`, root markdown | `product` (no SAS services) |
| PLATFORM | `apps/indexer/**`, `apps/backend/migrations/**`, `**/requirements*.txt`, `deploy/**`, `.github/**` | `platform` |
| UNKNOWN | anything else | **reject** |

Requested `product` + any PLATFORM/UNKNOWN path → **reject** (never switches to platform).

Auditable artifacts: `classification.json`, `changed_files.txt` (Actions artifact `release-classification`, 30 days) and host logs under `/var/log/polkaudit-deploy/`.

---

## 4. Test results (local)

```text
python3 -m unittest deploy.alibaba.tests…  (via path)
# classify
OK — product-only, indexer reject, migration reject, shared deps reject,
     unknown fail-closed, treasury remediation eligible, CLI exit codes

bash deploy/alibaba/tests/test_remote_deploy_invariants.sh
OK — PRODUCT lacks alembic/indexer systemctl/daemon-reload/nginx
OK — PLATFORM has stop → WriterLock wait → alembic → start indexer
```

Also re-run product accuracy + indexer regressions after these deploy-only edits (should remain green; deploy scripts are not imported by app tests).

---

## 5. Production activation procedure (separate auth)

1. Merge Design A commit(s) via PLATFORM deploy **or** first-time manual copy of classifier + `remote-deploy.sh` with care (chicken/egg: new script must exist on host before PRODUCT can run).
2. Confirm host script contains `DEPLOY_MODE` gate.
3. Dry-run classify against the product-accuracy diff:
   ```bash
   git diff --name-only 1887bbb HEAD > /tmp/files.txt
   python3 deploy/alibaba/classify_release.py --files-from /tmp/files.txt --requested-mode product
   ```
4. Only then authorize product accuracy release (below).

---

## 6. Product accuracy release procedure (after Design A live on host)

1. Branch from `1887bbb` with **only** treasury terminology / coverage files.
2. Classify → must be `product`.
3. `workflow_dispatch` with `deploy_mode=product` **or** merge to main if auto-classifies product.
4. Verify Actions artifact mode=product; SAS audit log PID preserved.
5. Auth API checks: #201 `lifecycle_label=Approval`; 401 without key; votes for 1666.
6. Deploy landing on Vercel if landing files included.
7. Marketing remains NO-GO until sync gates pass.

---

## 7. Rollback strategy (PRODUCT)

- Non-destructive: redeploy previous product SHA with `DEPLOY_MODE=product`.
- Indexer process never stopped by PRODUCT rollback.
- Do **not** run `alembic downgrade` for product-only rollbacks.
- UI rollback = reinstall prior `frontend.tar.gz` / `console.tar.gz`.

PLATFORM rollback remains the existing migration-aware procedure (keep `i9` files if DB is at `i9`).

---

## 8. Remaining risks

1. **Chicken/egg:** Host still runs pre-Design-A `remote-deploy.sh` until Design A itself is shipped (requires one PLATFORM or manual script install).
2. Shared git tree means a misclassified release that changes indexer files would update on-disk indexer sources; mitigated by classifier + post-sync diff + PID assert.
3. Backend `pip install -r requirements.txt` on PRODUCT still runs even when requirements unchanged (safe with separate venv; if requirements change, classifier forces PLATFORM).
4. Landing/Vercel remains a separate human step.
5. PLATFORM path is newly hardened (stop + WriterLock wait); first production PLATFORM run should be watched closely.

---

## 9. Recommendation

**CONDITIONAL GO** — implement locally verified; activate Design A on production under separate authorization, then run the product accuracy PRODUCT deploy.

**NO-GO** for marketing.
