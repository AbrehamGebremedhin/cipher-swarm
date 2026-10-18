#!/usr/bin/env bash
# Daily forward test: fresh live snapshot, score every forecast whose horizon has passed, record today's
# forecasts, write a calibration report. Forecasts recorded now are out-of-sample by construction.
#
#   ./daily.sh                                   # free: mock research model, quant forecasts only
#   SWARM_DAILY_LLM=deepseek ./daily.sh          # real research model (about 450k tokens a day for all coins)
#
# Output goes to $SWARM_DAILY_DIR (default runs/daily). The scoreboard there, scores.db, accumulates across days.
# Install the cron entry yourself, e.g. once a day:  5 0 * * *  cd /path/to/cipher-swarm && ./daily.sh >> runs/daily/cron.log 2>&1
set -euo pipefail
cd "$(dirname "$0")"

DIR=${SWARM_DAILY_DIR:-runs/daily}
LLM=${SWARM_DAILY_LLM:-mock}
STAMP=$(date -u +%Y%m%d)
SNAP="$DIR/snap-$STAMP.db"
SCORES="$DIR/scores.db"
SWARM="uv run python -m cipher_swarm"
mkdir -p "$DIR"

if command -v flock >/dev/null; then  # a slow snapshot must not overlap the next day's job
    exec 9>"$DIR/.lock"
    flock -n 9 || { echo "previous daily run still going, skipping"; exit 0; }
fi

echo "== $STAMP snapshot"
$SWARM snapshot --source live --out "$SNAP"

echo "== resolve forecasts whose horizon has passed"
if [ -f "$SCORES" ]; then
    $SWARM resolve --scores "$SCORES" --snapshot "$SNAP"
fi

echo "== forecast ($LLM research model, no AI forecasters, no ledger)"
$SWARM run --llm "$LLM" --db "$DIR/run-$STAMP.db" --snapshot "$SNAP" --run-id "daily-$STAMP" \
    --scores "$SCORES" --route none --no-allocate --no-ledger --workers 4 --out "$DIR/brief-$STAMP.json"

echo "== calibration"
$SWARM calibration --scores "$SCORES" > "$DIR/calibration-$STAMP.json"
$SWARM scores --scores "$SCORES" | grep -A3 '"counts"' || true

find "$DIR" -name 'snap-*.db' -mtime +7 -delete  # resolve only needs the newest snapshot
echo "== done: $DIR/calibration-$STAMP.json"
