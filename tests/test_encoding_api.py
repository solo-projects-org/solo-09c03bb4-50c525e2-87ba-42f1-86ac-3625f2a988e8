"""API tests for POST /audit/encoding-check.

Covers the happy path, negative exported scores, cross-piece shared-b
conflict, individually-unsolvable pieces, the three snapshot-consistency
rejections (stale snapshot, piece set, totals), strict request validation,
vocabulary aliases and end-to-end count-scaling invariance.
"""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from app.main import app, store


def fresh_client() -> TestClient:
    store.reset()
    return TestClient(app)


def bins(rows: list[tuple[int, int, int]]) -> list[dict]:
    return [{"score": s, "positives": p, "negatives": n} for s, p, n in rows]


def seed(client: TestClient, reports: dict[str, list[tuple[int, int, int]]]) -> int:
    """Submit original reports and return the current snapshot version."""

    for shard_id, rows in reports.items():
        response = client.post(f"/shards/{shard_id}/report", json={"bins": bins(rows)})
        assert response.status_code == 201, response.text
    return client.get("/audit").json()["snapshot_version"]


def check_body(
    version: int,
    pieces: list[dict],
    ratios: list[dict],
    *,
    version_key: str = "snapshot_version",
    pieces_key: str = "pieces",
    ratio_key: str = "ratios",
) -> dict:
    return {version_key: version, pieces_key: pieces, ratio_key: ratios}


NEG_ORIG = [(10, 2, 1), (20, 1, 2), (30, 3, 0), (40, 0, 2)]
NEG_EXPORT = [(-90, 2, 1), (-80, 1, 2), (-70, 3, 0), (-60, 0, 2)]


def test_negative_scores_happy_path_returns_exact_interval() -> None:
    client = fresh_client()
    version = seed(client, {"piece-neg": NEG_ORIG})
    body = check_body(
        version,
        [{"piece_id": "piece-neg", "bins": bins(NEG_EXPORT)}],
        [{"p": 1, "q": 1}, {"p": 2, "q": 1}, {"p": 1, "q": 2}],
    )
    response = client.post("/audit/encoding-check", json=body)
    assert response.status_code == 200, response.text
    out = response.json()
    assert out["snapshot_version"] == version
    assert out["piece_ids"] == ["piece-neg"]
    assert out["ratio_count"] == 3
    by_ratio = {r["ratio"]: r for r in out["results"]}
    assert by_ratio["1/1"]["feasible"] is True
    assert by_ratio["1/1"]["interval"] == [-100, -100]
    assert by_ratio["1/1"]["b_lower"] == -100 and by_ratio["1/1"]["b_upper"] == -100
    assert by_ratio["1/1"]["piece_results"][0]["interval"] == [-100, -100]
    assert by_ratio["2/1"]["feasible"] is False
    assert by_ratio["2/1"]["interval"] is None
    assert by_ratio["2/1"]["failure_kind"] == "piece_unsolvable"
    assert by_ratio["2/1"]["unsolvable_piece_ids"] == ["piece-neg"]
    assert by_ratio["2/1"]["piece_results"][0]["reason"] == "b_interval_empty"
    assert out["solvable_ratio_indices"] == [0]
    assert "1/1" in out["conclusion"]


def test_cross_piece_conflict_reports_each_piece_solvable() -> None:
    client = fresh_client()
    version = seed(
        client,
        {
            "piece-a": [(0, 1, 0), (1, 0, 1)],
            "piece-b": [(0, 1, 0), (1, 0, 1)],
        },
    )
    body = check_body(
        version,
        [
            {"piece_id": "piece-a", "bins": bins([(5, 1, 0), (6, 0, 1)])},
            {"piece_id": "piece-b", "bins": bins([(9, 1, 0), (10, 0, 1)])},
        ],
        [{"p": 1, "q": 1}],
    )
    response = client.post("/audit/encoding-check", json=body)
    assert response.status_code == 200, response.text
    result = response.json()["results"][0]
    assert result["feasible"] is False
    assert result["interval"] is None
    assert result["failure_kind"] == "cross_piece_conflict"
    assert result["unsolvable_piece_ids"] == []
    intervals = {p["piece_id"]: p["interval"] for p in result["piece_results"]}
    assert intervals == {"piece-a": [5, 5], "piece-b": [9, 9]}
    assert all(p["feasible"] for p in result["piece_results"])
    assert "不能共用" in result["message"] or "互不相交" in result["message"]
    assert "跨片" in response.json()["conclusion"]


