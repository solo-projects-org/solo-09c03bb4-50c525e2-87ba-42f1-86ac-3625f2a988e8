"""Exactness and property tests for the fixed-point encoding core.

The oracle here is a deliberately simple brute force: for a tiny histogram it
enumerates every integer b in a theoretically safe range, actually applies
``floor((p*s+b)/q)`` to every bin, aggregates counts and compares the whole
histogram with the export.  The interval derived by ``app.encoding`` must
match the brute-force feasible set exactly (and must always be one contiguous
closed interval).
"""

from __future__ import annotations

import random
import time

import pytest

from app.encoding import (
    AlignmentFailure,
    PieceRequest,
    Ratio,
    align_piece,
    b_interval_for_alignment,
    canonical_histogram,
    evaluate_batch,
)

Bin = tuple[int, int, int]


def encode_bins(original: list[Bin] | tuple[Bin, ...], p: int, q: int, b: int) -> tuple[Bin, ...]:
    """Independent reference encoder with count aggregation."""

    aggregated: dict[int, list[int]] = {}
    for score, pos, neg in original:
        target = (p * score + b) // q  # floor division, also correct for negatives
        slot = aggregated.setdefault(target, [0, 0])
        slot[0] += pos
        slot[1] += neg
    return tuple(
        (target, counts[0], counts[1])
        for target, counts in sorted(aggregated.items())
    )


def brute_feasible_b(
    original: tuple[Bin, ...], exported: tuple[Bin, ...], p: int, q: int
) -> list[int]:
    """Enumerate every b that makes the encoded original equal the export."""

    assert original and exported
    smin, smax = original[0][0], original[-1][0]
    tmin, tmax = exported[0][0], exported[-1][0]
    # Any feasible b maps the lowest original score to the lowest exported
    # score and the highest to the highest (monotone surjection).  These two
    # window bounds bracket the entire feasible set.
    outer_low = tmin * q - p * smin
    outer_high = (tmax + 1) * q - p * smax - 1

    feasible: list[int] = []
    for b in range(outer_low, outer_high + 1):
        if encode_bins(original, p, q, b) == exported:
            feasible.append(b)
    return feasible


def core_interval(
    original: tuple[Bin, ...], exported: tuple[Bin, ...], p: int, q: int
) -> tuple[int, int] | None:
    alignment = align_piece("piece", original, exported)
    assert not isinstance(alignment, AlignmentFailure), alignment.detail
    return b_interval_for_alignment(alignment, original, Ratio(p, q))


# ---------------------------------------------------------------------------
# Hand-checked cases
# ---------------------------------------------------------------------------


def test_negative_export_scores_shift_is_singleton_interval() -> None:
    original = (
        (10, 2, 1),
        (20, 1, 2),
        (30, 3, 0),
        (40, 0, 2),
    )
    exported = (
        (-90, 2, 1),
        (-80, 1, 2),
        (-70, 3, 0),
        (-60, 0, 2),
    )
    # p=q=1, b=-100 is the exact firmware shift.
    assert core_interval(original, exported, 1, 1) == (-100, -100)
    assert brute_feasible_b(original, exported, 1, 1) == [-100]

    # The other candidate ratios cannot align the score pairs.
    assert core_interval(original, exported, 2, 1) is None
    assert brute_feasible_b(original, exported, 2, 1) == []
    assert core_interval(original, exported, 1, 2) is None
    assert brute_feasible_b(original, exported, 1, 2) == []


def test_negative_original_scores_and_floor_division() -> None:
    # Original scores cross zero; p=2, q=3, true b=1.
    original = ((-5, 1, 0), (-3, 0, 2), (-1, 2, 1), (2, 1, 1))
    p, q, b_true = 2, 3, 1
    exported = encode_bins(original, p, q, b_true)
    # Hand values: floor((2s+1)/3): s=-5 -> floor(-9/3)=-3; -3 -> floor(-5/3)=-2;
    # -1 -> floor(-1/3)=-1; 2 -> floor(5/3)=1.
    assert exported == (
        (-3, 1, 0),
        (-2, 0, 2),
        (-1, 2, 1),
        (1, 1, 1),
    )
    interval = core_interval(original, exported, p, q)
    assert interval is not None
    low, high = interval
    assert low <= b_true <= high
    brute = brute_feasible_b(original, exported, p, q)
    assert brute == list(range(low, high + 1))


