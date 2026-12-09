"""Exact fixed-point encoding audit for the post-firmware export mismatch.

After the QC camera firmware update the exported integer confidence scores
are related to the original report scores by one shared fixed-point map

    t = floor((p * s + b) / q) = (p * s + b) // q          (q > 0)

where ``(p, q)`` is a candidate ratio with ``1 <= p, q <= 10**9`` and the
integer offset ``b`` is shared by every piece (shard) in the batch.

For every candidate ratio this module derives the **closed interval of all
integer ``b``** for which encoding the snapshot's original histogram
reproduces the submitted exported histogram of every piece exactly: same
exported score bins and identical positive/negative counts in every bin.

Mathematical notes
------------------
* The map is non-decreasing in ``s`` (``p, q > 0``), so the sorted original
  bins are partitioned into consecutive groups, each group landing on one
  sorted exported bin.
* Exact count equality forces every exported cumulative
  ``(positives, negatives)`` boundary to coincide with an original
  cumulative boundary.  Every canonical bin adds a non-zero count vector, so
  cumulative vectors are unique; the count alignment is therefore unique
  whenever it exists.
* For an original score ``s`` aligned to exported score ``t`` the valid
  offsets are the integer window

      t*q - p*s <= b <= (t + 1)*q - p*s - 1

  (equivalent to ``floor((p*s + b)/q) == t`` for negative operands too,
  because Python's ``//`` is floor division and ``q > 0``).

The feasible ``b`` interval of a piece is the intersection of its per-bin
windows; the batch interval is the intersection over all pieces.  Everything
uses arbitrary-precision Python integers, so count scaling by a common
factor changes neither the alignment nor any interval.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

from .metrics import Bin

#: Candidate-ratio limits from the task spec.
MAX_RATIO_VALUE = 10**9
#: At most 64 candidate ratios per request.
MAX_RATIOS = 64
#: Defensive per-histogram bin cap (the spec's working scale is 100k bins).
MAX_BINS_PER_HISTOGRAM = 1_000_000


class EncodingInputError(ValueError):
    """The encoding-check payload is malformed (wrong types/ranges/duplicates)."""


class EncodingRejected(Exception):
    """A well-formed request is inconsistent with the referenced snapshot.

    Carries a stable machine-readable ``code`` and a human-readable
    ``message`` (Chinese with English keywords) so the API can explain the
    rejection reason instead of silently producing an empty audit.
    """

    def __init__(self, code: str, message: str, context: Mapping[str, object] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.context: dict[str, object] = dict(context or {})


@dataclass(frozen=True)
class Ratio:
    """One candidate fixed-point ratio ``p/q``."""

    p: int
    q: int

    def label(self) -> str:
        return f"{self.p}/{self.q}"


@dataclass(frozen=True)
class PieceRequest:
    """One exported piece histogram in canonical (sorted, unique) form."""

    piece_id: str
    bins: tuple[Bin, ...]


def canonical_histogram(
    rows: Sequence[tuple[int, int, int]], *, what: str
) -> tuple[Bin, ...]:
    """Validate and canonicalize a ``(score, positives, negatives)`` histogram.

    Strict integer typing happens in the Pydantic layer; here we enforce the
    domain rules: non-negative counts, unique scores, at least one surviving
    bin.  All-zero rows are dropped exactly as the report store does (they
    carry no examples and impose no constraint).  The result is sorted by
    score so every later comparison is order-independent.
    """

    if not rows:
        raise EncodingInputError(f"{what}: histogram must not be empty")
    if len(rows) > MAX_BINS_PER_HISTOGRAM:
        raise EncodingInputError(
            f"{what}: too many score bins (limit {MAX_BINS_PER_HISTOGRAM})"
        )

    seen: set[int] = set()
    normalized: list[Bin] = []
    for score, positives, negatives in rows:
        if positives < 0 or negatives < 0:
            raise EncodingInputError(
                f"{what}: negative counts are not allowed (score={score}, "
                f"positives={positives}, negatives={negatives})"
            )
        if score in seen:
            raise EncodingInputError(f"{what}: duplicate score {score}")
        seen.add(score)
        if positives == 0 and negatives == 0:
            continue
        normalized.append((score, positives, negatives))

    if not normalized:
        raise EncodingInputError(
            f"{what}: histogram contains no positive or negative examples"
        )
    normalized.sort(key=lambda item: item[0])
    return tuple(normalized)


def histogram_totals(bins: Sequence[Bin]) -> tuple[int, int]:
    """Return ``(total_positives, total_negatives)`` for a histogram."""

    return sum(pos for _, pos, _ in bins), sum(neg for _, _, neg in bins)


@dataclass(frozen=True)
class Group:
    """One exported bin aligned to a contiguous range of original bins.

    The original bins at indices ``[start, stop)`` (into the sorted original
    histogram) must all encode to ``target``, the exported integer score.
    """

    target: int
    start: int
    stop: int
    export_positives: int
    export_negatives: int


@dataclass(frozen=True)
class Alignment:
    """A count-compatible monotone alignment of one piece's two histograms."""

    piece_id: str
    groups: tuple[Group, ...]
    original_totals: tuple[int, int]
    exported_totals: tuple[int, int]


