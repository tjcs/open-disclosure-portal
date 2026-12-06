#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PG_BIN="/opt/homebrew/opt/postgresql@18/bin"
PGDATA="${REPO_ROOT}/.pgdata"
PGLOG="${PGDATA}/postgres.log"
PGPORT="${PGPORT:-55432}"
PGHOST="127.0.0.1"
DB_NAME="open_disclosure_portal"
ADMIN_USER="odp_admin"
ADMIN_PASS="odp_admin_dev"
PORTAL_USER="odp_portal_ro"
PORTAL_PASS="odp_portal_ro_dev"

if [[ ! -x "${PG_BIN}/postgres" ]]; then
  echo "Error: Homebrew PostgreSQL 18 not found at ${PG_BIN}" >&2
  exit 1
fi

export PATH="${PG_BIN}:${PATH}"
export PGPASSWORD="${ADMIN_PASS}"

cmd_init() {
  if [[ -f "${PGDATA}/PG_VERSION" ]]; then
    echo "Postgres cluster already initialized at ${PGDATA}"
    return 0
  fi
  mkdir -p "${PGDATA}"
  "${PG_BIN}/initdb" \
    -D "${PGDATA}" \
    -U "${ADMIN_USER}" \
    --encoding=UTF8 \
    --locale=en_US.UTF-8 \
    --auth=scram-sha-256 \
    --pwfile=<(printf '%s\n' "${ADMIN_PASS}")

  {
    echo "port = ${PGPORT}"
    echo "listen_addresses = '127.0.0.1'"
    echo "unix_socket_directories = '${PGDATA}'"
    echo "max_connections = 100"
    echo "shared_buffers = 256MB"
    echo "log_timezone = 'UTC'"
    echo "timezone = 'UTC'"
  } >> "${PGDATA}/postgresql.conf"

  echo "Initialized PostgreSQL 18 cluster at ${PGDATA} on port ${PGPORT}"
}

cmd_ensure_db_and_roles() {
  "${PG_BIN}/psql" -h "${PGHOST}" -p "${PGPORT}" -U "${ADMIN_USER}" -d postgres -v ON_ERROR_STOP=1 <<SQL
DO \$\$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${PORTAL_USER}') THEN
    CREATE ROLE ${PORTAL_USER} LOGIN PASSWORD '${PORTAL_PASS}';
  END IF;
END
\$\$;
ALTER ROLE ${PORTAL_USER} SET search_path = public;
SQL

  if ! "${PG_BIN}/psql" -h "${PGHOST}" -p "${PGPORT}" -U "${ADMIN_USER}" -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname='${DB_NAME}'" | grep -q 1; then
    "${PG_BIN}/createdb" -h "${PGHOST}" -p "${PGPORT}" -U "${ADMIN_USER}" -O "${ADMIN_USER}" "${DB_NAME}"
    echo "Created database ${DB_NAME}"
  fi
}

cmd_start() {
  if [[ ! -f "${PGDATA}/PG_VERSION" ]]; then
    cmd_init
  fi
  if "${PG_BIN}/pg_ctl" -D "${PGDATA}" status >/dev/null 2>&1; then
    echo "PostgreSQL 18 already running on ${PGHOST}:${PGPORT}"
  else
    "${PG_BIN}/pg_ctl" -D "${PGDATA}" -l "${PGLOG}" -o "-p ${PGPORT} -k ${PGDATA}" -w start
  fi
  cmd_ensure_db_and_roles
}

cmd_stop() {
  if [[ ! -f "${PGDATA}/PG_VERSION" ]]; then
    echo "No Postgres cluster at ${PGDATA}"
    return 0
  fi
  if "${PG_BIN}/pg_ctl" -D "${PGDATA}" status >/dev/null 2>&1; then
    "${PG_BIN}/pg_ctl" -D "${PGDATA}" -w stop
  else
    echo "PostgreSQL 18 is not running"
  fi
}

cmd_status() {
  if [[ ! -f "${PGDATA}/PG_VERSION" ]]; then
    echo "Not initialized (${PGDATA})"
    return 1
  fi
  "${PG_BIN}/pg_ctl" -D "${PGDATA}" status
  "${PG_BIN}/pg_isready" -h "${PGHOST}" -p "${PGPORT}" -U "${ADMIN_USER}"
}

cmd_reset() {
  cmd_stop || true
  rm -rf "${PGDATA}"
  cmd_start
}

cmd_psql() {
  shift
  exec "${PG_BIN}/psql" -h "${PGHOST}" -p "${PGPORT}" -U "${ADMIN_USER}" -d "${DB_NAME}" "$@"
}

usage() {
  echo "Usage: $0 {init|start|stop|status|reset|psql [args...]}" >&2
  exit 2
}

case "${1:-}" in
  init) cmd_init ;;
  start) cmd_start ;;
  stop) cmd_stop ;;
  status) cmd_status ;;
  reset) cmd_reset ;;
  psql) cmd_psql "$@" ;;
  *) usage ;;
esac
