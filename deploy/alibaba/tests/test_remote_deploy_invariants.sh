#!/usr/bin/env bash
# Static invariants for PRODUCT vs PLATFORM sections of remote-deploy.sh.
# Also verifies PLATFORM preserves hardened 1887bbb safety helpers.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DEPLOY_SH="$(cd "$SCRIPT_DIR/.." && pwd)/remote-deploy.sh"
BASELINE_SH="${BASELINE_SH:-}"

[[ -f "$DEPLOY_SH" ]] || { echo "missing $DEPLOY_SH"; exit 1; }

extract_fn() {
  local name="$1"
  awk -v fn="$name" '
    $0 ~ "^"fn"\\(\\)" {grab=1}
    grab {print}
    grab && /^\}$/ {exit}
  ' "$DEPLOY_SH"
}

PRODUCT_BODY="$(extract_fn deploy_product)"
PLATFORM_BODY="$(extract_fn deploy_platform)"

fail=0
assert_not_in_product() {
  local pat="$1"
  if grep -E "$pat" <<<"$PRODUCT_BODY" >/dev/null; then
    echo "FAIL: PRODUCT body matches forbidden pattern: $pat"
    fail=1
  else
    echo "OK: PRODUCT lacks /$pat/"
  fi
}

assert_in_platform() {
  local pat="$1"
  if grep -E "$pat" <<<"$PLATFORM_BODY" >/dev/null; then
    echo "OK: PLATFORM contains /$pat/"
  else
    echo "FAIL: PLATFORM missing required pattern: $pat"
    fail=1
  fi
}

assert_in_script() {
  local pat="$1"
  if grep -E "$pat" "$DEPLOY_SH" >/dev/null; then
    echo "OK: script contains /$pat/"
  else
    echo "FAIL: script missing /$pat/"
    fail=1
  fi
}

echo "== hardened helpers preserved from 1887bbb =="
for fn in resolve_psql_url query_writer_lock_count query_dlq_count query_cursor_state stop_indexer_before_migrations; do
  assert_in_script "^${fn}\\(\\)"
done
assert_in_script 'INDEXER_WRITER_LOCK_KEY=5786927932296741961'
assert_in_script 'STOP_WAIT_SECONDS'
assert_in_script 'INDEXER_HEALTH_URL'
assert_in_script 'dead_letter_queue grew during startup'
assert_in_script 'cursor inconsistency: MAX[(]processed_blocks[)]'
assert_in_script 'fingerprint_indexer_runtime'

echo "== PRODUCT must never touch indexer/alembic =="
assert_not_in_product 'alembic[[:space:]]+upgrade'
assert_not_in_product 'systemctl[[:space:]]+(stop|start|restart|reload)[[:space:]]+polkaudit-indexer'
assert_not_in_product "cd '\\\$INSTALL_DIR/apps/indexer'|cd \"\\\$INSTALL_DIR/apps/indexer\""
assert_not_in_product 'apps/indexer/venv'
assert_not_in_product 'daemon-reload'
assert_not_in_product 'nginx-polkaudit'
assert_not_in_product 'stop_indexer_before_migrations'

if grep -E 'diff --name-only.*apps/indexer' <<<"$PRODUCT_BODY" >/dev/null; then
  echo "OK: PRODUCT verifies apps/indexer git diff is empty"
else
  echo "FAIL: PRODUCT missing indexer tree isolation diff"
  fail=1
fi
if grep -E 'fingerprint_indexer_runtime' <<<"$PRODUCT_BODY" >/dev/null; then
  echo "OK: PRODUCT verifies indexer runtime fingerprint"
else
  echo "FAIL: PRODUCT missing runtime fingerprint check"
  fail=1
fi

echo "== PLATFORM must preserve migration safety =="
assert_in_platform 'stop_indexer_before_migrations'
assert_in_platform 'alembic upgrade head'
assert_in_platform 'systemctl restart polkaudit-backend polkaudit-indexer'
assert_in_platform 'query_writer_lock_count'
assert_in_platform 'dead_letter_queue grew during startup'
assert_in_platform 'cursor inconsistency'

echo "== script requires DEPLOY_MODE =="
grep -q "DEPLOY_MODE must be" "$DEPLOY_SH"
grep -q "require_deploy_mode" "$DEPLOY_SH"
grep -q 'export DEPLOY_MODE' "$DEPLOY_SH"

# indexer stop only in PLATFORM / stop_indexer helper (not PRODUCT)
STOP_LINES="$(grep -n 'systemctl stop polkaudit-indexer' "$DEPLOY_SH" || true)"
prod_line="$(grep -n '^deploy_product' "$DEPLOY_SH" | head -1 | cut -d: -f1)"
plat_line="$(grep -n '^deploy_platform' "$DEPLOY_SH" | head -1 | cut -d: -f1)"
while IFS= read -r line; do
  [[ -z "$line" ]] && continue
  lineno="${line%%:*}"
  if (( lineno >= prod_line && lineno < plat_line )); then
    # product appears after platform in current file — check not inside product body
    :
  fi
  if grep -n 'systemctl stop polkaudit-indexer' <<<"$PRODUCT_BODY" >/dev/null; then
    echo "FAIL: PRODUCT contains indexer stop"
    fail=1
  fi
done <<<"$STOP_LINES"
echo "OK: PRODUCT body has no indexer stop"

# Optional baseline marker comparison
if [[ -n "$BASELINE_SH" && -f "$BASELINE_SH" ]]; then
  echo "== baseline marker equivalence =="
  for marker in 'stop_indexer_before_migrations' 'query_writer_lock_count' 'query_dlq_count' 'query_cursor_state' 'INDEXER_WRITER_LOCK_KEY=5786927932296741961' 'dead_letter_queue grew during startup' 'cursor inconsistency: MAX(processed_blocks)'; do
    if grep -F "$marker" "$BASELINE_SH" >/dev/null && grep -F "$marker" "$DEPLOY_SH" >/dev/null; then
      echo "OK: preserved marker: $marker"
    else
      echo "FAIL: missing baseline marker: $marker"
      fail=1
    fi
  done
fi

exit "$fail"
