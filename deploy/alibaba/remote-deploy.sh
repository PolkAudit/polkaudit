#!/usr/bin/env bash
# Idempotent deploy ON the SAS host (GitHub Actions SSHs here after uploading Next builds).
# Assumes setup-sas.sh already ran once.
# SSH login is often root on Alibaba SAS; app processes run as RUN_USER (polkaudit).
#
# Design A (additive on 1887bbb hardened baseline sha256 74d5d781…):
#   DEPLOY_MODE=platform|product is REQUIRED (fail closed if unset/invalid).
#   platform — functionally equivalent to the hardened 1887bbb procedure
#   product  — product services only; never stop/restart indexer; never alembic
set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-/opt/polkaudit}"
BRANCH="${BRANCH:-main}"
ARTIFACT_DIR="${ARTIFACT_DIR:-/tmp/polkaudit-artifacts}"
ENV_DIR="${ENV_DIR:-/etc/polkaudit}"
SYSTEMD_DIR="${SYSTEMD_DIR:-/etc/systemd/system}"
STOP_WAIT_SECONDS="${STOP_WAIT_SECONDS:-30}"
HEALTH_RETRY_COUNT="${HEALTH_RETRY_COUNT:-10}"
HEALTH_RETRY_DELAY="${HEALTH_RETRY_DELAY:-2}"
BACKEND_HEALTH_URL="${BACKEND_HEALTH_URL:-http://127.0.0.1:8080/health}"
INDEXER_HEALTH_URL="${INDEXER_HEALTH_URL:-http://127.0.0.1:8001/health}"
FRONTEND_HEALTH_URL="${FRONTEND_HEALTH_URL:-http://127.0.0.1:3000/}"
CONSOLE_HEALTH_URL="${CONSOLE_HEALTH_URL:-http://127.0.0.1:3001/}"
HTTPS_HEALTH_URL="${HTTPS_HEALTH_URL:-https://127.0.0.1/}"
DEPLOY_MODE="${DEPLOY_MODE:-}"
TARGET_SHA="${TARGET_SHA:-}"
CLASSIFICATION_JSON="${CLASSIFICATION_JSON:-}"
AUDIT_DIR="${AUDIT_DIR:-/var/log/polkaudit-deploy}"

# Exclusive indexer WriterLock (0x504F4C4B41554449 = "POLKAUDI")
INDEXER_WRITER_LOCK_KEY=5786927932296741961
INDEXER_WRITER_LOCK_CLASSID=1347374155
INDEXER_WRITER_LOCK_OBJID=1096107081

# Prefer dedicated app user (Alibaba SAS is often root-only SSH)
if [[ -z "${RUN_USER:-}" ]]; then
  if id polkaudit &>/dev/null; then
    RUN_USER=polkaudit
  elif id ubuntu &>/dev/null; then
    RUN_USER=ubuntu
  else
    RUN_USER=root
  fi
fi
if [[ "$RUN_USER" == "root" ]]; then
  echo "WARNING: RUN_USER=root — prefer creating user polkaudit via setup-sas.sh"
fi

as_user() {
  if [[ "$(id -un)" == "$RUN_USER" ]]; then
    bash -c "$1"
  elif [[ "$(id -u)" -eq 0 ]]; then
    sudo -u "$RUN_USER" bash -c "$1"
  else
    sudo -u "$RUN_USER" bash -c "$1"
  fi
}

as_root() {
  if [[ "$(id -u)" -eq 0 ]]; then
    bash -c "$1"
  else
    sudo bash -c "$1"
  fi
}

die() { echo "ERROR: $*" >&2; exit 1; }

require_deploy_mode() {
  case "${DEPLOY_MODE}" in
    product|platform) ;;
    *)
      die "DEPLOY_MODE must be 'product' or 'platform' (got '${DEPLOY_MODE:-<empty>}'). Fail closed — refusing deploy."
      ;;
  esac
}

# Read psql-compatible DATABASE_URL without printing secrets.
resolve_psql_url() {
  local env_file=""
  if [[ -f "$ENV_DIR/indexer.env" ]]; then
    env_file="$ENV_DIR/indexer.env"
  elif [[ -f "$ENV_DIR/backend.env" ]]; then
    env_file="$ENV_DIR/backend.env"
  else
    echo "ERROR: neither $ENV_DIR/indexer.env nor $ENV_DIR/backend.env exists" >&2
    return 1
  fi

  local raw_url
  raw_url="$(grep -E '^DATABASE_URL=' "$env_file" | head -n 1 | cut -d= -f2- | tr -d '\r' | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//" -e 's/+asyncpg//')"
  if [[ -z "$raw_url" ]]; then
    echo "ERROR: DATABASE_URL not found in $env_file" >&2
    return 1
  fi
  printf '%s' "$raw_url"
}

