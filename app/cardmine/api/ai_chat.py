"""卡片 AI 多轮对话接口：线程管理、后台生成、SSE 订阅/续接与当前答案。"""

import asyncio
import json
import logging
import threading
import time
from contextlib import closing
from dataclasses import dataclass, field

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..ai import AIError, chat
from ..ai import models as ai_models
from ..db import connect
from .cards import get_card
from .settings import load_settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["ai-chat"])

FLUSH_INTERVAL_SECONDS = 1.5
_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}


@dataclass
class _ChatRun:
    card_id: int
    thread_id: int
    message_id: int
    parts: list[str] = field(default_factory=list)
    done: bool = False
    stopped: bool = False
    error: str | None = None
    final_message: dict | None = None
    task: asyncio.Task | None = None
    subscribers: set[asyncio.Queue] = field(default_factory=set)
    last_flush: float = 0.0


_runs_by_card: dict[int, _ChatRun] = {}
_runs_by_thread: dict[int, _ChatRun] = {}
_pending_cards: set[int] = set()
_runs_lock = threading.Lock()


class ThreadIn(BaseModel):
    title: str = ""
    model_preset_id: str | None = None


class ThreadPatchIn(BaseModel):
    model_preset_id: str | None = None


class MessageIn(BaseModel):
    content: str = Field(..., min_length=1)
    model_preset_id: str | None = None


class RetryIn(BaseModel):
    model_preset_id: str | None = None


class NewThreadMessageIn(BaseModel):
    title: str = ""
    content: str = Field(..., min_length=1)
    model_preset_id: str | None = None


class GatewayModelsIn(BaseModel):
    base_url: str = ""
    api_key: str = ""


