#!/usr/bin/env bash
# End-to-end walk-through of the firmware encoding-check API for ONE sample.
#
#   docker compose up -d --build
#   ./scripts/encoding_demo.sh samples/encoding_negative_scores.json
#   ./scripts/encoding_demo.sh samples/encoding_cross_piece_conflict.json
#
# The service keeps reports in memory and the check requires the exported
# piece-id set to equal the snapshot's effective piece set exactly, so run
# one sample per fresh service: `docker compose restart` (or use
# scripts/encoding_demo_all.sh, which isolates scenarios automatically).
#
# Requires curl and python3 (stdlib only for the assertion step).
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SAMPLE="${1:-$ROOT/samples/encoding_negative_scores.json}"

if [ ! -f "$SAMPLE" ]; then
  echo "ERROR: sample file not found: $SAMPLE" >&2
  exit 2
fi

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

pretty() { python3 -I -c 'import json,sys; print(json.dumps(json.load(sys.stdin), indent=2, ensure_ascii=False))'; }

echo "== health ($BASE) =="
curl -sS --retry 3 "$BASE/health"; echo

code="$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/audit")"
if [ "$code" != "409" ]; then
  echo "ERROR: GET $BASE/audit -> HTTP $code; encoding_demo.sh needs a fresh service" >&2
  echo "(no effective reports; the encoding check must reference the snapshot" >&2
  echo " built from the sample's setup_reports). Restart the stack or use" >&2
  echo " scripts/encoding_demo_all.sh." >&2
  exit 2
fi
echo "(fresh state confirmed: GET /audit -> 409)"

echo
echo "== sample: $(basename "$SAMPLE") =="
python3 -I - "$SAMPLE" "$TMP" <<'PY'
import json
import pathlib
import sys

sample_path = pathlib.Path(sys.argv[1])
tmp = pathlib.Path(sys.argv[2])
fx = json.loads(sample_path.read_text(encoding="utf-8"))
for report in fx["setup_reports"]:
    (tmp / f"setup-{report['shard_id']}.json").write_text(
        json.dumps({"bins": report["bins"]}, ensure_ascii=False), encoding="utf-8"
    )
(tmp / "sample.json").write_text(json.dumps(fx, ensure_ascii=False), encoding="utf-8")
print(f"scenario: {fx['scenario']}")
print(f"title: {fx['title']}")
PY

echo
echo "== 1. post the sample's original reports (build the snapshot) =="
for setup_file in "$TMP"/setup-*.json; do
  shard="$(basename "$setup_file" | sed 's/^setup-//; s/\.json$//')"
  code="$(curl -sS -o "$TMP/setup-response.json" -w '%{http_code}' \
    -X POST "$BASE/shards/${shard}/report" \
    -H 'Content-Type: application/json' --data-binary "@$setup_file")"
  if [ "$code" != "201" ]; then
    echo "ERROR: setup report for shard ${shard} failed with HTTP $code" >&2
    cat "$TMP/setup-response.json" >&2
    exit 1
  fi
  echo "  posted original report for piece/shard '${shard}' -> HTTP 201"
done

SNAP="$(curl -sS "$BASE/audit" | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["snapshot_version"])')"
echo "  current snapshot_version = ${SNAP}"

python3 -I - "$TMP/sample.json" "$SNAP" "$TMP/body.json" <<'PY'
import json
import pathlib
import sys

fx = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
body = dict(fx["encoding_check"])
body["snapshot_version"] = int(sys.argv[2])
pathlib.Path(sys.argv[3]).write_text(
    json.dumps(body, ensure_ascii=False), encoding="utf-8"
)
PY

echo
echo "== 2. POST /audit/encoding-check =="
http_code="$(curl -sS -o "$TMP/response.json" -w '%{http_code}' \
  -X POST "$BASE/audit/encoding-check" \
  -H 'Content-Type: application/json' --data-binary "@$TMP/body.json")"
echo "HTTP $http_code"
pretty < "$TMP/response.json"

if [ "$http_code" != "200" ]; then
  echo "ERROR: encoding check returned HTTP $http_code" >&2
  exit 1
fi

echo
echo "== 3. assert the live response against the brute-force expected fixture =="
python3 -I - "$TMP/sample.json" "$TMP/response.json" <<'PY'
import json
import pathlib
import sys

fx = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
resp = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding="utf-8"))
expected = fx["expected"]

assert resp["snapshot_version"] >= 1
assert resp["solvable_ratio_indices"] == expected["solvable_ratio_indices"], (
    resp["solvable_ratio_indices"], expected["solvable_ratio_indices"]
)
assert len(resp["results"]) == len(expected["results"])
for actual, want in zip(resp["results"], expected["results"]):
    assert actual["ratio"] == want["ratio"]
    assert actual["feasible"] == want["feasible"], (
        actual["ratio"], actual["feasible"], want
    )
    assert actual["interval"] == want["interval"], (
        actual["ratio"], actual["interval"], want["interval"]
    )
    assert actual["failure_kind"] == want["failure_kind"], (
        actual["ratio"], actual["failure_kind"], want["failure_kind"]
    )
    assert actual["unsolvable_piece_ids"] == want["unsolvable_piece_ids"], (
        actual["ratio"], actual["unsolvable_piece_ids"], want["unsolvable_piece_ids"]
    )
    print(
        f"  OK {actual['ratio']:>12}: feasible={str(actual['feasible']):<5} "
        f"interval={str(actual['interval']):<12} kind={actual['failure_kind']}"
    )

print()
print("conclusion:", resp["conclusion"])
print(f"ALL ASSERTIONS PASSED for sample '{fx['scenario']}'")
PY