query_writer_lock_count() {
  local psql_url="$1"
  PGOPTIONS='-c default_transaction_read_only=on' psql "$psql_url" -XAt -v ON_ERROR_STOP=1 -c "
    SELECT COUNT(*)
      FROM pg_locks
     WHERE locktype = 'advisory'
       AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
       AND objsubid = 1
       AND classid = ${INDEXER_WRITER_LOCK_CLASSID}
       AND objid = ${INDEXER_WRITER_LOCK_OBJID}
       AND ((classid::bigint << 32) | objid::bigint) = ${INDEXER_WRITER_LOCK_KEY};
  "
}

query_writer_lock_pid() {
  local psql_url="$1"
  PGOPTIONS='-c default_transaction_read_only=on' psql "$psql_url" -XAt -v ON_ERROR_STOP=1 -c "
    SELECT COALESCE(pid::text, '')
      FROM pg_locks
     WHERE locktype = 'advisory'
       AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
       AND objsubid = 1
       AND classid = ${INDEXER_WRITER_LOCK_CLASSID}
       AND objid = ${INDEXER_WRITER_LOCK_OBJID}
       AND ((classid::bigint << 32) | objid::bigint) = ${INDEXER_WRITER_LOCK_KEY}
       AND granted
     ORDER BY pid
     LIMIT 1;
  "
}

query_dlq_count() {
  local psql_url="$1"
  PGOPTIONS='-c default_transaction_read_only=on' psql "$psql_url" -XAt -v ON_ERROR_STOP=1 -c "
    SELECT CASE
             WHEN to_regclass('public.dead_letter_queue') IS NULL THEN 0
             ELSE (SELECT COUNT(*) FROM dead_letter_queue)
           END;
  "
}

query_cursor_state() {
  local psql_url="$1"
  PGOPTIONS='-c default_transaction_read_only=on' psql "$psql_url" -XAt -F '|' -v ON_ERROR_STOP=1 -c "
    SELECT
      CASE WHEN to_regclass('public.indexer_cursor') IS NULL THEN 0 ELSE 1 END,
      CASE WHEN to_regclass('public.indexer_cursor') IS NULL THEN 0
           ELSE (SELECT COUNT(*) FROM indexer_cursor WHERE id = 1) END,
      CASE WHEN to_regclass('public.indexer_cursor') IS NULL THEN -1
           ELSE COALESCE((SELECT range_start FROM indexer_cursor WHERE id = 1), -1) END,
      CASE WHEN to_regclass('public.indexer_cursor') IS NULL THEN -1
           ELSE COALESCE((SELECT contiguous_through FROM indexer_cursor WHERE id = 1), -1) END,
      CASE WHEN to_regclass('public.processed_blocks') IS NULL THEN -1
           ELSE COALESCE((SELECT MAX(block_number) FROM processed_blocks), -1) END;
  "
}

stop_indexer_before_migrations() {
  local psql_url="$1"
  echo "== stopping polkaudit-indexer before migrations =="

  if as_root "systemctl cat polkaudit-indexer >/dev/null 2>&1"; then
    as_root "systemctl stop polkaudit-indexer"
  else
    echo "INFO: polkaudit-indexer unit not yet installed; verifying no active writer lock"
  fi

  local i pid active_state sub_state lock_count
  for ((i = 1; i <= STOP_WAIT_SECONDS; i++)); do
    pid="0"
    active_state="inactive"
    sub_state="dead"
    if as_root "systemctl cat polkaudit-indexer >/dev/null 2>&1"; then
      pid="$(as_root "systemctl show polkaudit-indexer -p MainPID --value" | tr -d '[:space:]')"
      active_state="$(as_root "systemctl show polkaudit-indexer -p ActiveState --value" | tr -d '[:space:]')"
      sub_state="$(as_root "systemctl show polkaudit-indexer -p SubState --value" | tr -d '[:space:]')"
    fi
    lock_count="$(query_writer_lock_count "$psql_url" | tr -d '[:space:]')"

    if [[ "$pid" == "0" && "$active_state" != "active" && "$active_state" != "activating" && "$active_state" != "deactivating" && "$lock_count" == "0" ]]; then
      echo "Indexer stopped cleanly before migrations (MainPID=${pid}, ActiveState=${active_state}/${sub_state}, active_writer_locks=${lock_count})"
      return 0
    fi
    echo "Waiting for polkaudit-indexer stop + WriterLock release (${i}/${STOP_WAIT_SECONDS}s: MainPID=${pid}, state=${active_state}/${sub_state}, locks=${lock_count})…"
    sleep 1
  done

  echo "ERROR: polkaudit-indexer did not stop or release WriterLock (${INDEXER_WRITER_LOCK_KEY}) within ${STOP_WAIT_SECONDS}s — aborting before migrations" >&2
  as_root "systemctl --no-pager --full status polkaudit-indexer || true" >&2
  return 1
}