def test_floor_merges_adjacent_bins_and_aggregates_counts() -> None:
    # p=1, q=4, b=0 collapses s=0..3 onto t=0 with aggregated counts (2, 3).
    original = ((0, 1, 0), (1, 0, 1), (2, 1, 1), (3, 0, 1))
    exported = ((0, 2, 3),)
    assert encode_bins(original, 1, 4, 0) == exported
    assert core_interval(original, exported, 1, 4) == (0, 0)
    assert brute_feasible_b(original, exported, 1, 4) == [0]


def test_wide_closed_interval_when_windows_overlap() -> None:
    # One original/export pair with q=5 gives a q-wide b window.
    original = ((10, 1, 1),)
    exported = ((3, 1, 1),)
    # floor((1*10+b)/5) == 3  <=>  15 <= 10+b < 20  <=>  b in [5, 9].
    assert core_interval(original, exported, 1, 5) == (5, 9)
    assert brute_feasible_b(original, exported, 1, 5) == list(range(5, 10))


def test_count_alignment_failure_is_ratio_independent() -> None:
    # Original positive count 2 sits entirely at score 1; the export splits
    # that positive count across two exported bins -> impossible monotone map.
    original = ((1, 2, 0), (2, 0, 3))
    exported = ((0, 1, 0), (1, 1, 3))
    alignment = align_piece("bad", original, exported)
    assert isinstance(alignment, AlignmentFailure)
    assert alignment.reason == "count_alignment_mismatch"
    # The same failure is reported for every ratio by the batch evaluator.
    report = evaluate_batch(
        snapshot_version=1,
        originals={"bad": original},
        pieces=[PieceRequest("bad", exported)],
        ratios=[Ratio(1, 1), Ratio(7, 13), Ratio(10**9, 10**9)],
    )
    for verdict in report.ratio_verdicts:
        assert verdict.feasible is False
        assert verdict.lower is None and verdict.upper is None
        assert verdict.failure_kind == "piece_unsolvable"
        assert verdict.unsolvable_piece_ids == ("bad",)
        assert verdict.piece_verdicts[0].reason == "count_alignment_mismatch"
    assert report.solvable_ratio_indices == ()


def test_disjoint_b_windows_give_empty_piece_interval() -> None:
    # q=1 makes every aligned pair constrain b to one exact value; the two
    # pairs demand different b -> empty for this ratio.
    original = ((0, 1, 0), (1, 0, 1))
    exported = ((5, 1, 0), (6, 0, 1))
    assert core_interval(original, exported, 1, 1) == (5, 5)  # consistent shift
    exported_conflict = ((5, 1, 0), (7, 0, 1))
    assert core_interval(original, exported_conflict, 1, 1) is None
    assert brute_feasible_b(original, exported_conflict, 1, 1) == []


# ---------------------------------------------------------------------------
# Randomized brute-force equivalence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(40))
def test_random_single_piece_interval_matches_brute_force(seed: int) -> None:
    rng = random.Random(seed)
    n = rng.randint(1, 6)
    scores = sorted(rng.sample(range(-6, 7), n))
    original: Bin = tuple(
        (score, rng.randint(0, 3), rng.randint(0, 3))
        for score in scores
    )  # type: ignore[assignment]
    original = tuple(
        (s, p if p + ng > 0 else 1, ng) for s, p, ng in original
    )
    # Ensure no all-zero row slipped through.
    original = tuple((s, p, ng) for s, p, ng in original if p + ng > 0)
    assert original

    p_true = rng.randint(1, 4)
    q_true = rng.randint(1, 4)
    b_true = rng.randint(-15, 15)
    exported = encode_bins(original, p_true, q_true, b_true)

    ratios = [(p_true, q_true)]
    ratios.extend((rng.randint(1, 5), rng.randint(1, 5)) for _ in range(3))

    for p, q in ratios:
        got = core_interval(original, exported, p, q)
        brute = brute_feasible_b(original, exported, p, q)
        if brute:
            assert got is not None, (seed, p, q, brute)
            low, high = got
            assert (low, high) == (brute[0], brute[-1])
            # The feasible set must be the whole closed interval, no gaps.
            assert brute == list(range(low, high + 1))
        else:
            assert got is None, (seed, p, q, got, brute)


