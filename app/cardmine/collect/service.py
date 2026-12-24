"""采集流程：抓取 RSS → 清洗 → AI 切题 → 归并 → 自动推送。"""

import hashlib
import json
import re
import threading
import time
import uuid
from contextlib import closing
from dataclasses import asdict, dataclass, field
from typing import Callable

from .. import groups
from ..ai import AIClient, AIError
from ..anki import push_targets
from ..db import connect, utc_now
from ..importer.textfmt import normalize_front
from .chunk import ChunkLimitError, MAX_INPUT_CHARS, build_extract_chunks
from .clean import clean_post
from .extract import extract_mentions
from .skipped import store_skipped_mention
from .merge import Merger, drop_vectors, ensure_module
from .rss import FeedError, fetch_feed

Progress = Callable[[str, int, int], None]

MAX_RETRY_POSTS = 20
MAX_AI_ATTEMPTS = 3

_run_lock = threading.Lock()


def is_running() -> bool:
    return _run_lock.locked()


@dataclass
class FetchReport:
    feeds: int = 0
    items: int = 0
    new_posts: int = 0
    processed_posts: int = 0
    mentions: int = 0
    skipped: int = 0
    attached: int = 0
    created: int = 0
    candidates: int = 0
    ai_failed: int = 0
    embeddings: int = 0
    push: dict | None = None
    errors: list[str] = field(default_factory=list)
    elapsed_ms: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


def _notify(progress: Progress | None, phase: str, done: int, total: int) -> None:
    if progress:
        progress(phase, done, total)


def _start_log(conn, feed_id: int) -> int:
    cursor = conn.execute(
        "INSERT INTO fetch_log(feed_id, started_at) VALUES(?, ?)",
        (feed_id, utc_now()),
    )
    conn.commit()
    return cursor.lastrowid


def _finish_log(
    conn,
    log_id: int,
    items: int,
    new_posts: int,
    all_new: int,
    error: str | None,
) -> None:
    conn.execute(
        "UPDATE fetch_log SET finished_at=?, items=?, new_posts=?, all_new=?, error=? "
        "WHERE id=?",
        (utc_now(), items, new_posts, all_new, error, log_id),
    )
    conn.commit()


def _insert_post(conn, feed_url: str, item) -> int:
    cursor = conn.execute(
        "INSERT INTO post(guid, feed_id, title, author, url, raw_html, clean_md, "
        "fetched_at, ai_status) "
        "VALUES(?, (SELECT id FROM feed WHERE url=?), ?, ?, ?, ?, ?, ?, 'pending')",
        (
            item.guid,
            feed_url,
            item.title,
            item.author,
            item.link,
            item.description,
            clean_post(item.description),
            utc_now(),
        ),
    )
    conn.commit()
    return cursor.lastrowid


def _build_chat_client(settings: dict) -> AIClient:
    return AIClient(
        settings.get("ai_base_url", ""),
        settings.get("ai_api_key", ""),
        settings.get("ai_chat_model", ""),
        settings.get("ai_embedding_model", ""),
        settings.get("ai_embedding_base_url", ""),
        settings.get("ai_embedding_api_key", ""),
        disable_thinking=bool(settings.get("ai_disable_thinking", True)),
        thinking_param_mode=str(
            settings.get("ai_thinking_param_mode") or "chat_template_kwargs"
        ),
    )


def _ai_client(settings: dict) -> AIClient:
    return _build_chat_client(settings)


def _mark_ai_failure(
    conn, post_id: int, message: str, *, abandon: bool = False
) -> None:
    """记录切题失败：写原因、累加次数，确定性超限或达上限后标记 abandoned。"""
    row = conn.execute(
        "SELECT ai_attempts FROM post WHERE id = ?", (post_id,)
    ).fetchone()
    attempts = int(row["ai_attempts"] or 0) + 1 if row is not None else 1
    status = "abandoned" if abandon or attempts >= MAX_AI_ATTEMPTS else "failed"
    conn.execute(
        "UPDATE post SET ai_status = ?, ai_attempts = ?, ai_error = ?, "
        " ai_last_attempt_at = ? WHERE id = ?",
        (status, attempts, message[:500], utc_now(), post_id),
    )