def _sse(event: str, payload: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _reserve_card(card_id: int) -> None:
    with _runs_lock:
        if card_id in _runs_by_card or card_id in _pending_cards:
            raise HTTPException(status_code=409, detail="这张卡已有 AI 回复正在生成")
        _pending_cards.add(card_id)


def _release_pending(card_id: int) -> None:
    with _runs_lock:
        _pending_cards.discard(card_id)


def _register_run(run: _ChatRun) -> None:
    with _runs_lock:
        _pending_cards.discard(run.card_id)
        _runs_by_card[run.card_id] = run
        _runs_by_thread[run.thread_id] = run


def _unregister_run(run: _ChatRun) -> None:
    with _runs_lock:
        if _runs_by_card.get(run.card_id) is run:
            _runs_by_card.pop(run.card_id, None)
        if _runs_by_thread.get(run.thread_id) is run:
            _runs_by_thread.pop(run.thread_id, None)


def _get_run_by_card(card_id: int) -> _ChatRun | None:
    with _runs_lock:
        return _runs_by_card.get(card_id)


def _get_run_by_thread(thread_id: int) -> _ChatRun | None:
    with _runs_lock:
        return _runs_by_thread.get(thread_id)


def _broadcast(run: _ChatRun, event: str, payload: dict) -> None:
    for queue in list(run.subscribers):
        queue.put_nowait((event, payload))


def _finalize_partial(run: _ChatRun) -> dict | None:
    content = "".join(run.parts).strip()
    if not content:
        chat.delete_message(run.message_id)
        return None
    try:
        return chat.update_message(run.message_id, content, "interrupted")
    except LookupError:
        return None


def _flush_streaming(run: _ChatRun) -> None:
    content = "".join(run.parts)
    if not content:
        return
    try:
        chat.update_message(run.message_id, content, "streaming")
    except LookupError:
        return


async def _execute_run(run: _ChatRun, client, messages: list[dict]) -> None:
    try:
        async for delta in client.chat_text_stream(messages):
            run.parts.append(delta)
            _broadcast(run, "delta", {"text": delta, "message_id": run.message_id})
            now = time.monotonic()
            if now - run.last_flush >= FLUSH_INTERVAL_SECONDS:
                _flush_streaming(run)
                run.last_flush = now
        content = "".join(run.parts).strip()
        if not content:
            raise AIError("模型返回空内容")
        message = chat.update_message(run.message_id, content, "done")
        run.final_message = message
        run.done = True
        _broadcast(run, "done", {"message": message})
    except asyncio.CancelledError:
        message = _finalize_partial(run)
        run.final_message = message
        run.stopped = True
        run.done = True
        _broadcast(run, "interrupted", {"message": message})
        raise
    except AIError as exc:
        message = _finalize_partial(run)
        run.final_message = message
        run.error = str(exc)
        run.done = True
        payload: dict = {"message": str(exc)}
        if message is not None:
            payload["message_id"] = message["id"]
        _broadcast(run, "error", payload)
    except Exception as exc:  # noqa: BLE001 - 流式响应必须给出可读错误
        logger.exception("AI 对话生成失败")
        message = _finalize_partial(run)
        run.final_message = message
        error_text = f"生成失败：{exc}"
        run.error = error_text
        run.done = True
        payload = {"message": error_text}
        if message is not None:
            payload["message_id"] = message["id"]
        _broadcast(run, "error", payload)
    finally:
        run.done = True
        _unregister_run(run)
        for queue in list(run.subscribers):
            queue.put_nowait(None)
        run.subscribers.clear()


async def _iter_subscription(
    run: _ChatRun, queue: asyncio.Queue, first_event: tuple[str, dict]
):
    try:
        yield _sse(first_event[0], first_event[1])
        while True:
            item = await queue.get()
            if item is None:
                break
            yield _sse(item[0], item[1])
    finally:
        run.subscribers.discard(queue)


def _start_run_stream(
    *,
    card_id: int,
    thread_id: int,
    client,
    messages: list[dict],
    started_payload: dict,
    model_label: str | None = None,
) -> StreamingResponse:
    placeholder = chat.append_message(
        thread_id, "assistant", "", "streaming", model_label=model_label
    )
    run = _ChatRun(
        card_id=card_id,
        thread_id=thread_id,
        message_id=placeholder["id"],
        last_flush=time.monotonic(),
    )
    queue: asyncio.Queue = asyncio.Queue()
    run.subscribers.add(queue)
    _register_run(run)
    run.task = asyncio.create_task(_execute_run(run, client, messages))
    started_payload["message_id"] = placeholder["id"]
    started_payload["thread_id"] = thread_id
    if model_label:
        started_payload["model_label"] = model_label
    return StreamingResponse(
        _iter_subscription(run, queue, ("started", started_payload)),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


async def stop_all_runs() -> None:
    with _runs_lock:
        runs = list(_runs_by_thread.values())
    for run in runs:
        if run.task and not run.task.done():
            run.stopped = True
            run.task.cancel()
    if runs:
        await asyncio.gather(
            *(run.task for run in runs if run.task is not None),
            return_exceptions=True,
        )


def _require_configured_client(settings: dict, preset: dict | None = None):
    client = chat.client_for(settings, preset=preset)
    if not client.configured:
        raise HTTPException(status_code=400, detail="未配置 AI 模型，请先在设置页填写")
    return client


@router.get("/ai/chat-models")
def get_chat_models() -> dict:
    return ai_models.list_chat_models(load_settings())


@router.post("/ai/models")
def fetch_models(payload: GatewayModelsIn) -> dict:
    settings = load_settings()
    try:
        return ai_models.fetch_gateway_models(
            settings, base_url=payload.base_url, api_key=payload.api_key
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except AIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/cards/{card_id}/ai-threads")
def list_threads(card_id: int) -> dict:
    try:
        threads = chat.list_threads(card_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    active_run = _get_run_by_card(card_id)
    active_thread_id = active_run.thread_id if active_run else None
    for item in threads:
        item["generating"] = item["id"] == active_thread_id
    return {"threads": threads, "active_thread_id": active_thread_id}


@router.post("/cards/{card_id}/ai-threads")
def create_thread(card_id: int, payload: ThreadIn) -> dict:
    settings = load_settings()
    preset = ai_models.resolve_chat_model(settings, payload.model_preset_id)
    try:
        thread = chat.create_thread(card_id, model_preset_id=preset["id"])
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if payload.title.strip():
        title = payload.title.strip()[:60]
        with closing(connect()) as conn, conn:
            conn.execute(
                "UPDATE ai_thread SET title = ? WHERE id = ?",
                (title, thread["id"]),
            )
        thread["title"] = title
    thread["generating"] = False
    return {"thread": thread}


@router.patch("/ai-threads/{thread_id}")
def update_thread(thread_id: int, payload: ThreadPatchIn) -> dict:
    settings = load_settings()
    preset = ai_models.resolve_chat_model(settings, payload.model_preset_id)
    try:
        thread = chat.set_thread_model(thread_id, preset["id"])
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    thread["generating"] = _get_run_by_thread(thread_id) is not None
    return {"thread": thread}


@router.post("/cards/{card_id}/ai-threads/send")
async def create_thread_and_send(card_id: int, payload: NewThreadMessageIn):
    settings = load_settings()
    preset = ai_models.resolve_chat_model(settings, payload.model_preset_id)
    client = _require_configured_client(settings, preset)
    content = payload.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="消息内容不能为空")

    try:
        chat.list_threads(card_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    _reserve_card(card_id)
    created_thread_id: int | None = None
    try:
        thread = chat.create_thread(card_id, model_preset_id=preset["id"])
        created_thread_id = int(thread["id"])
        title = payload.title.strip()[:60]
        if title:
            with closing(connect()) as conn, conn:
                conn.execute(
                    "UPDATE ai_thread SET title = ? WHERE id = ?",
                    (title, created_thread_id),
                )
            thread["title"] = title
        else:
            thread["title"] = chat.title_from(content)
        user_message = chat.append_message(created_thread_id, "user", content)
        messages = chat.build_messages(settings, created_thread_id)
        thread["message_count"] = 1
        thread["generating"] = True
        return _start_run_stream(
            card_id=card_id,
            thread_id=created_thread_id,
            client=client,
            messages=messages,
            started_payload={
                "thread": thread,
                "user_message": user_message,
                "model_preset_id": preset["id"],
            },
            model_label=preset["display_label"] if preset["model"] else None,
        )
    except Exception:
        _release_pending(card_id)
        if created_thread_id is not None:
            try:
                chat.delete_thread(created_thread_id)
            except LookupError:
                pass
        raise


@router.delete("/ai-threads/{thread_id}")
def delete_thread(thread_id: int) -> dict:
    if _get_run_by_thread(thread_id) is not None:
        raise HTTPException(
            status_code=409, detail="该对话正在生成中，请先停止后再删除"
        )
    try:
        chat.delete_thread(thread_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"deleted": thread_id}


@router.get("/ai-threads/{thread_id}/messages")
def list_messages(thread_id: int) -> dict:
    try:
        messages = chat.list_messages(thread_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    active_run = _get_run_by_thread(thread_id)
    return {
        "messages": messages,
        "generating": active_run is not None,
        "streaming_message_id": active_run.message_id if active_run else None,
    }


@router.post("/ai-threads/{thread_id}/messages")
async def send_message(thread_id: int, payload: MessageIn):
    settings = load_settings()
    try:
        thread = chat.get_thread(thread_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    requested_id = (
        payload.model_preset_id
        if payload.model_preset_id is not None
        else thread.get("model_preset_id")
    )
    preset = ai_models.resolve_chat_model(settings, requested_id)
    client = _require_configured_client(settings, preset)
    content = payload.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="消息内容不能为空")

    card_id = int(thread["kp_id"])
    _reserve_card(card_id)
    try:
        chat.set_thread_model(thread_id, preset["id"])
        user_message = chat.append_message(thread_id, "user", content)
        messages = chat.build_messages(settings, thread_id)
        return _start_run_stream(
            card_id=card_id,
            thread_id=thread_id,
            client=client,
            messages=messages,
            started_payload={
                "user_message": user_message,
                "model_preset_id": preset["id"],
            },
            model_label=preset["display_label"] if preset["model"] else None,
        )
    except Exception:
        _release_pending(card_id)
        raise


@router.post("/ai-threads/{thread_id}/retry")
async def retry_thread(thread_id: int, payload: RetryIn | None = None):
    settings = load_settings()
    try:
        thread = chat.get_thread(thread_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    requested_id = (
        payload.model_preset_id
        if payload is not None and payload.model_preset_id is not None
        else thread.get("model_preset_id")
    )
    preset = ai_models.resolve_chat_model(settings, requested_id)
    client = _require_configured_client(settings, preset)
    card_id = int(thread["kp_id"])
    _reserve_card(card_id)
    try:
        latest = chat.latest_message(thread_id)
        if latest is None:
            raise HTTPException(status_code=400, detail="当前对话没有可重试的消息")
        if latest["role"] == "assistant" and latest["status"] == "interrupted":
            chat.delete_message(int(latest["id"]))
        elif latest["role"] != "user":
            raise HTTPException(
                status_code=400, detail="只能重试未完成或尚未回复的消息"
            )
        chat.set_thread_model(thread_id, preset["id"])
        messages = chat.build_messages(settings, thread_id)
        return _start_run_stream(
            card_id=card_id,
            thread_id=thread_id,
            client=client,
            messages=messages,
            started_payload={
                "retried": True,
                "model_preset_id": preset["id"],
            },
            model_label=preset["display_label"] if preset["model"] else None,
        )
    except Exception:
        _release_pending(card_id)
        raise


@router.get("/ai-threads/{thread_id}/stream")
async def stream_thread(thread_id: int):
    run = _get_run_by_thread(thread_id)
    if run is None or run.done:
        try:
            chat.get_thread(thread_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        async def _ended():
            yield _sse("ended", {"thread_id": thread_id})

        return StreamingResponse(
            _ended(), media_type="text/event-stream", headers=_SSE_HEADERS
        )

    snapshot = {
        "thread_id": run.thread_id,
        "message_id": run.message_id,
        "text": "".join(run.parts),
    }
    queue: asyncio.Queue = asyncio.Queue()
    run.subscribers.add(queue)
    return StreamingResponse(
        _iter_subscription(run, queue, ("snapshot", snapshot)),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )


@router.post("/ai-threads/{thread_id}/stop")
async def stop_thread(thread_id: int) -> dict:
    run = _get_run_by_thread(thread_id)
    if run is None:
        return {"stopped": False, "generating": False, "message": None}
    if run.task and not run.task.done():
        run.stopped = True
        run.task.cancel()
        await asyncio.gather(run.task, return_exceptions=True)
    return {
        "stopped": True,
        "generating": False,
        "message": run.final_message,
    }


@router.post("/ai-threads/{thread_id}/messages/{message_id}/answer")
def set_current_answer(thread_id: int, message_id: int) -> dict:
    try:
        card_id = chat.set_answer(thread_id, message_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return get_card(card_id)


@router.delete("/cards/{card_id}/ai-answer")
def clear_answer(card_id: int) -> dict:
    with closing(connect()) as conn, conn:
        row = conn.execute(
            "SELECT id FROM knowledge_point WHERE id = ?", (card_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="卡片不存在")
        conn.execute(
            "UPDATE knowledge_point SET ai_back_md = NULL, ai_status = 'none', "
            "ai_error = NULL, ai_generated_at = NULL, ai_answer_message_id = NULL "
            "WHERE id = ?",
            (card_id,),
        )
    return get_card(card_id)
