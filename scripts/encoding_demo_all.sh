#!/usr/bin/env bash
# Run every encoding sample end-to-end.
#
# State isolation matters: each sample's check requires its piece set to equal
# the snapshot exactly, and reports live in memory.  This wrapper therefore
# gives every sample a fresh service:
#
#   * if `docker compose` is available, it restarts the Compose service
#     between samples (the recommended path from the task);
#   * otherwise it starts a temporary local uvicorn on an ephemeral port
#     from the repository root (used for verification in environments
#     without Docker).
#
# Usage: ./scripts/encoding_demo_all.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

SAMPLES=(
  "samples/encoding_negative_scores.json"
  "samples/encoding_cross_piece_conflict.json"
  "samples/encoding_shared_interval.json"
  "samples/encoding_piece_unsolvable.json"
)

wait_health() {
  local base="$1"
  for _ in $(seq 1 60); do
    if curl -sS --max-time 2 "$base/health" >/dev/null 2>&1; then
      return 0
    fi
    sleep 1
  done
  echo "ERROR: service at $base did not become healthy" >&2
  return 1
}

run_local() {
  local sample="$1"
  local port="${LOCAL_PORT:-8123}"
  local base="http://127.0.0.1:${port}"
  echo "(starting temporary local uvicorn on ${port})"
  python3 -m uvicorn app.main:app --host 127.0.0.1 --port "$port" >"$ROOT/.encoding-demo-uvicorn.log" 2>&1 &
  local pid=$!
  trap 'kill "$pid" 2>/dev/null || true' RETURN
  wait_health "$base"
  BASE="$base" ./scripts/encoding_demo.sh "$sample"
  kill "$pid" 2>/dev/null || true
  wait "$pid" 2>/dev/null || true
  trap - RETURN
  rm -f "$ROOT/.encoding-demo-uvicorn.log"
}

USE_DOCKER=0
if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
  USE_DOCKER=1
fi

for sample in "${SAMPLES[@]}"; do
  echo
  echo "################################################################"
  echo "## $sample"
  echo "################################################################"
  if [ "$USE_DOCKER" = "1" ]; then
    docker compose restart auc-audit >/dev/null
    wait_health "http://127.0.0.1:${PORT:-8000}"
    BASE="http://127.0.0.1:${PORT:-8000}" ./scripts/encoding_demo.sh "$sample"
  else
    run_local "$sample"
  fi
done

echo
echo "All encoding samples passed."