def _post_seen(conn, feed_url: str, item) -> bool:
    """同 guid 或同 feed 同 URL 都算已入库（guid 会随页面改版变化）。"""
    if conn.execute("SELECT 1 FROM post WHERE guid = ?", (item.guid,)).fetchone():
        return True
    return (
        conn.execute(
            "SELECT 1 FROM post p JOIN feed f ON f.id = p.feed_id "
            "WHERE f.url = ? AND p.url = ?",
            (feed_url, item.link),
        ).fetchone()
        is not None
    )


def _dedup_chunk_mentions(mentions: list[dict]) -> list[dict]:
    seen: set[tuple[int, str]] = set()
    merged: list[dict] = []
    for item in mentions:
        unit_no = int(item.get("unit_no") or 0)
        question = str(item.get("question") or "").strip()
        if len(question) < 2:
            continue
        raw_question = str(item.get("raw_question") or question).strip() or question
        norm = normalize_front(question) or re.sub(r"\s+", "", question)
        key = (unit_no, norm)
        if key in seen:
            continue
        seen.add(key)
        merged.append({**item, "question": question, "raw_question": raw_question, "unit_no": unit_no})
    return merged


def _extract_chunk_with_retry(
    client: AIClient,
    post_dict: dict,
    module_paths: list[str],
    group_path: str | None,
    chunk,
) -> list[dict]:
    for attempt in range(2):
        try:
            return extract_mentions(
                client,
                post_dict,
                module_paths,
                group_path,
                chunk=chunk,
            )
        except AIError as exc:
            if (
                attempt == 0
                and not isinstance(exc, ChunkLimitError)
                and "finish_reason=length" not in str(exc)
            ):
                time.sleep(0.5)
                continue
            raise
    return []


def _extract_with_checkpoints(
    conn,
    client: AIClient,
    post_id: int,
    post_dict: dict,
    module_paths: list[str],
    group_path: str | None,
    progress: Progress | None,
) -> list[dict]:
    clean_md = post_dict.get("clean_md") or ""
    chunks = build_extract_chunks(clean_md)
    if not chunks:
        conn.execute("DELETE FROM extract_chunk WHERE post_id = ?", (post_id,))
        conn.commit()
        return []

    content_hash = hashlib.sha256(clean_md.encode("utf-8")).hexdigest()
    now = utc_now()
    conn.execute(
        "DELETE FROM extract_chunk WHERE post_id = ? AND content_hash != ?",
        (post_id, content_hash),
    )
    existing_rows = {
        int(row["chunk_index"]): row
        for row in conn.execute(
            "SELECT chunk_index, status, result_json FROM extract_chunk "
            "WHERE post_id = ? AND content_hash = ?",
            (post_id, content_hash),
        ).fetchall()
    }
    for chunk in chunks:
        if chunk.chunk_index not in existing_rows:
            conn.execute(
                "INSERT INTO extract_chunk"
                "(post_id, content_hash, chunk_index, unit_no, section, status, updated_at) "
                "VALUES(?, ?, ?, ?, ?, 'pending', ?)",
                (
                    post_id,
                    content_hash,
                    chunk.chunk_index,
                    chunk.unit_no,
                    chunk.section or None,
                    now,
                ),
            )
    conn.commit()

    all_mentions: list[dict] = []
    total = len(chunks)
    for pos, chunk in enumerate(chunks):
        _notify(progress, "AI 切题", pos, total)
        row = existing_rows.get(chunk.chunk_index)
        if row is not None and row["status"] == "done" and row["result_json"] is not None:
            try:
                cached = json.loads(row["result_json"])
                if isinstance(cached, list):
                    all_mentions.extend(cached)
                    continue
            except json.JSONDecodeError:
                pass

        try:
            chunk_mentions = _extract_chunk_with_retry(
                client, post_dict, module_paths, group_path, chunk
            )
        except AIError as exc:
            conn.execute(
                "UPDATE extract_chunk SET status = 'failed', error_msg = ?, "
                "attempts = attempts + 1, updated_at = ? "
                "WHERE post_id = ? AND content_hash = ? AND chunk_index = ?",
                (str(exc)[:500], utc_now(), post_id, content_hash, chunk.chunk_index),
            )
            conn.commit()
            if total == 1:
                raise
            raise AIError(f"分块 {chunk.chunk_index + 1}/{total} 失败: {exc}") from exc

        normalized_items = []
        for item in chunk_mentions:
            normalized = dict(item)
            normalized["unit_no"] = int(normalized.get("unit_no", chunk.unit_no) or chunk.unit_no)
            normalized_items.append(normalized)

        conn.execute(
            "UPDATE extract_chunk SET status = 'done', result_json = ?, error_msg = NULL, "
            "attempts = attempts + 1, updated_at = ? "
            "WHERE post_id = ? AND content_hash = ? AND chunk_index = ?",
            (
                json.dumps(normalized_items, ensure_ascii=False),
                utc_now(),
                post_id,
                content_hash,
                chunk.chunk_index,
            ),
        )
        conn.commit()
        all_mentions.extend(normalized_items)

    _notify(progress, "AI 切题", total, total)
    return _dedup_chunk_mentions(all_mentions)


