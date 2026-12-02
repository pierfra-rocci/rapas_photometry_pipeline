#!/usr/bin/env bash
# Install the RAPAS batch API and queue worker as systemd services.
#
# The units are the checked-in files next to this script; this script only
# rewrites their project path, run-as account and API bind address, then
# enables them. It is idempotent: re-running it updates the unit files and
# leaves an existing environment file alone (it may hold an SMTP password).
#
#   sudo ./deploy/install-systemd.sh
#   sudo ./deploy/install-systemd.sh --project-dir /srv/rpp --api-port 8080
#   sudo ./deploy/install-systemd.sh --dry-run          # print, change nothing
#
# See deploy/README.md for the manual equivalent and the environment variables.

set -euo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -P "$SCRIPT_DIR/.." && pwd)"

PROJECT_DIR="$REPO_ROOT"
RUN_USER=""
RUN_GROUP=""
PYTHON=""
API_HOST="127.0.0.1"
API_PORT="8000"
UNITS="both"
START=1
DRY_RUN=0
UNIT_DIR="/etc/systemd/system"
ENV_DIR="/etc/rpp"

usage() {
    cat <<'EOF'
Usage: install-systemd.sh [options]

Options:
  --project-dir DIR   Project checkout the units run from (default: this repo)
  --user NAME         Account the services run as (default: owner of the checkout)
  --group NAME        Group for the services (default: the account's primary group)
  --python PATH       Interpreter for both units (default: <project>/.venv/bin/python)
  --api-host ADDR     API bind address (default: 127.0.0.1)
  --api-port PORT     API port (default: 8000)
  --units WHICH       both | worker | api (default: both)
  --no-start          Install and enable, but do not start now
  --dry-run           Print the rendered units and the planned changes, then exit
  -h, --help          Show this help

Environment files are installed once, as /etc/rpp/rpp-{api,worker}.env, from
deploy/rpp-{api,worker}.env.example. An existing file is never overwritten.
EOF
}

die() {
    printf 'error: %s\n' "$1" >&2
    exit 1
}

info() {
    printf '%s\n' "$1"
}

need_value() {
    [ "$2" -ge 2 ] || die "$1 needs a value"
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --project-dir) need_value "$1" "$#"; PROJECT_DIR="$2"; shift 2 ;;
        --user)        need_value "$1" "$#"; RUN_USER="$2"; shift 2 ;;
        --group)       need_value "$1" "$#"; RUN_GROUP="$2"; shift 2 ;;
        --python)      need_value "$1" "$#"; PYTHON="$2"; shift 2 ;;
        --api-host)    need_value "$1" "$#"; API_HOST="$2"; shift 2 ;;
        --api-port)    need_value "$1" "$#"; API_PORT="$2"; shift 2 ;;
        --units)       need_value "$1" "$#"; UNITS="$2"; shift 2 ;;
        --no-start)    START=0; shift ;;
        --dry-run)     DRY_RUN=1; shift ;;
        -h|--help)     usage; exit 0 ;;
        *)             die "unknown option: $1 (try --help)" ;;
    esac
done

case "$UNITS" in
    both)   WANT_WORKER=1; WANT_API=1 ;;
    worker) WANT_WORKER=1; WANT_API=0 ;;
    api)    WANT_WORKER=0; WANT_API=1 ;;
    *)      die "--units must be both, worker or api" ;;
esac

case "$API_PORT" in
    ''|*[!0-9]*) die "--api-port must be a number" ;;
esac

[ -n "$API_HOST" ] || die "--api-host must not be empty"
[ -d "$PROJECT_DIR" ] || die "no such project directory: $PROJECT_DIR"
PROJECT_DIR="$(cd -P "$PROJECT_DIR" && pwd)"

if [ "$DRY_RUN" -eq 0 ] && [ "$(id -u)" -ne 0 ]; then
    die "run as root (sudo $0 ...) or use --dry-run"
fi

# --- Preconditions ----------------------------------------------------------

for required in api/main.py scripts/run_worker.py; do
    [ -f "$PROJECT_DIR/$required" ] || die "$PROJECT_DIR does not look like the RPP checkout (missing $required)"
done

if [ -z "$PYTHON" ]; then
    PYTHON="$PROJECT_DIR/.venv/bin/python"
fi
[ -x "$PYTHON" ] || die "interpreter not found or not executable: $PYTHON (create the venv or pass --python)"

if [ -z "$RUN_USER" ]; then
    RUN_USER="$(stat -c '%U' "$PROJECT_DIR" 2>/dev/null || true)"
    [ -n "$RUN_USER" ] || die "cannot determine the owner of $PROJECT_DIR; pass --user"
fi
id "$RUN_USER" >/dev/null 2>&1 || die "no such account: $RUN_USER"
if [ -z "$RUN_GROUP" ]; then
    RUN_GROUP="$(id -gn "$RUN_USER" 2>/dev/null || true)"
    [ -n "$RUN_GROUP" ] || die "cannot determine the primary group of $RUN_USER; pass --group"
fi
[ "$(id -u "$RUN_USER")" -ne 0 ] || info "warning: running the services as root is not recommended"

if [ "$WANT_API" -eq 1 ]; then
    "$PYTHON" -c 'import uvicorn' 2>/dev/null \
        || die "$PYTHON cannot import uvicorn; the API unit would crash-loop"
fi
"$PYTHON" -c 'import sqlalchemy' 2>/dev/null \
    || die "$PYTHON cannot import sqlalchemy; the units would crash-loop"

# --- Rendering --------------------------------------------------------------

escape_sed() {
    printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'
}

