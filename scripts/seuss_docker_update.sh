#!/bin/sh
# SEUSS Docker update (production or observation installation).
#
# Usage (from the installation directory, i.e. the extracted repo root):
#   ./scripts/seuss_docker_update.sh [prod|observation]
#
# What it does:
#   1. Backs up the live config + status into ./backups/<timestamp>/
#   2. Downloads the branch zip (SEUSS_BRANCH, default: dev) from GitHub
#   3. Copies the new code over the installation, preserving the
#      instance data directory (data/ for prod, docker-test/ for
#      observation) untouched
#   4. Rebuilds/restarts via docker compose
#   5. Health-checks /api/battery on the configured host port
#
# No manual file copying for the user: config, state and logs are
# never moved by hand. Rollback: restore the timestamped backup
# from ./backups/ and re-checkout the previous code version.
set -eu

MODE="${1:-prod}"
case "$MODE" in
    prod)
        COMPOSE_FILE="docker-compose.yml"
        DATA_DIR="data"
        DEFAULT_PORT="5001"
        ;;
    observation)
        COMPOSE_FILE="docker-compose.observation.yml"
        DATA_DIR="docker-test"
        DEFAULT_PORT="5000"
        ;;
    *)
        echo "usage: $0 [prod|observation]" >&2
        exit 2
        ;;
esac

BRANCH="${SEUSS_BRANCH:-dev}"
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
cd "$ROOT"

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

# --- download & extract ----------------------------------------------
TMP_DIR=$(mktemp -d)
trap 'rm -rf "$TMP_DIR"' EXIT INT TERM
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

# --- copy code over, instance data untouched --------------------------
for entry in "$INNER_DIR"/* "$INNER_DIR"/.[!.]*; do
    [ -e "$entry" ] || continue
    base=$(basename "$entry")
    case "$base" in
        data|docker-test)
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
URL_CHECK="http://${HOST}:${PORT}/api/battery"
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
    $COMPOSE -f "$COMPOSE_FILE" logs --tail=30 seuss-observation 2>/dev/null || true
    echo "rollback: restore $BACKUP_DIR and re-run the previous code version" >&2
    exit 1
fi
echo "update OK (backup: $BACKUP_DIR)"
