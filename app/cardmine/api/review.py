"""审核队列接口：候选查询、合并/保持/忽略、全库扫描与撤销。"""

import threading
import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from .. import review, review_relations
from ..anki.service import delete_target_notes
from ..db import utc_now
from .settings import load_settings

router = APIRouter(prefix="/api", tags=["review"])

_jobs: dict[str, dict] = {}
_lock = threading.Lock()
_ACTIVE = ("queued", "running")


class ResolveIn(BaseModel):
    action: str
    keep_side: str = "left"
    back_mode: str = "merge"
    delete_unclaimed_notes: bool = True


class BatchIn(BaseModel):
    ids: list[int] = Field(min_length=1)
    action: str
    keep_side: str = "left"
    keep_sides: dict[int, str] | None = None
    delete_unclaimed_notes: bool = True


class ScanIn(BaseModel):
    mode: str = "verify"


class AttachSplitIn(BaseModel):
    residual_questions: list[str] = Field(default_factory=list)
    target_kp_ids: list[int] = Field(default_factory=list)


def _cleanup_unclaimed_notes(result: dict, enabled: bool) -> dict:
    result["deleted_notes"] = []
    result["note_delete_errors"] = []
    unclaimed = result.get("unclaimed_notes") or []
    if not enabled or not unclaimed:
        return result
    deleted, errors = delete_target_notes(unclaimed)
    review.mark_deleted_notes(deleted)
    result["deleted_notes"] = [int(item["note_id"]) for item in deleted]
    result["note_delete_errors"] = errors
    return result


@router.get("/dup-candidates")
def list_candidates(
    status: str = "pending",
    q: str | None = None,
    group_id: int | None = Query(None, ge=1),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
) -> dict:
    return review.list_candidates(status, page, page_size, q, group_id)


@router.post("/dup-candidates/{candidate_id}/resolve")
def resolve_candidate(candidate_id: int, payload: ResolveIn) -> dict:
    try:
        result = review.resolve_candidate(
            candidate_id, payload.action, payload.keep_side, payload.back_mode
        )
    except review.ReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return _cleanup_unclaimed_notes(result, payload.delete_unclaimed_notes)


@router.post("/dup-candidates/batch")
def resolve_batch(payload: BatchIn) -> dict:
    try:
        result = review.resolve_batch(
            payload.ids, payload.action, payload.keep_side, payload.keep_sides
        )
    except review.ReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
    return _cleanup_unclaimed_notes(result, payload.delete_unclaimed_notes)


@router.post("/dup-candidates/{candidate_id}/attach-split")
def attach_and_split(candidate_id: int, payload: AttachSplitIn) -> dict:
    try:
        return review_relations.attach_and_split(
            candidate_id, payload.residual_questions, payload.target_kp_ids
        )
    except review.ReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/dup-candidates/{candidate_id}/keep-demote-alias")
def keep_and_demote_alias(candidate_id: int) -> dict:
    try:
        return review_relations.keep_and_demote_alias(candidate_id)
    except review.ReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/dup-candidates/{candidate_id}/absorb-exact-only")
def absorb_exact_only(candidate_id: int) -> dict:
    try:
        return review_relations.absorb_exact_only(candidate_id)
    except review.ReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


def _set(job_id: str, **fields: Any) -> None:
    with _lock:
        job = _jobs.get(job_id)
        if job is not None:
            job.update(fields)


def _run_scan(job_id: str, settings: dict, mode: str) -> None:
    def progress(phase: str, done: int, total: int) -> None:
        _set(job_id, phase=phase, processed=done, total=total)

    _set(job_id, status="running", started_at=utc_now())
    try:
        report = review.scan(settings, progress, mode)
        _set(job_id, status="done", report=report, finished_at=utc_now())
    except Exception as exc:  # noqa: BLE001
        _set(job_id, status="failed", error=str(exc), finished_at=utc_now())


@router.post("/dedupe/scan")
def start_scan(payload: ScanIn | None = None) -> dict:
    mode = (payload or ScanIn()).mode
    if mode not in {"verify", "vector"}:
        raise HTTPException(status_code=400, detail="不支持的扫描模式")
    with _lock:
        if any(job["status"] in _ACTIVE for job in _jobs.values()) or review.is_scanning():
            raise HTTPException(status_code=409, detail="已有全库扫描任务在运行，请稍候")
        if len(_jobs) > 20:
            for job_id in [
                key for key, job in _jobs.items() if job["status"] not in _ACTIVE
            ][: len(_jobs) - 20]:
                _jobs.pop(job_id, None)

        job_id = uuid.uuid4().hex[:12]
        _jobs[job_id] = {
            "job_id": job_id,
            "status": "queued",
            "mode": mode,
            "phase": "排队中",
            "processed": 0,
            "total": 0,
            "report": None,
            "error": None,
            "created_at": utc_now(),
            "started_at": None,
            "finished_at": None,
        }

    settings = load_settings()
    threading.Thread(
        target=_run_scan, args=(job_id, settings, mode), daemon=True
    ).start()
    return {"job_id": job_id, "mode": mode}


@router.get("/dedupe/jobs/{job_id}")
def get_scan_job(job_id: str) -> dict:
    with _lock:
        job = _jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="扫描任务不存在")
        return dict(job)


@router.get("/review/actions")
def list_actions(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=50),
) -> dict:
    return review.list_actions(page, page_size)


@router.post("/review/actions/{action_id}/undo")
def undo_action(action_id: int) -> dict:
    try:
        return review.undo_action(action_id)
    except review.ReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
