#!/bin/sh
# UI update-request watcher: run this every 5 minutes (cron/systemd
# timer -- see extras/docker-autoupdate/seuss-update-request.*).
#
# The web UI's update button (POST /api/update) only drops a marker
# file (data/state/update.requested) -- the app itself cannot rebuild
# the host installation from inside the container. This watcher is
# the other half: when the marker exists it runs the normal update
# script (which clears the marker on success / already-current, and
# keeps it on failure so the next tick retries). Without a watcher
# installed, button clicks queue forever and nothing happens --
# clicking repeatedly only rewrites the same marker file.
#
# Usage: ./scripts/seuss_update_watcher.sh [dev|main]
# Branch selection is passed through to seuss_docker_update.sh
# (argument > $SEUSS_BRANCH > ./.env > main).
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT="${SEUSS_UPDATE_ROOT:-$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)}"

REQUEST_FILE="$ROOT/data/state/update.requested"
if [ ! -f "$REQUEST_FILE" ]; then
    exit 0
fi

echo "seuss_update_watcher: update requested ($(cat "$REQUEST_FILE" 2>/dev/null)) -- running update"
exec /bin/sh "$ROOT/scripts/seuss_docker_update.sh" "$@"