def test_individually_unsolvable_piece_is_named() -> None:
    client = fresh_client()
    # Original positive count 2 at score 1 cannot split across two export bins.
    version = seed(client, {"bad": [(1, 2, 0), (2, 0, 3)]})
    body = check_body(
        version,
        [{"piece_id": "bad", "bins": bins([(0, 1, 0), (1, 1, 3)])}],
        [{"p": 1, "q": 1}, {"p": 9, "q": 2}],
    )
    response = client.post("/audit/encoding-check", json=body)
    assert response.status_code == 200, response.text
    for result in response.json()["results"]:
        assert result["feasible"] is False
        assert result["failure_kind"] == "piece_unsolvable"
        assert result["unsolvable_piece_ids"] == ["bad"]
        piece = result["piece_results"][0]
        assert piece["feasible"] is False
        assert piece["reason"] == "count_alignment_mismatch"
        assert "cumulative" in piece["detail"]


def test_successful_shared_interval_is_intersection_across_pieces() -> None:
    client = fresh_client()
    # Both pieces encoded with p=1,q=5,b=2: single pair each, windows overlap
    # the shared b intersection.
    version = seed(
        client,
        {
            "a": [(10, 1, 1)],
            "b": [(20, 2, 0)],
        },
    )
    # t_a = floor((10 + 2)/5) = 2 ; t_b = floor((20 + 2)/5) = 4
    body = check_body(
        version,
        [
            {"piece_id": "a", "bins": bins([(2, 1, 1)])},
            {"piece_id": "b", "bins": bins([(4, 2, 0)])},
        ],
        [{"p": 1, "q": 5}],
    )
    out = client.post("/audit/encoding-check", json=body).json()
    result = out["results"][0]
    # piece a window: t=2,s=10,q=5 -> b in [10-10, 15-10-1] = [0,4]
    # piece b window: t=4,s=20 -> b in [20-20, 25-20-1] = [0,4]
    assert result["interval"] == [0, 4]
    assert result["feasible"] is True


# ---------------------------------------------------------------------------
# Snapshot consistency gates
# ---------------------------------------------------------------------------


def test_unknown_and_stale_snapshot_are_rejected_with_reason() -> None:
    client = fresh_client()
    version = seed(client, {"A": [(1, 1, 0)]})
    body = check_body(version, [{"piece_id": "A", "bins": bins([(1, 1, 0)])}], [{"p": 1, "q": 1}])

    # A newer revision advances the snapshot: the old number is expired.
    client.post("/shards/A/report", json={"bins": bins([(2, 1, 0)])})
    stale = client.post("/audit/encoding-check", json=body)
    assert stale.status_code == 409
    payload = stale.json()
    assert payload["reason_code"] == "snapshot_expired"
    assert str(version) in payload["detail"] and str(version + 1) in payload["detail"]
    assert payload["context"]["current_snapshot_version"] == version + 1

    # A number nobody ever issued.
    unknown_body = check_body(999, body["pieces"], body["ratios"])
    unknown = client.post("/audit/encoding-check", json=unknown_body)
    assert unknown.status_code == 409
    assert unknown.json()["reason_code"] == "snapshot_unknown"

    # Empty store (fresh reset) has no effective snapshot at all.
    fresh_client()
    empty = client.post(
        "/audit/encoding-check",
        json=check_body(1, [{"piece_id": "A", "bins": bins([(1, 1, 0)])}], [{"p": 1, "q": 1}]),
    )
    assert empty.status_code == 409
    assert empty.json()["reason_code"] == "snapshot_unavailable"


