import base64
import json
import sqlite3
from contextlib import closing
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from .. import aliases, groups, review
from ..anki.service import delete_target_notes
from ..collect.merge import drop_vectors
from ..db import connect, utc_now
from ..importer.textfmt import normalize_front
from ..search import like_escape, split_terms, term_filter

router = APIRouter(prefix="/api", tags=["cards"])

SORTS = {
    "updated_desc": "kp.updated_at DESC, kp.id DESC",
    "mentions_desc": "mention_count DESC, kp.updated_at DESC, kp.id DESC",
    "recent_desc": "(last_mention_at IS NULL), last_mention_at DESC, kp.updated_at DESC, kp.id DESC",
}
BASE_SORTS = {
    "mentions_desc": "mention_count DESC, updated_at DESC, id DESC",
    "recent_desc": "(last_mention_at IS NULL), last_mention_at DESC, updated_at DESC, id DESC",
}
BASE_REVERSE_SORTS = {
    "mentions_desc": "mention_count ASC, updated_at ASC, id ASC",
    "recent_desc": "(last_mention_at IS NOT NULL), last_mention_at ASC, updated_at ASC, id ASC",
}
STATUSES = {"draft", "ready", "archived"}


def _encode_cursor(sort: str, row: sqlite3.Row | dict) -> str:
    payload: dict = {
        "s": sort,
        "id": int(row["id"]),
        "u": row["updated_at"],
    }
    if sort == "mentions_desc":
        payload["mc"] = int(row["mention_count"] or 0)
    elif sort == "recent_desc":
        payload["lm"] = row["last_mention_at"]
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(token: str, expected_sort: str) -> dict:
    try:
        padded = token + "=" * (-len(token) % 4)
        data = json.loads(
            base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail="无效的分页游标") from exc
    if not isinstance(data, dict) or data.get("s") != expected_sort:
        raise HTTPException(status_code=400, detail="游标与排序方式不匹配")
    if not isinstance(data.get("id"), int) or not isinstance(data.get("u"), str):
        raise HTTPException(status_code=400, detail="无效的分页游标")
    if expected_sort == "mentions_desc" and not isinstance(data.get("mc"), int):
        raise HTTPException(status_code=400, detail="无效的分页游标")
    if expected_sort == "recent_desc" and "lm" not in data:
        raise HTTPException(status_code=400, detail="无效的分页游标")
    return data


def _cursor_condition(
    sort: str, direction: str, cursor: dict, prefix: str = ""
) -> tuple[str, list]:
    op = "<" if direction == "after" else ">"
    u_col = f"{prefix}updated_at"
    id_col = f"{prefix}id"
    u_cond = f"({u_col} {op} ? OR ({u_col} = ? AND {id_col} {op} ?))"
    u_params = [cursor["u"], cursor["u"], cursor["id"]]
    if sort == "updated_desc":
        return u_cond, u_params
    if sort == "mentions_desc":
        mc = cursor["mc"]
        return (
            f"(mention_count {op} ? OR (mention_count = ? AND {u_cond}))",
            [mc, mc, *u_params],
        )
    lm = cursor["lm"]
    if direction == "after":
        if lm is not None:
            return (
                f"(last_mention_at IS NULL OR last_mention_at < ? "
                f"OR (last_mention_at = ? AND {u_cond}))",
                [lm, lm, *u_params],
            )
        return f"(last_mention_at IS NULL AND {u_cond})", u_params
    if lm is not None:
        return (
            f"(last_mention_at IS NOT NULL AND (last_mention_at > ? "
            f"OR (last_mention_at = ? AND {u_cond})))",
            [lm, lm, *u_params],
        )
    return f"(last_mention_at IS NOT NULL OR {u_cond})", u_params


