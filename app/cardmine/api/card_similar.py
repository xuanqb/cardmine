"""卡片详情页相似卡检索与向量索引维护接口。"""

from contextlib import closing

from fastapi import APIRouter, HTTPException, Query

from .. import search, similar
from ..db import connect
from .settings import load_settings

router = APIRouter(prefix="/api", tags=["cards"])


@router.get("/cards/{card_id}/similar")
def get_similar_cards(
    card_id: int,
    threshold: float | None = Query(None, ge=0.0, le=1.0),
    limit: int = Query(similar.DEFAULT_LIMIT, ge=1, le=similar.MAX_LIMIT),
    status: str | None = Query(None),
) -> dict:
    settings = load_settings()
    if threshold is None:
        raw_threshold = settings.get("similar_threshold")
        effective_threshold = (
            similar.DEFAULT_THRESHOLD
            if raw_threshold is None
            else float(raw_threshold)
        )
    else:
        effective_threshold = threshold
    try:
        return similar.find_similar_cards(
            card_id,
            settings,
            threshold=effective_threshold,
            limit=limit,
            status=status,
        )
    except similar.SimilarError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.get("/cards/{card_id}/search")
def search_cards_for_detail(
    card_id: int,
    q: str = Query(""),
    limit: int = Query(search.DEFAULT_SEARCH_LIMIT, ge=1, le=search.MAX_SEARCH_LIMIT),
    status: str | None = Query(None),
) -> dict:
    try:
        return search.search_group_cards(card_id, q, limit=limit, status=status)
    except search.SearchError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.get("/similar/index-status")
def get_back_index_status() -> dict:
    settings = load_settings()
    dim = int(settings.get("ai_embedding_dim") or 1024)
    with closing(connect()) as conn:
        status = similar.back_index_status(conn, dim)
        front = similar.front_index_status(conn, dim)
    return {**status, "front": front, "indexing": similar.is_indexing()}


@router.post("/similar/index-refresh")
def refresh_back_index() -> dict:
    settings = load_settings()
    try:
        return similar.sync_back_index(settings)
    except similar.SimilarError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@router.post("/similar/front-index-refresh")
def refresh_front_index() -> dict:
    settings = load_settings()
    try:
        return similar.sync_front_index(settings)
    except similar.SimilarError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc
