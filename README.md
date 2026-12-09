# AUC Audit API

FastAPI service that audits ROC AUC computed from shard reports of
**integer confidence scores**: for each score it receives the number of
positive and negative examples. No raw per-example scores are stored.

AUC is the average score over every positive/negative pair: positive
confidence above negative → 1, equal → 0.5, below → 0.

Because the reports are integer histograms, **all pair counts are exact
integers** and the float AUC is one correctly rounded division
(`(2 * wins_twice) / (2 * pairs)` from integer arithmetic). Nothing
accumulates floating-point error, which is why the full-batch AUC is
bit-for-bit identical before and after re-sharding.

A second, firmware-oriented audit (`POST /audit/encoding-check`) answers the
post-update mismatch question: given the snapshot number from `/audit`,
per-piece **exported** integer-score histograms and up to 64 candidate
ratios `p/q`, it decides whether the whole batch can be explained by one
shared fixed-point map `t = floor((p*s + b)/q)` with a single integer `b`
and returns the exact closed interval of feasible `b` per ratio. See
[*Firmware encoding audit*](#firmware-encoding-audit-post-auditencoding-check)
and the implementation/results write-up [`ENCODING_AUDIT_REPORT.md`](ENCODING_AUDIT_REPORT.md).

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | liveness |
| `POST` | `/shards/{shard_id}/report` | submit/replace one shard's whole report |
| `GET` | `/audit` | metrics from one consistent snapshot |
| `GET` | `/reports` | effective report per shard (version, example counts) |
| `POST` | `/audit/encoding-check` | check exported histograms against one snapshot for candidate `p/q` ratios; per-ratio shared-`b` closed intervals and conflict diagnosis |
| `POST` | `/encoding-check`, `/audit/encoding` | aliases of `/audit/encoding-check` (not listed in OpenAPI) |

Every `POST /shards/{shard_id}/report` replaces that shard's whole report.
`?revision_of=<shard_id>` marks an explicit late annotation and makes a
missing target an error instead of a first submission. If the body is
rejected, the old report stays effective.

### Audit response

```json
{
  "snapshot_version": 5,
  "snapshot_created_at": "...",
  "effective_reports": [{"shard_id": "shard-1", "report_version": 1, "...": "..."}],
  "full_batch": {
    "positives": 19, "negatives": 17, "pairs": 323, "auc": 0.5696594427244582,
    "auc_note": null,
    "positive_higher": 161, "equal": 46, "positive_lower": 116
  },
  "within_shard": {
    "positives": 19, "negatives": 17, "pairs": 61, "auc": 0.6065573770491803,
    "auc_note": null,
    "positive_higher": 32, "equal": 10, "positive_lower": 19
  },
  "missed_cross_shard_pairs": {
    "pairs": 262, "positive_higher": 129, "equal": 36, "positive_lower": 97
  }
}
```

* `full_batch.auc` — AUC over every positive/negative pair in the batch.
* `within_shard.auc` — the same AUC restricted to pairs whose two examples
  are in the same shard (pair-weighted, not an average of per-shard AUCs).
* `missed_cross_shard_pairs` — exactly the pairs excluded from
  `within_shard`, split into positive-higher / equal / lower.
* `positive_higher` / `equal` / `positive_lower` in `full_batch` and
  `within_shard` are the same split for their own pair sets.
* Invariants (always satisfied): `full_batch.pairs == within_shard.pairs +
  missed_cross_shard_pairs.pairs`, and the three branch counts sum to the
  pair count.
* When a pair set is empty, `auc` is `null` and `auc_note` says why: no
  positives, no negatives, or (for `within_shard`) every candidate pair spans
  two shards.

### Semantics and decisions

* **Validation.** Counts must be integers (JSON numbers such as `1.0`, or
  booleans, are rejected with 422 by strict parsing). Negative counts are
  rejected with **409** and the previously effective report is kept. Empty
  bins or all-zero counts are also refused. Duplicate scores are rejected.
* **Whole-shard replacement.** A body always replaces that shard entirely and
  is never merged with or added to earlier counts, so late annotations that
  report a complete corrected shard are safe to re-send. `revision_of=<shard>`
  is accepted as an explicit late-annotation marker; using it for a shard
  with no effective report, or naming a different shard, is refused (409).
  A rejected report never advances the shard's `report_version` or the
  snapshot.
* **Consistency during revisions.** `GET /audit` reads one immutable
  snapshot reference and derives every field (metrics, pair counts and the
  listed report versions) from it. Submissions validate fully and compute the
  summary before atomically publishing a new snapshot, so at no point can an
  audit mix an old report version with new metrics. A test races audits
  against 200 revisions to prove this.
* **Persistence.** Reports live in process memory. One uvicorn worker is
  used on purpose: scaling to several workers would require an external
  store, which is out of scope here (see *Not done*).

## Firmware encoding audit (`POST /audit/encoding-check`)

After the QC camera firmware update, exported confidence scores no longer
match the original reports. This endpoint helps the QC team decide whether
the batch is explainable by **one shared set of fixed-point parameters**.

The original score `s` (from the effective reports of the snapshot named by
`snapshot_version`) is encoded to the exported integer score

```
t = floor((p * s + b) / q) = (p*s + b) // q      # q > 0, exact floor for negatives
```

where each candidate ratio has `1 <= p, q <= 10**9` and the integer offset
`b` is **shared by every piece** in the batch. The request carries the
snapshot number returned by `GET /audit`, one exported histogram per piece
(`piece_id` + `bins` with `score`/`positives`/`negatives`; exported scores
may be negative) and `1..64` ratios.

### Request

```json
{
  "snapshot_version": 1,
  "pieces": [
    {
      "piece_id": "piece-neg",
      "bins": [
        {"score": -90, "positives": 2, "negatives": 1},
        {"score": -80, "positives": 1, "negatives": 2},
        {"score": -70, "positives": 3, "negatives": 0},
        {"score": -60, "positives": 0, "negatives": 2}
      ]
    }
  ],
  "ratios": [{"p": 1, "q": 1}, {"p": 2, "q": 1}, {"p": 1, "q": 2}]
}
```

Field-name aliases `snapshot_id`/`snapshot`, `shards`, `shard_id`/`id` and
`histogram` are accepted for compatibility with the shard-report vocabulary.
The body is parsed strictly: floats/booleans for integer fields, unknown
fields, `p`/`q` outside `[1, 10**9]`, more than 64 ratios, duplicate piece
ids or duplicate bin scores all yield **422**.

### Consistency gates (whole request rejected with 409 and a reason)

The check uses only the one effective original-report set of the referenced
snapshot. Before any ratio is evaluated:

1. **Snapshot freshness** — `snapshot_version` must equal the current
   effective snapshot version. A smaller number is `snapshot_expired`
   (the response names the current version and asks for a fresh `GET /audit`);
   a larger/unknown number is `snapshot_unknown`; with no reports at all the
   code is `snapshot_unavailable`.
2. **Piece-set equality** — the requested piece ids must be exactly the
   snapshot's shard ids. `piece_set_mismatch` lists `missing_piece_ids` and
   `extra_piece_ids`.
3. **Per-piece class totals** — each piece's exported
   `sum(positives)`/`sum(negatives)` must equal the original report's totals.
   `piece_totals_mismatch` reports both pairs.

The 409 body is `{"detail": "<human-readable reason>", "reason_code": "...",
"context": {...}}`.

### Response: one closed `b` interval per ratio

For every ratio the response contains `results[i]` with:

* `interval`: the **batch closed interval** `[b_min, b_max]` of integer `b`
  that works for every piece, or `null` when no shared `b` exists;
  `b_lower`/`b_upper` duplicate the endpoints.
* `piece_results[]`: the same interval (or `null`) for each piece with the
  alignment reason when that piece is individually impossible
  (`count_alignment_mismatch` or `b_interval_empty`).
* `failure_kind`: `null` when feasible; otherwise
  - `piece_unsolvable` with `unsolvable_piece_ids` naming the pieces that
    have no solution on their own for this ratio; or
  - `cross_piece_conflict` when **every** piece has a non-empty interval but
    the intervals do not intersect, i.e. each piece is individually
    explainable yet no single shared `b` exists.
* `message` / top-level `conclusion`: Chinese explanations with the exact
  intervals and the feasible ratio indices (`solvable_ratio_indices`).

A feasible example (the negative-score sample, ratio `1/1`):

```json
{
  "ratio": "1/1", "feasible": true, "interval": [-100, -100],
  "b_lower": -100, "b_upper": -100, "failure_kind": null,
  "piece_results": [{"piece_id": "piece-neg", "feasible": true, "interval": [-100, -100], "aligned_groups": 4}]
}
```

A cross-piece conflict (two pieces requiring `b = 5` and `b = 9`):

```json
{
  "ratio": "1/1", "feasible": false, "interval": null,
  "failure_kind": "cross_piece_conflict", "unsolvable_piece_ids": [],
  "piece_results": [
    {"piece_id": "piece-alpha", "feasible": true, "interval": [5, 5]},
    {"piece_id": "piece-beta", "feasible": true, "interval": [9, 9]}
  ]
}
```

### How the interval is computed (exact integer arithmetic)

The encoding is monotone, so sorted original score levels split into
consecutive groups, each group landing on one sorted exported bin. Exact
per-bin count equality forces every exported cumulative
`(positives, negatives)` boundary to coincide with an original cumulative
boundary; canonical bins are non-zero, so cumulative vectors are unique and
the alignment is unique when it exists (this also handles floor merging of
several original levels into one exported bin with aggregated counts). For
an original score `s` aligned to exported score `t`,

```
floor((p*s + b)/q) = t  iff  t*q - p*s <= b <= (t+1)*q - p*s - 1
```

Each piece interval is the intersection of its per-bin windows; the batch
interval is the intersection across pieces. There is **no floating point
anywhere**, so multiplying every count on both sides by the same factor
changes neither the alignment nor any interval (covered by property tests
with factors 1/2/7/1000 and an end-to-end HTTP scaling test). The
implementation supports the stated **100,000 total bins** across original
reports and exports with 64 ratios (measured ~1.2 s in the core and
~0.43 s for a 100k-bin HTTP call with 4 ratios in this environment).

### Encoding samples and demo

| File | Scenario | Expected headline |
| --- | --- | --- |
| `samples/encoding_negative_scores.json` | negative exported scores (`s-100` shifts 10..40 to -90..-60) | `1/1` → `interval [-100,-100]`; decoys `2/1`, `1/2` empty |
| `samples/encoding_cross_piece_conflict.json` | two identical original pieces exported with `b=5` vs `b=9` | both ratios `cross_piece_conflict`; per-piece `[5,5]` / `[9,9]` (and `[11,11]` / `[19,19]` for `1/2`) |
| `samples/encoding_shared_interval.json` | floor merging + cross-piece intersection | `1/10` → shared closed interval `[5,7]`; `1/1` names `piece-merge` unsolvable |
| `samples/encoding_piece_unsolvable.json` | one original score's counts split across two export bins | both ratios `piece_unsolvable` / `count_alignment_mismatch` |

Each fixture contains `setup_reports` (the original reports to POST), the
`encoding_check` body (snapshot version injected by the runner) and an
`expected` block produced by an independent brute-force `b` enumerator in
`scripts/make_encoding_samples.py` and cross-checked against the core.

Run one sample against a fresh Compose stack (the service is in-memory and
the piece set must match the snapshot exactly, so restart between samples):

```bash
docker compose up -d --build
./scripts/encoding_demo.sh samples/encoding_negative_scores.json
docker compose restart
./scripts/encoding_demo.sh samples/encoding_cross_piece_conflict.json
```

`./scripts/encoding_demo_all.sh` runs all four samples and isolates each one:
it restarts the Compose service when Docker Compose is available, otherwise
it starts a temporary local uvicorn per sample. Regenerate the fixtures
byte-stably with `python3 -I scripts/make_encoding_samples.py`.

## Run with Docker Compose

```bash
docker compose up -d --build
curl -s localhost:8000/health
./scripts/demo.sh            # end-to-end sample walk-through
docker compose down
```

`./scripts/demo.sh` needs a fresh service (it refuses to run if `/audit`
already returns 200). Restart with `docker compose restart` for another run.

## Tests

```bash
python3 -m pip install -e '.[test]'
python3 -m pytest -q
```

96 tests: hand-checked AUCs, a brute-force pair enumerator, re-sharding
invariance across several seeds and shard counts, sample fixtures, report
rejection/revision behaviour, snapshot consistency under concurrent
revisions, plus the encoding audit: randomized brute-force equivalence of
the derived `b` intervals (40 seeds × several ratios), batch intersection
and conflict diagnosis, common-count scaling invariance, the 100k-bin/64-
ratio performance bound, every HTTP gate and strict-validation case, and
all four committed encoding samples through the API.

## Samples (`samples/`)

* `small_known_auc.json` — positives at 1, 2, 3; negatives at 2, 4. Pair
  outcomes 0,0,0.5,0,1,0 → AUC = 1.5/6 = **0.25** exactly. API returns
  `0.25`; error ≤ 1e-12 (it is exactly representable and checked to the bit).
* `reshuffle_seed_2024.json` — a base batch (`(1,2,5),(2,3,4),(3,6,1),
  (4,1,3),(5,4,0),(6,0,2)`) re-sharded into 4 shards with `random.Random(2024)`.
  Base AUC = **293/480 = 0.6104166666666667**, 240 pairs. Re-sharding keeps
  full-batch AUC and pair counts bit-identical; the within-shard AUC is
  71/110 over 55 pairs (documented in the fixture), and the remaining 185
  pairs are cross-shard. `demo.sh` additionally loads the small sample, so its
  combined batch is 184/323 over 323 pairs.

Regenerate the re-shuffle fixture (byte-stable):

```bash
python3 -I scripts/make_samples.py
```

## Layout

```
app/metrics.py       exact pair counting (integer → one float division)
app/encoding.py      fixed-point encoding audit: cumulative alignment,
                     exact b-interval derivation, batch intersection/diagnosis
app/sampling.py      deterministic re-sharding for samples/tests
app/store.py         copy-on-write snapshots, whole-shard replacement
app/models.py        strict request/response schemas (AUC + encoding check)
app/main.py          FastAPI endpoints (AUC audit + encoding-check API)
scripts/             fixture generators, expected-value helper, demos
samples/             AUC fixtures + encoding scenario fixtures (4)
tests/               AUC tests + encoding core/API/sample tests
ENCODING_AUDIT_REPORT.md  task write-up: implementation, measured results, remainders
```

## Not done

* No persistence: restarting the container loses reports. Multi-worker
  deployment would need a shared store.
* No authentication or per-shard authorization.
* Scores are unbounded Python ints (fine for the histogram math); there is
  no declared confidence-score range. The candidate `p/q` are bounded to
  `[1, 10**9]` per the encoding-check spec; `b` itself is derived exactly and
  is not range-limited.
* Audit cost is linear in the number of distinct scores per report and
  re-computed on every submission; for very large batches a cached
  incremental merge per shard would be worthwhile. The encoding check is
  `O(64 × total bins)` exact integer work with the count alignment computed
  once per piece.
* Snapshot history is not retained: the encoding check accepts only the
  current effective snapshot number and reports older numbers as expired.
  Auditing a historical snapshot would require a snapshot store.
* Docker Compose is provided and the image build path (`pip install .`,
  which now includes `app/encoding.py`) was verified by installing the
  package into a clean Python user site and importing it, and the service
  was exercised with real uvicorn + curl via `scripts/encoding_demo_all.sh`;
  however **no Docker daemon/CLI was available in this verification
  environment**, so `docker compose up --build` itself was not executed
  here.
