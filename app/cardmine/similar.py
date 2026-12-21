"""卡片详情页相似卡检索：合并同组正面向量与背面分块向量，只读返回 Top-N 结果。"""

from __future__ import annotations

import hashlib
import math
import re
import sqlite3
import struct
import threading
import time
from contextlib import closing

from .ai import AIClient, AIError
from .collect.merge import VectorStore
from .db import connect

try:
    import numpy as np
except ImportError:  # pragma: no cover - 无 numpy 环境降级为纯 Python
    np = None

DEFAULT_THRESHOLD = 0.65
DEFAULT_LIMIT = 10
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
        valid = norms > 0.0
        scores = np.zeros(len(item_blobs), dtype=np.float32)
        if np.any(valid):
            scores[valid] = (mat[valid] @ q_unit) / norms[valid]
        return scores.tolist()

    q_unit = _normalize_py(_unblob(query_blob, dim))
    if q_unit is None:
        return [0.0] * len(item_blobs)
    result: list[float] = []
    for raw in item_blobs:
        vec = _normalize_py(_unblob(raw, dim))
        result.append(math.sumprod(q_unit, vec) if vec is not None else 0.0)
    return result


def find_similar_cards(
    card_id: int,
    settings: dict,
    threshold: float = DEFAULT_THRESHOLD,
    limit: int = DEFAULT_LIMIT,
) -> dict:
    """只读检索同组未归档相似卡，合并正面相似与背面分块相似并按最高分去重排序。"""
    threshold = max(0.0, min(1.0, float(threshold)))
    limit = max(1, min(30, int(limit)))
    dim = int(settings.get("ai_embedding_dim") or 1024)
    blob_bytes = dim * 4
    client = _build_client(settings)

    with closing(connect()) as conn:
        target = conn.execute(
            "SELECT id, front_md, front_norm, group_id FROM knowledge_point WHERE id = ?",
            (card_id,),
        ).fetchone()
        if target is None:
            raise SimilarError("卡片不存在", 404)

        index_status = back_index_status(conn, dim)
        store: VectorStore | None = None
        front_blobs: dict[int, bytes] = {}
        try:
            store = VectorStore(conn, dim)
            front_blobs = store.load_blobs()
        except sqlite3.Error:
            store = None

        query_blob = front_blobs.get(card_id)
        if query_blob is None or len(query_blob) != blob_bytes:
            if not client.embeddings_configured:
                raise SimilarError("未配置 Embedding 模型，无法查找相似卡")
            front_text = (target["front_md"] or "").strip()
            if not front_text:
                return {
                    "items": [],
                    "threshold": threshold,
                    "index": index_status,
                }
            try:
                vector = client.embed([front_text[:2000]])[0]
            except AIError as exc:
                raise SimilarError(f"计算当前卡片正面向量失败: {exc}", 502) from exc
            query_blob = _blob(vector)
            if store is not None and len(query_blob) == blob_bytes:
                try:
                    store.store(card_id, vector, target["front_norm"] or "")
                    conn.commit()
                except sqlite3.Error:
                    pass

        peers = conn.execute(
            "SELECT kp.id, kp.front_md, kp.status, "
            "length(trim(kp.back_md)) > 0 AS has_back, "
            "m.path AS module_path, "
            "(SELECT COUNT(*) FROM mention me WHERE me.kp_id = kp.id) AS mention_count "
            "FROM knowledge_point kp "
            "LEFT JOIN module m ON m.id = kp.module_id "
            "WHERE kp.group_id IS ? AND kp.status != 'archived' AND kp.id != ?",
            (target["group_id"], card_id),
        ).fetchall()
        peer_meta = {int(row["id"]): dict(row) for row in peers}
        if not peer_meta:
            return {
                "items": [],
                "threshold": threshold,
                "index": index_status,
            }

        merged: dict[int, dict] = {}

        # 第一路：正面向量相似度
        f_ids: list[int] = []
        f_blobs: list[bytes] = []
        for kp_id in peer_meta:
            raw = front_blobs.get(kp_id)
            if raw is not None and len(raw) == blob_bytes:
                f_ids.append(kp_id)
                f_blobs.append(raw)
        for kp_id, score in zip(f_ids, _dot_scores(query_blob, f_blobs, dim)):
            if score < threshold:
                continue
            merged[kp_id] = {
                "front_score": float(score),
                "back_score": None,
                "matched_heading": "",
                "matched_text": "",
            }

        # 第二路：背面分块向量相似度
        chunk_rows = conn.execute(
            "SELECT c.kp_id, c.heading, c.text, e.vector "
            "FROM kp_back_chunk c "
            "JOIN kp_back_embedding e ON e.chunk_id = c.id AND e.dim = ? "
            "JOIN knowledge_point kp ON kp.id = c.kp_id "
            "WHERE kp.group_id IS ? AND kp.status != 'archived' AND kp.id != ?",
            (dim, target["group_id"], card_id),
        ).fetchall()
        c_entries: list[tuple[int, str, str]] = []
        c_blobs: list[bytes] = []
        for row in chunk_rows:
            raw = bytes(row["vector"])
            if len(raw) != blob_bytes:
                continue
            c_entries.append((int(row["kp_id"]), row["heading"] or "", row["text"] or ""))
            c_blobs.append(raw)
        for (kp_id, heading, text), score in zip(
            c_entries, _dot_scores(query_blob, c_blobs, dim)
        ):
            if score < threshold:
                continue
            current = merged.get(kp_id)
            if current is None:
                merged[kp_id] = {
                    "front_score": None,
                    "back_score": float(score),
                    "matched_heading": heading,
                    "matched_text": text,
                }
            elif current["back_score"] is None or score > current["back_score"]:
                current["back_score"] = float(score)
                current["matched_heading"] = heading
                current["matched_text"] = text

        items: list[dict] = []
        for kp_id, hit in merged.items():
            meta = peer_meta[kp_id]
            fs = hit["front_score"]
            bs = hit["back_score"]
            best = max(v for v in (fs, bs) if v is not None)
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
                    "matched_heading": hit["matched_heading"],
                    "matched_text": hit["matched_text"],
                }
            )
        items.sort(key=lambda item: item["score"], reverse=True)
        return {
            "items": items[:limit],
            "threshold": threshold,
            "index": index_status,
        }