def _module_ids(conn, module_id: int) -> list[int]:
    """返回该模块及其所有子模块的 id。"""
    row = conn.execute("SELECT path FROM module WHERE id = ?", (module_id,)).fetchone()
    if row is None:
        return []
    path = row["path"]
    rows = conn.execute(
        "SELECT id FROM module WHERE path = ? OR path LIKE ? ESCAPE '\\'",
        (path, like_escape(path) + "/%"),
    ).fetchall()
    return [item["id"] for item in rows]


def _build_card_filters(
    conn: sqlite3.Connection,
    module_id: int | None,
    status: list[str] | None,
    flagged: bool,
    q: str | None,
    sort: str,
    compound: bool = False,
) -> tuple[str, list, bool] | None:
    if sort not in SORTS:
        raise HTTPException(status_code=400, detail="不支持的排序方式")
    if status is not None and any(item not in STATUSES for item in status):
        raise HTTPException(status_code=400, detail="不支持的状态")

    where: list[str] = []
    params: list = []

    if module_id is not None:
        ids = _module_ids(conn, module_id)
        if not ids:
            return None
        placeholders = ",".join("?" for _ in ids)
        where.append(f"kp.module_id IN ({placeholders})")
        params.extend(ids)

    if status:
        placeholders = ",".join("?" for _ in status)
        where.append(f"kp.status IN ({placeholders})")
        params.extend(status)

    terms = split_terms(q)
    if terms:
        clause, term_params = term_filter(terms, ("kp.front_md", "kp.back_md"))
        where.append(clause)
        params.extend(term_params)

    if flagged:
        where.append(
            "(COALESCE(s.anki_flag, 0) > 0 OR COALESCE(s.flag_clear_pending, 0) > 0)"
        )

    if compound:
        # 仅用于找出疑似复合卡：多个问号，或并列多个对象、且不是对比题。
        qmarks = (
            "(LENGTH(kp.front_md) - LENGTH(REPLACE(kp.front_md, '？', '')))"
            " + (LENGTH(kp.front_md) - LENGTH(REPLACE(kp.front_md, '?', '')))"
        )
        where.append(
            "("
            f" {qmarks} >= 2"
            f" OR ({qmarks} >= 1 AND LENGTH(kp.front_md) >= 12"
            "  AND (kp.front_md LIKE '%及%' OR kp.front_md LIKE '%以及%'"
            "   OR kp.front_md LIKE '%、%' OR kp.front_md LIKE '%分别%'"
            "   OR kp.front_md LIKE '%和%' OR kp.front_md LIKE '%与%')"
            "  AND kp.front_md NOT LIKE '%区别%'"
            "  AND kp.front_md NOT LIKE '%不同%'"
            "  AND kp.front_md NOT LIKE '%差异%')"
            ")"
        )

    clause = f"WHERE {' AND '.join(where)}" if where else ""
    return clause, params, flagged