indexer_main_pid() {
  if as_root "systemctl cat polkaudit-indexer >/dev/null 2>&1"; then
    as_root "systemctl show polkaudit-indexer -p MainPID --value" | tr -d '[:space:]'
  else
    echo "0"
  fi
}

# Shared-checkout protection: effective indexer runtime fingerprint.
fingerprint_indexer_runtime() {
  local install="${1:-$INSTALL_DIR}"
  {
    echo "GIT_INDEXER_TREE"
    git -C "$install" ls-files -s -- apps/indexer 2>/dev/null || true
    echo "REQ"
    if [[ -f "$install/apps/indexer/requirements.txt" ]]; then
      sha256sum "$install/apps/indexer/requirements.txt"
    fi
    echo "UNIT_TEMPLATE"
    if [[ -f "$install/deploy/alibaba/polkaudit-indexer.service" ]]; then
      sha256sum "$install/deploy/alibaba/polkaudit-indexer.service"
    fi
    echo "HOST_UNIT"
    if [[ -f "${SYSTEMD_DIR}/polkaudit-indexer.service" ]]; then
      sha256sum "${SYSTEMD_DIR}/polkaudit-indexer.service"
    fi
    echo "INDEXER_ENV"
    if [[ -f "$ENV_DIR/indexer.env" ]]; then
      sha256sum "$ENV_DIR/indexer.env"
      grep -E '^[A-Z0-9_]+=' "$ENV_DIR/indexer.env" | cut -d= -f1 | sort
    fi
  } | sha256sum | awk '{print $1}'
}

install_next_app() {
  local name="$1"
  local tarball="$ARTIFACT_DIR/${name}.tar.gz"
  local dest="$INSTALL_DIR/apps/${name}/.next/standalone"
  if [[ -f "$tarball" ]]; then
    echo "Installing $name from $tarball"
    as_root "rm -rf '$dest'; mkdir -p '$dest'; tar -xzf '$tarball' -C '$dest'; chown -R '$RUN_USER:$RUN_USER' '$INSTALL_DIR/apps/${name}/.next'"
  else
    echo "No artifact for $name at $tarball — skipping UI update"
  fi
}

write_audit() {
  local phase="$1"
  as_root "mkdir -p '$AUDIT_DIR'" || true
  local ts file
  ts="$(date -u +%Y%m%dT%H%M%SZ)"
  file="$AUDIT_DIR/${ts}-${DEPLOY_MODE}-${phase}.log"
  {
    echo "phase=$phase"
    echo "utc=$ts"
    echo "deploy_mode=$DEPLOY_MODE"
    echo "branch=$BRANCH"
    echo "install_dir=$INSTALL_DIR"
    echo "git_head=$(git -C "$INSTALL_DIR" rev-parse HEAD 2>/dev/null || true)"
    echo "target_sha=${TARGET_SHA}"
    echo "indexer_pid=$(indexer_main_pid)"
    echo "classification_json=${CLASSIFICATION_JSON}"
    if [[ -n "$CLASSIFICATION_JSON" && -f "$CLASSIFICATION_JSON" ]]; then
      echo "---- classification ----"
      cat "$CLASSIFICATION_JSON"
    fi
  } | as_root "tee '$file' >/dev/null" || true
  echo "AUDIT $file"
}

git_sync() {
  echo "== git sync ($BRANCH) as $RUN_USER =="
  as_user "
    cd '$INSTALL_DIR'
    git fetch --prune origin
    git checkout '$BRANCH'
    git reset --hard origin/${BRANCH}
  "
  if [[ -n "$TARGET_SHA" ]]; then
    local head want
    head="$(git -C "$INSTALL_DIR" rev-parse HEAD)"
    want="$(git -C "$INSTALL_DIR" rev-parse --verify "${TARGET_SHA}^{commit}")"
    [[ "$head" == "$want" ]] || die "HEAD $head does not match TARGET_SHA $TARGET_SHA ($want)"
  fi
}