def _process_post(
    conn,
    merger: Merger,
    client: AIClient,
    post_id: int,
    report: FetchReport,
    progress: Progress | None = None,
) -> list[dict]:
    post = conn.execute(
        "SELECT p.*, f.group_id AS feed_group_id "
        "FROM post p JOIN feed f ON f.id = p.feed_id WHERE p.id = ?",
        (post_id,),
    ).fetchone()
    if post is None:
        return []

    group_id = post["feed_group_id"]
    group = groups.get_group(conn, group_id)

    if not client.configured:
        # 配置问题不是内容问题：保持待处理，不累计失败次数
        conn.execute(
            "UPDATE post SET ai_error = ? WHERE id = ?",
            ("未配置 AI，无法切题", post_id),
        )
        conn.commit()
        report.ai_failed += 1
        report.errors.append(f"面经 {post_id}: 未配置 AI，无法切题")
        return []

    module_paths = groups.subtree_paths(conn, group_id) if group is not None else [
        row["path"] for row in conn.execute("SELECT path FROM module ORDER BY path")
    ]
    _notify(progress, "AI 切题", 0, 1)
    try:
        mentions = _extract_with_checkpoints(
            conn,
            client,
            post_id,
            dict(post),
            module_paths,
            group["path"] if group is not None else None,
            progress,
        )
    except AIError as exc:
        _mark_ai_failure(
            conn, post_id, str(exc), abandon=isinstance(exc, ChunkLimitError)
        )
        conn.commit()
        report.ai_failed += 1
        report.errors.append(f"面经 {post_id}: {exc}")
        return []

    conn.execute("DELETE FROM mention WHERE post_id = ?", (post_id,))
    # 立即释放写锁，避免归并阶段的向量/LLM 网络请求阻塞前台写入
    conn.commit()
    report.processed_posts += 1
    _notify(progress, "归并题目", 0, 1)
    items = _store_mentions(conn, merger, post_id, group, group_id, mentions, report)
    _notify(progress, "归并题目", 1, 1)
    conn.execute(
        "UPDATE post SET ai_status='done', ai_error = NULL, ai_last_attempt_at = ? "
        "WHERE id = ?",
        (utc_now(), post_id),
    )
    conn.execute("DELETE FROM extract_chunk WHERE post_id = ?", (post_id,))
    conn.commit()
    return items


