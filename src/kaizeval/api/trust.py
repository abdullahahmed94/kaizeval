"""Trust: golden sets of human-labelled answers, judge calibration, and the evidence behind a run."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, select

from .. import audit, jobs
from ..models import CalibrationRun, EvaluationRun, GoldenItem, GoldenSet, Job
from ..services import datasets as dataset_service
from ..services import trust
from .deps import Ctx, fail, idempotency_key, job_dict, page, scoped, ser, workspace_ctx
from .knowledge import _read

router = APIRouter(prefix="/workspaces/{workspace_id}")


class CalibrationCreate(BaseModel):
    golden_set_id: str
    config: dict[str, Any] = Field(default_factory=dict)


def _calibration_dict(run: CalibrationRun, *, full: bool = True) -> dict[str, Any]:
    data = ser(run)
    data.pop("judgments", None)  # working state of the run, not part of its result
    if not full and data.get("result"):
        # the list view keeps the headline numbers and leaves the per-answer disagreements out
        data["result"] = {**data["result"], "judges": [
            {k: v for k, v in judge.items() if k not in ("disagreements", "by_category", "threshold_scan")}
            for judge in data["result"].get("judges", [])]}
    return data


@router.post("/golden-sets:import", status_code=201)
async def import_golden_set(file: UploadFile = File(...), name: str | None = Form(None), description: str = Form(""),
                            ctx: Ctx = Depends(workspace_ctx("editor"))) -> dict[str, Any]:
    """Import answers that people have labelled (.csv, .jsonl, .json).

    Columns: question, agent_answer, human_verdict (pass / fail / partial) or human_score, and
    optionally expected_answer, key_facts, evidence, severity, category, language, labelers,
    notes, label_source (human or model; only human labels count as evidence about a judge).
    """
    data = await _read(file)
    try:
        rows = dataset_service.parse_import(file.filename or "", data)
        golden, summary = trust.import_golden(ctx.db, workspace_id=ctx.ws, name=name or file.filename or "Golden set",
                                              rows=rows, user_id=ctx.user.id, source_name=file.filename or "upload",
                                              description=description)
    except (dataset_service.DatasetError, trust.TrustError, ValueError) as exc:
        ctx.db.rollback()
        raise fail(422, "INVALID_IMPORT", str(exc)) from exc
    ctx.db.commit()
    return {"golden_set": ser(golden), "import": summary}


@router.get("/golden-sets")
def list_golden_sets(limit: int = 50, offset: int = 0, ctx: Ctx = Depends(workspace_ctx())) -> dict[str, Any]:
    query = select(GoldenSet).where(GoldenSet.workspace_id == ctx.ws).order_by(GoldenSet.created_at.desc())
    return page(ctx.db, query, limit=limit, offset=offset)


@router.get("/golden-sets/{golden_set_id}")
def get_golden_set(golden_set_id: str, ctx: Ctx = Depends(workspace_ctx())) -> dict[str, Any]:
    return ser(scoped(ctx, GoldenSet, golden_set_id))


@router.get("/golden-sets/{golden_set_id}/items")
def golden_items(golden_set_id: str, limit: int = 50, offset: int = 0, ctx: Ctx = Depends(workspace_ctx())) -> dict[str, Any]:
    golden = scoped(ctx, GoldenSet, golden_set_id)
    query = select(GoldenItem).where(GoldenItem.golden_set_id == golden.id).order_by(GoldenItem.position)
    return page(ctx.db, query, limit=limit, offset=offset)


@router.delete("/golden-sets/{golden_set_id}", status_code=204)
def delete_golden_set(golden_set_id: str, ctx: Ctx = Depends(workspace_ctx("owner"))) -> None:
    golden = scoped(ctx, GoldenSet, golden_set_id)
    ctx.db.execute(delete(CalibrationRun).where(CalibrationRun.golden_set_id == golden.id))
    ctx.db.execute(delete(GoldenItem).where(GoldenItem.golden_set_id == golden.id))
    ctx.db.delete(golden)
    audit.record(ctx.db, workspace_id=ctx.ws, user_id=ctx.user.id, action="golden_set.deleted", subject_type="golden_set",
                 subject_id=golden_set_id, detail={"name": golden.name})
    ctx.db.commit()


@router.post("/calibration-runs:estimate")
def estimate_calibration(body: CalibrationCreate, ctx: Ctx = Depends(workspace_ctx())) -> dict[str, Any]:
    """What a calibration would cost before it starts: model calls (exact) and input tokens (rough). Nothing is run."""
    try:
        return trust.estimate_calibration(ctx.db, workspace_id=ctx.ws, golden_set_id=body.golden_set_id, config=body.config)
    except trust.TrustError as exc:
        raise fail(409, "CANNOT_START", str(exc)) from exc


@router.post("/calibration-runs", status_code=202)
def start_calibration(body: CalibrationCreate, request: Request, ctx: Ctx = Depends(workspace_ctx("editor"))) -> dict[str, Any]:
    """Let every configured judge label the golden set, and compare it with the human labels."""
    key = idempotency_key(request)
    if key:
        existing = ctx.db.scalar(select(Job).where(Job.workspace_id == ctx.ws, Job.idempotency_key == key))
        if existing is not None:
            return {"job": job_dict(existing),
                    "calibration_run": _calibration_dict(scoped(ctx, CalibrationRun, existing.payload["calibration_run_id"]))}
    scoped(ctx, GoldenSet, body.golden_set_id)
    try:
        run = trust.create_calibration(ctx.db, workspace_id=ctx.ws, golden_set_id=body.golden_set_id, config=body.config,
                                       user_id=ctx.user.id)
    except trust.TrustError as exc:
        raise fail(409, "CANNOT_START", str(exc)) from exc
    audit.record(ctx.db, workspace_id=ctx.ws, user_id=ctx.user.id, action="calibration.started",
                 subject_type="calibration_run", subject_id=run.id, detail={"golden_set_id": body.golden_set_id})
    run_id = run.id
    job = jobs.enqueue(ctx.db, workspace_id=ctx.ws, kind="calibration.run", payload={"calibration_run_id": run_id},
                       created_by=ctx.user.id, idempotency_key=key)
    ctx.db.expire_all()
    run = scoped(ctx, CalibrationRun, run_id)
    if run.job_id is None:
        run.job_id = job.id
        ctx.db.commit()
    return {"job": job_dict(job), "calibration_run": _calibration_dict(run)}


@router.get("/calibration-runs")
def list_calibrations(golden_set_id: str | None = None, limit: int = 50, offset: int = 0,
                      ctx: Ctx = Depends(workspace_ctx())) -> dict[str, Any]:
    query = select(CalibrationRun).where(CalibrationRun.workspace_id == ctx.ws).order_by(CalibrationRun.created_at.desc())
    if golden_set_id:
        query = query.where(CalibrationRun.golden_set_id == golden_set_id)
    return page(ctx.db, query, limit=limit, offset=offset, transform=lambda run: _calibration_dict(run, full=False))


@router.get("/calibration-runs/{run_id}")
def get_calibration(run_id: str, ctx: Ctx = Depends(workspace_ctx())) -> dict[str, Any]:
    run = scoped(ctx, CalibrationRun, run_id)
    job = ctx.db.get(Job, run.job_id) if run.job_id else None
    return {**_calibration_dict(run), "job": job_dict(job) if job else None}


@router.get("/judges")
def judges(ctx: Ctx = Depends(workspace_ctx())) -> dict[str, Any]:
    """Every judge that has been calibrated in this workspace, with its newest result."""
    return {"items": list(trust.latest_judge_calibrations(ctx.db, ctx.ws).values()), "defaults": trust.DEFAULTS,
            "variants": trust.VARIANTS}


@router.get("/evaluation-runs/{run_id}/labelling-file")
def labelling_file(run_id: str, ctx: Ctx = Depends(workspace_ctx())) -> Response:
    """The answers of a run as a CSV with an empty `human_verdict` column, for a person to fill in.

    Filled in (pass / fail / partial), the same file is imported with `POST /golden-sets:import`;
    rows left empty are skipped. Not available for a holdout run.
    """
    run = scoped(ctx, EvaluationRun, run_id)
    try:
        text, rows = trust.labelling_file(ctx.db, run)
    except trust.TrustError as exc:
        raise fail(409, "NOT_AVAILABLE", str(exc)) from exc
    audit.record(ctx.db, workspace_id=ctx.ws, user_id=ctx.user.id, action="labelling_file.exported",
                 subject_type="evaluation_run", subject_id=run.id, detail={"rows": rows})
    ctx.db.commit()
    # The byte-order mark makes spreadsheet programs read Arabic and other non-Latin text correctly.
    return Response(("\ufeff" + text).encode("utf-8"), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="answers-to-label-{run.id[:8]}.csv"'})


@router.get("/evaluation-runs/{run_id}/trust")
def evaluation_trust(run_id: str, target: float | None = None, min_cases: int | None = None,
                     ctx: Ctx = Depends(workspace_ctx())) -> dict[str, Any]:
    """PASS, REVIEW_REQUIRED, FAIL or INSUFFICIENT_EVIDENCE for one run, with the reasons."""
    return trust.run_trust(ctx.db, scoped(ctx, EvaluationRun, run_id), target=target, min_cases=min_cases)