@router.get("/cards")
def list_cards(
    module_id: int | None = None,
    status: Annotated[list[str] | None, Query()] = None,
    flagged: bool = False,
    compound: bool = False,
    q: str | None = None,
    sort: str = "updated_desc",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict:
    with closing(connect()) as conn:
        built = _build_card_filters(
            conn, module_id, status, flagged, q, sort, compound
        )
        if built is None:
            return {
                "items": [],
                "total": 0,
                "page": page,
                "page_size": page_size,
                "head_cursor": None,
                "tail_cursor": None,
            }
        clause, params, _ = built

        total = conn.execute(
            f"""
            SELECT COUNT(DISTINCT kp.id) FROM knowledge_point kp
            LEFT JOIN anki_sync s ON s.kp_id = kp.id
            {clause}
            """,
            params,
        ).fetchone()[0]

        rows = conn.execute(
            f"""
            SELECT kp.id, kp.front_md, kp.status, kp.updated_at,
                   kp.origin, kp.ai_status,
                   (TRIM(COALESCE(kp.ai_back_md, '')) != '') AS has_ai_answer,
                   COALESCE(s.anki_flag, 0) AS anki_flag,
                   COALESCE(s.flag_clear_pending, 0) AS flag_clear_pending,
                   m.path AS module_path,
                   (SELECT COUNT(DISTINCT me.post_id || char(0) || COALESCE(me.unit_no, 0)) FROM mention me WHERE me.kp_id = kp.id) AS mention_count,
                   (SELECT MAX(me.created_at) FROM mention me WHERE me.kp_id = kp.id)
                       AS last_mention_at
            FROM knowledge_point kp
            LEFT JOIN module m ON m.id = kp.module_id
            LEFT JOIN (
                SELECT kp_id, MAX(anki_flag) AS anki_flag,
                       MAX(flag_clear_pending) AS flag_clear_pending
                FROM anki_sync GROUP BY kp_id
            ) s ON s.kp_id = kp.id
            {clause}
            ORDER BY {SORTS[sort]}
            LIMIT ? OFFSET ?
            """,
            [*params, page_size, (page - 1) * page_size],
        ).fetchall()

    return {
        "items": [dict(row) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "head_cursor": _encode_cursor(sort, rows[0]) if rows else None,
        "tail_cursor": _encode_cursor(sort, rows[-1]) if rows else None,
    }


@router.get("/cards/ids")
def list_card_ids(
    module_id: int | None = None,
    status: Annotated[list[str] | None, Query()] = None,
    flagged: bool = False,
    compound: bool = False,
    q: str | None = None,
    sort: str = "updated_desc",
    after: str | None = None,
    before: str | None = None,
    limit: Annotated[int | None, Query(ge=1, le=200)] = None,
) -> dict:
    """返回当前筛选条件下的有序卡片 ID（支持游标切片，供编辑页跨页上下张导航）。"""
    if after and before:
        raise HTTPException(status_code=400, detail="after 与 before 不能同时使用")
    direction = "before" if before else "after"
    cursor = _decode_cursor(before or after, sort) if (before or after) else None

    with closing(connect()) as conn:
        built = _build_card_filters(
            conn, module_id, status, flagged, q, sort, compound
        )
        if built is None:
            return {
                "ids": [],
                "head_cursor": None,
                "tail_cursor": None,
                "has_more": False,
            }
        clause, params, need_sync_join = built
        sync_join = (
            """
            LEFT JOIN (
                SELECT kp_id, MAX(anki_flag) AS anki_flag,
                       MAX(flag_clear_pending) AS flag_clear_pending
                FROM anki_sync GROUP BY kp_id
            ) s ON s.kp_id = kp.id
            """
            if need_sync_join
            else ""
        )
        limit_sql = "LIMIT ?" if limit is not None else ""
        limit_params = [limit + 1] if limit is not None else []

        if sort == "updated_desc":
            where_parts = [clause[6:]] if clause else []
            sql_params = list(params)
            if cursor is not None:
                c_sql, c_params = _cursor_condition(sort, direction, cursor, prefix="kp.")
                where_parts.append(c_sql)
                sql_params.extend(c_params)
            where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
            order_sql = "kp.updated_at ASC, kp.id ASC" if before else SORTS[sort]
            rows = conn.execute(
                f"""
                SELECT kp.id, kp.updated_at
                FROM knowledge_point kp
                {sync_join}
                {where_sql}
                ORDER BY {order_sql}
                {limit_sql}
                """,
                [*sql_params, *limit_params],
            ).fetchall()
        else:
            cursor_where = ""
            cursor_params: list = []
            if cursor is not None:
                c_sql, cursor_params = _cursor_condition(sort, direction, cursor)
                cursor_where = f"WHERE {c_sql}"
            order_sql = BASE_REVERSE_SORTS[sort] if before else BASE_SORTS[sort]
            rows = conn.execute(
                f"""
                SELECT id, updated_at, mention_count, last_mention_at
                FROM (
                    SELECT kp.id, kp.updated_at,
                           (SELECT COUNT(DISTINCT me.post_id || char(0) || COALESCE(me.unit_no, 0)) FROM mention me WHERE me.kp_id = kp.id) AS mention_count,
                           (SELECT MAX(me.created_at) FROM mention me WHERE me.kp_id = kp.id)
                               AS last_mention_at
                    FROM knowledge_point kp
                    {sync_join}
                    {clause}
                ) base
                {cursor_where}
                ORDER BY {order_sql}
                {limit_sql}
                """,
                [*params, *cursor_params, *limit_params],
            ).fetchall()

    has_more = False
    if limit is not None and len(rows) > limit:
        has_more = True
        rows = rows[:limit]
    if before:
        rows = list(reversed(rows))
    return {
        "ids": [int(row["id"]) for row in rows],
        "head_cursor": _encode_cursor(sort, rows[0]) if rows else None,
        "tail_cursor": _encode_cursor(sort, rows[-1]) if rows else None,
        "has_more": has_more,
    }


def _fetch_detail(conn: sqlite3.Connection, card_id: int) -> dict:
    row = conn.execute(
        """
        SELECT kp.*, m.path AS module_path,
               COALESCE(s.anki_flag, 0) AS anki_flag,
               COALESCE(s.flag_clear_pending, 0) AS flag_clear_pending
        FROM knowledge_point kp
        LEFT JOIN module m ON m.id = kp.module_id
        LEFT JOIN (
            SELECT kp_id, MAX(anki_flag) AS anki_flag,
                   MAX(flag_clear_pending) AS flag_clear_pending
            FROM anki_sync GROUP BY kp_id
        ) s ON s.kp_id = kp.id
        WHERE kp.id = ?
        """,
        (card_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="卡片不存在")

    variants = conn.execute(
        """
        SELECT me.id, me.raw_text, me.status AS mention_status, me.unit_no,
               me.created_at, p.id AS post_id, p.title AS post_title,
               p.url AS post_url, p.fetched_at
        FROM mention me
        JOIN post p ON p.id = me.post_id
        WHERE me.kp_id = ?
        ORDER BY me.created_at DESC, me.id DESC
        """,
        (card_id,),
    ).fetchall()

    sources = conn.execute(
        """
        SELECT DISTINCT p.id, p.title, p.url, p.fetched_at
        FROM mention me
        JOIN post p ON p.id = me.post_id
        WHERE me.kp_id = ?
        ORDER BY p.fetched_at DESC
        """,
        (card_id,),
    ).fetchall()

    detail = dict(row)
    detail["ai_stale"] = bool(
        (detail.get("ai_back_md") or "").strip()
        and detail.get("ai_front_norm")
        and detail["ai_front_norm"] != detail.get("front_norm")
    )
    detail["mention_count"] = len({(item["post_id"], item["unit_no"] or 0) for item in variants})
    detail["last_mention_at"] = variants[0]["created_at"] if variants else None
    detail["variants"] = [dict(item) for item in variants]
    detail["sources"] = [dict(item) for item in sources]
    detail["aliases"] = aliases.list_for_survivor(conn, card_id)
    detail["anki_links"] = [
        dict(item)
        for item in conn.execute(
            """
            SELECT s.target_id, t.name AS target_name, s.anki_note_id,
                   s.detached, s.anki_flag, s.flag_clear_pending, s.pushed_at,
                   s.last_error
            FROM anki_sync s
            LEFT JOIN anki_target t ON t.id = s.target_id
            WHERE s.kp_id = ?
            ORDER BY t.sort, t.id
            """,
            (card_id,),
        )
    ]
    detail["conflicts"] = [
        dict(item)
        for item in conn.execute(
            """
            SELECT c.id, c.kind, c.note, c.target_id, t.name AS target_name,
                   c.system_front, c.system_back, c.system_deck,
                   c.target_front, c.target_back, c.target_deck,
                   c.status, c.resolution, c.created_at
            FROM sync_conflict c
            LEFT JOIN anki_target t ON t.id = c.target_id
            WHERE c.kp_id = ? AND c.status = 'pending'
            ORDER BY c.id
            """,
            (card_id,),
        )
    ]
    return detail


@router.get("/cards/{card_id}")
def get_card(card_id: int) -> dict:
    with closing(connect()) as conn:
        return _fetch_detail(conn, card_id)


@router.post("/cards/{card_id}/flag/clear")
def clear_anki_flag(card_id: int, target_id: int | None = None) -> dict:
    """登记清除 Anki 旗帜；真正的清除在下一次推送时按目标执行。"""
    with closing(connect()) as conn, conn:
        exists = conn.execute(
            "SELECT 1 FROM knowledge_point WHERE id = ?", (card_id,)
        ).fetchone()
        if exists is None:
            raise HTTPException(status_code=404, detail="卡片不存在")
        if target_id is not None:
            rows = conn.execute(
                "SELECT kp_id, target_id, COALESCE(anki_flag, 0) AS anki_flag "
                "FROM anki_sync WHERE kp_id = ? AND target_id = ?",
                (card_id, target_id),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT kp_id, target_id, COALESCE(anki_flag, 0) AS anki_flag "
                "FROM anki_sync WHERE kp_id = ? AND COALESCE(anki_flag, 0) > 0",
                (card_id,),
            ).fetchall()
        pending = [row for row in rows if row["anki_flag"]]
        if not pending:
            raise HTTPException(
                status_code=400, detail="这张卡没有从 Anki 同步到旗帜"
            )
        for row in pending:
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, flag_clear_pending) "
                "VALUES(?, ?, ?) "
                "ON CONFLICT(kp_id, target_id) DO UPDATE SET "
                "flag_clear_pending = excluded.flag_clear_pending",
                (row["kp_id"], row["target_id"], row["anki_flag"]),
            )
        return _fetch_detail(conn, card_id)


@router.delete("/cards/{card_id}/aliases/{alias_id}")
def delete_card_alias(card_id: int, alias_id: int) -> dict:
    with closing(connect()) as conn, conn:
        if conn.execute(
            "SELECT 1 FROM knowledge_point WHERE id = ?", (card_id,)
        ).fetchone() is None:
            raise HTTPException(status_code=404, detail="卡片不存在")
        if not aliases.delete_for_card(conn, card_id, alias_id):
            raise HTTPException(status_code=404, detail="来源问题不存在")
        return _fetch_detail(conn, card_id)


class CardMerge(BaseModel):
    survivor_id: int = Field(ge=1)
    source_ids: list[int] = Field(min_length=1)
    delete_unclaimed_notes: bool = False


@router.post("/cards/merge")
def merge_cards(payload: CardMerge) -> dict:
    try:
        result = review.merge_cards(payload.survivor_id, payload.source_ids)
    except review.ReviewError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc

    result["deleted_notes"] = []
    result["note_delete_errors"] = []
    if payload.delete_unclaimed_notes and result["unclaimed_notes"]:
        deleted, errors = delete_target_notes(
            result["unclaimed_notes"], result.get("survivor_note_ids")
        )
        review.mark_deleted_notes(
            [{**item, "action_id": result["action_id"]} for item in deleted]
        )
        result["deleted_notes"] = [int(item["note_id"]) for item in deleted]
        result["note_delete_errors"] = errors

    with closing(connect()) as conn:
        result["card"] = _fetch_detail(conn, payload.survivor_id)
    return result


class CardArchive(BaseModel):
    ids: list[int] = Field(min_length=1)
    dry_run: bool = False


class CardModuleMove(BaseModel):
    ids: list[int] = Field(min_length=1)
    module_id: int = Field(ge=1)


@router.post("/cards/move")
def move_cards(payload: CardModuleMove) -> dict:
    """把选择集中的卡片批量移动到同组的另一个模块。"""
    ids = list(dict.fromkeys(payload.ids))
    placeholders = ",".join("?" for _ in ids)

    with closing(connect()) as conn, conn:
        module = conn.execute(
            "SELECT id, path FROM module WHERE id = ?", (payload.module_id,)
        ).fetchone()
        if module is None:
            raise HTTPException(status_code=400, detail="目标模块不存在")
        target_group = groups.root_of(conn, payload.module_id)

        rows = conn.execute(
            f"SELECT id, group_id, module_id FROM knowledge_point "
            f"WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        found = {row["id"]: row for row in rows}
        missing = [card_id for card_id in ids if card_id not in found]

        current_groups = {row["group_id"] for row in rows}
        if len(current_groups) > 1:
            raise HTTPException(
                status_code=400,
                detail="所选卡片分属多个组，批量移动模块只能在同组内进行",
            )
        if rows and next(iter(current_groups)) != target_group:
            raise HTTPException(
                status_code=400,
                detail="目标模块与所选卡片不属于同一组，无法批量移动",
            )

        updated = [
            row["id"] for row in rows if row["module_id"] != payload.module_id
        ]
        skipped = [
            row["id"] for row in rows if row["module_id"] == payload.module_id
        ]
        if updated:
            now = utc_now()
            update_placeholders = ",".join("?" for _ in updated)
            conn.execute(
                f"UPDATE knowledge_point SET module_id = ?, updated_at = ? "
                f"WHERE id IN ({update_placeholders})",
                [payload.module_id, now, *updated],
            )

    return {
        "updated_ids": updated,
        "skipped_ids": skipped,
        "failed": [{"id": card_id, "reason": "卡片不存在"} for card_id in missing],
    }


@router.post("/cards/archive")
def archive_cards(payload: CardArchive) -> dict:
    ids = list(dict.fromkeys(payload.ids))
    placeholders = ",".join("?" for _ in ids)

    with closing(connect()) as conn, conn:
        rows = conn.execute(
            f"""
            SELECT kp.id, kp.status,
                   (SELECT COUNT(*) FROM anki_sync s
                    WHERE s.kp_id = kp.id AND s.anki_note_id IS NOT NULL)
                       AS note_count
            FROM knowledge_point kp
            WHERE kp.id IN ({placeholders})
            """,
            ids,
        ).fetchall()
        found = {row["id"]: row for row in rows}

        missing = [card_id for card_id in ids if card_id not in found]
        skipped = [
            card_id
            for card_id in ids
            if card_id in found and found[card_id]["status"] == "archived"
        ]
        to_archive = [
            card_id
            for card_id in ids
            if card_id in found and found[card_id]["status"] != "archived"
        ]

        if payload.dry_run:
            return {
                "dry_run": True,
                "to_archive": len(to_archive),
                "skipped": len(skipped),
                "failed": len(missing),
                "linked_notes": sum(
                    1 for card_id in to_archive if found[card_id]["note_count"]
                ),
            }

        if to_archive:
            placeholders = ",".join("?" for _ in to_archive)
            conn.execute(
                f"UPDATE knowledge_point SET status = 'archived', updated_at = ? "
                f"WHERE id IN ({placeholders})",
                [utc_now(), *to_archive],
            )

    return {
        "archived_ids": to_archive,
        "skipped_ids": skipped,
        "failed": [{"id": card_id, "reason": "卡片不存在"} for card_id in missing],
    }


class CardReady(BaseModel):
    ids: list[int] = Field(min_length=1)


@router.post("/cards/ready")
def mark_cards_ready(payload: CardReady) -> dict:
    ids = list(dict.fromkeys(payload.ids))
    placeholders = ",".join("?" for _ in ids)

    with closing(connect()) as conn, conn:
        rows = conn.execute(
            f"SELECT id, status FROM knowledge_point WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        found = {row["id"]: row["status"] for row in rows}

        updated = [card_id for card_id in ids if found.get(card_id) == "draft"]
        skipped = [
            card_id for card_id in ids if card_id in found and found[card_id] != "draft"
        ]
        missing = [card_id for card_id in ids if card_id not in found]

        if updated:
            update_placeholders = ",".join("?" for _ in updated)
            conn.execute(
                f"UPDATE knowledge_point SET status = 'ready', updated_at = ? "
                f"WHERE id IN ({update_placeholders}) AND status = 'draft'",
                [utc_now(), *updated],
            )

    return {
        "updated_ids": updated,
        "skipped_ids": skipped,
        "failed": [{"id": card_id, "reason": "卡片不存在"} for card_id in missing],
    }


class SplitItem(BaseModel):
    front_md: str = Field(min_length=1)
    back_md: str | None = None


class CardSplit(BaseModel):
    items: list[SplitItem] = Field(min_length=2, max_length=10)
    bind_index: int = Field(0, ge=0)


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


class CardUpdate(BaseModel):
    front_md: str | None = None
    back_md: str | None = None
    module_id: int | None = Field(None, ge=1)
    status: str | None = None


@router.patch("/cards/{card_id}")
def update_card(card_id: int, payload: CardUpdate) -> dict:
    updates = payload.model_dump(exclude_unset=True)

    with closing(connect()) as conn, conn:
        current = conn.execute(
            "SELECT id, status, back_md, front_norm, group_id FROM knowledge_point "
            "WHERE id = ?",
            (card_id,),
        ).fetchone()
        if current is None:
            raise HTTPException(status_code=404, detail="卡片不存在")

        target_group = current["group_id"]
        if "module_id" in updates:
            exists = conn.execute(
                "SELECT 1 FROM module WHERE id = ?", (updates["module_id"],)
            ).fetchone()
            if exists is None:
                raise HTTPException(status_code=400, detail="模块不存在")
            target_group = groups.root_of(conn, updates["module_id"])
            if "front_md" not in updates:
                collision = conn.execute(
                    "SELECT id FROM knowledge_point WHERE front_norm = ? "
                    "AND group_id IS ? AND id != ?",
                    (current["front_norm"], target_group, card_id),
                ).fetchone()
                if collision:
                    raise HTTPException(
                        status_code=409, detail="目标组内已有相同问法，请使用合并功能"
                    )

        fields: list[str] = []
        params: list = []
        front_changed = False

        if "front_md" in updates:
            front_md = (updates["front_md"] or "").strip()
            if not normalize_front(front_md):
                raise HTTPException(status_code=400, detail="正面不能为空")
            front_norm = normalize_front(front_md)
            front_changed = front_norm != current["front_norm"]
            collision = conn.execute(
                "SELECT id FROM knowledge_point WHERE front_norm = ? "
                "AND group_id IS ? AND id != ?",
                (front_norm, target_group, card_id),
            ).fetchone()
            if collision:
                raise HTTPException(
                    status_code=409, detail="该组内已有相同问法，请使用合并功能"
                )
            fields.extend(["front_md = ?", "front_norm = ?"])
            params.extend([front_md, front_norm])

        if "back_md" in updates:
            fields.append("back_md = ?")
            params.append(updates["back_md"] or "")

        if "module_id" in updates:
            fields.extend(["module_id = ?", "group_id = ?"])
            params.extend([updates["module_id"], target_group])

        if "status" in updates:
            status = updates["status"]
            if status not in STATUSES:
                raise HTTPException(status_code=400, detail="不支持的状态")
            fields.append("status = ?")
            params.append(status)
        else:
            new_back = updates.get("back_md")
            if (
                new_back is not None
                and new_back.strip()
                and current["status"] == "draft"
            ):
                fields.append("status = 'ready'")

        if fields:
            fields.append("updated_at = ?")
            params.append(utc_now())
            params.append(card_id)
            conn.execute(
                f"UPDATE knowledge_point SET {', '.join(fields)} WHERE id = ?", params
            )
            if front_changed:
                drop_vectors(conn, card_id)
            if target_group != current["group_id"]:
                aliases.move_group(conn, card_id, target_group)
            if front_changed:
                aliases.drop_self_aliases(conn, card_id, front_norm, target_group)

        return _fetch_detail(conn, card_id)