def retry_post(settings: dict, post_id: int) -> dict:
    """手动重切一篇面经：清零失败次数后立即执行一次切题。"""
    if not _run_lock.acquire(blocking=False):
        raise RuntimeError("已有采集或导入任务在运行")
    try:
        client = _ai_client(settings)
        report = FetchReport()
        with closing(connect()) as conn:
            post = conn.execute(
                "SELECT id FROM post WHERE id = ?", (post_id,)
            ).fetchone()
            if post is None:
                raise LookupError("面经不存在")
            conn.execute("UPDATE post SET ai_attempts = 0 WHERE id = ?", (post_id,))
            conn.commit()
            merger = Merger(conn, client, settings)
            items = _process_post(conn, merger, client, post_id, report)
    finally:
        _run_lock.release()

    return {
        "post_id": post_id,
        "mentions": len(items),
        "ai_failed": report.ai_failed,
        "errors": report.errors,
    }


def _store_mentions(
    conn,
    merger: Merger,
    post_id: int,
    group,
    group_id: int | None,
    mentions: list[dict],
    report: FetchReport,
) -> list[dict]:
    items: list[dict] = []
    seq_by_raw: dict[tuple[int, str], int] = {}
    new_kps_by_seq: dict[tuple[int, str], set[int]] = {}
    failed_by_seq: dict[tuple[int, str], int] = {}
    next_seq = 1
    for item in mentions:
        unit_no = int(item.get("unit_no") or 0)
        raw_text = str(item.get("raw_question") or item["question"]).strip() or item["question"]
        seq_key = (unit_no, raw_text)
        if seq_key not in seq_by_raw:
            seq_by_raw[seq_key] = next_seq
            next_seq += 1
        seq = seq_by_raw[seq_key]
        if not item.get("reusable", True):
            store_skipped_mention(conn, post_id, unit_no, seq, raw_text, item, report)
            continue
        module_id = (
            ensure_module(conn, item["module"], "ai", group) if item["module"] else None
        )
        # 本轮若已有同 raw_text 的原子问句失败占用了 kp_id IS NULL 唯一槽位，
        # 保留该失败行不覆盖/不删除；后续成功的原子问句直接新建带 kp_id 的行。
        failed_mention_id = failed_by_seq.get(seq_key)
        using_failed_slot = failed_mention_id is not None
        if using_failed_slot:
            mention_id = failed_mention_id
        else:
            existing_unattached = conn.execute(
                "SELECT id FROM mention WHERE post_id = ? AND unit_no = ? AND raw_text = ? "
                "AND kp_id IS NULL AND status != 'skipped'",
                (post_id, unit_no, raw_text),
            ).fetchone()
            if existing_unattached is not None:
                mention_id = int(existing_unattached["id"])
            else:
                cursor = conn.execute(
                    "INSERT INTO mention(post_id, unit_no, seq, raw_text, context_md, status, created_at) "
                    "VALUES(?, ?, ?, ?, ?, 'pending', ?)",
                    (post_id, unit_no, seq, raw_text, item.get("context"), utc_now()),
                )
                mention_id = int(cursor.lastrowid)
        # 调用 embed / LLM 对齐前提交已写入的模块与占位 mention，避免跨 HTTP 持写锁
        conn.commit()
        # 同一原话本轮刚新建的兄弟原子卡跳过向量互撞；命中既有老卡的 attached 不排除，
        # 避免漏掉「后续原子卡 vs 老胖卡」的包含检测。精确匹配仍保持生效以便自然去重。
        action, kp_id = merger.resolve(
            item["question"], module_id, mention_id, group_id,
            exclude_kp_ids=new_kps_by_seq.get(seq_key, ()),
        )
        if action in ("created", "candidate") and kp_id is not None:
            new_kps_by_seq.setdefault(seq_key, set()).add(int(kp_id))
        if kp_id is not None:
            dup_link = conn.execute(
                "SELECT id FROM mention WHERE post_id = ? AND unit_no = ? AND raw_text = ? AND kp_id = ? AND id != ?",
                (post_id, unit_no, raw_text, kp_id, mention_id),
            ).fetchone()
            if dup_link is not None:
                if not using_failed_slot:
                    conn.execute("DELETE FROM mention WHERE id = ?", (mention_id,))
                conn.commit()
                continue
        elif not using_failed_slot:
            failed_by_seq[seq_key] = mention_id
        status = "pending" if action in ("candidate", "failed") else "attached"
        if using_failed_slot and kp_id is not None:
            cursor = conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, context_md, kp_id, status, created_at) "
                "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                (post_id, unit_no, seq, raw_text, item.get("context"), kp_id, status, utc_now()),
            )
            if action == "candidate":
                conn.execute(
                    "UPDATE dup_candidate SET mention_id = ? WHERE mention_id = ? AND right_kp_id = ?",
                    (int(cursor.lastrowid), failed_mention_id, kp_id),
                )
        elif not using_failed_slot:
            conn.execute(
                "UPDATE mention SET kp_id = ?, status = ? WHERE id = ?",
                (kp_id, status, mention_id),
            )
        conn.commit()
        report.mentions += 1
        if action == "attached":
            report.attached += 1
        elif action == "created":
            report.created += 1
        elif action == "candidate":
            report.candidates += 1
        items.append(
            {
                "question": item["question"],
                "raw_question": raw_text,
                "module": item["module"],
                "action": action,
                "kp_id": kp_id,
                "kp_front": _kp_front(conn, kp_id),
            }
        )
    return items


