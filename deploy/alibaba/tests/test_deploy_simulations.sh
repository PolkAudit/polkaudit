#!/usr/bin/env bash
# Local simulations for Design A corrected remote-deploy (no production access).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../../.." && pwd)"
DEPLOY_SH="$ROOT/deploy/alibaba/remote-deploy.sh"
CLASSIFY="$ROOT/deploy/alibaba/classify_release.py"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
fail=0

ok() { echo "OK: $*"; }
bad() { echo "FAIL: $*"; fail=1; }

echo "== empty/invalid DEPLOY_MODE fail closed =="
if DEPLOY_MODE= bash "$DEPLOY_SH" >/dev/null 2>"$TMP/err"; then bad "empty DEPLOY_MODE should fail"; else ok "empty DEPLOY_MODE exits nonzero"; fi
grep -q "Fail closed" "$TMP/err" && ok "empty mode message" || bad "missing fail-closed message"
if DEPLOY_MODE=full bash "$DEPLOY_SH" >/dev/null 2>"$TMP/err2"; then bad "invalid mode should fail"; else ok "invalid DEPLOY_MODE rejected"; fi

echo "== classification gates =="
python3 "$CLASSIFY" --file deploy/alibaba/remote-deploy.sh --file .github/workflows/deploy-alibaba-sas.yml --requested-mode auto >"$TMP/c1.json"
python3 -c 'import json;d=json.load(open("'"$TMP"'/c1.json")); assert d["mode"]=="platform" and d["ok_for_requested"]'
ok "Design A infra classifies PLATFORM"

python3 "$CLASSIFY" --file apps/frontend/app/treasury/page.tsx --file apps/backend/src/treasury_semantics.py --requested-mode product >"$TMP/c2.json"
python3 -c 'import json;d=json.load(open("'"$TMP"'/c2.json")); assert d["mode"]=="product" and d["ok_for_requested"]'
ok "product remediation classifies PRODUCT"

if python3 "$CLASSIFY" --file apps/frontend/app/page.tsx --file apps/indexer/src/main.py --requested-mode product >"$TMP/c3.json"; then
  bad "mixed product request should fail"
else
  ok "mixed/ambiguous PRODUCT request fail-closed"
fi

echo "== DEPLOY_MODE survives re-exec export list =="
grep -q 'export DEPLOY_MODE' "$DEPLOY_SH" && ok "re-exec exports DEPLOY_MODE" || bad "DEPLOY_MODE not exported on re-exec"
grep -q 'concurrency:' "$ROOT/.github/workflows/deploy-alibaba-sas.yml" && ok "workflow concurrency present" || bad "missing concurrency"
grep -q 'group: deploy-alibaba-sas' "$ROOT/.github/workflows/deploy-alibaba-sas.yml" && ok "single deploy group" || bad "missing group"
grep -q "DEPLOY_MODE='\${DEPLOY_MODE}'" "$ROOT/.github/workflows/deploy-alibaba-sas.yml" \
  || grep -q 'DEPLOY_MODE=' "$ROOT/.github/workflows/deploy-alibaba-sas.yml" && ok "workflow passes DEPLOY_MODE" || bad "workflow missing DEPLOY_MODE"

echo "== PLATFORM negative markers (abort conditions present) =="
for msg in \
  'did not stop or release WriterLock' \
  'dead_letter_queue grew during startup' \
  'cursor inconsistency: MAX(processed_blocks)' \
  'expected active_writer_locks=1'
 do
  grep -Fq "$msg" "$DEPLOY_SH" && ok "PLATFORM aborts on: $msg" || bad "missing abort: $msg"
done

echo "== PRODUCT negative markers =="
for msg in \
  'indexer paths changed' \
  'effective indexer runtime fingerprint changed' \
  'indexer PID changed' \
  'WriterLock session pid changed' \
  'DLQ grew' \
  'cursor did not advance'
 do
  grep -Fq "$msg" "$DEPLOY_SH" && ok "PRODUCT aborts on: $msg" || bad "missing abort: $msg"
done

echo "== PRODUCT must not invoke indexer systemctl mutations =="
PRODUCT_BODY="$(awk '/^deploy_product\(\)/{g=1} g{print} g && /^\}$/{exit}' "$DEPLOY_SH")"
if grep -E 'systemctl (stop|start|restart|reload)[[:space:]]+polkaudit-indexer' <<<"$PRODUCT_BODY" >/dev/null; then
  bad "PRODUCT attempts indexer systemctl mutation"
else
  ok "PRODUCT has no indexer restart/stop"
fi
if grep -E 'alembic upgrade' <<<"$PRODUCT_BODY" >/dev/null; then
  bad "PRODUCT runs alembic"
else
  ok "PRODUCT has no alembic"
fi

echo "== shared-checkout fingerprint covers deps + env + unit =="
FP_FN="$(awk '/^fingerprint_indexer_runtime\(\)/{g=1} g{print} g && /^\}$/{exit}' "$DEPLOY_SH")"
for tok in 'apps/indexer' 'requirements.txt' 'polkaudit-indexer.service' 'indexer.env'; do
  grep -Fq "$tok" <<<"$FP_FN" && ok "fingerprint includes $tok" || bad "fingerprint missing $tok"
done

echo "== bootstrap: re-exec after git sync preserves mode =="
# Ensure order: require_deploy_mode before cd; git_sync before re-exec; case after re-exec
REQ_LINE=$(grep -n '^require_deploy_mode$' "$DEPLOY_SH" | head -1 | cut -d: -f1)
CD_LINE=$(grep -n '^cd "\$INSTALL_DIR"$' "$DEPLOY_SH" | head -1 | cut -d: -f1)
REEXEC_LINE=$(grep -n 'exec bash "\$INSTALL_DIR/deploy/alibaba/remote-deploy.sh"' "$DEPLOY_SH" | head -1 | cut -d: -f1)
CASE_LINE=$(grep -n 'case "\$DEPLOY_MODE" in' "$DEPLOY_SH" | tail -1 | cut -d: -f1)
if (( REQ_LINE < CD_LINE && REEXEC_LINE < CASE_LINE )); then
  ok "bootstrap ordering require→cd→reexec→dispatch"
else
  bad "bootstrap ordering incorrect ($REQ_LINE/$CD_LINE/$REEXEC_LINE/$CASE_LINE)"
fi

# Simulate old-script handoff: env DEPLOY_MODE set, script exports on re-exec
grep -q 'POLKAUDIT_REMOTE_DEPLOY_REEXEC' "$DEPLOY_SH" && ok "re-exec gate present" || bad "missing re-exec"

exit "$fail"
