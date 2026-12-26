import json
from contextlib import closing
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from ..ai import models as ai_models
from ..db import connect

router = APIRouter(prefix="/api", tags=["settings"])

DEFAULT_SETTINGS: dict[str, Any] = {
    "ai_base_url": "",
    "ai_api_key": "",
    "ai_chat_model": "",
    "ai_disable_thinking": True,
    "ai_thinking_param_mode": "chat_template_kwargs",
    "ai_split_auto_run": False,
    "ai_answer_base_url": "",
    "ai_answer_api_key": "",
    "ai_answer_model": "",
    "ai_answer_reasoning_effort": "",
    "ai_answer_models": [],
    "ai_embedding_base_url": "",
    "ai_embedding_api_key": "",
    "ai_embedding_model": "",
    "ai_embedding_dim": 1024,
    "candidate_current_role": "",
    "candidate_target_role": "",
    "candidate_years": 0,
    "candidate_notes": "",
    "dup_high_threshold": 0.92,
    "dup_low_threshold": 0.82,
    "dup_vector_threshold": 0.92,
    "similar_default_status": "ready",
    "similar_threshold": 0.65,
    "anki_model": "Basic",
    "anki_sync_enabled": True,
    "anki_conflict_guard": True,
}


class SettingsIn(BaseModel):
    ai_base_url: str | None = None
    ai_api_key: str | None = None
    ai_chat_model: str | None = None
    ai_disable_thinking: bool | None = None
    ai_thinking_param_mode: str | None = None
    ai_split_auto_run: bool | None = None
    ai_answer_base_url: str | None = None
    ai_answer_api_key: str | None = None
    ai_answer_model: str | None = None
    ai_answer_reasoning_effort: str | None = None
    ai_answer_models: list[dict[str, Any]] | None = None
    ai_embedding_base_url: str | None = None
    ai_embedding_api_key: str | None = None
    ai_embedding_model: str | None = None
    ai_embedding_dim: int | None = Field(None, ge=1)
    candidate_current_role: str | None = Field(None, max_length=100)
    candidate_target_role: str | None = Field(None, max_length=100)
    candidate_years: int | None = Field(None, ge=0, le=60)
    candidate_notes: str | None = Field(None, max_length=3000)
    dup_high_threshold: float | None = Field(None, ge=0, le=1)
    dup_low_threshold: float | None = Field(None, ge=0, le=1)
    dup_vector_threshold: float | None = Field(None, ge=0, le=1)
    similar_default_status: str | None = None
    similar_threshold: float | None = Field(None, ge=0, le=1)
    anki_model: str | None = None
    anki_sync_enabled: bool | None = None
    anki_conflict_guard: bool | None = None


def load_settings() -> dict[str, Any]:
    values = dict(DEFAULT_SETTINGS)
    with closing(connect()) as conn:
        rows = conn.execute("SELECT key, value FROM setting").fetchall()
    for row in rows:
        if row["key"] not in values:
            continue
        try:
            values[row["key"]] = json.loads(row["value"])
        except json.JSONDecodeError:
            continue
    values["ai_answer_models"] = ai_models.normalize_presets(
        values.get("ai_answer_models")
    )
    return values


@router.get("/settings")
def get_settings() -> dict[str, Any]:
    return load_settings()


@router.put("/settings")
def update_settings(payload: SettingsIn) -> dict[str, Any]:
    updates = payload.model_dump(exclude_unset=True, exclude_none=True)

    effort = updates.get("ai_answer_reasoning_effort")
    if effort is not None and effort not in {
        "",
        "low",
        "medium",
        "high",
        "xhigh",
        "max",
    }:
        raise HTTPException(status_code=400, detail="不支持的思考强度")

    thinking_mode = updates.get("ai_thinking_param_mode")
    if thinking_mode is not None and thinking_mode not in {
        "chat_template_kwargs",
        "reasoning_effort_none",
        "thinking_disabled",
        "none",
    }:
        raise HTTPException(status_code=400, detail="不支持的思考关闭协议")

    if "ai_answer_models" in updates:
        try:
            updates["ai_answer_models"] = ai_models.normalize_presets(
                updates["ai_answer_models"], strict=True
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    merged = {**load_settings(), **updates}
    if merged["dup_high_threshold"] <= merged["dup_low_threshold"]:
        raise HTTPException(status_code=400, detail="去重高阈值必须大于低阈值")

    similar_default = updates.get("similar_default_status")
    if similar_default is not None and similar_default not in {
        "",
        "ready",
        "draft",
    }:
        raise HTTPException(status_code=400, detail="不支持的相似卡默认状态")

    if updates:
        with closing(connect()) as conn, conn:
            conn.executemany(
                "INSERT INTO setting(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                [
                    (key, json.dumps(value, ensure_ascii=False))
                    for key, value in updates.items()
                ],
            )

    return load_settings()
