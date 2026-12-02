# Product Accuracy Launch Blocker Remediation

**Date:** 2026-12-02  
**Scope:** Local product corrections + read-only production validation  
**Marketing claim:** **NOT approved** (sync and stability gates unchanged)

## Verdict: LOCAL PASS (product terminology) / MARKETING still NO-GO

## 1. Terminology errors identified

| Location | Misleading wording | Correct semantics |
|----------|-------------------|-------------------|
| `apps/frontend/app/treasury/page.tsx` | “Treasury disbursements”; all values shown as DOT/planck | Approvals ≠ payment; asset-aware display |
| `apps/frontend/components/empty-treasury.tsx` | “Treasury disbursements will appear…” | Approvals and disbursements when evidenced |
| `apps/frontend/app/page.tsx` | “Sum of spend values (planck)” | Raw sum; not always DOT planck |
| `apps/dashboard/app/treasury/page.tsx` | “Treasury Spending”; no lifecycle status | “Treasury events” + Approval/Disbursement |
| `apps/landing/components/use-cases.tsx` | “Track grant disbursements…” | “Track grant approvals…” |
| `apps/landing/components/features.tsx` | “spending activity” only | Approvals and disbursements when evidenced |
| `apps/landing` FAQ | Implied full realtime / no coverage limits | Catch-up lag + indexed≠full-chain + approval≠paid |
| `apps/backend/.../alert_service.py` | “…paid to {beneficiary}…” | “approved for” / “paid to” by event kind |
| `apps/backend/.../activity.py` | Title “Treasury spend” | “Treasury approval” / “…disbursement” |
| Production app (live) | Still shows old “disbursements” copy | Pending deploy of this change set |

**Not blanket-replaced:** `Treasury.Awarded` / `Treasury.Paid` remain **Disbursement** with “paid to”.

## 2. Files modified

- `apps/backend/src/treasury_semantics.py` **(new)**
- `apps/backend/src/schemas/treasury.py`
- `apps/backend/src/services/alert_service.py`
- `apps/backend/src/services/activity.py`
- `apps/backend/src/services/export_csv.py`
- `apps/backend/tests/test_treasury_semantics.py` **(new)**
- `apps/backend/tests/test_p03_correctness.py`
- `apps/frontend/app/treasury/page.tsx`
- `apps/frontend/components/empty-treasury.tsx`
- `apps/frontend/components/overview-banner.tsx`
- `apps/frontend/app/page.tsx`
- `apps/frontend/app/components/page.tsx`
- `apps/frontend/app/exports/page.tsx`
- `apps/frontend/lib/api.ts`
- `apps/dashboard/app/treasury/page.tsx`
- `apps/dashboard/lib/api.ts`
- `apps/landing/components/{use-cases,faq,features}.tsx`
- `apps/console/app/alerts/page.tsx`

## 3. Corrected user-facing wording (examples)

- Status column: **Approval** for `Treasury.AssetSpendApproved` / `SpendApproved`
- Status column: **Disbursement** only for `Awarded` / `Paid`
- Banner: indexed ranges + islands; not full-chain until catch-up
- Empty state: approvals authorize; disbursements need Awarded/Paid evidence
- Alerts: `Treasury Approval Alert: … approved for …` (not “paid to”) for #201-class events

## 4. Authenticated API validation (SAS, read-only)

| Check | Result |
|-------|--------|
| No `X-API-KEY` | **401** `Not authenticated` (expected) |
| Invalid key | **401** `Invalid API Key` (expected) |
| Valid key `/stats/overview` | **200** — tip advancing; lag large |
| `/treasury/spends` | **200** — 1 row, block **28040602**, value `795500000000` |
| DB `event_key` | ends with `Treasury.AssetSpendApproved` (**approval**) |
| `/proposals/1674` | **200** Approved / Confirmed, lifecycle 2 |
| `/proposals/1676` | **200** Proposed / Submitted |
| `/proposals/1666` | **404** (no proposal row; expected) |
| `/proposals/1666/votes` | **200** — Nay, balance `100000000000`, block 26863938 |
| Asset metadata on #201 | `display_status=unresolved` (prod data gap; UI must not invent DOT) |

## 5. Regression tests

- `apps/backend`: `tests/test_treasury_semantics.py` + `test_p03_correctness.py` → **12 passed**
- `apps/indexer`: `test_p03_correctness` + golden + parser → **25 passed**

## 6. Remaining marketing blockers

1. Forward sync not within 10 of finalized (~290k+ lag at last product check).
2. Runtime upgrade **33844576** verification still PENDING.
3. 24h post-sync stability not started.
4. These product fixes **not deployed** (prod UI still says “disbursements”).
5. Spend #201 asset metadata unresolved in DB (raw USDC units; not DOT).
6. Beneficiary display can show raw Substrate multi-location dicts in activity feed.
7. Marketing launch remains **NO-GO** until sync + stability + post-deploy product acceptance.

## 7. Recommended deployment approach

1. Branch from production release commit **1887bbb** (or current prod HEAD).
2. Cherry-pick / merge this product-accuracy change set (backend + frontend + landing + dashboard).
3. Deploy **backend + app/landing/dashboard** only — do **not** stop/restart the indexer for this change.
4. No migrations required (additive JSON fields only).
5. Smoke: unauthenticated 401; authenticated treasury row shows `lifecycle_label=Approval`; overview no longer says planck-as-DOT.
6. Re-run marketing scorecard only after sync gates pass separately.

## 8. Final local assessment

**LOCAL PASS** for treasury terminology + coverage messaging + auth contract validation.  
**MARKETING: NO-GO** (unchanged; synchronization and acceptance gates incomplete).
