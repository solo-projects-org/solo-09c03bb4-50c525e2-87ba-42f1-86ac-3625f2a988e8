"""FastAPI application exposing the AUC audit endpoints."""

from __future__ import annotations

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from . import encoding as enc
from .metrics import PairStats
from .models import (
    AuditOut,
    CrossPairBreakdownOut,
    EffectiveReportOut,
    EncodingCheckIn,
    EncodingCheckOut,
    EncodingRejectedOut,
    PieceEncodingOut,
    PairBreakdownOut,
    RatioEncodingOut,
    ReportIn,
    ReportOut,
    RejectedOut,
)
from .store import EffectiveReport, ReportStore, ReportValidationError, Snapshot

app = FastAPI(
    title="AUC Audit API",
    version="1.1.0",
    description=(
        "Audit ROC AUC over shard reports of integer-confidence-score counts. "
        "Returns the full-batch AUC, the within-shard pair AUC, and the counts "
        "of positive/negative pairs excluded from the within-shard AUC because "
        "they span shards.  POST /audit/encoding-check additionally verifies "
        "whether post-firmware exported histograms can be explained by one "
        "shared fixed-point map floor((p*s+b)/q) per candidate ratio."
    ),
)

store = ReportStore()


@app.exception_handler(enc.EncodingRejected)
async def encoding_rejected_handler(
    request: Request, exc: enc.EncodingRejected
) -> JSONResponse:
    """Return the consistency rejection with a stable code and context."""

    return JSONResponse(
        status_code=409,
        content=EncodingRejectedOut(
            detail=exc.message,
            reason_code=exc.code,
            context=exc.context,
        ).model_dump(mode="json"),
    )


def _pair_breakdown(stats: PairStats, scope: str) -> PairBreakdownOut:
    note = None
    if stats.pair_count == 0:
        missing = []
        if stats.positives == 0:
            missing.append("no positives")
        if stats.negatives == 0:
            missing.append("no negatives")
        if missing:
            detail = f" ({', '.join(missing)})"
            reason = f"No positive/negative pair is available{detail}"
        elif scope == "shard":
            reason = (
                "Every positive/negative candidate pair spans two shards, so "
                "no within-shard pair exists"
            )
        else:
            reason = "No positive/negative pair is available"
        note = f"{reason}; this AUC is undefined and left empty."
    return PairBreakdownOut(
        positives=stats.positives,
        negatives=stats.negatives,
        pairs=stats.pair_count,
        auc=stats.auc,
        auc_note=note,
        positive_higher=stats.positive_higher,
        equal=stats.equal,
        positive_lower=stats.positive_lower,
    )


def _report_out(report: EffectiveReport) -> EffectiveReportOut:
    return EffectiveReportOut(
        shard_id=report.shard_id,
        report_version=report.report_version,
        positives=sum(pos for _, pos, _ in report.bins),
        negatives=sum(neg for _, _, neg in report.bins),
        score_bins=len(report.bins),
        received_at=report.received_at,
    )


def _audit(snapshot: Snapshot) -> AuditOut:
    """Build every response field from one immutable snapshot reference."""

    if snapshot.summary is None:
        raise HTTPException(
            status_code=409,
            detail="No effective shard report yet; submit a report before auditing.",
        )
    summary = snapshot.summary
    return AuditOut(
        snapshot_version=snapshot.version,
        snapshot_created_at=snapshot.created_at,
        effective_reports=[
            _report_out(report)
            for report in sorted(snapshot.reports.values(), key=lambda item: item.shard_id)
        ],
        full_batch=_pair_breakdown(summary.full_batch, scope="batch"),
        within_shard=_pair_breakdown(summary.within_shard, scope="shard"),
        missed_cross_shard_pairs=CrossPairBreakdownOut(
            pairs=summary.cross_shard.pair_count,
            positive_higher=summary.cross_shard.positive_higher,
            equal=summary.cross_shard.equal,
            positive_lower=summary.cross_shard.positive_lower,
        ),
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/shards/{shard_id}/report",
    response_model=ReportOut,
    status_code=201,
    responses={
        409: {"model": RejectedOut, "description": "Rejected; previous report kept"},
        422: {"description": "Malformed body (non-integer counts, unknown fields, ...)"},
    },
)
def submit_report(
    shard_id: str,
    report: ReportIn,
    revision_of: str | None = Query(
        default=None,
        description=(
            "Pass the shard id to replace that shard's whole earlier report "
            "(late annotation).  The old report stays effective if the new one "
            "is rejected."
        ),
    ),
) -> ReportOut:
    try:
        effective, snapshot = store.submit(shard_id, report, revision_of)
    except ReportValidationError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"{exc} (previous report kept)",
        ) from exc
    return ReportOut(
        shard_id=effective.shard_id,
        report_version=effective.report_version,
        # Captured atomically with the report by store.submit.
        snapshot_version=snapshot.version,
        received_at=effective.received_at,
    )


