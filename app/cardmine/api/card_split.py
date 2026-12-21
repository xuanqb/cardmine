from contextlib import closing

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import review
from ..ai import AIError, split as ai_split
from ..db import connect
from .cards import _fetch_detail
from .settings import load_settings

router = APIRouter(prefix="/api", tags=["cards"])


class SplitItem(BaseModel):
    front_md: str = Field(min_length=1)
    back_md: str | None = None
    target_kp_id: int | None = Field(None, ge=1)


class SplitSuggestIn(BaseModel):
    front_md: str | None = None
    back_md: str | None = None


class CardSplit(BaseModel):
    items: list[SplitItem] = Field(min_length=2, max_length=10)
    bind_index: int = Field(0, ge=0)


@router.post("/cards/{card_id}/split/suggest")
def suggest_split_card(
    card_id: int, payload: SplitSuggestIn | None = None
) -> dict:
    with closing(connect()) as conn:
        row = conn.execute(
            "SELECT id, front_md, back_md, group_id FROM knowledge_point WHERE id = ?",
            (card_id,),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="卡片不存在")
        note = conn.execute(
            "SELECT 1 FROM anki_sync WHERE kp_id = ? AND anki_note_id IS NOT NULL "
            "LIMIT 1",
            (card_id,),
        ).fetchone()
        if note is not None:
            raise HTTPException(status_code=409, detail="这张卡已推送到 Anki，不能拆")

    settings = load_settings()
    client = ai_split.client_for(settings)
    if not client.configured:
        raise HTTPException(status_code=400, detail="未配置 AI 模型，请先在设置页填写")

    raw_front = payload.front_md if payload is not None else None
    front = (raw_front or "").strip() or (row["front_md"] or "")
    raw_back = payload.back_md if payload is not None else None
    back = (row["back_md"] or "") if raw_back is None else raw_back

    try:
        return ai_split.suggest_split(
            card_id=card_id,
            group_id=row["group_id"],
            front_md=front,
            back_md=back,
            client=client,
            settings=settings,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except AIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post("/cards/{card_id}/split")
def split_card(card_id: int, payload: CardSplit) -> dict:
    try:
        result = review.split_card(
            card_id,
            [item.model_dump() for item in payload.items],
            payload.bind_index,
        )
    except review.ReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    with closing(connect()) as conn:
        result["card"] = _fetch_detail(conn, card_id)
    return result
