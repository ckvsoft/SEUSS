#!/bin/sh
# SEUSS Docker update (production installation).
#
# Usage (from the installation directory, i.e. the extracted repo root):
#   ./scripts/seuss_docker_update.sh [dev|main]
# Branch selection like the Venus installer: argument wins, then
# $SEUSS_BRANCH from the environment, then SEUSS_BRANCH from ./.env,
# then main (stable). Use dev only for test installs.
#
# What it does:
#   1. Backs up the live config + status into ./backups/<timestamp>/
#   2. Downloads the branch zip (dev|main) from GitHub
#   3. Copies the new code over the installation, preserving the
#      instance data directory (data/) untouched
#   4. Rebuilds/restarts via docker compose
#   5. Health-checks /api/battery on the configured host port
#
# Timer/cron friendly: if the downloaded tree matches the installed
# code, it exits 0 without backups, copying or rebuilding.
#
# No manual file copying for the user: config, state and logs are
# never moved by hand. Rollback: restore the timestamped backup
# from ./backups/ and re-checkout the previous code version.
set -eu

COMPOSE_FILE="docker-compose.yml"
DATA_DIR="data"
DEFAULT_PORT="5001"

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT="${SEUSS_UPDATE_ROOT:-$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)}"
cd "$ROOT"

# UI update requests (POST /api/update) drop this marker file; the
# watcher (scripts/seuss_update_watcher.sh on a 5-min timer/cron)
# picks it up and runs this script. Clear it once the request is
# fulfilled (already current, or update succeeded) -- NOT on failure,
# so the next watcher tick retries.
UPDATE_REQUEST_FILE="$ROOT/$DATA_DIR/state/update.requested"
_clear_update_request() {
    rm -f "$UPDATE_REQUEST_FILE" 2>/dev/null || true
}

# --- self-re-exec guard -------------------------------------------------
# This script replaces its own file during the copy below. A shell
# reads its script incrementally, so overwriting the running file
# makes it continue at the old byte offset inside the NEW text
# (observed on QNAP: syntax error around the backup block). Re-exec
# from a private temp copy first; the copy loop may then safely
# replace scripts/seuss_docker_update.sh on disk.
if [ -z "${SEUSS_UPDATER_REEXEC:-}" ]; then
    _self_tmp=$(mktemp)
    cp "$0" "$_self_tmp"
    chmod +x "$_self_tmp" 2>/dev/null || true
    SEUSS_UPDATER_REEXEC=1 SEUSS_UPDATER_TMP="$_self_tmp" \
        SEUSS_UPDATE_ROOT="$ROOT" exec /bin/sh "$_self_tmp" "$@"
fi

# Branch: argument > $SEUSS_BRANCH (environment) > ./.env > main.
BRANCH="${1:-${SEUSS_BRANCH:-}}"
if [ -z "$BRANCH" ] && [ -f "$ROOT/.env" ]; then
    BRANCH=$(grep -E '^SEUSS_BRANCH=' "$ROOT/.env" | tail -n 1 | cut -d= -f2-)
fi
[ -n "$BRANCH" ] || BRANCH="main"
case "$BRANCH" in
    dev|main) ;;
    *)
        echo "usage: $0 [dev|main]  (default: main)" >&2
        exit 2
        ;;
esac

if [ ! -f "$COMPOSE_FILE" ]; then
    echo "error: $COMPOSE_FILE not found in $ROOT" >&2
    exit 1
fi

# --- compose command -------------------------------------------------
if docker compose version >/dev/null 2>&1; then
    COMPOSE="docker compose"
elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE="docker-compose"
else
    echo "error: neither 'docker compose' nor 'docker-compose' found" >&2
    exit 1
fi


# --- download & extract ----------------------------------------------
TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"; [ -z "${SEUSS_UPDATER_TMP:-}" ] || rm -f "$SEUSS_UPDATER_TMP"' EXIT INT TERM
ZIP_FILE="$TMP_DIR/seuss.zip"
URL="https://github.com/ckvsoft/SEUSS/archive/refs/heads/${BRANCH}.zip"
echo "downloading $URL"
wget -q -O "$ZIP_FILE" "$URL"
mkdir -p "$TMP_DIR/extracted"
if command -v unzip >/dev/null 2>&1; then
    unzip -q "$ZIP_FILE" -d "$TMP_DIR/extracted"
elif command -v python3 >/dev/null 2>&1; then
    python3 -m zipfile -e "$ZIP_FILE" "$TMP_DIR/extracted"
