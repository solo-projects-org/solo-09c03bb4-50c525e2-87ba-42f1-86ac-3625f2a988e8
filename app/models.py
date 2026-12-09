"""Request and response models for the AUC audit API."""

from __future__ import annotations

from datetime import datetime

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator


class ScoreBinIn(BaseModel):
    """Positive/negative example counts at one integer confidence score."""

    model_config = ConfigDict(extra="forbid", strict=True)

    score: int
    positives: int
    negatives: int


class ReportIn(BaseModel):
    """A complete shard report: this body replaces the whole shard."""

    model_config = ConfigDict(extra="forbid", strict=True)

    bins: list[ScoreBinIn]


class ReportOut(BaseModel):
    shard_id: str
    report_version: int
    snapshot_version: int
    accepted: bool = True
    received_at: datetime


class EffectiveReportOut(BaseModel):
    shard_id: str
    report_version: int
    positives: int
    negatives: int
    score_bins: int
    received_at: datetime


class PairBreakdownOut(BaseModel):
    positives: int
    negatives: int
    pairs: int
    auc: float | None
    auc_note: str | None = None
    positive_higher: int
    equal: int
    positive_lower: int


class CrossPairBreakdownOut(BaseModel):
    pairs: int
    positive_higher: int
    equal: int
    positive_lower: int


class AuditOut(BaseModel):
    snapshot_version: int
    snapshot_created_at: datetime
    effective_reports: list[EffectiveReportOut]
    full_batch: PairBreakdownOut
    within_shard: PairBreakdownOut
    missed_cross_shard_pairs: CrossPairBreakdownOut


class RejectedOut(BaseModel):
    """Error body for rejected reports or an audit with no data."""

    detail: str


# ---------------------------------------------------------------------------
# Firmware fixed-point encoding audit (POST /audit/encoding-check)
# ---------------------------------------------------------------------------


class EncodingBinIn(BaseModel):
    """One exported integer-score bin with its positive/negative counts.

    The exported score may be negative (the post-firmware fixed-point offset
    can shift the whole range below zero); counts must be non-negative.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    score: int
    positives: int = Field(ge=0)
    negatives: int = Field(ge=0)


class RatioIn(BaseModel):
    """One candidate fixed-point ratio p/q; both bounds are 1..10**9."""

    model_config = ConfigDict(extra="forbid", strict=True)

    p: int = Field(ge=1, le=1_000_000_000)
    q: int = Field(ge=1, le=1_000_000_000)


class PieceCheckIn(BaseModel):
    """One piece's exported histogram.

    The canonical field names are ``piece_id``/``bins``; ``shard_id`` and
    ``histogram`` are accepted as vocabulary aliases because the snapshot's
    effective reports are keyed by shard id and the export is itself a
    histogram.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    piece_id: str = Field(
        min_length=1,
        max_length=128,
        validation_alias=AliasChoices("piece_id", "shard_id", "id"),
    )
    bins: list[EncodingBinIn] = Field(
        min_length=1,
        max_length=1_000_000,
        validation_alias=AliasChoices("bins", "histogram"),
    )


class EncodingCheckIn(BaseModel):
    """Body of the encoding check: snapshot number, exported pieces, ratios.

    ``snapshot_version`` is the number returned by ``GET /audit``.  The
    server loads exactly that snapshot's effective original reports; a
    stale/unknown number is rejected rather than silently using the newest
    snapshot.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    snapshot_version: int = Field(
        ge=0,
        validation_alias=AliasChoices("snapshot_version", "snapshot_id", "snapshot"),
    )
    pieces: list[PieceCheckIn] = Field(
        min_length=1,
        max_length=10_000,
        validation_alias=AliasChoices("pieces", "shards"),
    )
    ratios: list[RatioIn] = Field(
        min_length=1,
        max_length=64,
        validation_alias=AliasChoices("ratios", "candidates"),
    )

    @model_validator(mode="after")
    def _reject_duplicate_piece_ids(self) -> "EncodingCheckIn":
        ids = [piece.piece_id for piece in self.pieces]
        if len(set(ids)) != len(ids):
            duplicates = sorted({pid for pid in ids if ids.count(pid) > 1})
            raise ValueError(f"duplicate piece_id values in request: {duplicates}")
        return self


class PieceEncodingOut(BaseModel):
    """Per-piece feasibility of one ratio."""

    piece_id: str
    feasible: bool
    #: Closed interval ``[lower, upper]`` of feasible integer b, or null.
    interval: list[int] | None = None
    b_lower: int | None = None
    b_upper: int | None = None
    aligned_groups: int
    reason: str | None = None
    detail: str | None = None


class RatioEncodingOut(BaseModel):
    """Batch answer for one candidate ratio."""

    index: int
    p: int
    q: int
    ratio: str
    #: True when the whole batch shares at least one integer b.
    feasible: bool
    #: Batch closed interval ``[b_min, b_max]``; null when no shared b exists.
    interval: list[int] | None = None
    b_lower: int | None = None
    b_upper: int | None = None
    piece_results: list[PieceEncodingOut]
    #: ``piece_unsolvable`` | ``cross_piece_conflict`` | null.
    failure_kind: str | None = None
    unsolvable_piece_ids: list[str] = []
    message: str | None = None


class EncodingCheckOut(BaseModel):
    """Response of ``POST /audit/encoding-check``."""

    ok: bool = True
    endpoint: str = "/audit/encoding-check"
    snapshot_version: int
    snapshot_created_at: datetime
    piece_ids: list[str]
    ratio_count: int
    results: list[RatioEncodingOut]
    solvable_ratio_indices: list[int]
    conclusion: str


class EncodingRejectedOut(BaseModel):
    """Structured 409 body for snapshot/piece-set/total consistency rejects."""

    detail: str
    reason_code: str
    context: dict[str, object] = {}
