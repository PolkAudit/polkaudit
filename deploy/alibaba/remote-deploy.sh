#!/usr/bin/env bash
# Idempotent deploy ON the SAS host (GitHub Actions SSHs here after uploading Next builds).
# Assumes setup-sas.sh already ran once.
# SSH login is often root on Alibaba SAS; app processes run as RUN_USER (polkaudit).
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

cd "$INSTALL_DIR"

# Root SSH + polkaudit-owned tree
git config --global --add safe.directory "$INSTALL_DIR" 2>/dev/null || true
as_user "git config --global --add safe.directory '$INSTALL_DIR'" 2>/dev/null || true

echo "== git sync ($BRANCH) as $RUN_USER =="
as_user "
  cd '$INSTALL_DIR'
  git fetch --prune origin
  git checkout '$BRANCH'
  git reset --hard origin/${BRANCH}
"

# After reset, this script file may be a new inode. Re-exec once so new steps
# (e.g. pre-migration indexer stop) run — bash keeps the pre-reset FD otherwise.
if [[ -z "${POLKAUDIT_REMOTE_DEPLOY_REEXEC:-}" ]]; then
  export POLKAUDIT_REMOTE_DEPLOY_REEXEC=1
  export INSTALL_DIR BRANCH ARTIFACT_DIR RUN_USER ENV_DIR SYSTEMD_DIR
  export STOP_WAIT_SECONDS HEALTH_RETRY_COUNT HEALTH_RETRY_DELAY
  export BACKEND_HEALTH_URL INDEXER_HEALTH_URL FRONTEND_HEALTH_URL CONSOLE_HEALTH_URL HTTPS_HEALTH_URL
  echo "== re-exec remote-deploy.sh @ $(git -C "$INSTALL_DIR" rev-parse --short HEAD) =="
  exec bash "$INSTALL_DIR/deploy/alibaba/remote-deploy.sh"
fi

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
install_next_app frontend
install_next_app console
# Landing stays on Vercel — do not install/start on SAS

echo "== refresh systemd units =="
for unit in indexer backend frontend console; do
  src="$INSTALL_DIR/deploy/alibaba/polkaudit-${unit}.service"
  if [[ -f "$src" ]]; then
    as_root "sed 's/User=polkaudit/User=${RUN_USER}/; s/Group=polkaudit/Group=${RUN_USER}/; s/User=ubuntu/User=${RUN_USER}/; s/Group=ubuntu/Group=${RUN_USER}/' '$src' > '${SYSTEMD_DIR}/polkaudit-${unit}.service'"
  fi
done

# Nginx + HTTPS: base proxy config, then always reattach Let's Encrypt (Chrome requires HTTPS).
NGINX_CONFIGURED=0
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
# Backend can take a few seconds after systemctl restart; retry so CI is not flaky.
backend_ok=0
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
indexer_ok=0
last_idx_reason="not checked"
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
      # Immediate failure — do not mask active startup failures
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

# Critical services MUST be active (never suppress with || true).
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

echo "Deploy OK @ $(git -C "$INSTALL_DIR" rev-parse --short HEAD) (landing = Vercel; console on SAS)"
