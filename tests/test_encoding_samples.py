"""The committed encoding sample fixtures must reproduce their expected answers
through the real HTTP API (TestClient), each on a fresh snapshot state.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app, store

SAMPLES = Path(__file__).resolve().parents[1] / "samples"
ENCODING_SAMPLES = sorted(SAMPLES.glob("encoding_*.json"))


def load(name: str) -> dict:
    return json.loads((SAMPLES / name).read_text(encoding="utf-8"))


def test_encoding_samples_exist() -> None:
    names = {p.name for p in ENCODING_SAMPLES}
    assert "encoding_negative_scores.json" in names
    assert "encoding_cross_piece_conflict.json" in names
    assert len(ENCODING_SAMPLES) >= 4


def _run_fixture(fixture: dict) -> dict:
    store.reset()
    client = TestClient(app)

    for report in fixture["setup_reports"]:
        response = client.post(
            f"/shards/{report['shard_id']}/report",
            json={"bins": report["bins"]},
        )
        assert response.status_code == 201, response.text

    snapshot_version = client.get("/audit").json()["snapshot_version"]
    body = dict(fixture["encoding_check"])
    body["snapshot_version"] = snapshot_version

    response = client.post("/audit/encoding-check", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_every_encoding_sample_matches_brute_expected() -> None:
    for path in ENCODING_SAMPLES:
        fixture = json.loads(path.read_text(encoding="utf-8"))
        out = _run_fixture(fixture)

        assert out["snapshot_version"] >= 1
        assert out["piece_ids"] == [p["piece_id"] for p in fixture["encoding_check"]["pieces"]]
        assert out["solvable_ratio_indices"] == fixture["expected"]["solvable_ratio_indices"]

        assert len(out["results"]) == len(fixture["expected"]["results"])
        for actual, expected in zip(out["results"], fixture["expected"]["results"]):
            assert actual["ratio"] == expected["ratio"], path.name
            assert actual["feasible"] == expected["feasible"], (path.name, actual["ratio"])
            assert actual["interval"] == expected["interval"], (
                path.name,
                actual["ratio"],
                actual["interval"],
                expected["interval"],
            )
            assert actual["failure_kind"] == expected["failure_kind"], (
                path.name,
                actual["ratio"],
                actual["failure_kind"],
            )
            assert actual["unsolvable_piece_ids"] == expected["unsolvable_piece_ids"], (
                path.name,
                actual["ratio"],
            )
            # The response always carries per-piece verdicts with intervals.
            assert len(actual["piece_results"]) == len(fixture["encoding_check"]["pieces"])
            for piece in actual["piece_results"]:
                if piece["feasible"]:
                    assert piece["interval"] == [piece["b_lower"], piece["b_upper"]]
                    assert piece["b_lower"] <= piece["b_upper"]
                else:
                    assert piece["interval"] is None


def test_negative_sample_specifics() -> None:
    out = _run_fixture(load("encoding_negative_scores.json"))
    first = out["results"][0]
    assert first["ratio"] == "1/1"
    assert first["interval"] == [-100, -100]
    # The exported score range is entirely negative.
    export_scores = [b["score"] for b in load("encoding_negative_scores.json")["encoding_check"]["pieces"][0]["bins"]]
    assert all(score < 0 for score in export_scores)


def test_conflict_sample_specifics() -> None:
    out = _run_fixture(load("encoding_cross_piece_conflict.json"))
    for result in out["results"]:
        assert result["failure_kind"] == "cross_piece_conflict"
        assert result["interval"] is None
        assert all(piece["feasible"] for piece in result["piece_results"])
    first = out["results"][0]
    intervals = {p["piece_id"]: p["interval"] for p in first["piece_results"]}
    assert intervals == {"piece-alpha": [5, 5], "piece-beta": [9, 9]}