else
    echo "error: need unzip or python3 to extract the download" >&2
    exit 1
fi
INNER_DIR="$TMP_DIR/extracted/SEUSS-$BRANCH"
if [ ! -d "$INNER_DIR" ]; then
    # Branch names with characters GitHub sanitizes differently:
    # fall back to the single top-level directory in the zip.
    INNER_DIR=$(find "$TMP_DIR/extracted" -mindepth 1 -maxdepth 1 -type d | head -n 1)
fi
if [ -z "$INNER_DIR" ] || [ ! -d "$INNER_DIR" ]; then
    echo "error: unexpected zip layout, no code directory found" >&2
    exit 1
fi

# --- no-change detection (timer/cron auto-updates) ---------------------
# Identical tree -> exit without touching backups, code or containers.
# Any diff error (incl. BusyBox diff without --exclude) falls through
# to a normal update.
if command -v diff >/dev/null 2>&1; then
    if diff -qr --exclude=data --exclude=docker-test --exclude=backups \
            --exclude=.env --exclude=__pycache__ --exclude=.git \
            "$INNER_DIR" "$ROOT" >/dev/null 2>&1; then
        echo "already up to date (branch $BRANCH) - nothing to do"
        _clear_update_request
        exit 0
    fi
fi

# --- backup instance data --------------------------------------------
STAMP=$(date +%Y%m%d-%H%M%S)
BACKUP_DIR="$ROOT/backups/$STAMP"
mkdir -p "$BACKUP_DIR"
if [ -f "$ROOT/$DATA_DIR/config.json" ]; then
    cp "$ROOT/$DATA_DIR/config.json" "$BACKUP_DIR/config.json"
fi
if [ -f "$ROOT/$DATA_DIR/state/status.json" ]; then
    mkdir -p "$BACKUP_DIR/state"
    cp "$ROOT/$DATA_DIR/state/status.json" "$BACKUP_DIR/state/status.json"
fi
echo "backup: $BACKUP_DIR"

# --- copy code over, instance data untouched --------------------------
for entry in "$INNER_DIR"/* "$INNER_DIR"/.[!.]*; do
    [ -e "$entry" ] || continue
    base=$(basename "$entry")
    case "$base" in
        data)
            echo "preserve: $base/"
            continue
            ;;
    esac
    if [ -d "$entry" ]; then
        mkdir -p "$ROOT/$base"
        cp -R "$entry"/. "$ROOT/$base"/
    else
        cp "$entry" "$ROOT/$base"
    fi
done

# --- rebuild & restart -------------------------------------------------
echo "rebuilding via: $COMPOSE -f $COMPOSE_FILE up -d --build"
# shellcheck disable=SC2086
$COMPOSE -f "$COMPOSE_FILE" up -d --build

# --- health check -------------------------------------------------------
HOST="127.0.0.1"
PORT="$DEFAULT_PORT"
if [ -f "$ROOT/.env" ]; then
    _b=$(grep -E '^SEUSS_BIND_IP=' "$ROOT/.env" | tail -n 1 | cut -d= -f2-)
    [ -n "$_b" ] && HOST="$_b"
    _p=$(grep -E '^SEUSS_HOST_PORT=' "$ROOT/.env" | tail -n 1 | cut -d= -f2-)
    [ -n "$_p" ] && PORT="$_p"
fi
_bp=""
if [ -f "$ROOT/.env" ]; then
    _bp=$(grep -E '^SEUSS_BASE_PATH=' "$ROOT/.env" | tail -n 1 | cut -d= -f2-)
fi
URL_CHECK="http://${HOST}:${PORT}${_bp}/api/battery"
echo "health check: $URL_CHECK"
_ok=0
_i=0
while [ "$_i" -lt 12 ]; do
    if command -v curl >/dev/null 2>&1; then
        curl -fsS -m 5 "$URL_CHECK" >/dev/null 2>&1 && _ok=1 && break
    else
        wget -q -O /dev/null "$URL_CHECK" 2>/dev/null && _ok=1 && break
    fi
    _i=$((_i + 1))
    sleep 5
done
if [ "$_ok" != "1" ]; then
    echo "error: health check failed after update - inspect logs:" >&2
    # shellcheck disable=SC2086
    $COMPOSE -f "$COMPOSE_FILE" logs --tail=30 seuss 2>/dev/null || true
    echo "rollback: restore $BACKUP_DIR and re-run the previous code version" >&2
    exit 1
fi
_clear_update_request
echo "update OK (backup: $BACKUP_DIR)"