def _kp_front(conn, kp_id: int | None) -> str:
    if kp_id is None:
        return ""
    row = conn.execute(
        "SELECT front_md FROM knowledge_point WHERE id = ?", (kp_id,)
    ).fetchone()
    return row["front_md"] if row is not None else ""


def _manual_client(settings: dict) -> AIClient:
    return _build_chat_client(settings)


def _manual_text(text: str) -> str:
    text = (text or "").strip()
    if not text:
        raise ValueError("面经正文不能为空")
    if len(text) > MAX_INPUT_CHARS:
        raise ValueError(f"正文超过 {MAX_INPUT_CHARS} 字，请拆分后分次导入")
    return text


def _manual_group(conn, group_id: int):
    group = groups.get_group(conn, group_id)
    if group is None:
        raise ValueError("请选择有效的顶层组")
    return group


def _manual_title(title: str | None, text: str) -> str:
    title = (title or "").strip()
    if title:
        return title[:200]
    for line in text.splitlines():
        candidate = line.strip().lstrip("#").strip()
        if candidate and set(candidate) - {"-", "="}:
            return candidate[:200]
    return f"手动导入 {utc_now()[:10]}"


def _manual_feed(conn, group) -> int:
    url = f"manual://group/{group['id']}"
    row = conn.execute("SELECT id FROM feed WHERE url = ?", (url,)).fetchone()
    if row is not None:
        return int(row["id"])
    cursor = conn.execute(
        "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
        "VALUES(?, ?, 0, 60, ?)",
        (url, f"手动导入 · {group['name']}", group["id"]),
    )
    return int(cursor.lastrowid)


def prepare_manual_post(settings: dict, title: str | None, text: str, group_id: int) -> dict:
    """入库前的同步校验，错误直接返回给调用方，不写库。"""
    text = _manual_text(text)
    with closing(connect()) as conn:
        _manual_group(conn, group_id)
    if not _manual_client(settings).configured:
        raise ValueError("未配置 AI，无法切题")
    return {"title": _manual_title(title, text), "text": text}