def test_batch_shared_b_matches_intersection_of_brute_intervals() -> None:
    rng = random.Random(99)
    pieces_original: dict[str, tuple[Bin, ...]] = {}
    pieces_export: dict[str, tuple[Bin, ...]] = {}
    shared_p, shared_q, shared_b = 2, 3, 7
    for pid in ("A", "B", "C"):
        scores = sorted(rng.sample(range(-8, 9), rng.randint(2, 6)))
        orig = tuple(
            (s, max(1, rng.randint(0, 3)), rng.randint(0, 3)) for s in scores
        )
        pieces_original[pid] = orig
        pieces_export[pid] = encode_bins(orig, shared_p, shared_q, shared_b)

    ratios = [Ratio(shared_p, shared_q), Ratio(1, 1), Ratio(5, 2)]
    report = evaluate_batch(
        snapshot_version=3,
        originals=pieces_original,
        pieces=[PieceRequest(pid, pieces_export[pid]) for pid in ("A", "B", "C")],
        ratios=ratios,
    )
    assert report.solvable_ratio_indices == (0,)
    true_verdict = report.ratio_verdicts[0]
    assert true_verdict.feasible
    assert true_verdict.lower is not None and true_verdict.upper is not None
    assert true_verdict.lower <= shared_b <= true_verdict.upper

    # Independent batch oracle: intersect each piece's brute feasible sets.
    for idx, ratio in enumerate(ratios):
        sets = [
            set(brute_feasible_b(pieces_original[pid], pieces_export[pid], ratio.p, ratio.q))
            for pid in ("A", "B", "C")
        ]
        shared = set.intersection(*sets)
        verdict = report.ratio_verdicts[idx]
        if shared:
            assert verdict.feasible
            assert (verdict.lower, verdict.upper) == (min(shared), max(shared))
            assert shared == set(range(verdict.lower, verdict.upper + 1))
        else:
            assert not verdict.feasible
            assert verdict.lower is None and verdict.upper is None


def test_cross_piece_conflict_is_diagnosed() -> None:
    orig_a = ((0, 1, 0), (1, 0, 1))
    orig_b = ((0, 1, 0), (1, 0, 1))
    exp_a = ((5, 1, 0), (6, 0, 1))    # b = 5 for p=q=1
    exp_b = ((9, 1, 0), (10, 0, 1))   # b = 9 for p=q=1
    report = evaluate_batch(
        snapshot_version=1,
        originals={"A": orig_a, "B": orig_b},
        pieces=[PieceRequest("A", exp_a), PieceRequest("B", exp_b)],
        ratios=[Ratio(1, 1)],
    )
    verdict = report.ratio_verdicts[0]
    assert verdict.feasible is False
    assert verdict.failure_kind == "cross_piece_conflict"
    assert verdict.unsolvable_piece_ids == ()
    intervals = {pv.piece_id: (pv.lower, pv.upper) for pv in verdict.piece_verdicts}
    assert intervals == {"A": (5, 5), "B": (9, 9)}
    assert report.solvable_ratio_indices == ()
    assert "不能共用" in verdict.message or "互不相交" in verdict.message


# ---------------------------------------------------------------------------
# Scale invariance: common count multiplication leaves everything unchanged
# ---------------------------------------------------------------------------


def scale_bins(bins: tuple[Bin, ...], factor: int) -> tuple[Bin, ...]:
    return tuple((s, p * factor, n * factor) for s, p, n in bins)


@pytest.mark.parametrize("factor", [1, 2, 7, 1000])
def test_common_count_scaling_preserves_intervals_and_conclusions(factor: int) -> None:
    rng = random.Random(777)
    originals: dict[str, tuple[Bin, ...]] = {}
    exports: dict[str, tuple[Bin, ...]] = {}
    p, q, b = 3, 5, -4
    for pid in ("A", "B"):
        scores = sorted(rng.sample(range(-10, 11), 7))
        orig = tuple(
            (s, max(1, rng.randint(0, 4)), rng.randint(0, 4)) for s in scores
        )
        originals[pid] = orig
        exports[pid] = encode_bins(orig, p, q, b)

    ratios = [Ratio(p, q), Ratio(1, 1), Ratio(2, 3), Ratio(10**9, 1)]

    base = evaluate_batch(
        snapshot_version=1,
        originals=originals,
        pieces=[PieceRequest(pid, exports[pid]) for pid in ("A", "B")],
        ratios=ratios,
    )
    scaled = evaluate_batch(
        snapshot_version=1,
        originals={pid: scale_bins(o, factor) for pid, o in originals.items()},
        pieces=[
            PieceRequest(pid, scale_bins(exports[pid], factor))
            for pid in ("A", "B")
        ],
        ratios=ratios,
    )

    assert [v.feasible for v in scaled.ratio_verdicts] == [
        v.feasible for v in base.ratio_verdicts
    ]
    for base_v, scaled_v in zip(base.ratio_verdicts, scaled.ratio_verdicts):
        assert (scaled_v.lower, scaled_v.upper) == (base_v.lower, base_v.upper)
        assert scaled_v.failure_kind == base_v.failure_kind
        assert [
            (pv.lower, pv.upper, pv.reason) for pv in scaled_v.piece_verdicts
        ] == [(pv.lower, pv.upper, pv.reason) for pv in base_v.piece_verdicts]
    assert scaled.solvable_ratio_indices == base.solvable_ratio_indices