render_unit() {
    local source="$1" target="$2"
    sed \
        -e "s|/opt/rpp|$(escape_sed "$PROJECT_DIR")|g" \
        -e "s|^User=.*|User=$RUN_USER|" \
        -e "s|^Group=.*|Group=$RUN_GROUP|" \
        -e "s|^ExecStart=[^ ]*|ExecStart=$(escape_sed "$PYTHON")|" \
        -e "s|--host 127.0.0.1 --port 8000|--host $API_HOST --port $API_PORT|" \
        "$source" > "$target"
    # The templates are edited by hand; catch a stale path instead of installing
    # a unit that points at a directory somebody else owns.
    if [ "$PROJECT_DIR" != "/opt/rpp" ] && command grep -q '/opt/rpp' "$target"; then
        die "$(basename "$source") still references /opt/rpp after rendering"
    fi
}

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

render_unit "$SCRIPT_DIR/rpp-worker.service" "$TMP_DIR/rpp-worker.service"
render_unit "$SCRIPT_DIR/rpp-api.service" "$TMP_DIR/rpp-api.service"

if [ "$DRY_RUN" -eq 1 ]; then
    info "project:  $PROJECT_DIR"
    info "account:  $RUN_USER:$RUN_GROUP"
    info "python:   $PYTHON"
    info "units:    $UNIT_DIR, env files: $ENV_DIR"
    if [ "$WANT_WORKER" -eq 1 ]; then
        info ""
        info "--- rpp-worker.service ---"
        cat "$TMP_DIR/rpp-worker.service"
    fi
    if [ "$WANT_API" -eq 1 ]; then
        info ""
        info "api bind: $API_HOST:$API_PORT"
        info "--- rpp-api.service ---"
        cat "$TMP_DIR/rpp-api.service"
    fi
    info ""
    info "dry run: nothing was written"
    exit 0
fi

# --- Install ----------------------------------------------------------------

install_unit() {
    local name="$1"
    install -m 0644 -o root -g root "$TMP_DIR/$name" "$UNIT_DIR/$name"
    info "installed $UNIT_DIR/$name"
}

install_env() {
    local name="$1" example="$SCRIPT_DIR/$1.env.example"
    [ -f "$example" ] || return 0
    if [ -e "$ENV_DIR/$name.env" ]; then
        info "kept $ENV_DIR/$name.env (already present)"
    else
        install -d -m 0750 "$ENV_DIR"
        install -m 0640 -o root -g "$RUN_GROUP" "$example" "$ENV_DIR/$name.env"
        info "created $ENV_DIR/$name.env from $(basename "$example")"
    fi
}

install -d -m 0755 "$UNIT_DIR"
[ -d "$ENV_DIR" ] || install -d -m 0750 "$ENV_DIR"

if [ "$WANT_WORKER" -eq 1 ]; then
    install_unit rpp-worker.service
    install_env rpp-worker
fi
if [ "$WANT_API" -eq 1 ]; then
    install_unit rpp-api.service
    install_env rpp-api
fi

# --- Queue schema preflight -------------------------------------------------
# A database that predates the batch feature keeps its old analysis_jobs
# columns: create_all() adds missing tables, never missing columns.

DB_PATH="$(command grep -h '^RPP_DB_PATH=' "$ENV_DIR/rpp-api.env" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
[ -n "${DB_PATH:-}" ] || DB_PATH="$PROJECT_DIR/users.db"
DB_PATH="${DB_PATH%\"}"; DB_PATH="${DB_PATH#\"}"

if [ -f "$DB_PATH" ]; then
    schema_state="$("$PYTHON" - "$DB_PATH" <<'PY'
import sqlite3
import sys

con = sqlite3.connect(sys.argv[1])
names = {row[0] for row in con.execute(
    "SELECT name FROM sqlite_master WHERE type = 'table'"
)}
if "analysis_jobs" not in names:
    print("fresh")
else:
    columns = {row[1] for row in con.execute("PRAGMA table_info(analysis_jobs)")}
    print("ready" if "batch_id" in columns else "legacy")
PY
)"
    case "$schema_state" in
        ready)  info "queue schema in $DB_PATH already has the batch columns" ;;
        legacy) info ""
                info "! $DB_PATH predates the batch schema. Run the migration first:"
                info "    sudo -u $RUN_USER $PYTHON $PROJECT_DIR/scripts/migrate_batch_jobs.py --db-path $DB_PATH"
                info "" ;;
        *)      info "no queue tables in $DB_PATH yet; the API creates them on start" ;;
    esac
else
    info "no database at $DB_PATH yet; the API creates the schema on first start"
fi

# --- Activate ---------------------------------------------------------------

command -v systemctl >/dev/null 2>&1 || die "systemctl not found; install the units by hand (see deploy/README.md)"

systemctl daemon-reload
info "reloaded systemd"

services=""
if [ "$WANT_WORKER" -eq 1 ]; then
    services="rpp-worker"
fi
if [ "$WANT_API" -eq 1 ]; then
    services="${services:+$services }rpp-api"
fi

# shellcheck disable=SC2086 - word splitting is the point here
systemctl enable $services

if [ "$START" -eq 1 ]; then
    # shellcheck disable=SC2086
    systemctl restart $services
    sleep 1
    # shellcheck disable=SC2086
    systemctl --no-pager --lines=0 status $services
else
    info "not started (--no-start); start with: systemctl start $services"
fi

info ""
info "logs:  journalctl -u ${services// / -u } -f"
info "env:   $ENV_DIR/rpp-api.env, $ENV_DIR/rpp-worker.env"