def run_manual_post(
    settings: dict,
    title: str | None,
    text: str,
    group_id: int,
    progress: Progress | None = None,
) -> dict:
    """把整篇面经当成一个 post 走采集链路：切题、归并、计入出现次数。"""
    started = time.time()
    prepared = prepare_manual_post(settings, title, text, group_id)
    text = prepared["text"]
    if not _run_lock.acquire(blocking=False):
        raise ValueError("采集或导入任务正在运行，请稍后重试")

    try:
        with closing(connect()) as conn:
            group = _manual_group(conn, group_id)
            feed_id = _manual_feed(conn, group)
            cursor = conn.execute(
                "INSERT INTO post"
                "(guid, feed_id, title, author, url, raw_html, clean_md, fetched_at, ai_status) "
                "VALUES(?, ?, ?, '手动导入', NULL, ?, ?, ?, 'pending')",
                (
                    f"manual-{uuid.uuid4().hex}",
                    feed_id,
                    prepared["title"],
                    text,
                    text,
                    utc_now(),
                ),
            )
            post_id = int(cursor.lastrowid)
            conn.commit()

            client = _manual_client(settings)
            merger = Merger(conn, client, settings)
            report = FetchReport()

            _notify(progress, "补全向量", 0, 1)
            if merger.vector_ready:
                report.embeddings += merger.backfill()
                if merger.vector_error:
                    report.errors.append(f"向量检索不可用: {merger.vector_error}")
            _notify(progress, "补全向量", 1, 1)

            items = _process_post(conn, merger, client, post_id, report, progress)
            conn.commit()
    finally:
        _run_lock.release()

    result = report.to_dict()
    result["post_id"] = post_id
    result["title"] = prepared["title"]
    result["items"] = items
    result["elapsed_ms"] = int((time.time() - started) * 1000)
    return result


def delete_manual_post(post_id: int) -> dict:
    """删除手动导入的面经及其独占的未作答卡片。"""
    if not _run_lock.acquire(blocking=False):
        raise ValueError("采集或导入任务正在运行，请稍后重试")

    removed = 0
    try:
        with closing(connect()) as conn:
            post = conn.execute(
                "SELECT p.id, f.url AS feed_url, f.group_id AS feed_group_id "
                "FROM post p JOIN feed f ON f.id = p.feed_id WHERE p.id = ?",
                (post_id,),
            ).fetchone()
            if post is None:
                raise ValueError("面经不存在")
            if not (post["feed_url"] or "").startswith("manual://"):
                raise ValueError("只能删除手动导入的面经")

            kp_ids = [
                int(row["kp_id"])
                for row in conn.execute(
                    "SELECT DISTINCT kp_id FROM mention "
                    "WHERE post_id = ? AND kp_id IS NOT NULL",
                    (post_id,),
                )
            ]
            conn.execute("DELETE FROM mention WHERE post_id = ?", (post_id,))
            conn.execute("DELETE FROM post WHERE id = ?", (post_id,))

            modules: set[int] = set()
            for kp_id in kp_ids:
                if conn.execute(
                    "SELECT 1 FROM mention WHERE kp_id = ?", (kp_id,)
                ).fetchone():
                    continue
                row = conn.execute(
                    "SELECT module_id, status FROM knowledge_point WHERE id = ?",
                    (kp_id,),
                ).fetchone()
                if row is None or row["status"] != "draft":
                    continue
                if row["module_id"]:
                    modules.add(int(row["module_id"]))
                drop_vectors(conn, kp_id)
                conn.execute("DELETE FROM knowledge_point WHERE id = ?", (kp_id,))
                removed += 1

            for module_id in sorted(modules, reverse=True):
                if conn.execute(
                    "SELECT 1 FROM module WHERE parent_id = ?", (module_id,)
                ).fetchone():
                    continue
                if conn.execute(
                    "SELECT 1 FROM knowledge_point WHERE module_id = ?", (module_id,)
                ).fetchone():
                    continue
                if conn.execute(
                    "SELECT 1 FROM kp_alias WHERE module_id = ?", (module_id,)
                ).fetchone():
                    continue
                conn.execute("DELETE FROM module WHERE id = ?", (module_id,))
            conn.commit()
    finally:
        _run_lock.release()

    return {"post_id": post_id, "removed_cards": removed}