# ---------------------------------------------------------------------------
# PLATFORM — functionally equivalent to hardened 1887bbb post-sync body
# ---------------------------------------------------------------------------
deploy_platform() {
  echo "======== DEPLOY_MODE=platform (1887bbb-equivalent hardened path) ========"
  write_audit preflight

  local PSQL_URL DLQ_BEFORE
  PSQL_URL="$(resolve_psql_url)"
  stop_indexer_before_migrations "$PSQL_URL"
  DLQ_BEFORE="$(query_dlq_count "$PSQL_URL" | tr -d '[:space:]')"

  echo "== indexer deps =="
  as_user "
    cd '$INSTALL_DIR/apps/indexer'
    ./venv/bin/pip install -q -r requirements.txt
  "

  echo "== backend deps + migrations =="
  # Fail-closed: polkaudit-indexer is already stopped; if alembic fails, set -e exits
  # immediately and leaves polkaudit-indexer stopped.
  as_user "
    set -a
    source '$ENV_DIR/backend.env'
    set +a
    cd '$INSTALL_DIR/apps/backend'
    ./venv/bin/pip install -q -r requirements.txt
    ./venv/bin/alembic upgrade head
  "

  echo "== install Next.js standalone artifacts (if present) =="
  install_next_app frontend
  install_next_app console
  # Landing stays on Vercel — do not install/start on SAS

  echo "== refresh systemd units =="
  local unit src
  for unit in indexer backend frontend console; do
    src="$INSTALL_DIR/deploy/alibaba/polkaudit-${unit}.service"
    if [[ -f "$src" ]]; then
      as_root "sed 's/User=polkaudit/User=${RUN_USER}/; s/Group=polkaudit/Group=${RUN_USER}/; s/User=ubuntu/User=${RUN_USER}/; s/Group=ubuntu/Group=${RUN_USER}/' '$src' > '${SYSTEMD_DIR}/polkaudit-${unit}.service'"
    fi
  done

  # Nginx + HTTPS: base proxy config, then always reattach Let's Encrypt (Chrome requires HTTPS).
  local NGINX_CONFIGURED=0
  if [[ -f "$INSTALL_DIR/deploy/alibaba/nginx-polkaudit.conf" ]]; then
    NGINX_CONFIGURED=1
    as_root "
      set -e
      SITE=/etc/nginx/sites-available/polkaudit
      cp '$INSTALL_DIR/deploy/alibaba/nginx-polkaudit.conf' \"\$SITE\"
      ln -sfn \"\$SITE\" /etc/nginx/sites-enabled/polkaudit
      rm -f /etc/nginx/sites-enabled/default
      nginx -t

      if [[ -d /etc/letsencrypt/live/app.polkaudit.xyz ]]; then
        echo 'nginx: reinstalling TLS for app + api + console (if cert covers them)'
        certbot --nginx \
          -d app.polkaudit.xyz -d api.polkaudit.xyz -d console.polkaudit.xyz \
          --non-interactive --reinstall --redirect \
          --agree-tos --register-unsafely-without-email \
          || certbot --nginx \
            -d app.polkaudit.xyz -d api.polkaudit.xyz \
            --non-interactive --reinstall --redirect \
            --agree-tos --register-unsafely-without-email \
          || certbot install --cert-name app.polkaudit.xyz --nginx --non-interactive || true
      else
        echo 'WARNING: no certs in /etc/letsencrypt/live/app.polkaudit.xyz — run certbot once on the host'
      fi

      nginx -t && systemctl reload nginx
      ss -tlnp | grep -E ':443|:80' || true
    "
  fi

  as_root "
    systemctl daemon-reload
    systemctl enable polkaudit-backend polkaudit-indexer polkaudit-frontend polkaudit-console
    systemctl disable --now polkaudit-landing 2>/dev/null || true
    systemctl restart polkaudit-backend polkaudit-indexer
    if [[ -f '$INSTALL_DIR/apps/frontend/.next/standalone/server.js' ]]; then systemctl restart polkaudit-frontend; fi
    if [[ -f '$INSTALL_DIR/apps/console/.next/standalone/server.js' ]]; then systemctl restart polkaudit-console; fi
  "

  echo "== health checks =="
  local backend_ok=0 i body
  for ((i = 1; i <= HEALTH_RETRY_COUNT; i++)); do
    if body="$(curl -fsS --connect-timeout 2 "$BACKEND_HEALTH_URL" 2>/dev/null)"; then
      echo "backend_health: $body"
      backend_ok=1
      break
    fi
    echo "backend not ready (attempt ${i}/${HEALTH_RETRY_COUNT})…"
    sleep "$HEALTH_RETRY_DELAY"
  done
  if [[ "$backend_ok" -ne 1 ]]; then
    echo "ERROR: backend health check failed after ${HEALTH_RETRY_COUNT} retries" >&2
    as_root "systemctl --no-pager --full status polkaudit-backend || true" >&2
    as_root "journalctl -u polkaudit-backend -n 40 --no-pager || true" >&2
    exit 1
  fi

  # Indexer health, WriterLock acquisition, cursor consistency, and zero startup DLQ growth.
  local indexer_ok=0 last_idx_reason="not checked"
  local lock_count dlq_after has_cursor_tbl cursor_rows range_start contig_through max_pb idx_body
  for ((i = 1; i <= HEALTH_RETRY_COUNT; i++)); do
    if ! as_root "systemctl is-active --quiet polkaudit-indexer"; then
      last_idx_reason="polkaudit-indexer systemd unit is not active"
    elif ! idx_body="$(curl -fsS --connect-timeout 2 "$INDEXER_HEALTH_URL" 2>/dev/null)"; then
      last_idx_reason="indexer health endpoint unreachable ($INDEXER_HEALTH_URL)"
    elif [[ "$idx_body" != *'"healthy"'* ]]; then
      last_idx_reason="indexer health endpoint reported non-healthy payload: $idx_body"
    else
      lock_count="$(query_writer_lock_count "$PSQL_URL" | tr -d '[:space:]')"
      dlq_after="$(query_dlq_count "$PSQL_URL" | tr -d '[:space:]')"
      IFS='|' read -r has_cursor_tbl cursor_rows range_start contig_through max_pb < <(query_cursor_state "$PSQL_URL")

      if [[ "$lock_count" != "1" ]]; then
        last_idx_reason="expected active_writer_locks=1 for key ${INDEXER_WRITER_LOCK_KEY}, got ${lock_count}"
      elif (( dlq_after > DLQ_BEFORE )); then
        last_idx_reason="dead_letter_queue grew during startup (${DLQ_BEFORE} -> ${dlq_after})"
        break
      elif [[ "$has_cursor_tbl" == "1" && "$cursor_rows" == "1" && "$max_pb" != "-1" && "$max_pb" != "$contig_through" ]]; then
        last_idx_reason="cursor inconsistency: MAX(processed_blocks)=${max_pb} != contiguous_through=${contig_through}"
        break
      elif [[ "$has_cursor_tbl" == "1" && "$cursor_rows" == "0" && "$max_pb" != "-1" ]]; then
        last_idx_reason="cursor missing while processed_blocks is non-empty (max=${max_pb})"
      else
        echo "indexer_health: $idx_body"
        echo "indexer_verify: active_writer_locks=${lock_count} range_start=${range_start} contiguous_through=${contig_through} max_pb=${max_pb} dlq=${dlq_after} (delta=$((dlq_after - DLQ_BEFORE)))"
        indexer_ok=1
        break
      fi
    fi
    echo "indexer not ready (attempt ${i}/${HEALTH_RETRY_COUNT}: ${last_idx_reason})…"
    sleep "$HEALTH_RETRY_DELAY"
  done

  if [[ "$indexer_ok" -ne 1 ]]; then
    echo "ERROR: indexer post-restart verification failed: ${last_idx_reason}" >&2
    as_root "systemctl --no-pager --full status polkaudit-indexer || true" >&2
    as_root "journalctl -u polkaudit-indexer -n 40 --no-pager || true" >&2
    exit 1
  fi

  curl -fsS -o /dev/null -w "frontend:%{http_code}\n" "$FRONTEND_HEALTH_URL" || echo "frontend: not up yet"
  curl -fsS -o /dev/null -w "console:%{http_code}\n" "$CONSOLE_HEALTH_URL" || echo "console: not up yet"
  curl -fsS -o /dev/null -w "https_app:%{http_code}\n" --connect-timeout 5 "$HTTPS_HEALTH_URL" -H "Host: app.polkaudit.xyz" -k \
    || echo "https_app: not listening (certbot may need first-time run)"

  as_root "systemctl is-active --quiet polkaudit-backend"
  as_root "systemctl is-active --quiet polkaudit-indexer"
  if [[ -f "$INSTALL_DIR/apps/frontend/.next/standalone/server.js" ]]; then
    as_root "systemctl is-active --quiet polkaudit-frontend"
  fi
  if [[ -f "$INSTALL_DIR/apps/console/.next/standalone/server.js" ]]; then
    as_root "systemctl is-active --quiet polkaudit-console"
  fi
  if [[ "$NGINX_CONFIGURED" -eq 1 ]]; then
    as_root "systemctl is-active --quiet nginx"
  fi

  write_audit post
  echo "PLATFORM deploy OK @ $(git -C "$INSTALL_DIR" rev-parse --short HEAD) (landing = Vercel; console on SAS)"
}