@app.get(
    "/audit",
    response_model=AuditOut,
    responses={409: {"model": RejectedOut, "description": "No report submitted yet"}},
)
def audit() -> AuditOut:
    # One snapshot reference feeds every field of this response.
    return _audit(store.snapshot())


@app.get("/reports", response_model=list[EffectiveReportOut])
def list_reports() -> list[EffectiveReportOut]:
    snapshot = store.snapshot()
    return [
        _report_out(report)
        for report in sorted(snapshot.reports.values(), key=lambda item: item.shard_id)
    ]


# ---------------------------------------------------------------------------
# Firmware fixed-point encoding audit
# ---------------------------------------------------------------------------


def _encoding_out(report: enc.BatchEncodingReport, snapshot: Snapshot) -> EncodingCheckOut:
    results: list[RatioEncodingOut] = []
    for verdict in report.ratio_verdicts:
        piece_results = [
            PieceEncodingOut(
                piece_id=pv.piece_id,
                feasible=pv.feasible,
                interval=[pv.lower, pv.upper] if pv.feasible and pv.lower is not None else None,
                b_lower=pv.lower if pv.feasible else None,
                b_upper=pv.upper if pv.feasible else None,
                aligned_groups=pv.aligned_groups,
                reason=pv.reason,
                detail=pv.detail,
            )
            for pv in verdict.piece_verdicts
        ]
        results.append(
            RatioEncodingOut(
                index=verdict.index,
                p=verdict.ratio.p,
                q=verdict.ratio.q,
                ratio=verdict.ratio.label(),
                feasible=verdict.feasible,
                interval=(
                    [verdict.lower, verdict.upper]
                    if verdict.feasible and verdict.lower is not None
                    and verdict.upper is not None
                    else None
                ),
                b_lower=verdict.lower if verdict.feasible else None,
                b_upper=verdict.upper if verdict.feasible else None,
                piece_results=piece_results,
                failure_kind=verdict.failure_kind,
                unsolvable_piece_ids=list(verdict.unsolvable_piece_ids),
                message=verdict.message,
            )
        )
    return EncodingCheckOut(
        snapshot_version=report.snapshot_version,
        snapshot_created_at=snapshot.created_at,
        piece_ids=list(report.piece_ids),
        ratio_count=len(results),
        results=results,
        solvable_ratio_indices=list(report.solvable_ratio_indices),
        conclusion=report.conclusion,
    )