def _auto_push(
    settings: dict, progress: Progress | None, report: FetchReport
) -> None:
    _notify(progress, "推送 Anki", 0, 1)
    try:
        result = push_targets(
            settings["anki_model"],
            settings["anki_sync_enabled"],
            settings.get("anki_conflict_guard", True),
            progress,
        )
        report.push = {
            key: result.get(key, 0)
            for key in ("changed", "added", "updated", "failed")
        }
        report.push["sync"] = result.get("sync", "skipped")
        if result.get("errors"):
            report.errors.extend(result["errors"][:5])
    except Exception as exc:  # noqa: BLE001 - 推送失败不影响抓取结果
        report.errors.append(f"自动推送失败: {exc}")
    finally:
        _notify(progress, "推送 Anki", 1, 1)


def run_fetch(settings: dict, progress: Progress | None = None) -> dict:
    if not _run_lock.acquire(blocking=False):
        raise RuntimeError("已有采集任务在运行")
    try:
        return _run_fetch(settings, progress)
    finally:
        _run_lock.release()


def _run_fetch(settings: dict, progress: Progress | None = None) -> dict:
    started = time.time()
    report = FetchReport()
    client = _ai_client(settings)

    with closing(connect()) as conn:
        feeds = conn.execute(
            "SELECT id, url FROM feed WHERE enabled = 1 ORDER BY id"
        ).fetchall()
    report.feeds = len(feeds)

    with closing(connect()) as conn:
        merger = Merger(conn, client, settings)
        _notify(progress, "补全向量", 0, 1)
        report.embeddings = merger.backfill()
        _notify(progress, "补全向量", 1, 1)
        if merger.vector_error:
            report.errors.append(f"向量检索不可用: {merger.vector_error}")

        total = len(feeds)
        for index, feed in enumerate(feeds, start=1):
            _notify(progress, "抓取 RSS", index - 1, total)
            log_id = _start_log(conn, feed["id"])
            try:
                items = fetch_feed(feed["url"])
            except FeedError as exc:
                _finish_log(conn, log_id, 0, 0, 0, str(exc))
                report.errors.append(str(exc))
                continue

            report.items += len(items)
            new_posts = 0
            for seq, item in enumerate(items, start=1):
                _notify(progress, f"抓取 RSS · {index}/{total}", seq, len(items))
                if _post_seen(conn, feed["url"], item):
                    continue
                post_id = _insert_post(conn, feed["url"], item)
                new_posts += 1
                _notify(progress, "AI 切题", new_posts, len(items))
                _process_post(conn, merger, client, post_id, report)

            all_new = 1 if len(items) >= 6 and new_posts == len(items) else 0
            conn.execute(
                "UPDATE feed SET last_fetched_at = ? WHERE id = ?",
                (utc_now(), feed["id"]),
            )
            _finish_log(conn, log_id, len(items), new_posts, all_new, None)
            report.new_posts += new_posts
            _notify(progress, "抓取 RSS", index, total)

        pending = conn.execute(
            "SELECT id FROM post WHERE ai_status IN ('pending', 'failed') "
            "ORDER BY id LIMIT ?",
            (MAX_RETRY_POSTS,),
        ).fetchall()
        for index, row in enumerate(pending, start=1):
            _notify(progress, "重试切题", index, len(pending))
            _process_post(conn, merger, client, row["id"], report)

        if merger.vector_ready:
            _notify(progress, "补全向量", 0, 1)
            report.embeddings += merger.backfill()
            _notify(progress, "补全向量", 1, 1)

    _auto_push(settings, progress, report)
    report.elapsed_ms = int((time.time() - started) * 1000)
    return report.to_dict()
