#!/usr/bin/env bash
# Usage: ./load/run.sh <users> <spawn_rate> <duration> [label]
#   HOST=http://localhost:8000  LAMP=50  FLASH_SALE=1 (everyone races for the limited lamp)
set -euo pipefail

USERS=${1:?users}
RATE=${2:?spawn rate}
DURATION=${3:?duration, e.g. 45s}
LABEL=${4:-run-$(date +%H%M%S)}
HOST=${HOST:-http://localhost:8000}
LAMP=${LAMP:-50}
DIR=$(cd "$(dirname "$0")" && pwd)
OUT="$DIR/results"
mkdir -p "$OUT"

echo "== prepare ($LABEL)"
uv run --with httpx python "$DIR/prepare.py" --host "$HOST" --lamp "$LAMP" --out "$OUT/$LABEL.start.json"

echo "== load: $USERS users, spawn $RATE/s, $DURATION against $HOST"
INSTANCES_OUT="$OUT/$LABEL.instances.txt" uv run --with locust locust -f "$DIR/locustfile.py" \
  --headless -u "$USERS" -r "$RATE" -t "$DURATION" --host "$HOST" \
  --csv "$OUT/$LABEL" --only-summary --stop-timeout 10 || true

echo "== verify"
cd "$DIR" && uv run --with httpx python verify.py --host "$HOST" --start "$OUT/$LABEL.start.json"
