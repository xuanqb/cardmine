"""卡片详情页相似卡检索：合并同组正面向量与背面分块向量，只读返回 Top-N 结果。"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import sqlite3
import struct
import threading
import time
from contextlib import closing

from .ai import AIClient, AIError
from .collect.merge import VectorStore, backfill_embeddings
from .db import connect

logger = logging.getLogger(__name__)

try:
    import numpy as np
except ImportError:  # pragma: no cover - 无 numpy 环境降级为纯 Python
    np = None

DEFAULT_THRESHOLD = 0.65
DEFAULT_LIMIT = 10
MAX_LIMIT = 200
SIMILAR_STATUSES = ("draft", "ready")
MAX_CHUNK_CHARS = 450
MIN_CHUNK_CHARS = 50
MAX_BACK_EMBED_CHARS = 1200
EMBED_BATCH_SIZE = 32

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.*)$")
_IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]+\)")
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_BLANK_RE = re.compile(r"\n{3,}")

_index_lock = threading.Lock()


class SimilarError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def is_indexing() -> bool:
    return _index_lock.locked()


def _blob(vector: list[float]) -> bytes:
    return struct.pack(f"{len(vector)}f", *vector)


def _unblob(raw: bytes, dim: int) -> tuple[float, ...]:
    return struct.unpack(f"{dim}f", raw)


def _normalize_py(vec: tuple[float, ...] | list[float]) -> tuple[float, ...] | None:
    norm_sq = math.sumprod(vec, vec)
    if norm_sq <= 0.0:
        return None
    inv = 1.0 / math.sqrt(norm_sq)
    return tuple(x * inv for x in vec)


def _back_hash(front_md: str, back_md: str) -> str:
    return hashlib.sha256(f"{front_md}\0{back_md}".encode("utf-8")).hexdigest()


def _build_client(settings: dict) -> AIClient:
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


def clean_back_md(text: str) -> str:
    """移除图片语法与内联 HTML 标签，保留 Markdown 结构。"""
    cleaned = _IMG_RE.sub("", text or "")
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _BLANK_RE.sub("\n\n", cleaned)
    return cleaned.strip()


def split_back_chunks(
    front_md: str,
    back_md: str,
    max_chars: int = MAX_CHUNK_CHARS,
    min_chars: int = MIN_CHUNK_CHARS,
) -> list[dict]:
    """按标题、分隔线与空行切分背面正文，生成带问题与小节前缀的分块。"""
    cleaned = clean_back_md(back_md)
    if not cleaned:
        return []

    sections: list[tuple[str, list[str]]] = []
    cur_heading = ""
    cur_lines: list[str] = []
    in_code = False
    for line in cleaned.split("\n"):
        if line.strip().startswith("```"):
            in_code = not in_code
            cur_lines.append(line)
            continue
        if not in_code:
            match = _HEADING_RE.match(line.strip())
            if match:
                if cur_lines:
                    sections.append((cur_heading, cur_lines))
                    cur_lines = []
                cur_heading = match.group(2).strip()
                continue
            if line.strip() == "---":
                if cur_lines:
                    sections.append((cur_heading, cur_lines))
                    cur_lines = []
                continue
        cur_lines.append(line)
    if cur_lines:
        sections.append((cur_heading, cur_lines))

    raw_chunks: list[dict] = []
    for heading, lines in sections:
        body = "\n".join(lines).strip()
        if not body:
            continue
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body) if p.strip()]
        buf = ""
        for para in paragraphs:
            if not buf:
                buf = para
            elif len(buf) + 2 + len(para) <= max_chars:
                buf = f"{buf}\n\n{para}"
            else:
                raw_chunks.append({"heading": heading, "text": buf})
                if len(para) > int(max_chars * 1.5):
                    sub_buf = ""
                    for ln in para.split("\n"):
                        if not sub_buf:
                            sub_buf = ln
                        elif len(sub_buf) + 1 + len(ln) <= max_chars:
                            sub_buf = f"{sub_buf}\n{ln}"
                        else:
                            raw_chunks.append({"heading": heading, "text": sub_buf})
                            sub_buf = ln
                    buf = sub_buf
                else:
                    buf = para
        if buf:
            raw_chunks.append({"heading": heading, "text": buf})

    merged: list[dict] = []
    for chunk in raw_chunks:
        if (
            len(chunk["text"]) < min_chars
            and merged
            and merged[-1]["heading"] == chunk["heading"]
            and len(merged[-1]["text"]) + len(chunk["text"]) < int(max_chars * 1.5)
        ):
            merged[-1]["text"] += "\n\n" + chunk["text"]
        elif len(chunk["text"]) < 20:
            continue
        else:
            merged.append(chunk)

    if not merged:
        return [{"chunk_index": 0, "heading": "", "text": cleaned}]

    return [
        {
            "chunk_index": idx,
            "heading": chunk["heading"],
            "text": chunk["text"],
        }
        for idx, chunk in enumerate(merged)
    ]


def _format_emb_text(front_md: str, heading: str, text: str) -> str:
    emb_body = _CODE_FENCE_RE.sub(
        lambda m: m.group(0)[:250] + ("..." if len(m.group(0)) > 250 else ""),
        text,
    )
    prefix = f"问题：{front_md}\n"
    if heading:
        prefix += f"小节：{heading}\n"
    return (prefix + emb_body)[:MAX_BACK_EMBED_CHARS]


def delete_back_chunks(conn: sqlite3.Connection, kp_id: int) -> None:
    """删除单张卡片的背面分块索引（不触碰正面向量）。"""
    conn.execute("DELETE FROM kp_back_chunk WHERE kp_id = ?", (kp_id,))


def front_index_status(conn: sqlite3.Connection, dim: int) -> dict[str, int]:
    """统计正面向量（vec_kp / kp_embedding）覆盖情况，口径与 backfill_embeddings 一致。"""
    total = int(conn.execute("SELECT COUNT(*) FROM knowledge_point").fetchone()[0])
    try:
        store = VectorStore(conn, dim)
    except sqlite3.Error:
        return {"total_cards": total, "indexed_cards": 0, "missing_cards": total}
    if store.kind == "vec":
        missing = int(
            conn.execute(
                "SELECT COUNT(*) FROM knowledge_point kp "
                "LEFT JOIN vec_kp v ON v.kp_id = kp.id "
                "LEFT JOIN kp_embedding_meta m ON m.kp_id = kp.id "
                "WHERE v.kp_id IS NULL OR m.front_norm IS NULL "
                "OR m.front_norm != kp.front_norm"
            ).fetchone()[0]
        )
    else:
        missing = int(
            conn.execute(
                "SELECT COUNT(*) FROM knowledge_point kp "
                "LEFT JOIN kp_embedding e ON e.kp_id = kp.id AND e.dim = ? "
                "LEFT JOIN kp_embedding_meta m ON m.kp_id = kp.id "
                "WHERE e.kp_id IS NULL OR m.front_norm IS NULL "
                "OR m.front_norm != kp.front_norm",
                (dim,),
            ).fetchone()[0]
        )
    return {
        "total_cards": total,
        "indexed_cards": max(0, total - missing),
        "missing_cards": missing,
    }


def sync_front_index(settings: dict) -> dict:
    """手动补齐所有缺失或过期（front_norm 不匹配）的正面向量。"""
    client = _build_client(settings)
    if not client.embeddings_configured:
        raise SimilarError("未配置 Embedding 模型，无法补齐正面向量")
    if not _index_lock.acquire(blocking=False):
        raise SimilarError("向量索引正在刷新，请稍候", 409)

    started = time.time()
    dim = int(settings.get("ai_embedding_dim") or 1024)
    try:
        with closing(connect()) as conn:
            try:
                store = VectorStore(conn, dim)
            except sqlite3.Error as exc:
                raise SimilarError(f"正面向量索引不可用: {exc}", 500) from exc
            try:
                embedded = backfill_embeddings(conn, client, store)
            except AIError as exc:
                raise SimilarError(f"正面向量补齐失败: {exc}", 502) from exc
            status = front_index_status(conn, dim)
            return {
                **status,
                "embedded_cards": embedded,
                "elapsed_ms": int((time.time() - started) * 1000),
            }
    finally:
        _index_lock.release()


def refresh_card_vectors(
    card_id: int,
    settings: dict,
    *,
    refresh_front: bool = False,
    refresh_back: bool = False,
) -> None:
    """单卡保存后的 best-effort 后台向量更新：失败仅记日志，不影响保存结果。"""
    if not refresh_front and not refresh_back:
        return
    client = _build_client(settings)
    if not client.embeddings_configured:
        return
    if not _index_lock.acquire(blocking=False):
        logger.info("跳过单卡 %s 向量刷新：全量索引刷新进行中", card_id)
        return

    dim = int(settings.get("ai_embedding_dim") or 1024)
    try:
        with closing(connect()) as conn:
            row = conn.execute(
                "SELECT id, front_md, back_md, front_norm, status "
                "FROM knowledge_point WHERE id = ?",
                (card_id,),
            ).fetchone()
            if row is None:
                return
            front_md = row["front_md"] or ""
            back_md = row["back_md"] or ""
            front_norm = row["front_norm"] or ""
            status = row["status"] or ""

            if status == "archived":
                delete_back_chunks(conn, card_id)
                conn.commit()
                return

            if refresh_front and front_md.strip():
                vector = client.embed([front_md[:2000]])[0]
                latest = conn.execute(
                    "SELECT front_norm FROM knowledge_point WHERE id = ?", (card_id,)
                ).fetchone()
                if latest is not None and (latest["front_norm"] or "") == front_norm:
                    store = VectorStore(conn, dim)
                    store.store(card_id, vector, front_norm)
                    conn.commit()

            if refresh_back:
                if not back_md.strip():
                    delete_back_chunks(conn, card_id)
                    conn.commit()
                    return
                cur_hash = _back_hash(front_md, back_md)
                existing = conn.execute(
                    "SELECT DISTINCT back_hash FROM kp_back_chunk WHERE kp_id = ?",
                    (card_id,),
                ).fetchone()
                if existing is not None and existing["back_hash"] == cur_hash:
                    return
                chunks = split_back_chunks(front_md, back_md)
                texts = [
                    _format_emb_text(front_md, ch["heading"], ch["text"])
                    for ch in chunks
                ]
                vectors = client.embed(texts) if texts else []
                latest = conn.execute(
                    "SELECT front_md, back_md, status FROM knowledge_point WHERE id = ?",
                    (card_id,),
                ).fetchone()
                if (
                    latest is None
                    or (latest["status"] or "") == "archived"
                    or _back_hash(latest["front_md"] or "", latest["back_md"] or "")
                    != cur_hash
                ):
                    return
                delete_back_chunks(conn, card_id)
                for ch, vec in zip(chunks, vectors):
                    chunk_id = int(
                        conn.execute(
                            "INSERT INTO kp_back_chunk(kp_id, chunk_index, heading, text, back_hash) "
                            "VALUES(?, ?, ?, ?, ?)",
                            (card_id, ch["chunk_index"], ch["heading"], ch["text"], cur_hash),
                        ).lastrowid
                    )
                    conn.execute(
                        "INSERT INTO kp_back_embedding(chunk_id, dim, vector) VALUES(?, ?, ?)",
                        (chunk_id, dim, _blob(vec)),
                    )
                conn.commit()
    except Exception:  # noqa: BLE001 - best-effort 后台任务不可影响保存
        logger.warning("单卡 %s 后台向量更新失败", card_id, exc_info=True)
    finally:
        _index_lock.release()


def back_index_status(conn: sqlite3.Connection, dim: int) -> dict[str, int]:
    """统计未归档有背面卡片的背面分块向量索引覆盖情况。"""
    cards = conn.execute(
        "SELECT id, front_md, back_md FROM knowledge_point "
        "WHERE status != 'archived' AND length(trim(back_md)) > 0"
    ).fetchall()
    live_hashes = {
        int(row["id"]): _back_hash(row["front_md"] or "", row["back_md"] or "")
        for row in cards
    }
    chunk_rows = conn.execute(
        "SELECT c.kp_id, c.back_hash, "
        "COUNT(*) AS total, "
        "SUM(CASE WHEN e.chunk_id IS NOT NULL THEN 1 ELSE 0 END) AS ready "
        "FROM kp_back_chunk c "
        "LEFT JOIN kp_back_embedding e ON e.chunk_id = c.id AND e.dim = ? "
        "GROUP BY c.kp_id, c.back_hash",
        (dim,),
    ).fetchall()
    indexed = 0
    for row in chunk_rows:
        kp_id = int(row["kp_id"])
        expected = live_hashes.get(kp_id)
        if expected is not None and row["back_hash"] == expected and row["ready"] == row["total"]:
            indexed += 1
    total_chunks = int(
        conn.execute(
            "SELECT COUNT(*) FROM kp_back_embedding WHERE dim = ?", (dim,)
        ).fetchone()[0]
    )
    return {
        "answered_cards": len(cards),
        "indexed_cards": indexed,
        "stale_cards": max(0, len(cards) - indexed),
        "chunks": total_chunks,
    }


def sync_back_index(settings: dict) -> dict:
    """按 back_hash 增量刷新背面分块向量索引，不改动任何卡片或别名。"""
    client = _build_client(settings)
    if not client.embeddings_configured:
        raise SimilarError("未配置 Embedding 模型，无法刷新背面索引")
    if not _index_lock.acquire(blocking=False):
        raise SimilarError("背面索引正在刷新，请稍候", 409)

    started = time.time()
    dim = int(settings.get("ai_embedding_dim") or 1024)
    try:
        with closing(connect()) as conn:
            cards = conn.execute(
                "SELECT id, front_md, back_md FROM knowledge_point "
                "WHERE status != 'archived' AND length(trim(back_md)) > 0 ORDER BY id"
            ).fetchall()
            live_hashes = {
                int(row["id"]): _back_hash(row["front_md"] or "", row["back_md"] or "")
                for row in cards
            }
            card_fronts = {int(row["id"]): row["front_md"] or "" for row in cards}
            existing_hashes = {
                int(row["kp_id"]): row["back_hash"]
                for row in conn.execute("SELECT DISTINCT kp_id, back_hash FROM kp_back_chunk")
            }

            stale_ids = [
                kp_id
                for kp_id, old_hash in existing_hashes.items()
                if live_hashes.get(kp_id) != old_hash
            ]
            if stale_ids:
                placeholders = ",".join("?" * len(stale_ids))
                conn.execute(
                    f"DELETE FROM kp_back_chunk WHERE kp_id IN ({placeholders})",
                    stale_ids,
                )

            chunked_cards = 0
            for row in cards:
                kp_id = int(row["id"])
                cur_hash = live_hashes[kp_id]
                if existing_hashes.get(kp_id) == cur_hash:
                    continue
                chunks = split_back_chunks(row["front_md"] or "", row["back_md"] or "")
                if chunks:
                    conn.executemany(
                        "INSERT INTO kp_back_chunk(kp_id, chunk_index, heading, text, back_hash) "
                        "VALUES(?, ?, ?, ?, ?)",
                        [
                            (kp_id, ch["chunk_index"], ch["heading"], ch["text"], cur_hash)
                            for ch in chunks
                        ],
                    )
                    chunked_cards += 1
            conn.execute("DELETE FROM kp_back_embedding WHERE dim != ?", (dim,))
            conn.commit()

            missing = conn.execute(
                "SELECT c.id, c.kp_id, c.heading, c.text "
                "FROM kp_back_chunk c "
                "LEFT JOIN kp_back_embedding e ON e.chunk_id = c.id AND e.dim = ? "
                "WHERE e.chunk_id IS NULL ORDER BY c.id",
                (dim,),
            ).fetchall()

            embedded = 0
            for start in range(0, len(missing), EMBED_BATCH_SIZE):
                batch = missing[start : start + EMBED_BATCH_SIZE]
                texts = [
                    _format_emb_text(
                        card_fronts.get(int(row["kp_id"]), ""),
                        row["heading"] or "",
                        row["text"] or "",
                    )
                    for row in batch
                ]
                try:
                    vectors = client.embed(texts)
                except AIError as exc:
                    raise SimilarError(f"背面分块向量化失败: {exc}", 502) from exc
                conn.executemany(
                    "INSERT INTO kp_back_embedding(chunk_id, dim, vector) VALUES(?, ?, ?) "
                    "ON CONFLICT(chunk_id) DO UPDATE SET dim = excluded.dim, vector = excluded.vector",
                    [(int(row["id"]), dim, _blob(vec)) for row, vec in zip(batch, vectors)],
                )
                conn.commit()
                embedded += len(batch)

            status = back_index_status(conn, dim)
            return {
                **status,
                "chunked_cards": chunked_cards,
                "embedded_chunks": embedded,
                "elapsed_ms": int((time.time() - started) * 1000),
            }
    finally:
        _index_lock.release()


def _dot_scores(query_blob: bytes, item_blobs: list[bytes], dim: int) -> list[float]:
    if not item_blobs:
        return []
    if np is not None:
        q = np.frombuffer(query_blob, dtype=np.float32)
        q_norm = float(np.linalg.norm(q))
        if q_norm <= 0.0:
            return [0.0] * len(item_blobs)
        q_unit = q / q_norm
        mat = np.frombuffer(b"".join(item_blobs), dtype=np.float32).reshape(
            len(item_blobs), dim
        )
        norms = np.linalg.norm(mat, axis=1)
        dots = mat @ q_unit
        if bool(np.all(norms > 0.0)):
            return (dots / norms).tolist()
        valid = norms > 0.0
        safe_norms = np.where(valid, norms, 1.0)
        return np.where(valid, dots / safe_norms, 0.0).tolist()

    q_unit = _normalize_py(_unblob(query_blob, dim))
    if q_unit is None:
        return [0.0] * len(item_blobs)
    result: list[float] = []
    for raw in item_blobs:
        vec = _normalize_py(_unblob(raw, dim))
        result.append(math.sumprod(q_unit, vec) if vec is not None else 0.0)
    return result


def _load_front_vector(
    conn: sqlite3.Connection,
    store: VectorStore | None,
    kp_id: int,
    dim: int,
    blob_bytes: int,
) -> bytes | None:
    if store is None:
        return None
    if store.kind == "vec":
        row = conn.execute(
            "SELECT embedding AS vec FROM vec_kp WHERE kp_id = ?", (kp_id,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT vector AS vec FROM kp_embedding WHERE kp_id = ? AND dim = ?",
            (kp_id, dim),
        ).fetchone()
    if row is None or row["vec"] is None:
        return None
    raw = bytes(row["vec"])
    return raw if len(raw) == blob_bytes else None


def _search_front_hits(
    conn: sqlite3.Connection,
    store: VectorStore | None,
    card_id: int,
    group_id: int | None,
    query_blob: bytes,
    dim: int,
    blob_bytes: int,
    threshold: float,
    limit: int,
    status: str | None = None,
) -> dict[int, float]:
    """返回同组未归档卡片中正面向量相似度达标的 Top-limit {kp_id: score}。"""
    if store is None:
        return {}
    status_sql, status_params = ("status = ?", (status,)) if status else ("status != 'archived'", ())
    if store.kind == "vec":
        rows = conn.execute(
            "SELECT kp_id, distance FROM vec_kp "
            "WHERE embedding MATCH ? "
            f"AND kp_id IN (SELECT id FROM knowledge_point WHERE group_id IS ? AND {status_sql} AND id != ?) "
            "AND k = ? ORDER BY distance",
            (query_blob, group_id, *status_params, card_id, limit),
        ).fetchall()
        return {int(r["kp_id"]): 1.0 - float(r["distance"]) for r in rows if 1.0 - float(r["distance"]) >= threshold}

    # 降级路径（无 sqlite-vec，使用普通表 kp_embedding）
    peer_ids = [
        int(row["id"])
        for row in conn.execute(
            f"SELECT id FROM knowledge_point WHERE group_id IS ? AND {status_sql} AND id != ?",
            (group_id, *status_params, card_id),
        ).fetchall()
    ]
    if not peer_ids:
        return {}
    front_blobs = store.load_blobs()
    f_ids: list[int] = []
    f_blobs: list[bytes] = []
    for kp_id in peer_ids:
        raw = front_blobs.get(kp_id)
        if raw is not None and len(raw) == blob_bytes:
            f_ids.append(kp_id)
            f_blobs.append(raw)
    scored = [
        (kp_id, float(score))
        for kp_id, score in zip(f_ids, _dot_scores(query_blob, f_blobs, dim))
        if score >= threshold
    ]
    scored.sort(key=lambda item: item[1], reverse=True)
    return dict(scored[:limit])


def _empty_similar_result(threshold: float, index_status: dict, missing_front: bool) -> dict:
    return {"items": [], "threshold": threshold, "index": index_status, "missing_front_vector": missing_front, "has_more": False, "max_limit": MAX_LIMIT}


def find_similar_cards(
    card_id: int,
    settings: dict,
    threshold: float = DEFAULT_THRESHOLD,
    limit: int = DEFAULT_LIMIT,
    status: str | None = None,
) -> dict:
    """只读检索同组未归档相似卡，合并正面向量与背面分块向量并按最高分去重排序。"""
    if status is not None and status not in SIMILAR_STATUSES:
        raise SimilarError("不支持的状态筛选", 400)
    threshold = max(0.0, min(1.0, float(threshold)))
    limit = max(1, min(MAX_LIMIT, int(limit)))
    dim = int(settings.get("ai_embedding_dim") or 1024)
    blob_bytes = dim * 4
    status_sql, status_params = ("kp.status = ?", (status,)) if status else ("kp.status != 'archived'", ())
    with closing(connect()) as conn:
        target = conn.execute(
            "SELECT id, group_id FROM knowledge_point WHERE id = ?",
            (card_id,),
        ).fetchone()
        if target is None:
            raise SimilarError("卡片不存在", 404)

        group_id = target["group_id"]
        index_status = back_index_status(conn, dim)
        store: VectorStore | None = None
        try:
            store = VectorStore(conn, dim)
        except sqlite3.Error:
            store = None

        query_blob = _load_front_vector(conn, store, card_id, dim, blob_bytes)
        if query_blob is None:
            return _empty_similar_result(threshold, index_status, True)

        merged: dict[int, dict] = {}

        # 第一路：正面向量相似度（多取 1 条以精确判断 has_more）
        for kp_id, score in _search_front_hits(
            conn, store, card_id, group_id, query_blob, dim, blob_bytes, threshold, limit + 1, status=status
        ).items():
            merged[kp_id] = {
                "front_score": score,
                "back_score": None,
                "chunk_id": None,
            }

        # 第二路：背面分块向量相似度（先只读向量，仅对最终命中块回表查正文）
        chunk_rows = conn.execute(
            "SELECT c.id, c.kp_id, e.vector "
            "FROM kp_back_chunk c "
            "JOIN kp_back_embedding e ON e.chunk_id = c.id AND e.dim = ? "
            "JOIN knowledge_point kp ON kp.id = c.kp_id "
            f"WHERE kp.group_id IS ? AND {status_sql} AND kp.id != ?",
            (dim, group_id, *status_params, card_id),
        ).fetchall()
        c_entries: list[tuple[int, int]] = []
        c_blobs: list[bytes] = []
        for row in chunk_rows:
            raw = bytes(row["vector"])
            if len(raw) != blob_bytes:
                continue
            c_entries.append((int(row["id"]), int(row["kp_id"])))
            c_blobs.append(raw)
        for (chunk_id, kp_id), score in zip(
            c_entries, _dot_scores(query_blob, c_blobs, dim)
        ):
            if score < threshold:
                continue
            current = merged.get(kp_id)
            if current is None:
                merged[kp_id] = {
                    "front_score": None,
                    "back_score": float(score),
                    "chunk_id": chunk_id,
                }
            elif current["back_score"] is None or score > current["back_score"]:
                current["back_score"] = float(score)
                current["chunk_id"] = chunk_id

        if not merged:
            return _empty_similar_result(threshold, index_status, False)

        has_more = len(merged) > limit
        # 全局 Top-limit（数学上与全量排序完全等价）
        ranked = sorted(
            merged.items(),
            key=lambda kv: max(v for v in (kv[1]["front_score"], kv[1]["back_score"]) if v is not None),
            reverse=True,
        )[:limit]
        top_ids = [kp_id for kp_id, _ in ranked]

        # 对仅靠背面入围的候选卡补查正面分，保证双路徽标完整
        missing_front_ids: list[int] = []
        missing_front_blobs: list[bytes] = []
        for kp_id, hit in ranked:
            if hit["front_score"] is not None:
                continue
            raw = _load_front_vector(conn, store, kp_id, dim, blob_bytes)
            if raw is not None:
                missing_front_ids.append(kp_id)
                missing_front_blobs.append(raw)
        for kp_id, score in zip(
            missing_front_ids, _dot_scores(query_blob, missing_front_blobs, dim)
        ):
            if score >= threshold:
                merged[kp_id]["front_score"] = float(score)

        # 仅回表加载最终 Top-limit 卡片元数据与命中分块文本
        id_placeholders = ",".join("?" * len(top_ids))
        meta_rows = conn.execute(
            "SELECT kp.id, kp.front_md, kp.status, "
            "length(trim(kp.back_md)) > 0 AS has_back, "
            "m.path AS module_path, "
            "(SELECT COUNT(*) FROM mention me WHERE me.kp_id = kp.id) AS mention_count "
            "FROM knowledge_point kp "
            "LEFT JOIN module m ON m.id = kp.module_id "
            f"WHERE kp.id IN ({id_placeholders})",
            top_ids,
        ).fetchall()
        meta_by_id = {int(row["id"]): dict(row) for row in meta_rows}

        chunk_ids = [
            int(hit["chunk_id"])
            for _, hit in ranked
            if hit["chunk_id"] is not None
        ]
        chunk_by_id: dict[int, tuple[str, str]] = {}
        if chunk_ids:
            ch_placeholders = ",".join("?" * len(chunk_ids))
            ch_rows = conn.execute(
                f"SELECT id, heading, text FROM kp_back_chunk WHERE id IN ({ch_placeholders})",
                chunk_ids,
            ).fetchall()
            chunk_by_id = {
                int(row["id"]): (row["heading"] or "", row["text"] or "")
                for row in ch_rows
            }

        items: list[dict] = []
        for kp_id, hit in ranked:
            meta = meta_by_id.get(kp_id)
            if meta is None:
                continue
            fs = hit["front_score"]
            bs = hit["back_score"]
            best = max(v for v in (fs, bs) if v is not None)
            heading, text = (
                chunk_by_id.get(int(hit["chunk_id"]), ("", ""))
                if hit["chunk_id"] is not None
                else ("", "")
            )
            items.append(
                {
                    "id": kp_id,
                    "front_md": meta["front_md"],
                    "status": meta["status"],
                    "module_path": meta["module_path"],
                    "has_back": bool(meta["has_back"]),
                    "mention_count": int(meta["mention_count"] or 0),
                    "score": round(best, 4),
                    "front_score": round(fs, 4) if fs is not None else None,
                    "back_score": round(bs, 4) if bs is not None else None,
                    "matched_heading": heading,
                    "matched_text": text,
                }
            )
        items.sort(key=lambda item: item["score"], reverse=True)
        return {
            "items": items,
            "threshold": threshold,
            "index": index_status,
            "missing_front_vector": False,
            "has_more": has_more,
            "max_limit": MAX_LIMIT,
        }