# ---------------------------------------------------------------------------
# PRODUCT — product services only; shared-checkout fail-closed isolation
# ---------------------------------------------------------------------------
deploy_product() {
  echo "======== DEPLOY_MODE=product ========"
  local PSQL_URL
  PSQL_URL="$(resolve_psql_url)"

  if [[ -z "${PRODUCT_INDEXER_PID_BEFORE:-}" ]]; then
    PRODUCT_INDEXER_PID_BEFORE="$(indexer_main_pid)"
    export PRODUCT_INDEXER_PID_BEFORE
  fi
  if [[ -z "${PRODUCT_PRE_SYNC_SHA:-}" ]]; then
    PRODUCT_PRE_SYNC_SHA="$(git -C "$INSTALL_DIR" rev-parse HEAD)"
    export PRODUCT_PRE_SYNC_SHA
  fi
  if [[ -z "${PRODUCT_INDEXER_FP_BEFORE:-}" ]]; then
    PRODUCT_INDEXER_FP_BEFORE="$(fingerprint_indexer_runtime "$INSTALL_DIR")"
    export PRODUCT_INDEXER_FP_BEFORE
  fi
  if [[ -z "${PRODUCT_LOCK_PID_BEFORE:-}" ]]; then
    PRODUCT_LOCK_PID_BEFORE="$(query_writer_lock_pid "$PSQL_URL" | tr -d '[:space:]')"
    export PRODUCT_LOCK_PID_BEFORE
  fi
  if [[ -z "${PRODUCT_CONTIG_BEFORE:-}" ]]; then
    local _h _cr _rs _ct _mp
    IFS='|' read -r _h _cr _rs _ct _mp < <(query_cursor_state "$PSQL_URL")
    PRODUCT_CONTIG_BEFORE="${_ct}"
    PRODUCT_MAXPB_BEFORE="${_mp}"
    export PRODUCT_CONTIG_BEFORE PRODUCT_MAXPB_BEFORE
  fi
  if [[ -z "${PRODUCT_DLQ_BEFORE:-}" ]]; then
    PRODUCT_DLQ_BEFORE="$(query_dlq_count "$PSQL_URL" | tr -d '[:space:]')"
    export PRODUCT_DLQ_BEFORE
  fi

  [[ "$PRODUCT_INDEXER_PID_BEFORE" != "0" && -n "$PRODUCT_INDEXER_PID_BEFORE" ]] \
    || die "PRODUCT refused: polkaudit-indexer is not running"
  [[ "$(query_writer_lock_count "$PSQL_URL" | tr -d '[:space:]')" == "1" ]] \
    || die "PRODUCT refused: expected WriterLock held (count=1) before product deploy"

  echo "indexer_pid_before=$PRODUCT_INDEXER_PID_BEFORE"
  echo "writer_lock_pid_before=$PRODUCT_LOCK_PID_BEFORE"
  echo "pre_sync_sha=$PRODUCT_PRE_SYNC_SHA"
  echo "indexer_fp_before=$PRODUCT_INDEXER_FP_BEFORE"
  write_audit preflight

  local head_sha indexer_diff fp_after
  head_sha="$(git -C "$INSTALL_DIR" rev-parse HEAD)"
  indexer_diff="$(git -C "$INSTALL_DIR" diff --name-only "$PRODUCT_PRE_SYNC_SHA" "$head_sha" -- apps/indexer || true)"
  if [[ -n "$indexer_diff" ]]; then
    die "PRODUCT isolation failure: indexer paths changed between $PRODUCT_PRE_SYNC_SHA and $head_sha: $indexer_diff"
  fi
  fp_after="$(fingerprint_indexer_runtime "$INSTALL_DIR")"
  [[ "$fp_after" == "$PRODUCT_INDEXER_FP_BEFORE" ]] \
    || die "PRODUCT isolation failure: effective indexer runtime fingerprint changed ($PRODUCT_INDEXER_FP_BEFORE → $fp_after). Independent indexer restart could load unapproved code/config."

  if [[ -n "$CLASSIFICATION_JSON" && -f "$CLASSIFICATION_JSON" ]]; then
    local mode
    mode="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("mode",""))' "$CLASSIFICATION_JSON" 2>/dev/null || true)"
    if [[ -n "$mode" && "$mode" != "product" ]]; then
      die "PRODUCT isolation failure: classification artifact mode=$mode (expected product)"
    fi
  fi

  echo "== PRODUCT: backend deps only (no alembic, no indexer pip, no unit/nginx refresh) =="
  as_user "
    set -a
    source '$ENV_DIR/backend.env'
    set +a
    cd '$INSTALL_DIR/apps/backend'
    ./venv/bin/pip install -q -r requirements.txt
  "

  echo "== PRODUCT: install UI artifacts (if present) =="
  install_next_app frontend
  install_next_app console

  echo "== PRODUCT: restart product services only =="
  as_root "
    systemctl restart polkaudit-backend
    if [[ -f '$INSTALL_DIR/apps/frontend/.next/standalone/server.js' ]]; then systemctl restart polkaudit-frontend; fi
    if [[ -f '$INSTALL_DIR/apps/console/.next/standalone/server.js' ]]; then systemctl restart polkaudit-console; fi
  "

  local pid_after lock_after lock_pid_after dlq_after
  pid_after="$(indexer_main_pid)"
  [[ "$pid_after" == "$PRODUCT_INDEXER_PID_BEFORE" ]] \
    || die "PRODUCT isolation failure: indexer PID changed ($PRODUCT_INDEXER_PID_BEFORE → $pid_after)"
  as_root "systemctl is-active --quiet polkaudit-indexer" \
    || die "PRODUCT isolation failure: indexer not active"

  lock_after="$(query_writer_lock_count "$PSQL_URL" | tr -d '[:space:]')"
  [[ "$lock_after" == "1" ]] || die "PRODUCT isolation failure: WriterLock count=$lock_after (expected 1)"
  lock_pid_after="$(query_writer_lock_pid "$PSQL_URL" | tr -d '[:space:]')"
  [[ "$lock_pid_after" == "$PRODUCT_LOCK_PID_BEFORE" ]] \
    || die "PRODUCT isolation failure: WriterLock session pid changed ($PRODUCT_LOCK_PID_BEFORE → $lock_pid_after)"

  dlq_after="$(query_dlq_count "$PSQL_URL" | tr -d '[:space:]')"
  (( dlq_after <= PRODUCT_DLQ_BEFORE )) \
    || die "PRODUCT isolation failure: DLQ grew (${PRODUCT_DLQ_BEFORE} -> ${dlq_after})"

  local advanced=0 i _h _cr _rs _ct _mp
  for ((i = 1; i <= HEALTH_RETRY_COUNT; i++)); do
    IFS='|' read -r _h _cr _rs _ct _mp < <(query_cursor_state "$PSQL_URL")
    if [[ "$_ct" != "-1" && "$PRODUCT_CONTIG_BEFORE" != "-1" ]] && (( _ct < PRODUCT_CONTIG_BEFORE )); then
      die "PRODUCT isolation failure: contiguous_through regressed (${PRODUCT_CONTIG_BEFORE} -> ${_ct})"
    fi
    if [[ "$_mp" != "-1" && "$PRODUCT_MAXPB_BEFORE" != "-1" ]] && (( _mp < PRODUCT_MAXPB_BEFORE )); then
      die "PRODUCT isolation failure: MAX(processed_blocks) regressed (${PRODUCT_MAXPB_BEFORE} -> ${_mp})"
    fi
    if [[ "$_ct" != "-1" && "$PRODUCT_CONTIG_BEFORE" != "-1" ]] && (( _ct > PRODUCT_CONTIG_BEFORE )); then
      advanced=1
      echo "cursor_advanced contiguous_through ${PRODUCT_CONTIG_BEFORE} -> ${_ct}"
      break
    fi
    if [[ "$_mp" != "-1" && "$PRODUCT_MAXPB_BEFORE" != "-1" ]] && (( _mp > PRODUCT_MAXPB_BEFORE )); then
      advanced=1
      echo "cursor_advanced max_pb ${PRODUCT_MAXPB_BEFORE} -> ${_mp}"
      break
    fi
    sleep "$HEALTH_RETRY_DELAY"
  done
  if [[ "$advanced" -ne 1 ]]; then
    die "PRODUCT isolation failure: cursor did not advance during observation (before contiguous_through=${PRODUCT_CONTIG_BEFORE} max_pb=${PRODUCT_MAXPB_BEFORE})"
  fi

  fp_after="$(fingerprint_indexer_runtime "$INSTALL_DIR")"
  [[ "$fp_after" == "$PRODUCT_INDEXER_FP_BEFORE" ]] \
    || die "PRODUCT isolation failure: indexer runtime fingerprint changed after product service restarts"

  local backend_ok=0 body
  for ((i = 1; i <= HEALTH_RETRY_COUNT; i++)); do
    if body="$(curl -fsS --connect-timeout 2 "$BACKEND_HEALTH_URL" 2>/dev/null)"; then
      echo "backend_health: $body"
      backend_ok=1
      break
    fi
    echo "backend not ready (attempt ${i}/${HEALTH_RETRY_COUNT})…"
    sleep "$HEALTH_RETRY_DELAY"
  done
  [[ "$backend_ok" -eq 1 ]] || die "PRODUCT: backend health check failed"

  curl -fsS -o /dev/null -w "frontend:%{http_code}\n" "$FRONTEND_HEALTH_URL" || echo "frontend: not up yet"
  curl -fsS -o /dev/null -w "console:%{http_code}\n" "$CONSOLE_HEALTH_URL" || echo "console: not up yet"

  as_root "systemctl is-active --quiet polkaudit-backend"
  as_root "systemctl is-active --quiet polkaudit-indexer"

  write_audit post
  echo "PRODUCT deploy OK @ $(git -C "$INSTALL_DIR" rev-parse --short HEAD) (indexer PID preserved=$pid_after)"
}

# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------
require_deploy_mode

cd "$INSTALL_DIR"

git config --global --add safe.directory "$INSTALL_DIR" 2>/dev/null || true
as_user "git config --global --add safe.directory '$INSTALL_DIR'" 2>/dev/null || true

# Capture PRODUCT isolation anchors BEFORE git sync (first pass only).
if [[ "$DEPLOY_MODE" == "product" && -z "${PRODUCT_PRE_SYNC_SHA:-}" ]]; then
  PRODUCT_PRE_SYNC_SHA="$(git -C "$INSTALL_DIR" rev-parse HEAD)"
  PRODUCT_INDEXER_FP_BEFORE="$(fingerprint_indexer_runtime "$INSTALL_DIR")"
  PRODUCT_INDEXER_PID_BEFORE="$(indexer_main_pid)"
  export PRODUCT_PRE_SYNC_SHA PRODUCT_INDEXER_FP_BEFORE PRODUCT_INDEXER_PID_BEFORE
fi

git_sync

# After reset, this script file may be a new inode. Re-exec once so new steps run.
if [[ -z "${POLKAUDIT_REMOTE_DEPLOY_REEXEC:-}" ]]; then
  export POLKAUDIT_REMOTE_DEPLOY_REEXEC=1
  export INSTALL_DIR BRANCH ARTIFACT_DIR RUN_USER ENV_DIR SYSTEMD_DIR
  export STOP_WAIT_SECONDS HEALTH_RETRY_COUNT HEALTH_RETRY_DELAY
  export BACKEND_HEALTH_URL INDEXER_HEALTH_URL FRONTEND_HEALTH_URL CONSOLE_HEALTH_URL HTTPS_HEALTH_URL
  export DEPLOY_MODE TARGET_SHA CLASSIFICATION_JSON AUDIT_DIR
  export PRODUCT_PRE_SYNC_SHA PRODUCT_INDEXER_FP_BEFORE PRODUCT_INDEXER_PID_BEFORE
  export PRODUCT_LOCK_PID_BEFORE PRODUCT_CONTIG_BEFORE PRODUCT_MAXPB_BEFORE PRODUCT_DLQ_BEFORE
  echo "== re-exec remote-deploy.sh @ $(git -C "$INSTALL_DIR" rev-parse --short HEAD) mode=$DEPLOY_MODE =="
  exec bash "$INSTALL_DIR/deploy/alibaba/remote-deploy.sh"
fi

case "$DEPLOY_MODE" in
  platform) deploy_platform ;;
  product) deploy_product ;;
esac