def test_piece_set_mismatch_reports_missing_and_extra() -> None:
    client = fresh_client()
    version = seed(client, {"A": [(1, 1, 0)], "B": [(2, 0, 1)]})
    base_ratios = [{"p": 1, "q": 1}]

    missing = client.post(
        "/audit/encoding-check",
        json=check_body(
            version,
            [{"piece_id": "A", "bins": bins([(1, 1, 0)])}],
            base_ratios,
        ),
    )
    assert missing.status_code == 409
    payload = missing.json()
    assert payload["reason_code"] == "piece_set_mismatch"
    assert payload["context"]["missing_piece_ids"] == ["B"]
    assert "片号集合不符" in payload["detail"]

    extra = client.post(
        "/audit/encoding-check",
        json=check_body(
            version,
            [
                {"piece_id": "A", "bins": bins([(1, 1, 0)])},
                {"piece_id": "B", "bins": bins([(2, 0, 1)])},
                {"piece_id": "ghost", "bins": bins([(3, 1, 0)])},
            ],
            base_ratios,
        ),
    )
    assert extra.status_code == 409
    assert extra.json()["reason_code"] == "piece_set_mismatch"
    assert extra.json()["context"]["extra_piece_ids"] == ["ghost"]


def test_piece_totals_mismatch_is_rejected_with_numbers() -> None:
    client = fresh_client()
    version = seed(client, {"A": [(1, 2, 1), (2, 1, 2)]})
    bad_export = [{"piece_id": "A", "bins": bins([(1, 2, 2), (2, 1, 2)])}]  # neg 5 vs 3
    response = client.post(
        "/audit/encoding-check",
        json=check_body(version, bad_export, [{"p": 1, "q": 1}]),
    )
    assert response.status_code == 409
    payload = response.json()
    assert payload["reason_code"] == "piece_totals_mismatch"
    ctx = payload["context"]
    assert (ctx["original_positives"], ctx["original_negatives"]) == (3, 3)
    assert (ctx["exported_positives"], ctx["exported_negatives"]) == (3, 4)
    assert "总数不符" in payload["detail"]


# ---------------------------------------------------------------------------
# Strict schema validation
# ---------------------------------------------------------------------------


def test_request_validation_returns_422() -> None:
    client = fresh_client()
    version = seed(client, {"A": [(1, 1, 0)]})
    good_pieces = [{"piece_id": "A", "bins": bins([(1, 1, 0)])}]

    def post(payload: dict) -> int:
        return client.post("/audit/encoding-check", json=payload).status_code

    assert post(check_body(version, good_pieces, [])) == 422  # no ratios
    assert post(check_body(version, [], [{"p": 1, "q": 1}])) == 422  # no pieces
    assert post(
        check_body(version, good_pieces, [{"p": 1, "q": 1}] * 65)
    ) == 422  # > 64 ratios
    assert post(check_body(version, good_pieces, [{"p": 0, "q": 1}])) == 422
    assert post(check_body(version, good_pieces, [{"p": 1, "q": 0}])) == 422
    assert post(check_body(version, good_pieces, [{"p": 10**9 + 1, "q": 1}])) == 422
    assert post(check_body(version, good_pieces, [{"p": 1, "q": 10**9 + 1}])) == 422
    # Non-integer score / counts and booleans are rejected by strict parsing.
    assert post(
        check_body(version, [{"piece_id": "A", "bins": [{"score": 1.5, "positives": 1, "negatives": 0}]}],
                   [{"p": 1, "q": 1}])
    ) == 422
    assert post(
        check_body(version, [{"piece_id": "A", "bins": [{"score": 1, "positives": True, "negatives": 0}]}],
                   [{"p": 1, "q": 1}])
    ) == 422
    assert post(
        check_body(version, [{"piece_id": "A", "bins": bins([(1, -1, 0)])}],
                   [{"p": 1, "q": 1}])
    ) == 422
    # Unknown fields are forbidden.
    payload = check_body(version, good_pieces, [{"p": 1, "q": 1}])
    payload["unexpected"] = 1
    assert post(payload) == 422
    # Duplicate piece ids.
    dup = check_body(
        version,
        [
            {"piece_id": "A", "bins": bins([(1, 1, 0)])},
            {"piece_id": "A", "bins": bins([(1, 1, 0)])},
        ],
        [{"p": 1, "q": 1}],
    )
    assert post(dup) == 422
    # Duplicate scores inside one export histogram.
    dup_bin = check_body(
        version,
        [{"piece_id": "A", "bins": [{"score": 1, "positives": 1, "negatives": 0},
                                    {"score": 1, "positives": 0, "negatives": 1}]}],
        [{"p": 1, "q": 1}],
    )
    assert post(dup_bin) == 422