@dataclass(frozen=True)
class AlignmentFailure:
    """The two histograms cannot be aligned by counts for any ratio/b."""

    piece_id: str
    reason: str
    detail: str


AlignmentResult = Alignment | AlignmentFailure


def align_piece(
    piece_id: str,
    original: Sequence[Bin],
    exported: Sequence[Bin],
) -> AlignmentResult:
    """Align sorted original bins to sorted exported bins using count cumulatives.

    The monotone floor encoding turns the sorted original score sequence into
    a non-decreasing exported sequence.  Matching the per-bin positive and
    negative counts is therefore equivalent to matching cumulative count
    vectors at group boundaries.  Since canonical bins are non-zero, the
    cumulative vector after each original bin is unique, so a matching
    partition is unique.
    """

    orig_totals = histogram_totals(original)
    exp_totals = histogram_totals(exported)

    # The class totals are the first consistency gate: a mismatch can never be
    # repaired by any alignment or choice of b.
    if orig_totals != exp_totals:
        return AlignmentFailure(
            piece_id=piece_id,
            reason="total_count_mismatch",
            detail=(
                f"piece {piece_id!r}: totals disagree with the referenced original "
                f"report (original positives/negatives={orig_totals}, "
                f"exported={exp_totals})"
            ),
        )

    # cumulative (pos, neg) BEFORE original index i  ->  boundary index i.
    cumulative_index: dict[tuple[int, int], int] = {(0, 0): 0}
    cum_pos = 0
    cum_neg = 0
    for index, (_, pos, neg) in enumerate(original):
        cum_pos += pos
        cum_neg += neg
        cumulative_index[(cum_pos, cum_neg)] = index + 1

    groups: list[Group] = []
    exp_cum_pos = 0
    exp_cum_neg = 0
    for export_index, (target, pos, neg) in enumerate(exported):
        before = (exp_cum_pos, exp_cum_neg)
        start = cumulative_index.get(before)

        exp_cum_pos += pos
        exp_cum_neg += neg
        after = (exp_cum_pos, exp_cum_neg)
        stop = cumulative_index.get(after)

        if start is None or stop is None:
            if start is None:
                boundary = before
                location = (
                    f"before exported bin #{export_index} "
                    f"(exported score {exported[export_index][0]})"
                )
            else:
                boundary = after
                location = (
                    f"after exported bin #{export_index} "
                    f"(exported score {target})"
                )
            return AlignmentFailure(
                piece_id=piece_id,
                reason="count_alignment_mismatch",
                detail=(
                    f"count alignment impossible for piece {piece_id!r}: at {location} "
                    f"the exported cumulative counts (positives={boundary[0]}, "
                    f"negatives={boundary[1]}) do not occur as a boundary in the "
                    "sorted original report, so no monotone floor encoding can "
                    "reproduce the exported per-bin counts"
                ),
            )
        if stop <= start:  # pragma: no cover - defensive, cannot happen for non-zero bins
            return AlignmentFailure(
                piece_id=piece_id,
                reason="count_alignment_mismatch",
                detail=f"count alignment for piece {piece_id!r} produced an empty group",
            )

        groups.append(
            Group(
                target=target,
                start=start,
                stop=stop,
                export_positives=pos,
                export_negatives=neg,
            )
        )

    return Alignment(
        piece_id=piece_id,
        groups=tuple(groups),
        original_totals=orig_totals,
        exported_totals=exp_totals,
    )