def test_scaling_only_one_side_breaks_totals_and_is_not_silently_accepted() -> None:
    # Unequal scaling changes class totals; the API gate rejects this, while
    # the core alignment reports a total mismatch when called directly.
    original = ((1, 2, 1), (2, 1, 2))
    exported = encode_bins(original, 1, 1, 0)
    alignment = align_piece("p", scale_bins(original, 2), scale_bins(exported, 3))
    assert isinstance(alignment, AlignmentFailure)
    assert alignment.reason == "total_count_mismatch"


# ---------------------------------------------------------------------------
# Limits and performance: 100k total bins, 64 ratios, exact big integers
# ---------------------------------------------------------------------------


def test_100k_bins_and_64_ratios_fast_enough() -> None:
    # 50k original levels + 50k exported levels across three pieces.
    pieces_spec = [("big-a", 20_000), ("big-b", 20_000), ("big-c", 10_000)]
    originals: dict[str, tuple[Bin, ...]] = {}
    exports: dict[str, tuple[Bin, ...]] = {}
    true_p, true_q, true_b = 1, 1, 1000
    for pid, count in pieces_spec:
        # Contiguous unique scores; every bin has one positive and one negative.
        orig = tuple((s, 1, 1) for s in range(count))
        originals[pid] = orig
        exports[pid] = encode_bins(orig, true_p, true_q, true_b)

    # 64 ratios including the boundaries 1 and 10**9.
    ratios = [Ratio(1, 1), Ratio(10**9, 1), Ratio(1, 10**9)]
    ratios.extend(Ratio(p, q) for p, q in zip(range(2, 33), range(3, 64)))  # 31
    ratios.extend(Ratio(10**9 - i, 10**9 - i - 1) for i in range(30))  # 30
    assert len(ratios) == 64

    start = time.perf_counter()
    report = evaluate_batch(
        snapshot_version=1,
        originals=originals,
        pieces=[PieceRequest(pid, exports[pid]) for pid, _ in pieces_spec],
        ratios=ratios,
    )
    elapsed = time.perf_counter() - start

    true_index = next(i for i, r in enumerate(ratios) if (r.p, r.q) == (true_p, true_q))
    verdict = report.ratio_verdicts[true_index]
    assert verdict.feasible is True
    assert (verdict.lower, verdict.upper) == (1000, 1000)
    # Every result carries a well-formed interval-or-null answer.
    for verdict in report.ratio_verdicts:
        if verdict.feasible:
            assert verdict.lower is not None and verdict.upper is not None
            assert verdict.lower <= verdict.upper
        else:
            assert verdict.lower is None and verdict.upper is None
            assert verdict.failure_kind in {"piece_unsolvable", "cross_piece_conflict"}
    # Generous CI bound; the exact integer work is a few million operations.
    assert elapsed < 20.0, f"100k-bin/64-ratio audit took {elapsed:.2f}s"


def test_ratio_bounds_and_huge_scores_are_exact() -> None:
    # p and q at the spec maximum with a very large original score.
    p, q = 10**9, 10**9
    original = ((10**18, 3, 2),)
    b = 42
    exported = encode_bins(original, p, q, b)
    assert exported[0][0] == (p * 10**18 + b) // q == 10**18 + 0  # p==q
    interval = core_interval(original, exported, p, q)
    assert interval is not None
    low, high = interval
    assert low <= b <= high
    # Window width is q integers; for a single pair the core window is exact.
    assert (low, high) == (
        exported[0][0] * q - p * 10**18,
        (exported[0][0] + 1) * q - p * 10**18 - 1,
    )


def test_canonical_histogram_rules() -> None:
    assert canonical_histogram([(2, 1, 0), (1, 0, 1)], what="x") == (
        (1, 0, 1),
        (2, 1, 0),
    )
    assert canonical_histogram([(1, 0, 0), (2, 1, 1)], what="x") == ((2, 1, 1),)
    with pytest.raises(ValueError):
        canonical_histogram([], what="x")
    with pytest.raises(ValueError):
        canonical_histogram([(1, -1, 0)], what="x")
    with pytest.raises(ValueError):
        canonical_histogram([(1, 1, 0), (1, 0, 1)], what="x")
    with pytest.raises(ValueError):
        canonical_histogram([(1, 0, 0)], what="x")