def test_vocabulary_aliases_and_short_path_work() -> None:
    client = fresh_client()
    version = seed(client, {"A": [(1, 1, 0)]})
    # Alternative key names from the shard-report vocabulary.
    payload = {
        "snapshot_id": version,
        "shards": [{"shard_id": "A", "histogram": [{"score": 1, "positives": 1, "negatives": 0}]}],
        "candidates": [{"p": 1, "q": 1}],
    }
    response = client.post("/encoding-check", json=payload)
    assert response.status_code == 200, response.text
    out = response.json()
    assert out["piece_ids"] == ["A"]
    assert out["results"][0]["interval"] == [0, 0]  # b = t - s = 1 - 1


# ---------------------------------------------------------------------------
# End-to-end scale invariance through the HTTP layer
# ---------------------------------------------------------------------------


def test_api_count_scaling_keeps_intervals() -> None:
    def run_with_factor(factor: int) -> dict:
        client = fresh_client()
        orig = [(s, 1, 1) for s in range(0, 200)]
        scaled_orig = [(s, p * factor, n * factor) for s, p, n in orig]
        version = seed(client, {"scale-piece": scaled_orig})
        export = [(s + 10, p * factor, n * factor) for s, p, n in orig]
        body = check_body(
            version,
            [{"piece_id": "scale-piece", "bins": bins(export)}],
            [{"p": 1, "q": 1}, {"p": 3, "q": 2}, {"p": 1, "q": 7}],
        )
        response = client.post("/audit/encoding-check", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    first = run_with_factor(1)
    second = run_with_factor(50)
    assert [r["interval"] for r in second["results"]] == [
        r["interval"] for r in first["results"]
    ]
    assert [r["failure_kind"] for r in second["results"]] == [
        r["failure_kind"] for r in first["results"]
    ]
    # The true shift b=10 under p=q=1 is the first ratio.
    assert first["results"][0]["interval"] == [10, 10]


def test_api_handles_100k_total_bins() -> None:
    # The spec's working scale: original reports + exported histograms total
    # 100,000 distinct bins (50k + 50k here), through the whole HTTP stack.
    client = fresh_client()
    n = 50_000
    orig = [(s, 1, 1) for s in range(n)]
    version = seed(client, {"big": orig})
    export = [(s + 7, 1, 1) for s in range(n)]
    body = check_body(
        version,
        [{"piece_id": "big", "bins": bins(export)}],
        [
            {"p": 1, "q": 1},
            {"p": 3, "q": 2},
            {"p": 10**9, "q": 1},
            {"p": 1, "q": 10**9},
        ],
    )
    start = time.perf_counter()
    response = client.post("/audit/encoding-check", json=body)
    elapsed = time.perf_counter() - start
    assert response.status_code == 200, response.text
    out = response.json()
    assert out["results"][0]["interval"] == [7, 7]
    assert out["solvable_ratio_indices"] == [0]
    assert elapsed < 30.0, f"100k-bin API call took {elapsed:.2f}s"
