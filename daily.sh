#!/usr/bin/env bash
# Daily forward test: fresh live snapshot, score every forecast whose horizon has passed, record today's
# forecasts, write a calibration report. Forecasts recorded now are out-of-sample by construction.
#
#   ./daily.sh                                   # free: mock research model, quant forecasts only
#   SWARM_DAILY_LLM=deepseek ./daily.sh          # real research model (about 450k tokens a day for all coins)
#
# Output goes to $SWARM_DAILY_DIR (default runs/daily). The scoreboard there, scores.db, accumulates across days.
# Install the cron entry yourself, e.g. once a day:  5 0 * * *  cd /path/to/cipher-swarm && ./daily.sh >> runs/daily/cron.log 2>&1
#
# SWARM_DAILY_SOURCE=synthetic swaps the live snapshot for synthetic data (testing only; no network).
# SWARM_DAILY_SOURCE=hyperliquid uses only Hyperliquid data and skips the Binance preflight check.
set -euo pipefail
cd "$(dirname "$0")"

# cron runs with a minimal PATH, so look for uv in the usual user install location too
export PATH="${HOME:-}/.local/bin:/usr/local/bin:/usr/bin:/bin:${PATH:-}"
UV=$(command -v uv || true)
if [ -z "$UV" ]; then
    echo "daily.sh: uv not found on PATH or in ${HOME:-\$HOME}/.local/bin. Install uv (https://docs.astral.sh/uv/) or fix PATH." >&2
    exit 2
fi
SWARM=("$UV" run python -m cipher_swarm)

DIR=${SWARM_DAILY_DIR:-runs/daily}
LLM=${SWARM_DAILY_LLM:-mock}
SOURCE=${SWARM_DAILY_SOURCE:-live}
case "$SOURCE" in live|hyperliquid|synthetic) ;; *) echo "daily.sh: SWARM_DAILY_SOURCE must be live, hyperliquid or synthetic" >&2; exit 2 ;; esac
STAMP=$(date -u +%Y%m%d)
SNAP="$DIR/snap-$STAMP.db"
SCORES="$DIR/scores.db"

if [ "$SOURCE" != synthetic ]; then  # fail fast, and say why, on a host Binance blocks
    PREFLIGHT_ARGS=()
    if [ "$SOURCE" = hyperliquid ]; then PREFLIGHT_ARGS=(--source hyperliquid); fi
    if ! PRE=$("${SWARM[@]}" preflight "${PREFLIGHT_ARGS[@]}" 2>&1); then
        echo "$PRE" >&2
        if echo "$PRE" | grep -Eq 'HTTP Error (403|451)'; then
            echo "daily.sh: Binance answered 403/451: this host's IP is region-blocked. Build the snapshot on another machine." >&2
        else
            echo "daily.sh: preflight failed, see above." >&2
        fi
        exit 3
    fi
fi
mkdir -p "$DIR"

if command -v flock >/dev/null; then  # a slow snapshot must not overlap the next day's job
    exec 9>"$DIR/.lock"
    flock -n 9 || { echo "previous daily run still going, skipping"; exit 0; }
fi
rm -f -- "$SNAP".tmp*  # a crashed run's half-written snapshot (and its journal) must not block today's rerun

# a rerun on the same day gets its own run id (and files) instead of colliding with the first
RUN_ID="daily-$STAMP"
if [ -f "$SCORES" ] && "${SWARM[0]}" run python - "$SCORES" "$RUN_ID" <<'PY'
import sqlite3, sys
sys.exit(0 if sqlite3.connect(sys.argv[1]).execute("SELECT 1 FROM forecasts WHERE run_id=? LIMIT 1", (sys.argv[2],)).fetchone() else 1)
PY
then
    RUN_ID="$RUN_ID-$(date -u +%H%M)"
fi

echo "== $RUN_ID snapshot ($SOURCE)"
if [ "$SOURCE" != synthetic ]; then
    "${SWARM[@]}" snapshot --source "$SOURCE" --out "$SNAP"
else
    "${SWARM[@]}" snapshot --out "$SNAP"
fi

echo "== resolve forecasts whose horizon has passed"
if [ -f "$SCORES" ]; then
    "${SWARM[@]}" resolve --scores "$SCORES" --snapshot "$SNAP"
fi

echo "== forecast ($LLM research model, no AI forecasters, no ledger)"
"${SWARM[@]}" run --llm "$LLM" --db "$DIR/$RUN_ID.db" --snapshot "$SNAP" --run-id "$RUN_ID" \
    --scores "$SCORES" --route none --no-allocate --no-ledger --workers 4 --out "$DIR/brief-$RUN_ID.json"

echo "== calibration"
"${SWARM[@]}" calibration --scores "$SCORES" > "$DIR/calibration-$RUN_ID.json"
"${SWARM[@]}" scores --scores "$SCORES" | grep -A3 '"counts"' || true

find "$DIR" -name 'snap-*.db' -mtime +7 -delete  # resolve only needs the newest snapshot
echo "== done: $DIR/calibration-$RUN_ID.json"