def b_interval_for_alignment(
    alignment: Alignment,
    original: Sequence[Bin],
    ratio: Ratio,
) -> tuple[int, int] | None:
    """Intersect the per-score integer ``b`` windows for one aligned piece.

    Returns the closed interval ``[lower, upper]`` of feasible integer ``b``
    for this piece and ratio, or ``None`` when the windows are disjoint.
    """

    p, q = ratio.p, ratio.q
    lower: int | None = None
    upper: int | None = None

    for group in alignment.groups:
        for index in range(group.start, group.stop):
            score = original[index][0]
            # floor((p*s + b)/q) == target  <=>  window below.
            window_low = group.target * q - p * score
            window_high = (group.target + 1) * q - p * score - 1

            if lower is None:
                lower = window_low
                upper = window_high
            else:
                lower = max(lower, window_low)
                upper = min(upper, window_high)
            if lower > upper:
                return None

    if lower is None or upper is None:  # pragma: no cover - alignment has groups
        return None
    return lower, upper


@dataclass(frozen=True)
class PieceVerdict:
    """Feasibility of one piece under one ratio."""

    piece_id: str
    feasible: bool
    lower: int | None
    upper: int | None
    aligned_groups: int
    reason: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class RatioVerdict:
    """Batch result for one candidate ratio."""

    index: int
    ratio: Ratio
    feasible: bool
    #: Closed batch interval of the shared integer ``b``; None if impossible.
    lower: int | None
    upper: int | None
    piece_verdicts: tuple[PieceVerdict, ...]
    #: None when feasible; otherwise ``piece_unsolvable`` or
    #: ``cross_piece_conflict``.
    failure_kind: str | None = None
    unsolvable_piece_ids: tuple[str, ...] = ()
    message: str | None = None


@dataclass(frozen=True)
class BatchEncodingReport:
    """Full audit result for one snapshot and the submitted pieces/ratios."""

    snapshot_version: int
    piece_ids: tuple[str, ...]
    alignments: Mapping[str, AlignmentResult]
    ratio_verdicts: tuple[RatioVerdict, ...]
    solvable_ratio_indices: tuple[int, ...]
    conclusion: str


def _piece_interval_message(
    piece_id: str, ratio: Ratio, interval: tuple[int, int]
) -> str:
    low, high = interval
    if low == high:
        return f"piece {piece_id!r}: b = {low} (single integer)"
    return f"piece {piece_id!r}: b in [{low}, {high}]"