def _run_encoding_check(body: EncodingCheckIn) -> EncodingCheckOut:
    """Validate the request against the one referenced effective snapshot.

    The three consistency gates (snapshot freshness, piece-id set equality,
    per-piece positive/negative totals) all reject the whole request with an
    explanatory 409 before any ratio is evaluated.
    """

    snapshot = store.snapshot()
    requested_version = body.snapshot_version

    # Gate 1: the snapshot number must be the current effective snapshot.
    if requested_version != snapshot.version:
        if snapshot.version == 0:
            raise enc.EncodingRejected(
                code="snapshot_unavailable",
                message=(
                    f"快照号 {requested_version} 无效：服务中还没有任何生效原报数"
                    "（GET /audit 当前返回 409）。请先提交各片原报数，再用 GET /audit "
                    "返回的 snapshot_version 发起核查。"
                ),
                context={
                    "requested_snapshot_version": requested_version,
                    "current_snapshot_version": snapshot.version,
                },
            )
        if requested_version < snapshot.version:
            raise enc.EncodingRejected(
                code="snapshot_expired",
                message=(
                    f"快照号 {requested_version} 已过期：当前生效快照号为 "
                    f"{snapshot.version}（每次整份替换原报数都会发布新快照）。"
                    "核查只允许使用同一份生效原报数，请重新调用 GET /audit 取最新 "
                    "snapshot_version 后重试。"
                ),
                context={
                    "requested_snapshot_version": requested_version,
                    "current_snapshot_version": snapshot.version,
                },
            )
        raise enc.EncodingRejected(
            code="snapshot_unknown",
            message=(
                f"快照号 {requested_version} 不存在：当前生效快照号为 "
                f"{snapshot.version}。请使用 GET /audit 返回的 snapshot_version。"
            ),
            context={
                "requested_snapshot_version": requested_version,
                "current_snapshot_version": snapshot.version,
            },
        )

    original_reports = snapshot.reports

    # Gate 2: the exported piece-id set must equal the snapshot shard set.
    requested_ids = [piece.piece_id for piece in body.pieces]
    requested_set = set(requested_ids)
    snapshot_set = set(original_reports)
    if requested_set != snapshot_set:
        missing = sorted(snapshot_set - requested_set)
        extra = sorted(requested_set - snapshot_set)
        parts = [f"快照 {snapshot.version} 的片号集合为 {sorted(snapshot_set)}"]
        parts.append(f"请求中的片号集合为 {sorted(requested_set)}")
        if missing:
            parts.append(f"缺少导出片 {missing}（原报数存在但导出未提交）")
        if extra:
            parts.append(f"多余片 {extra}（导出片号在生效原报数中不存在）")
        raise enc.EncodingRejected(
            code="piece_set_mismatch",
            message=(
                "片号集合不符，已退回：" + "；".join(parts)
                + "。核查要求各片与同一份生效原报数一一对应。"
            ),
            context={
                "snapshot_version": snapshot.version,
                "snapshot_piece_ids": sorted(snapshot_set),
                "requested_piece_ids": sorted(requested_set),
                "missing_piece_ids": missing,
                "extra_piece_ids": extra,
            },
        )

    # Canonicalize exported histograms and gate 3: per-piece class totals.
    exported: list[enc.PieceRequest] = []
    for piece in body.pieces:
        try:
            export_bins = enc.canonical_histogram(
                [(row.score, row.positives, row.negatives) for row in piece.bins],
                what=f"piece {piece.piece_id!r} export",
            )
        except enc.EncodingInputError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        exp_pos, exp_neg = enc.histogram_totals(export_bins)
        original = original_reports[piece.piece_id].bins
        orig_pos, orig_neg = enc.histogram_totals(original)
        if (exp_pos, exp_neg) != (orig_pos, orig_neg):
            raise enc.EncodingRejected(
                code="piece_totals_mismatch",
                message=(
                    f"片 {piece.piece_id!r} 的正负例总数不符，已退回：快照 {snapshot.version} "
                    f"生效原报数为 positives={orig_pos}, negatives={orig_neg}；"
                    f"导出直方图合计为 positives={exp_pos}, negatives={exp_neg}。"
                    "只有总数一致时逐档编码核查才有意义；请核对导出是否来自同一批原报数。"
                ),
                context={
                    "snapshot_version": snapshot.version,
                    "piece_id": piece.piece_id,
                    "original_positives": orig_pos,
                    "original_negatives": orig_neg,
                    "exported_positives": exp_pos,
                    "exported_negatives": exp_neg,
                },
            )
        exported.append(enc.PieceRequest(piece_id=piece.piece_id, bins=export_bins))

    ratios = [enc.Ratio(p=item.p, q=item.q) for item in body.ratios]
    report = enc.evaluate_batch(
        snapshot_version=snapshot.version,
        originals={pid: report.bins for pid, report in original_reports.items()},
        pieces=exported,
        ratios=ratios,
    )
    return _encoding_out(report, snapshot)


@app.post(
    "/audit/encoding-check",
    response_model=EncodingCheckOut,
    responses={
        409: {"model": EncodingRejectedOut, "description": "Snapshot stale/unknown, piece set or totals mismatch"},
        422: {"description": "Malformed body: strict type/range/length violations or duplicate bins"},
    },
    summary="Check exported histograms against one snapshot with candidate p/q ratios",
)
def encoding_check(body: EncodingCheckIn) -> EncodingCheckOut:
    """Return, per candidate ratio, the closed interval of shared integer b.

    For each ratio the batch interval is the intersection of the feasible
    ``b`` intervals of all pieces.  An empty interval is returned as
    ``interval: null`` together with either the individually unsolvable
    pieces or a cross-piece shared-parameter conflict diagnosis.
    """

    return _run_encoding_check(body)


# Short vocabulary aliases for the same operation (hidden from OpenAPI; the
# documented canonical path is /audit/encoding-check above).
for _alias_path in ("/encoding-check", "/audit/encoding"):
    app.post(
        _alias_path,
        response_model=EncodingCheckOut,
        include_in_schema=False,
    )(encoding_check)
