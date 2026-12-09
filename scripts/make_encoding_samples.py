"""Generate the encoding-audit API sample fixtures (byte-stable).

Each fixture describes one QC scenario:

* ``setup_reports``  - the ORIGINAL effective report per piece, posted to
  ``POST /shards/{shard_id}/report`` to build the snapshot;
* ``encoding_check`` - the exported integer histograms and candidate ratios
  posted to ``POST /audit/encoding-check`` (the demo runner injects the
  live ``snapshot_version``);
* ``expected``       - the per-ratio answer computed here by an independent
  brute-force enumeration of every feasible integer ``b`` (the same oracle
  idea as tests/test_encoding_core.py), and cross-checked against
  ``app.encoding.evaluate_batch``.

Run from the repository root:

    python3 -I scripts/make_encoding_samples.py

The output is deterministic (no timestamps, fixed key order via json.dump).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.encoding import (  # noqa: E402
    PieceRequest,
    Ratio,
    evaluate_batch,
)

SAMPLES = ROOT / "samples"


def bins_json(rows: list[tuple[int, int, int]]) -> list[dict[str, int]]:
    return [
        {"score": score, "positives": pos, "negatives": neg}
        for score, pos, neg in rows
    ]


def encode(
    original: list[tuple[int, int, int]], p: int, q: int, b: int
) -> list[tuple[int, int, int]]:
    """Reference encoder with exact floor division and count aggregation."""

    aggregated: dict[int, list[int]] = {}
    for score, pos, neg in original:
        target = (p * score + b) // q
        slot = aggregated.setdefault(target, [0, 0])
        slot[0] += pos
        slot[1] += neg
    return [(t, c[0], c[1]) for t, c in sorted(aggregated.items())]


def brute_feasible(
    original: list[tuple[int, int, int]],
    exported: list[tuple[int, int, int]],
    p: int,
    q: int,
) -> list[int]:
    """All integer b reproducing ``exported`` for one piece/ratio."""

    smin, smax = original[0][0], original[-1][0]
    tmin, tmax = exported[0][0], exported[-1][0]
    low = tmin * q - p * smin
    high = (tmax + 1) * q - p * smax - 1
    return [b for b in range(low, high + 1) if encode(original, p, q, b) == exported]


def expected_for_scenario(scenario: dict[str, Any]) -> dict[str, Any]:
    """Compute the expected API answer with the brute-force batch oracle."""

    originals = {r["shard_id"]: [
        (b["score"], b["positives"], b["negatives"]) for b in r["bins"]
    ] for r in scenario["setup_reports"]}
    pieces = scenario["encoding_check"]["pieces"]
    ratios = scenario["encoding_check"]["ratios"]

    expected_results: list[dict[str, Any]] = []
    solvable: list[int] = []

    # Cross-check the shipped core against the brute oracle.
    core_report = evaluate_batch(
        snapshot_version=0,
        originals=originals,
        pieces=[
            PieceRequest(
                piece_id=p["piece_id"],
                bins=tuple((b["score"], b["positives"], b["negatives"]) for b in p["bins"]),
            )
            for p in pieces
        ],
        ratios=[Ratio(r["p"], r["q"]) for r in ratios],
    )

    for index, ratio in enumerate(ratios):
        p, q = ratio["p"], ratio["q"]
        per_piece: dict[str, list[int]] = {}
        for piece in pieces:
            pid = piece["piece_id"]
            exported = [(b["score"], b["positives"], b["negatives"]) for b in piece["bins"]]
            per_piece[pid] = brute_feasible(originals[pid], exported, p, q)

        unsolvable = [pid for pid, feasible_b in per_piece.items() if not feasible_b]
        shared: set[int] | None = None
        for feasible_b in per_piece.values():
            shared = set(feasible_b) if shared is None else shared & set(feasible_b)
        shared = shared or set()

        core_verdict = core_report.ratio_verdicts[index]
        if unsolvable:
            feasible = False
            interval = None
            kind = "piece_unsolvable"
            assert core_verdict.failure_kind == "piece_unsolvable", (index, core_verdict.failure_kind)
            assert tuple(unsolvable) == core_verdict.unsolvable_piece_ids
        elif not shared:
            feasible = False
            interval = None
            kind = "cross_piece_conflict"
            assert core_verdict.failure_kind == "cross_piece_conflict", (
                index, core_verdict.failure_kind
            )
        else:
            feasible = True
            kind = None
            interval = [min(shared), max(shared)]
            solvable.append(index)
            assert core_verdict.feasible
            assert (core_verdict.lower, core_verdict.upper) == (interval[0], interval[1])
            assert shared == set(range(interval[0], interval[1] + 1))

        expected_results.append(
            {
                "index": index,
                "ratio": f"{p}/{q}",
                "feasible": feasible,
                "interval": interval,
                "failure_kind": kind,
                "unsolvable_piece_ids": unsolvable,
            }
        )

    assert list(core_report.solvable_ratio_indices) == solvable
    return {"results": expected_results, "solvable_ratio_indices": solvable}


SCENARIOS: list[dict[str, Any]] = [
    {
        "file": "encoding_negative_scores.json",
        "scenario": "negative_export_scores",
        "title": "负分导出：固件偏移把正分区间整体移到负数",
        "description": (
            "固件定点参数为 p/q=1/1、全批共用 b=-100：原报数 s∈{10,20,30,40} 被编码为 "
            "t=s-100∈{-90,-80,-70,-60}（导出分数为负），每档正负例计数不变。"
            "候选比例含真实比例 1/1 与两个无解诱饵 2/1、1/2。"
        ),
        "setup_reports": [
            {
                "shard_id": "piece-neg",
                "bins": bins_json([
                    (10, 2, 1),
                    (20, 1, 2),
                    (30, 3, 0),
                    (40, 0, 2),
                ]),
            }
        ],
        "encoding_check": {
            "pieces": [
                {
                    "piece_id": "piece-neg",
                    "bins": bins_json([
                        (-90, 2, 1),
                        (-80, 1, 2),
                        (-70, 3, 0),
                        (-60, 0, 2),
                    ]),
                }
            ],
            "ratios": [
                {"p": 1, "q": 1},
                {"p": 2, "q": 1},
                {"p": 1, "q": 2},
            ],
        },
    },
    {
        "file": "encoding_cross_piece_conflict.json",
        "scenario": "cross_piece_conflict",
        "title": "跨片冲突：两片单独都有解，但共用 b 不一致",
        "description": (
            "两片原报数完全相同（s=0 正例 1 个；s=1 负例 1 个）。片 alpha 的导出对应 "
            "p/q=1/1、b=5（t=5,6）；片 beta 的导出对应 b=9（t=9,10）。"
            "因此每个比例下各片区间都非空却互不相交，API 应判定 cross_piece_conflict，"
            "而不是指出某一片单独无解。第二个候选 1/2 下两片的单点区间分别为 b=11 与 b=19，仍冲突。"
        ),
        "setup_reports": [
            {
                "shard_id": "piece-alpha",
                "bins": bins_json([(0, 1, 0), (1, 0, 1)]),
            },
            {
                "shard_id": "piece-beta",
                "bins": bins_json([(0, 1, 0), (1, 0, 1)]),
            },
        ],
        "encoding_check": {
            "pieces": [
                {
                    "piece_id": "piece-alpha",
                    "bins": bins_json([(5, 1, 0), (6, 0, 1)]),
                },
                {
                    "piece_id": "piece-beta",
                    "bins": bins_json([(9, 1, 0), (10, 0, 1)]),
                },
            ],
            "ratios": [
                {"p": 1, "q": 1},
                {"p": 1, "q": 2},
            ],
        },
    },
    {
        "file": "encoding_shared_interval.json",
        "scenario": "shared_closed_interval_with_merging",
        "title": "同参数可解释：floor 并档 + 跨片区间交集为闭区间 [5,7]",
        "description": (
            "候选 p/q=1/10。片 piece-merge 的三个原分档 s=0,1,2 在某些 b 下被 floor 合并到同一导出档 "
            "t=0（计数聚合为 positives=3, negatives=6），该片可行 b∈[0,7]；片 piece-wide 只有一个原分档 "
            "s=5 对应导出 t=1（计数 4 正 2 负），可行 b∈[5,14]。全批共用区间为交集 [5,7]（闭区间，3 个整数 b）。"
            "诱饵比例 1/1 下并档片的各对要求互相矛盾的 b，单独无解。"
        ),
        "setup_reports": [
            {
                "shard_id": "piece-merge",
                "bins": bins_json([
                    (0, 2, 1),
                    (1, 1, 2),
                    (2, 0, 3),
                ]),
            },
            {
                "shard_id": "piece-wide",
                "bins": bins_json([(5, 4, 2)]),
            },
        ],
        "encoding_check": {
            "pieces": [
                {
                    "piece_id": "piece-merge",
                    "bins": bins_json([(0, 3, 6)]),
                },
                {
                    "piece_id": "piece-wide",
                    "bins": bins_json([(1, 4, 2)]),
                },
            ],
            "ratios": [
                {"p": 1, "q": 10},
                {"p": 1, "q": 1},
            ],
        },
    },
    {
        "file": "encoding_piece_unsolvable.json",
        "scenario": "piece_individually_unsolvable",
        "title": "单片无解：同一原分档的计数被拆到两个导出档",
        "description": (
            "片 piece-bad-align 的原报数中 2 个正例都在同一原分 s=1（同一 s 必然映射到同一导出 t），"
            "导出却把正例拆成 t=0 档 1 个、t=1 档 1 个；累计正负向量对不上任何单调对齐，"
            "因此该片刻画为 count_alignment_mismatch，对任何比例/任何 b 都无解，API 应直接点名该片。"
        ),
        "setup_reports": [
            {
                "shard_id": "piece-bad-align",
                "bins": bins_json([(1, 2, 0), (2, 0, 3)]),
            }
        ],
        "encoding_check": {
            "pieces": [
                {
                    "piece_id": "piece-bad-align",
                    "bins": bins_json([(0, 1, 0), (1, 1, 3)]),
                }
            ],
            "ratios": [
                {"p": 1, "q": 1},
                {"p": 9, "q": 2},
            ],
        },
    },
]


def main() -> None:
    SAMPLES.mkdir(exist_ok=True)
    for scenario in SCENARIOS:
        expected = expected_for_scenario(scenario)
        fixture = {
            "format": "auc-audit-encoding-sample/v1",
            "scenario": scenario["scenario"],
            "title": scenario["title"],
            "description": scenario["description"],
            "how_to_run": (
                "Start the stack with 'docker compose up -d --build', ensure a fresh "
                "service (GET /audit -> 409), then run "
                f"'./scripts/encoding_demo.sh samples/{scenario['file']}'. "
                "The runner posts setup_reports, reads snapshot_version from GET /audit, "
                "injects it into encoding_check and POSTs /audit/encoding-check."
            ),
            "setup_reports": scenario["setup_reports"],
            "encoding_check": scenario["encoding_check"],
            "expected": expected,
        }
        path = SAMPLES / scenario["file"]
        path.write_text(json.dumps(fixture, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT)}")
        for result in expected["results"]:
            print(
                f"  {result['ratio']:>12}: feasible={result['feasible']} "
                f"interval={result['interval']} kind={result['failure_kind']} "
                f"unsolvable={result['unsolvable_piece_ids']}"
            )


if __name__ == "__main__":
    main()
