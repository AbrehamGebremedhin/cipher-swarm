#!/usr/bin/env bash
# 30-minute collector (Swarm 2.0 phase 1): append Hyperliquid open interest, funding, premium and predicted funding
# to the collector's own archive. Public endpoints only, no keys. Never writes into a run database or scores.db.
#
#   ./collect.sh                                   # archive at $SWARM_COLLECT_ARCHIVE (default archive/collector.db)
#
# Install the cron entry yourself, as its own entry, offset from the 00:05 UTC daily run (crontab times are the
# host's local time; these assume UTC):
#   25,55 * * * *  cd /path/to/cipher-swarm-v2 && ./collect.sh >> archive/collect.log 2>&1
# The collector also refuses to fetch between 00:00 and 00:20 UTC (it writes "skipped" no-data rows instead),
# so a misconfigured schedule cannot collide with the daily run.
set -euo pipefail
cd "$(dirname "$0")"

export PATH="${HOME:-}/.local/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"
UV=$(command -v uv || true)
if [ -z "$UV" ]; then
    echo "collect.sh: uv not found on PATH or in ${HOME:-\$HOME}/.local/bin." >&2
    exit 2
fi

ARCHIVE=${SWARM_COLLECT_ARCHIVE:-archive/collector.db}
mkdir -p "$(dirname "$ARCHIVE")"
if command -v flock >/dev/null; then  # a slow run (retries) must not overlap the next one
    exec 9>"$ARCHIVE.lock"
    flock -n 9 || { echo "previous collector run still going, skipping"; exit 0; }
fi
UNIVERSE_ARGS=()
if [ -n "${SWARM_UNIVERSE:-}" ]; then UNIVERSE_ARGS=(--universe "$SWARM_UNIVERSE"); fi
exec "$UV" run python -m cipher_swarm.collector --archive "$ARCHIVE" "${UNIVERSE_ARGS[@]}"