def evaluate_batch(
    snapshot_version: int,
    originals: Mapping[str, Sequence[Bin]],
    pieces: Sequence[PieceRequest],
    ratios: Sequence[Ratio],
) -> BatchEncodingReport:
    """Evaluate every candidate ratio against every piece of one snapshot.

    The count alignment is computed once per piece (it is ratio-independent);
    the ``b`` interval is then intersected per ratio and across pieces.
    """

    piece_ids = tuple(piece.piece_id for piece in pieces)

    # Alignment is independent of (p, q): compute once and reuse for all 64.
    alignments: dict[str, AlignmentResult] = {}
    for piece in pieces:
        alignments[piece.piece_id] = align_piece(
            piece.piece_id, originals[piece.piece_id], piece.bins
        )

    verdicts: list[RatioVerdict] = []
    solvable_indices: list[int] = []

    for index, ratio in enumerate(ratios):
        piece_verdicts: list[PieceVerdict] = []
        unsolvable: list[str] = []
        batch_low: int | None = None
        batch_high: int | None = None

        for piece in pieces:
            alignment = alignments[piece.piece_id]
            if isinstance(alignment, AlignmentFailure):
                piece_verdicts.append(
                    PieceVerdict(
                        piece_id=piece.piece_id,
                        feasible=False,
                        lower=None,
                        upper=None,
                        aligned_groups=0,
                        reason=alignment.reason,
                        detail=alignment.detail,
                    )
                )
                unsolvable.append(piece.piece_id)
                continue

            interval = b_interval_for_alignment(alignment, originals[piece.piece_id], ratio)
            if interval is None:
                piece_verdicts.append(
                    PieceVerdict(
                        piece_id=piece.piece_id,
                        feasible=False,
                        lower=None,
                        upper=None,
                        aligned_groups=len(alignment.groups),
                        reason="b_interval_empty",
                        detail=(
                            f"for p/q={ratio.label()} the integer-b windows implied by "
                            "the aligned score pairs are disjoint; this piece has no "
                            f"feasible b for this ratio"
                        ),
                    )
                )
                unsolvable.append(piece.piece_id)
                continue

            low, high = interval
            piece_verdicts.append(
                PieceVerdict(
                    piece_id=piece.piece_id,
                    feasible=True,
                    lower=low,
                    upper=high,
                    aligned_groups=len(alignment.groups),
                )
            )
            batch_low = low if batch_low is None else max(batch_low, low)
            batch_high = high if batch_high is None else min(batch_high, high)

        if unsolvable:
            message = (
                f"p/q={ratio.label()} 全批无解：{len(unsolvable)} 个片单独无解 "
                f"（{', '.join(unsolvable)}）；这些片的导出直方图无法由该比例下的 "
                "定点编码逐档复现，详见各片原因。"
            )
            verdicts.append(
                RatioVerdict(
                    index=index,
                    ratio=ratio,
                    feasible=False,
                    lower=None,
                    upper=None,
                    piece_verdicts=tuple(piece_verdicts),
                    failure_kind="piece_unsolvable",
                    unsolvable_piece_ids=tuple(unsolvable),
                    message=message,
                )
            )
            continue

        assert batch_low is not None and batch_high is not None
        if batch_low > batch_high:
            per_piece = "；".join(
                _piece_interval_message(pv.piece_id, ratio, (pv.lower, pv.upper))  # type: ignore[arg-type]
                for pv in piece_verdicts
                if pv.feasible
            )
            message = (
                f"p/q={ratio.label()} 全批无解：每一片单独都有可行 b，但各片的闭区间"
                "互不相交，无法用同一个整数 b 解释全批（跨片参数冲突）。"
                f"各片区间：{per_piece}。"
            )
            verdicts.append(
                RatioVerdict(
                    index=index,
                    ratio=ratio,
                    feasible=False,
                    lower=None,
                    upper=None,
                    piece_verdicts=tuple(piece_verdicts),
                    failure_kind="cross_piece_conflict",
                    unsolvable_piece_ids=(),
                    message=message,
                )
            )
            continue

        solvable_indices.append(index)
        if batch_low == batch_high:
            interval_text = f"b = {batch_low}"
        else:
            interval_text = f"b ∈ [{batch_low}, {batch_high}]"
        verdicts.append(
            RatioVerdict(
                index=index,
                ratio=ratio,
                feasible=True,
                lower=batch_low,
                upper=batch_high,
                piece_verdicts=tuple(piece_verdicts),
                message=(
                    f"p/q={ratio.label()} 可用同一整数 b 解释全批：{interval_text}。"
                ),
            )
        )

    total = len(ratios)
    solvable_labels = [ratios[i].label() for i in solvable_indices]
    if solvable_indices:
        if len(solvable_indices) == total:
            conclusion = (
                f"快照 {snapshot_version} 的 {len(piece_ids)} 个片可被全部 {total} 组候选比例 "
                f"（{', '.join(r.label() for r in ratios)}）分别用同一个全批共用整数 b 解释；"
                "每组比例的可行闭区间见对应 results[].interval。"
            )
        else:
            conclusion = (
                f"快照 {snapshot_version}：{len(solvable_indices)}/{total} 组候选比例存在全批共用 "
                f"b 的闭区间——可行比例 {solvable_labels}（indices={list(solvable_indices)}）；"
                "其余比例要么存在单独无解的片，要么各片单独有解但区间不能共用，"
                "详见各结果的 failure_kind 与 message。"
            )
    else:
        kinds = {v.failure_kind for v in verdicts}
        if kinds == {"cross_piece_conflict"}:
            conclusion = (
                f"快照 {snapshot_version}：{total} 组候选比例下每一片都单独有解，但没有任何一组"
                "比例能让所有片共享同一个整数 b（跨片定点参数冲突）；请核对各片导出是否来自同一固件参数。"
            )
        elif "piece_unsolvable" in kinds and not kinds - {"piece_unsolvable"}:
            bad = sorted({pid for v in verdicts for pid in v.unsolvable_piece_ids})
            conclusion = (
                f"快照 {snapshot_version}：{total} 组候选比例均无法解释全批；单独无解的片为 "
                f"{bad}，其每档正负例计数无法与同一份生效原报数对齐。"
            )
        else:
            conclusion = (
                f"快照 {snapshot_version}：{total} 组候选比例均无法解释全批；部分比例存在单独无解的片，"
                "部分比例为跨片 b 区间冲突，详见 results。"
            )

    return BatchEncodingReport(
        snapshot_version=snapshot_version,
        piece_ids=piece_ids,
        alignments=alignments,
        ratio_verdicts=tuple(verdicts),
        solvable_ratio_indices=tuple(solvable_indices),
        conclusion=conclusion,
    )
