"""审核队列：合并 / 保持独立 / 忽略，操作留痕与撤销，全库语义去重扫描。"""

import json
import math
import sqlite3
import threading
import time
from contextlib import closing
from typing import Any, Callable

from . import aliases
from .ai import AIClient, AIError
from .alias_quality import format_suspect_reason, is_alias_suspect, parse_json_list
from .collect.merge import Merger, _verify_same, drop_vectors
from .db import connect, utc_now
from .importer.textfmt import normalize_front
from .search import split_terms, term_filter

try:
    import numpy as np
except ImportError:  # pragma: no cover - 无 numpy 环境降级为纯 Python
    np = None

Progress = Callable[[str, int, int], None]

ACTIONS = {"merge", "keep", "ignore"}
SCAN_VERIFY_LIMIT = 60

_scan_lock = threading.Lock()


class ReviewError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def is_scanning() -> bool:
    return _scan_lock.locked()


def _notify(progress: Progress | None, phase: str, done: int, total: int) -> None:
    if progress:
        progress(phase, done, total)


def _snapshot(conn, table: str, where: str, params: tuple) -> list[dict]:
    return [dict(row) for row in conn.execute(f"SELECT * FROM {table} {where}", params)]


def _pair_key(left_id: int, right_id: int) -> tuple[int, int]:
    return (left_id, right_id) if left_id < right_id else (right_id, left_id)


def _move_mentions(conn, source_ids: list[int], survivor_id: int) -> None:
    """把来源卡的提及迁到存活卡。

    拆分后同一句话可能已同时挂在存活卡上，直接 UPDATE 会撞
    mention(post_id, raw_text, kp_id) 唯一约束，先删掉迁移后会重复的行。
    """
    placeholders = ",".join("?" * len(source_ids))
    conn.execute(
        f"DELETE FROM mention WHERE kp_id IN ({placeholders}) AND EXISTS ("
        " SELECT 1 FROM mention AS dup WHERE dup.kp_id = ?"
        " AND dup.post_id = mention.post_id AND dup.raw_text = mention.raw_text)",
        (*source_ids, survivor_id),
    )
    conn.execute(
        f"UPDATE mention SET kp_id = ?, status = 'attached' "
        f"WHERE kp_id IN ({placeholders})",
        (survivor_id, *source_ids),
    )


def _attach_orphan_pending_mentions(conn) -> None:
    """将已无对应待确认候选的 pending 提及收敛为 attached，避免卡在待确认状态。"""
    conn.execute(
        "UPDATE mention SET status = 'attached' "
        "WHERE kp_id IS NOT NULL AND status = 'pending' "
        "AND NOT EXISTS ("
        " SELECT 1 FROM dup_candidate c "
        " WHERE c.status = 'pending' AND c.mention_id = mention.id"
        ")"
    )


def _record_exclusion(conn, left, right, action_id: int, now: str) -> None:
    left_id, right_id = _pair_key(int(left["id"]), int(right["id"]))
    first, second = (
        (left, right) if int(left["id"]) == left_id else (right, left)
    )
    conn.execute(
        "INSERT INTO dup_exclusion"
        "(left_kp_id, right_kp_id, left_front_norm, right_front_norm, "
        " action_id, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(left_kp_id, right_kp_id) DO UPDATE SET "
        "left_front_norm = excluded.left_front_norm, "
        "right_front_norm = excluded.right_front_norm, "
        "action_id = excluded.action_id, created_at = excluded.created_at",
        (
            left_id,
            right_id,
            first["front_norm"] or "",
            second["front_norm"] or "",
            action_id,
            now,
        ),
    )


def _active_exclusion_pairs(conn) -> set[tuple[int, int]]:
    rows = conn.execute(
        "SELECT e.left_kp_id, e.right_kp_id, "
        "e.left_front_norm, e.right_front_norm, "
        "lk.front_norm AS left_norm, rk.front_norm AS right_norm "
        "FROM dup_exclusion e "
        "JOIN knowledge_point lk ON lk.id = e.left_kp_id "
        "JOIN knowledge_point rk ON rk.id = e.right_kp_id"
    ).fetchall()
    active: set[tuple[int, int]] = set()
    stale: list[tuple[int, int]] = []
    for row in rows:
        unchanged = (
            (row["left_front_norm"] or "") == (row["left_norm"] or "")
            and (row["right_front_norm"] or "") == (row["right_norm"] or "")
        )
        if unchanged:
            active.add((row["left_kp_id"], row["right_kp_id"]))
        else:
            stale.append((row["left_kp_id"], row["right_kp_id"]))
    if stale:
        conn.executemany(
            "DELETE FROM dup_exclusion WHERE left_kp_id = ? AND right_kp_id = ?",
            stale,
        )
        conn.commit()
    return active


def _attach_card_sources(conn, items: list[dict]) -> None:
    if not items:
        return
    kp_ids: set[int] = set()
    fronts: dict[int, str] = {}
    for item in items:
        item["left_sources"] = []
        item["right_sources"] = []
        for side_id, side_front in (
            ("left_kp_id", "left_front"),
            ("right_kp_id", "right_front"),
        ):
            kp_id = item.get(side_id)
            if kp_id is not None:
                kp_int = int(kp_id)
                kp_ids.add(kp_int)
                fronts.setdefault(kp_int, item.get(side_front) or "")
    if not kp_ids:
        return

    placeholders = ", ".join("?" for _ in kp_ids)
    rows = conn.execute(
        f"SELECT m.id AS mention_id, m.kp_id, m.raw_text, m.created_at, "
        f"p.id AS post_id, p.title AS post_title "
        f"FROM mention m JOIN post p ON p.id = m.post_id "
        f"WHERE m.kp_id IN ({placeholders}) "
        f"ORDER BY m.created_at DESC, m.id DESC",
        tuple(kp_ids),
    ).fetchall()

    by_kp_raw: dict[int, list[sqlite3.Row]] = {}
    for row in rows:
        by_kp_raw.setdefault(int(row["kp_id"]), []).append(row)

    def build_sources(kp_id: int | None, preferred_mention_id: int | None = None) -> list[dict]:
        if kp_id is None:
            return []
        kp_int = int(kp_id)
        candidates = by_kp_raw.get(kp_int)
        if not candidates:
            return []
        front = fronts.get(kp_int, "")
        ordered = sorted(
            candidates,
            key=lambda r: (
                0 if preferred_mention_id is not None and int(r["mention_id"]) == int(preferred_mention_id) else 1,
                0 if (r["raw_text"] or "") == front else 1,
            ),
        )
        seen_posts: set[int] = set()
        result: list[dict] = []
        for r in ordered:
            post_id = int(r["post_id"])
            if post_id in seen_posts:
                continue
            seen_posts.add(post_id)
            result.append(
                {
                    "post_id": post_id,
                    "post_title": r["post_title"],
                    "mention_id": int(r["mention_id"]),
                }
            )
        return result

    for item in items:
        item["left_sources"] = build_sources(item.get("left_kp_id"))
        item["right_sources"] = build_sources(
            item.get("right_kp_id"), item.get("mention_id")
        )


def list_candidates(
    status: str = "pending",
    page: int = 1,
    page_size: int = 20,
    q: str | None = None,
    group_id: int | None = None,
) -> dict:
    page = max(1, page)
    page_size = min(100, max(1, page_size))
    conditions: list[str] = []
    params: list[Any] = []
    if status and status != "all":
        conditions.append("c.status = ?")
        params.append(status)
    if group_id is not None:
        # 只按顶层组过滤；跨组遗留候选在任一侧所属组下都可见
        conditions.append("(lk.group_id = ? OR rk.group_id = ?)")
        params.extend([group_id, group_id])
    terms = split_terms(q)
    if terms:
        clause, term_params = term_filter(terms, ("lk.front_md", "rk.front_md"))
        conditions.append(clause)
        params.extend(term_params)
    where = " AND ".join(conditions) if conditions else "1 = 1"

    with closing(connect()) as conn:
        total = conn.execute(
            f"""
            SELECT COUNT(*) AS value FROM dup_candidate c
            JOIN knowledge_point lk ON lk.id = c.left_kp_id
            JOIN knowledge_point rk ON rk.id = c.right_kp_id
            WHERE {where}
            """,
            params,
        ).fetchone()["value"]

        rows = conn.execute(
            f"""
            SELECT c.id, c.left_kp_id, c.right_kp_id, c.mention_id, c.score,
                   c.reason, c.trigger_alias_id, c.sim_primary, c.sim_alias,
                   c.relation, c.residual_json, c.matched_kp_ids_json,
                   c.status, c.created_at, c.resolved_at,
                   ta.front_md AS trigger_alias_front,
                   EXISTS (SELECT 1 FROM anki_sync s WHERE s.kp_id = c.left_kp_id AND s.anki_note_id IS NOT NULL) AS left_has_anki,
                   lk.front_md AS left_front, lk.back_md AS left_back,
                   lk.status AS left_status, lm.path AS left_module,
                   rk.front_md AS right_front, rk.back_md AS right_back,
                   rk.status AS right_status, rm.path AS right_module,
                   EXISTS (
                       SELECT 1 FROM mention ml
                       JOIN mention mr ON mr.post_id = ml.post_id
                       WHERE ml.kp_id = c.left_kp_id
                         AND mr.kp_id = c.right_kp_id
                   ) AS same_post,
                   me.raw_text AS mention_text,
                   p.id AS post_id, p.title AS post_title
            FROM dup_candidate c
            JOIN knowledge_point lk ON lk.id = c.left_kp_id
            JOIN knowledge_point rk ON rk.id = c.right_kp_id
            LEFT JOIN module lm ON lm.id = lk.module_id
            LEFT JOIN module rm ON rm.id = rk.module_id
            LEFT JOIN mention me ON me.id = c.mention_id
            LEFT JOIN post p ON p.id = me.post_id
            LEFT JOIN kp_alias ta ON ta.id = c.trigger_alias_id
            WHERE {where}
            ORDER BY c.score DESC, c.created_at DESC, c.id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, page_size, (page - 1) * page_size),
        ).fetchall()

        items = [dict(row) for row in rows]
        for item in items:
            item["left_has_anki"] = bool(item.get("left_has_anki"))
            item["residual_questions"] = parse_json_list(item.pop("residual_json", None))
            item["matched_kp_ids"] = parse_json_list(item.pop("matched_kp_ids_json", None))
        _attach_card_sources(conn, items)

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def _module_ref_exists(conn, module_id) -> bool:
    return (
        conn.execute("SELECT 1 FROM module WHERE id = ?", (module_id,)).fetchone()
        is not None
    )


def _sanitize_module_refs(conn, table: str, row: dict) -> None:
    """快照里的模块/组已被删除时置空，避免撤销历史操作触发外键失败。"""
    if table not in ("knowledge_point", "kp_alias"):
        return
    for column in ("module_id", "group_id"):
        if row.get(column) is not None and not _module_ref_exists(conn, row[column]):
            row[column] = None


def _restore(conn, table: str, row: dict, key: str) -> None:
    _sanitize_module_refs(conn, table, row)
    exists = conn.execute(
        f"SELECT 1 FROM {table} WHERE {key} = ?", (row[key],)
    ).fetchone()
    valid = {
        item[1] for item in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    columns = [
        column for column in row if column != key and column in valid
    ]
    if not columns:
        return
    if exists:
        conn.execute(
            f"UPDATE {table} SET {', '.join(f'{column} = ?' for column in columns)} "
            f"WHERE {key} = ?",
            [row[column] for column in columns] + [row[key]],
        )
        return
    names = [column for column in row if column in valid]
    if not names:
        return
    conn.execute(
        f"INSERT INTO {table}({', '.join(names)}) "
        f"VALUES({', '.join('?' for _ in names)})",
        [row[name] for name in names],
    )


def _restore_sync(conn, row: dict) -> None:
    key = (row["kp_id"], row["target_id"])
    exists = conn.execute("SELECT 1 FROM anki_sync WHERE kp_id = ? AND target_id = ?", key).fetchone()
    columns = [column for column in row if column not in ("kp_id", "target_id")]
    if exists:
        conn.execute(f"UPDATE anki_sync SET {', '.join(f'{column} = ?' for column in columns)} WHERE kp_id = ? AND target_id = ?", [row[column] for column in columns] + list(key))
        return
    names = list(row)
    conn.execute(f"INSERT INTO anki_sync({', '.join(names)}) VALUES({', '.join('?' for _ in names)})", [row[name] for name in names])


def _resolve(
    conn, candidate, action: str, keep_side: str = "left", back_mode: str = "merge"
) -> dict:
    if keep_side not in ("left", "right"):
        raise ReviewError("不支持的保留方向")
    if back_mode not in ("merge", "left", "right"):
        raise ReviewError("不支持的背面处理方式")
    left_id = candidate["left_kp_id"]
    right_id = candidate["right_kp_id"]
    mention_id = candidate["mention_id"]

    left = conn.execute(
        "SELECT * FROM knowledge_point WHERE id = ?", (left_id,)
    ).fetchone()
    right = conn.execute(
        "SELECT * FROM knowledge_point WHERE id = ?", (right_id,)
    ).fetchone()
    if left is None or right is None:
        raise ReviewError("候选关联的卡片已不存在", 409)

    survivor = left if keep_side == "left" else right
    discarded = right if keep_side == "left" else left
    survivor_id = survivor["id"]
    discarded_id = discarded["id"]

    if action == "merge":
        kps = [dict(left), dict(right)]
        mentions = _snapshot(conn, "mention", "WHERE kp_id = ? OR id = ?", (discarded_id, mention_id)) if mention_id is not None else _snapshot(conn, "mention", "WHERE kp_id = ?", (discarded_id,))
        syncs = _snapshot(conn, "anki_sync", "WHERE kp_id IN (?, ?)", (left_id, right_id))
    elif action == "keep":
        kps, syncs = [], []
        mentions = _snapshot(conn, "mention", "WHERE id = ?", (mention_id,)) if mention_id is not None else []
    else:
        kps = [dict(right)]
        mentions = _snapshot(conn, "mention", "WHERE kp_id = ?", (right_id,))
        syncs = _snapshot(conn, "anki_sync", "WHERE kp_id = ?", (right_id,))

    now = utc_now()

    payload = {
        "action": action,
        "candidate": dict(candidate),
        "survivor_id": survivor_id if action == "merge" else None,
        "kps": kps,
        "mentions": mentions,
        "syncs": syncs,
        "summary": {
            "left_front": left["front_md"],
            "right_front": right["front_md"],
            "mention_text": mentions[0]["raw_text"] if mentions else None,
        },
    }
    cursor = conn.execute(
        "INSERT INTO review_action(candidate_id, action, payload, created_at) "
        "VALUES(?, ?, ?, ?)",
        (
            candidate["id"],
            action,
            json.dumps(payload, ensure_ascii=False),
            now,
        ),
    )
    action_id = cursor.lastrowid
    unclaimed_notes: list[dict] = []

    if action == "merge":
        if back_mode == "left":
            merged_back = left["back_md"] or ""
        elif back_mode == "right":
            merged_back = right["back_md"] or ""
        else:
            merged_back = survivor["back_md"] or ""
            if (
                discarded["back_md"]
                and discarded["back_md"].strip() != merged_back.strip()
            ):
                merged_back = (
                    f"{merged_back.rstrip()}\n\n---\n\n{discarded['back_md'].strip()}"
                    if merged_back.strip()
                    else discarded["back_md"].strip()
                )

        _move_mentions(conn, [discarded_id], survivor_id)

        survivor_syncs = {
            int(row["target_id"]): dict(row)
            for row in conn.execute(
                "SELECT * FROM anki_sync WHERE kp_id = ?", (survivor_id,)
            )
        }
        survivor_note_ids = {
            target_id: int(row["anki_note_id"])
            for target_id, row in survivor_syncs.items()
            if row["anki_note_id"] is not None
        }
        for row in conn.execute(
            "SELECT * FROM anki_sync WHERE kp_id = ?", (discarded_id,)
        ).fetchall():
            target_id = int(row["target_id"])
            note_id = row["anki_note_id"]
            if target_id not in survivor_note_ids and note_id is not None:
                if target_id in survivor_syncs:
                    conn.execute(
                        "DELETE FROM anki_sync WHERE kp_id = ? AND target_id = ?",
                        (survivor_id, target_id),
                    )
                conn.execute(
                    "UPDATE anki_sync SET kp_id = ? WHERE kp_id = ? AND target_id = ?",
                    (survivor_id, discarded_id, target_id),
                )
                survivor_note_ids[target_id] = int(note_id)
            else:
                conn.execute(
                    "DELETE FROM anki_sync WHERE kp_id = ? AND target_id = ?",
                    (discarded_id, target_id),
                )
                if (
                    note_id is not None
                    and survivor_note_ids.get(target_id) != int(note_id)
                ):
                    unclaimed_notes.append(
                        {
                            "kp_id": discarded_id,
                            "target_id": target_id,
                            "note_id": int(note_id),
                            "front_md": discarded["front_md"],
                            "action_id": action_id,
                        }
                    )

        status = survivor["status"]
        if merged_back.strip() and status == "draft":
            status = "ready"

        conn.execute(
            "UPDATE knowledge_point SET back_md = ?, status = ?, "
            "updated_at = ? WHERE id = ?",
            (merged_back, status, now, survivor_id),
        )
        conn.execute(
            "UPDATE anki_sync SET pushed_hash = NULL, pushed_front_hash = NULL, "
            "pushed_back_hash = NULL, force_push = 1 WHERE kp_id = ?",
            (survivor_id,),
        )
        demoted = aliases.record_merge(conn, action_id, survivor_id, [discarded])
        aliases.save_demoted_aliases(conn, action_id, payload, demoted)
        drop_vectors(conn, discarded_id)
        conn.execute("DELETE FROM knowledge_point WHERE id = ?", (discarded_id,))
        _attach_orphan_pending_mentions(conn)

    elif action == "keep":
        if mention_id is not None:
            conn.execute(
                "UPDATE mention SET status = 'attached' WHERE id = ?", (mention_id,)
            )
        conn.execute(
            "UPDATE dup_candidate SET status = 'kept', resolved_at = ? WHERE id = ?",
            (now, candidate["id"]),
        )
        _record_exclusion(conn, left, right, action_id, now)

    else:  # ignore
        if mention_id is not None:
            conn.execute("DELETE FROM mention WHERE id = ?", (mention_id,))
            remaining = conn.execute(
                "SELECT COUNT(*) AS value FROM mention WHERE kp_id = ?", (right_id,)
            ).fetchone()["value"]
            empty_draft = not (right["back_md"] or "").strip()
            if remaining == 0 and empty_draft:
                drop_vectors(conn, right_id)
                conn.execute("DELETE FROM knowledge_point WHERE id = ?", (right_id,))
        if conn.execute(
            "SELECT 1 FROM dup_candidate WHERE id = ?", (candidate["id"],)
        ).fetchone():
            conn.execute(
                "UPDATE dup_candidate SET status = 'ignored', resolved_at = ? WHERE id = ?",
                (now, candidate["id"]),
            )
        _attach_orphan_pending_mentions(conn)

    return {"action_id": action_id, "unclaimed_notes": unclaimed_notes}


def resolve_candidate(
    candidate_id: int, action: str, keep_side: str = "left", back_mode: str = "merge"
) -> dict:
    if action not in ACTIONS:
        raise ReviewError("不支持的操作")
    with closing(connect()) as conn:
        # 先拿写锁再读候选：否则并发删卡会级联删掉候选行，
        # 后续写 review_action 时触发 FOREIGN KEY constraint failed
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            candidate = conn.execute(
                "SELECT * FROM dup_candidate WHERE id = ?", (candidate_id,)
            ).fetchone()
            if candidate is None:
                raise ReviewError("候选不存在", 404)
            if candidate["status"] != "pending":
                raise ReviewError("该候选已处理")
            try:
                result = _resolve(conn, candidate, action, keep_side, back_mode)
            except sqlite3.IntegrityError as exc:
                raise ReviewError("候选关联的卡片已被删除，请刷新列表", 409) from exc
    return {"candidate_id": candidate_id, "action": action, **result}


def resolve_batch(
    candidate_ids: list[int], action: str, keep_side: str = "left"
) -> dict:
    if action not in ACTIONS:
        raise ReviewError("不支持的操作")
    resolved: list[int] = []
    errors: list[dict] = []
    unclaimed_notes: list[dict] = []
    seen: set[int] = set()
    for candidate_id in candidate_ids:
        if candidate_id in seen:
            continue
        seen.add(candidate_id)
        try:
            item = resolve_candidate(candidate_id, action, keep_side)
            resolved.append(candidate_id)
            unclaimed_notes.extend(item.get("unclaimed_notes") or [])
        except ReviewError as exc:
            errors.append({"id": candidate_id, "error": str(exc)})
    return {
        "resolved": resolved,
        "errors": errors,
        "unclaimed_notes": unclaimed_notes,
    }


def mark_deleted_notes(deleted_items: list[dict]) -> None:
    """记录已在 Anki 删除的 note，撤销合并时改为重置待推送而不是恢复旧 note_id。"""
    by_action: dict[int, list[list[int]]] = {}
    for item in deleted_items:
        action_id = item.get("action_id")
        if action_id is None:
            continue
        by_action.setdefault(int(action_id), []).append(
            [int(item["target_id"]), int(item["note_id"])]
        )
    if not by_action:
        return
    with closing(connect()) as conn, conn:
        for action_id, pairs in by_action.items():
            row = conn.execute(
                "SELECT payload FROM review_action WHERE id = ?", (action_id,)
            ).fetchone()
            if row is None:
                continue
            try:
                payload = json.loads(row["payload"])
            except (TypeError, json.JSONDecodeError):
                continue
            existing = payload.get("deleted_notes") or []
            merged = {
                (int(pair[0]), int(pair[1]))
                for pair in [*existing, *pairs]
                if isinstance(pair, (list, tuple)) and len(pair) == 2
            }
            payload["deleted_notes"] = [
                [target_id, note_id] for target_id, note_id in sorted(merged)
            ]
            conn.execute(
                "UPDATE review_action SET payload = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), action_id),
            )


def merge_cards(survivor_id: int, source_ids: list[int]) -> dict:
    """把手动多选的卡片并入一张存活卡，整次合并只留一条可撤销记录。"""
    sources: list[int] = []
    for raw in source_ids:
        cid = int(raw)
        if cid == survivor_id:
            raise ReviewError("存活卡片不能同时作为被合并卡片")
        if cid in sources:
            raise ReviewError("被合并卡片重复")
        sources.append(cid)
    if not sources:
        raise ReviewError("至少选择两张卡片才能合并")

    all_ids = [survivor_id, *sources]
    placeholders = ", ".join("?" for _ in all_ids)
    source_placeholders = ", ".join("?" for _ in sources)

    with closing(connect()) as conn, conn:
        rows = {}
        for cid in all_ids:
            row = conn.execute(
                "SELECT * FROM knowledge_point WHERE id = ?", (cid,)
            ).fetchone()
            if row is None:
                raise ReviewError(f"卡片 {cid} 不存在", 404)
            rows[cid] = row
        if len({row["group_id"] for row in rows.values()}) > 1:
            raise ReviewError("不能跨组合并卡片")
        survivor = rows[survivor_id]
        source_rows = [rows[cid] for cid in sources]

        kps = [dict(rows[cid]) for cid in all_ids]
        mentions = _snapshot(
            conn,
            "mention",
            f"WHERE kp_id IN ({source_placeholders}) "
            f"OR id IN (SELECT mention_id FROM dup_candidate "
            f"WHERE mention_id IS NOT NULL "
            f"AND (left_kp_id IN ({source_placeholders}) "
            f"OR right_kp_id IN ({source_placeholders})))",
            (*sources, *sources, *sources),
        )
        syncs = _snapshot(
            conn, "anki_sync", f"WHERE kp_id IN ({placeholders})", tuple(all_ids)
        )
        candidates = _snapshot(
            conn,
            "dup_candidate",
            f"WHERE left_kp_id IN ({source_placeholders}) "
            f"OR right_kp_id IN ({source_placeholders})",
            (*sources, *sources),
        )

        def priority(row) -> tuple:
            sync = conn.execute(
                "SELECT pushed_at FROM anki_sync "
                "WHERE kp_id = ? AND target_id = ?",
                (row["id"], target_id),
            ).fetchone()
            return (
                1 if row["status"] == "ready" else 0,
                (sync["pushed_at"] or "") if sync is not None else "",
                row["updated_at"] or "",
            )

        survivor_syncs = {
            int(row["target_id"]): dict(row)
            for row in conn.execute(
                "SELECT * FROM anki_sync WHERE kp_id = ?", (survivor_id,)
            )
        }
        survivor_note_ids = {
            target_id: row["anki_note_id"]
            for target_id, row in survivor_syncs.items()
            if row["anki_note_id"] is not None
        }
        source_syncs = {
            int(row["kp_id"]): dict(row)
            for row in conn.execute(
                "SELECT * FROM anki_sync WHERE kp_id IN "
                f"({source_placeholders})",
                tuple(sources),
            )
        }

        note_from = None
        for target_id in {
            int(row["target_id"]) for row in source_syncs.values()
        }:
            if target_id in survivor_note_ids:
                continue
            note_cards = [
                row
                for row in source_rows
                if source_syncs.get(row["id"], {}).get("target_id") == target_id
                and source_syncs[row["id"]]["anki_note_id"] is not None
            ]
            if not note_cards:
                continue
            picked = max(note_cards, key=priority)
            picked_sync = source_syncs[picked["id"]]
            conn.execute(
                "DELETE FROM anki_sync WHERE kp_id = ? AND target_id = ?",
                (survivor_id, target_id),
            )
            conn.execute(
                "UPDATE anki_sync SET kp_id = ? WHERE kp_id = ? AND target_id = ?",
                (survivor_id, picked["id"], target_id),
            )
            survivor_syncs[target_id] = picked_sync
            survivor_note_ids[target_id] = picked_sync["anki_note_id"]
            note_from = picked["id"]

        note_id = next(iter(survivor_note_ids.values()), None)
        unclaimed = [
            {
                "kp_id": row["kp_id"],
                "target_id": int(row["target_id"]),
                "note_id": row["anki_note_id"],
                "front_md": next(
                    (
                        item["front_md"]
                        for item in source_rows
                        if item["id"] == row["kp_id"]
                    ),
                    "",
                ),
            }
            for row in source_syncs.values()
            if row["anki_note_id"] is not None
            and survivor_note_ids.get(int(row["target_id"])) != row["anki_note_id"]
        ]

        merged_back = (survivor["back_md"] or "").strip()
        sections = {merged_back} if merged_back else set()
        for row in sorted(source_rows, key=lambda item: item["id"]):
            part = (row["back_md"] or "").strip()
            if not part or part in sections:
                continue
            sections.add(part)
            merged_back = f"{merged_back}\n\n---\n\n{part}" if merged_back else part

        now = utc_now()
        payload = {
            "action": "merge_cards",
            "candidate": None,
            "survivor_id": survivor_id,
            "kps": kps,
            "mentions": mentions,
            "syncs": syncs,
            "candidates": candidates,
            "summary": {
                "left_front": survivor["front_md"],
                "right_front": " / ".join(row["front_md"] for row in source_rows),
                "mention_text": None,
            },
        }
        cursor = conn.execute(
            "INSERT INTO review_action(candidate_id, action, payload, created_at) "
            "VALUES(NULL, ?, ?, ?)",
            ("merge_cards", json.dumps(payload, ensure_ascii=False), now),
        )
        action_id = cursor.lastrowid

        _move_mentions(conn, sources, survivor_id)
        conn.execute(
            "UPDATE knowledge_point SET back_md = ?, updated_at = ? WHERE id = ?",
            (merged_back, now, survivor_id),
        )
        demoted = aliases.record_merge(conn, action_id, survivor_id, source_rows)
        aliases.save_demoted_aliases(conn, action_id, payload, demoted)
        for source_id in sources:
            drop_vectors(conn, source_id)
        conn.execute(
            f"DELETE FROM knowledge_point WHERE id IN ({source_placeholders})",
            tuple(sources),
        )
        _attach_orphan_pending_mentions(conn)
        conn.execute(
            "UPDATE anki_sync SET pushed_hash = NULL, pushed_front_hash = NULL, "
            "pushed_back_hash = NULL, force_push = 1 WHERE kp_id = ?",
            (survivor_id,),
        )

    return {
        "survivor_id": survivor_id,
        "merged_ids": sources,
        "action_id": action_id,
        "anki_note_id": note_id,
        "note_from": note_from,
        "survivor_note_ids": survivor_note_ids,
        "unclaimed_notes": unclaimed,
    }


SPLIT_MIN_ITEMS = 2
SPLIT_MAX_ITEMS = 10


def _copy_mentions(conn, mentions: list[dict], kp_id: int) -> list[int]:
    """把原卡的提及复制到目标卡；同一子篇的同一句话在同一张卡上只保留一条。"""
    created: list[int] = []
    for row in mentions:
        unit_no = int(row.get("unit_no") or 0)
        exists = conn.execute(
            "SELECT 1 FROM mention WHERE post_id = ? AND unit_no = ? "
            "AND raw_text = ? AND kp_id = ?",
            (row["post_id"], unit_no, row["raw_text"], kp_id),
        ).fetchone()
        if exists is not None:
            continue
        cursor = conn.execute(
            "INSERT INTO mention"
            "(post_id, unit_no, seq, raw_text, context_md, "
            " kp_id, status, created_at) "
            "VALUES(?, ?, ?, ?, ?, ?, 'attached', ?)",
            (
                row["post_id"],
                unit_no,
                row["seq"],
                row["raw_text"],
                row["context_md"],
                kp_id,
                row["created_at"],
            ),
        )
        created.append(cursor.lastrowid)
    return created


def split_card(card_id: int, items: list[dict], bind_index: int = 0) -> dict:
    """把一张复合卡拆成多张单考点卡；绑定行沿用原卡，其余行新建或并入同问法卡。"""
    if not SPLIT_MIN_ITEMS <= len(items) <= SPLIT_MAX_ITEMS:
        raise ReviewError(f"拆卡需要 {SPLIT_MIN_ITEMS}–{SPLIT_MAX_ITEMS} 张子卡")
    if not 0 <= bind_index < len(items):
        raise ReviewError("请选择保留原卡的那一行")

    prepared: list[dict] = []
    for item in items:
        front = str(item.get("front_md") or "").strip()
        norm = normalize_front(front)
        if not norm:
            raise ReviewError("每张子卡都要填写正面")
        raw_back = item.get("back_md")
        raw_target = item.get("target_kp_id")
        target_kp_id = int(raw_target) if raw_target not in (None, "") else None
        prepared.append({"front_md": front, "front_norm": norm, "back_md": None if raw_back is None else str(raw_back).strip(), "target_kp_id": target_kp_id})
    if len({item["front_norm"] for item in prepared}) != len(prepared):
        raise ReviewError("子卡正面不能重复")

    with closing(connect()) as conn, conn:
        original = conn.execute(
            "SELECT * FROM knowledge_point WHERE id = ?", (card_id,)
        ).fetchone()
        if original is None:
            raise ReviewError("卡片不存在", 404)
        note = conn.execute(
            "SELECT 1 FROM anki_sync WHERE kp_id = ? AND anki_note_id IS NOT NULL "
            "LIMIT 1",
            (card_id,),
        ).fetchone()
        if note is not None:
            raise ReviewError("这张卡已推送到 Anki，不能拆", 409)

        group_id = original["group_id"]

        def find_same_front(norm: str):
            return conn.execute(
                "SELECT id FROM knowledge_point WHERE front_norm = ? "
                "AND group_id IS ? AND id != ?",
                (norm, group_id, card_id),
            ).fetchone()

        bind = prepared[bind_index]
        collision = find_same_front(bind["front_norm"])
        if collision is not None:
            raise ReviewError(
                f"保留原卡的问法已经有卡片 {collision['id']}，请换一行保留原卡", 409
            )

        mentions = _snapshot(conn, "mention", "WHERE kp_id = ?", (card_id,))
        # 别名的 embedding 是 BLOB，不能进 JSON 快照；撤销后由 backfill 重算
        alias_rows = [
            {key: value for key, value in row.items() if key != "embedding"}
            for row in _snapshot(conn, "kp_alias", "WHERE owner_kp_id = ?", (card_id,))
        ]
        edge_rows = _snapshot(
            conn, "kp_merge_edge", "WHERE survivor_kp_id = ?", (card_id,)
        )
        now = utc_now()
        created_ids: list[int] = []
        copied_mention_ids: list[int] = []
        merged_into: list[dict] = []

        for index, item in enumerate(prepared):
            if index == bind_index:
                continue
            explicit_target = item.get("target_kp_id")
            if explicit_target is not None:
                if explicit_target == card_id:
                    raise ReviewError("子卡目标不能指向原卡本身")
                t_row = conn.execute("SELECT id, group_id FROM knowledge_point WHERE id = ?", (explicit_target,)).fetchone()
                if t_row is None or t_row["group_id"] != group_id:
                    raise ReviewError("目标卡片不存在或跨组", 400)
                target_id = int(t_row["id"])
                merged_into.append({"front_md": item["front_md"], "kp_id": target_id})
                copied_mention_ids.extend(_copy_mentions(conn, mentions, target_id))
                continue
            existing = find_same_front(item["front_norm"])
            if existing is not None:
                target_id = int(existing["id"])
                merged_into.append(
                    {"front_md": item["front_md"], "kp_id": target_id}
                )
            else:
                target_id = conn.execute(
                    "INSERT INTO knowledge_point"
                    "(front_md, back_md, front_norm, module_id, group_id, status, "
                    " origin, created_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, 'draft', ?, ?, ?)",
                    (
                        item["front_md"],
                        item["back_md"] or "",
                        item["front_norm"],
                        original["module_id"],
                        group_id,
                        original["origin"],
                        now,
                        now,
                    ),
                ).lastrowid
                aliases.clear_stale_card_refs(conn, target_id)
                drop_vectors(conn, target_id)
                created_ids.append(target_id)
            copied_mention_ids.extend(_copy_mentions(conn, mentions, target_id))

        payload = {
            "action": "split_cards",
            "card_id": card_id,
            "kps": [dict(original)],
            "created_ids": created_ids,
            "copied_mention_ids": copied_mention_ids,
            "merged_into": merged_into,
            "bind_index": bind_index,
            "aliases": alias_rows,
            "merge_edges": edge_rows,
            "summary": {
                "left_front": original["front_md"],
                "right_front": " / ".join(item["front_md"] for item in prepared),
                "mention_text": None,
            },
        }
        action_id = conn.execute(
            "INSERT INTO review_action(candidate_id, action, payload, created_at) "
            "VALUES(NULL, ?, ?, ?)",
            ("split_cards", json.dumps(payload, ensure_ascii=False), now),
        ).lastrowid

        bound_back = (
            bind["back_md"]
            if bind["back_md"] is not None
            else (original["back_md"] or "")
        )
        conn.execute(
            "UPDATE knowledge_point SET front_md = ?, front_norm = ?, back_md = ?, "
            "updated_at = ? WHERE id = ?",
            (bind["front_md"], bind["front_norm"], bound_back, now, card_id),
        )
        if bind["front_norm"] != original["front_norm"]:
            # 原卡换了身份，旧向量与旧合并来源都不再属于它
            drop_vectors(conn, card_id)
        conn.execute("DELETE FROM kp_alias WHERE owner_kp_id = ?", (card_id,))
        conn.execute(
            "DELETE FROM kp_merge_edge WHERE survivor_kp_id = ?", (card_id,)
        )
        conn.execute(
            "UPDATE anki_sync SET pushed_hash = NULL, pushed_front_hash = NULL, "
            "pushed_back_hash = NULL, force_push = 1 WHERE kp_id = ?",
            (card_id,),
        )

    return {
        "card_id": card_id,
        "action_id": action_id,
        "created_ids": created_ids,
        "merged_into": merged_into,
        "copied_mentions": len(copied_mention_ids),
    }


def list_actions(page: int = 1, page_size: int = 10) -> dict:
    page = max(1, page)
    page_size = min(50, max(1, page_size))
    with closing(connect()) as conn:
        total = conn.execute("SELECT COUNT(*) AS value FROM review_action").fetchone()[
            "value"
        ]
        rows = conn.execute(
            "SELECT * FROM review_action ORDER BY id DESC LIMIT ? OFFSET ?",
            (page_size, (page - 1) * page_size),
        ).fetchall()

    items = []
    for row in rows:
        try:
            payload = json.loads(row["payload"])
        except json.JSONDecodeError:
            payload = {}
        kps = payload.get("kps") or []
        candidate = payload.get("candidate") or {}
        mentions = payload.get("mentions") or []
        summary = payload.get("summary") or {}
        items.append(
            {
                "id": row["id"],
                "action": row["action"],
                "created_at": row["created_at"],
                "undone_at": row["undone_at"],
                "left_front": summary.get("left_front")
                or (kps[0]["front_md"] if kps else None),
                "right_front": summary.get("right_front")
                or (kps[1]["front_md"] if len(kps) > 1 else None),
                "mention_text": summary.get("mention_text")
                or (mentions[0]["raw_text"] if mentions else None),
                "candidate_id": candidate.get("id"),
            }
        )
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def undo_action(action_id: int) -> dict:
    with closing(connect()) as conn, conn:
        row = conn.execute(
            "SELECT * FROM review_action WHERE id = ?", (action_id,)
        ).fetchone()
        if row is None:
            raise ReviewError("操作记录不存在", 404)
        if row["undone_at"] is not None:
            raise ReviewError("该操作已撤销")

        try:
            payload = json.loads(row["payload"])
        except json.JSONDecodeError as exc:
            raise ReviewError("操作快照损坏，无法撤销") from exc

        if row["action"] in ("merge", "merge_cards"):
            aliases.remove_merge(conn, action_id)
            aliases.restore_match_modes(conn, payload.get("demoted_aliases") or [])
            kp_ids = [snapshot["id"] for snapshot in payload.get("kps") or []]
            if kp_ids:
                conn.execute(
                    "DELETE FROM anki_sync WHERE kp_id IN "
                    f"({', '.join('?' for _ in kp_ids)})",
                    kp_ids,
                )
        elif row["action"] == "keep":
            conn.execute("DELETE FROM dup_exclusion WHERE action_id = ?", (action_id,))
        elif row["action"] in ("attach_and_split", "keep_and_demote_alias", "absorb_exact_only"):
            from .review_relations import undo_relation_action

            undo_relation_action(conn, action_id, row["action"], payload)
        elif row["action"] == "split_cards":
            mention_ids = [int(item) for item in payload.get("copied_mention_ids") or []]
            created_ids = [int(item) for item in payload.get("created_ids") or []]
            targets = [
                *created_ids,
                *[
                    int(item["kp_id"])
                    for item in payload.get("merged_into") or []
                    if item.get("kp_id") is not None
                ],
            ]
            if created_ids:
                placeholders = ", ".join("?" for _ in created_ids)
                pushed = conn.execute(
                    "SELECT 1 FROM anki_sync WHERE anki_note_id IS NOT NULL "
                    f"AND kp_id IN ({placeholders}) LIMIT 1",
                    created_ids,
                ).fetchone()
                if pushed is not None:
                    raise ReviewError("拆出的卡片已推送到 Anki，不能撤销")
            if mention_ids and targets:
                conn.execute(
                    f"DELETE FROM mention WHERE id IN "
                    f"({', '.join('?' for _ in mention_ids)}) "
                    f"AND kp_id IN ({', '.join('?' for _ in targets)})",
                    [*mention_ids, *targets],
                )
            if created_ids:
                for created_id in created_ids:
                    drop_vectors(conn, created_id)
                conn.execute(
                    f"DELETE FROM knowledge_point WHERE id IN "
                    f"({', '.join('?' for _ in created_ids)})",
                    created_ids,
                )

        deleted_notes = {
            (int(pair[0]), int(pair[1]))
            for pair in (payload.get("deleted_notes") or [])
            if isinstance(pair, (list, tuple)) and len(pair) == 2
        }
        for snapshot in payload.get("kps") or []:
            _restore(conn, "knowledge_point", snapshot, "id")
        for snapshot in payload.get("aliases") or []:
            _restore(conn, "kp_alias", snapshot, "id")
        for snapshot in payload.get("merge_edges") or []:
            _restore(conn, "kp_merge_edge", snapshot, "source_kp_id")
        for snapshot in payload.get("mentions") or []:
            _restore(conn, "mention", snapshot, "id")
        for snapshot in payload.get("syncs") or []:
            restored = dict(snapshot)
            note_id = restored.get("anki_note_id")
            if (
                note_id is not None
                and (int(restored["target_id"]), int(note_id)) in deleted_notes
            ):
                restored["anki_note_id"] = None
                restored["pushed_hash"] = None
                restored["pushed_front_hash"] = None
                restored["pushed_back_hash"] = None
                restored["force_push"] = 1
            _restore_sync(conn, restored)
        for snapshot in payload.get("candidates") or []:
            _restore(conn, "dup_candidate", snapshot, "id")

        candidate = payload.get("candidate")
        if candidate:
            candidate = dict(candidate)
            candidate["status"] = "pending"
            candidate["resolved_at"] = None
            _restore(conn, "dup_candidate", candidate, "id")

        conn.execute(
            "UPDATE review_action SET undone_at = ? WHERE id = ?",
            (utc_now(), action_id),
        )
    return {"action_id": action_id, "undone": True}


_SUMPROD = math.sumprod


def _normalize_vector(vector) -> tuple[float, ...] | None:
    norm_sq = _SUMPROD(vector, vector)
    if norm_sq <= 0.0:
        return None
    inv = 1.0 / math.sqrt(norm_sq)
    return tuple(x * inv for x in vector)


def _build_owner_resolver(conn, valid_ids: set[int]) -> Callable[[int | None], int | None]:
    edges = {
        int(row["source_kp_id"]): int(row["survivor_kp_id"])
        for row in conn.execute("SELECT source_kp_id, survivor_kp_id FROM kp_merge_edge")
    }
    cache: dict[int, int | None] = {}

    def owner_of(kp_id: int | None) -> int | None:
        if kp_id is None:
            return None
        key = int(kp_id)
        if key in cache:
            return cache[key]
        current = key
        seen: set[int] = set()
        while current in edges and current not in seen and len(seen) < aliases.MAX_CHAIN:
            seen.add(current)
            current = edges[current]
        resolved = current if current not in seen and current in valid_ids else None
        cache[key] = resolved
        return resolved

    return owner_of


def _score_group_pairs(
    grouped_cards: dict[int | None, list[tuple[int, tuple[float, ...]]]],
    excluded: set[tuple[int, int]],
    threshold: float,
    total_rows: int,
    progress: Progress | None,
) -> tuple[list[tuple[float, int, int]], int]:
    scored: list[tuple[float, int, int]] = []
    pairs = 0
    done = 0
    for group_items in grouped_cards.values():
        count = len(group_items)
        for i in range(count):
            left_id, left_vec = group_items[i]
            for j in range(i + 1, count):
                right_id, right_vec = group_items[j]
                pairs += 1
                key = _pair_key(left_id, right_id)
                if key in excluded:
                    continue
                score = _SUMPROD(left_vec, right_vec)
                if score >= threshold:
                    scored.append((score, key[0], key[1]))
            done += 1
            if done % 20 == 0:
                _notify(progress, "相似度检索", done, total_rows)
    scored.sort(key=lambda item: item[0], reverse=True)
    _notify(progress, "相似度检索", total_rows, total_rows)
    return scored, pairs


def _score_alias_pairs(
    alias_rows: list[dict],
    grouped_cards: dict[int | None, list[tuple[int, tuple[float, ...]]]],
    owner_of: Callable[[int | None], int | None],
    excluded: set[tuple[int, int]],
    threshold: float,
    progress: Progress | None,
) -> list[tuple[float, int, int, str, int, float | None]]:
    alias_best: dict[tuple[int, int], tuple[float, int, int, str, int, float | None]] = {}
    owner_vecs = {cid: vec for items in grouped_cards.values() for cid, vec in items}
    total = len(alias_rows)
    for index, alias_row in enumerate(alias_rows, start=1):
        owner = owner_of(alias_row["owner_kp_id"])
        if owner is None:
            continue
        alias_vec = _normalize_vector(alias_row["vector"])
        if alias_vec is None:
            continue
        owner_vec = owner_vecs.get(owner)
        for active_id, active_vec in grouped_cards.get(alias_row["group_id"], ()):
            if active_id == owner or _pair_key(owner, active_id) in excluded:
                continue
            score = _SUMPROD(alias_vec, active_vec)
            if score < threshold:
                continue
            key = (owner, active_id)
            current = alias_best.get(key)
            if current is None or score > current[0]:
                sim_p = _SUMPROD(owner_vec, active_vec) if owner_vec is not None else None
                alias_best[key] = (
                    score, owner, active_id, alias_row["front_md"], int(alias_row["id"]), sim_p
                )
        if index % 20 == 0:
            _notify(progress, "别名比对", index, total)
    _notify(progress, "别名比对", total, total)
    return sorted(alias_best.values(), key=lambda item: item[0], reverse=True)


def _scan_vectors_numpy(
    conn,
    merger: Merger,
    rows: list[sqlite3.Row],
    owner_of: Callable[[int | None], int | None],
    excluded: set[tuple[int, int]],
    threshold: float,
    progress: Progress | None,
) -> tuple[list[tuple[float, int, int]], list[tuple[float, int, int, str]], int, int, int]:
    dim = merger.dim
    blob_bytes = dim * 4
    blobs = merger.store.load_blobs()

    grouped_blobs: dict[int | None, tuple[list[int], list[bytes]]] = {}
    total_rows = 0
    for row in rows:
        kp_id = row["id"]
        blob = blobs.get(kp_id)
        if blob is None or len(blob) != blob_bytes:
            continue
        ids_list, vec_list = grouped_blobs.setdefault(row["group_id"], ([], []))
        ids_list.append(kp_id)
        vec_list.append(blob)
        total_rows += 1

    grouped_mats: dict[int | None, tuple[list[int], Any]] = {}
    scored: list[tuple[float, int, int]] = []
    pairs = 0
    done = 0
    block_size = 512

    for group_id, (ids_list, vec_list) in grouped_blobs.items():
        mat = np.frombuffer(b"".join(vec_list), dtype=np.float32).reshape(
            len(ids_list), dim
        )
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        valid = norms[:, 0] > 0.0
        if not np.all(valid):
            ids_list = [kp_id for kp_id, ok in zip(ids_list, valid.tolist()) if ok]
            mat = mat[valid]
            norms = norms[valid]
        if not ids_list:
            continue
        unit_mat = mat / norms
        grouped_mats[group_id] = (ids_list, unit_mat)

        count = len(ids_list)
        pairs += count * (count - 1) // 2
        for start in range(0, count, block_size):
            end = min(start + block_size, count)
            sims = unit_mat[start:end] @ unit_mat[start:].T
            rows_hit, cols_hit = np.nonzero(sims >= threshold)
            upper = cols_hit > rows_hit
            if np.any(upper):
                rows_hit = rows_hit[upper]
                cols_hit = cols_hit[upper]
                hit_scores = sims[rows_hit, cols_hit]
                for r, c, s in zip(
                    rows_hit.tolist(), cols_hit.tolist(), hit_scores.tolist()
                ):
                    key = _pair_key(ids_list[start + r], ids_list[start + c])
                    if key not in excluded:
                        scored.append((float(s), key[0], key[1]))
            _notify(progress, "相似度检索", min(total_rows, done + end), total_rows)
        done += count

    scored.sort(key=lambda item: item[0], reverse=True)
    _notify(progress, "相似度检索", total_rows, total_rows)

    alias_rows = aliases.load_blobs(conn, dim)
    total_aliases = len(alias_rows)
    alias_by_group: dict[int | None, list[tuple[int, int, str, bytes]]] = {}
    for row in alias_rows:
        owner = owner_of(row["owner_kp_id"])
        blob = row["embedding"]
        if owner is None or not blob or len(blob) != blob_bytes:
            continue
        alias_by_group.setdefault(row["group_id"], []).append(
            (owner, int(row["id"]), row["front_md"], bytes(blob))
        )

    alias_best: dict[tuple[int, int], tuple[float, int, int, str, int, float | None]] = {}
    alias_done = 0
    for group_id, entries in alias_by_group.items():
        target = grouped_mats.get(group_id)
        if target is None:
            alias_done += len(entries)
            continue
        ids_list, unit_mat = target
        id_to_idx = {kp_id: idx for idx, kp_id in enumerate(ids_list)}
        owners = [entry[0] for entry in entries]
        alias_ids = [entry[1] for entry in entries]
        alias_fronts = [entry[2] for entry in entries]
        alias_mat = np.frombuffer(
            b"".join(entry[3] for entry in entries), dtype=np.float32
        ).reshape(len(entries), dim)
        norms = np.linalg.norm(alias_mat, axis=1, keepdims=True)
        valid = norms[:, 0] > 0.0
        if not np.all(valid):
            keep = valid.tolist()
            owners = [owner for owner, ok in zip(owners, keep) if ok]
            alias_ids = [aid for aid, ok in zip(alias_ids, keep) if ok]
            alias_fronts = [front for front, ok in zip(alias_fronts, keep) if ok]
            alias_mat = alias_mat[valid]
            norms = norms[valid]
        if not owners:
            alias_done += len(entries)
            continue
        alias_unit = alias_mat / norms

        for start in range(0, len(owners), block_size):
            end = min(start + block_size, len(owners))
            sims = alias_unit[start:end] @ unit_mat.T
            rows_hit, cols_hit = np.nonzero(sims >= threshold)
            if rows_hit.size:
                hit_scores = sims[rows_hit, cols_hit]
                for r, c, s in zip(
                    rows_hit.tolist(), cols_hit.tolist(), hit_scores.tolist()
                ):
                    owner = owners[start + r]
                    active_id = ids_list[c]
                    if active_id == owner or _pair_key(owner, active_id) in excluded:
                        continue
                    key = (owner, active_id)
                    score = float(s)
                    current = alias_best.get(key)
                    if current is None or score > current[0]:
                        o_idx = id_to_idx.get(owner)
                        sim_p = float(unit_mat[o_idx] @ unit_mat[c]) if o_idx is not None else None
                        alias_best[key] = (
                            score, owner, active_id, alias_fronts[start + r],
                            alias_ids[start + r], sim_p,
                        )
        alias_done += len(entries)
        _notify(progress, "别名比对", alias_done, total_aliases)

    _notify(progress, "别名比对", total_aliases, total_aliases)
    alias_scored = sorted(
        alias_best.values(), key=lambda item: item[0], reverse=True
    )
    return scored, alias_scored, pairs, total_rows, total_aliases


def _scan_vectors_python(
    conn,
    merger: Merger,
    rows: list[sqlite3.Row],
    owner_of: Callable[[int | None], int | None],
    excluded: set[tuple[int, int]],
    threshold: float,
    progress: Progress | None,
) -> tuple[list[tuple[float, int, int]], list[tuple[float, int, int, str]], int, int, int]:
    vectors = merger.store.load_all()
    grouped_cards: dict[int | None, list[tuple[int, tuple[float, ...]]]] = {}
    total_rows = 0
    for row in rows:
        kp_id = row["id"]
        raw_vec = vectors.get(kp_id)
        if raw_vec is None:
            continue
        unit = _normalize_vector(raw_vec)
        if unit is None:
            continue
        grouped_cards.setdefault(row["group_id"], []).append((kp_id, unit))
        total_rows += 1

    alias_rows = aliases.load_all(conn, merger.dim)
    scored, pairs = _score_group_pairs(
        grouped_cards, excluded, threshold, total_rows, progress
    )
    alias_scored = _score_alias_pairs(
        alias_rows, grouped_cards, owner_of, excluded, threshold, progress
    )
    return scored, alias_scored, pairs, total_rows, len(alias_rows)


def scan(
    settings: dict, progress: Progress | None = None, mode: str = "verify"
) -> dict:
    if not _scan_lock.acquire(blocking=False):
        raise ReviewError("已有全库扫描任务在运行", 409)
    try:
        return _scan(settings, progress, mode)
    finally:
        _scan_lock.release()


def _scan(
    settings: dict, progress: Progress | None = None, mode: str = "verify"
) -> dict:
    started = time.time()
    vector_only = mode == "vector"
    client = AIClient(
        settings.get("ai_base_url", ""),
        settings.get("ai_api_key", ""),
        settings.get("ai_chat_model", ""),
        settings.get("ai_embedding_model", ""),
        settings.get("ai_embedding_base_url", ""),
        settings.get("ai_embedding_api_key", ""),
    )
    if not client.embeddings_configured:
        raise ReviewError("未配置 Embedding 模型，无法执行全库扫描")
    if not vector_only and not client.configured:
        raise ReviewError("未配置 Chat 模型，无法执行 AI 复核扫描")
    high = float(settings["dup_high_threshold"])
    low = min(high, float(settings["dup_low_threshold"]))
    threshold = (
        float(settings.get("dup_vector_threshold", high))
        if vector_only
        else low
    )

    errors: list[str] = []
    reviewed = 0
    inserted = 0
    above = 0
    pairs = 0
    alias_reviewed = 0
    alias_inserted = 0
    alias_above = 0

    with closing(connect()) as conn:
        merger = Merger(conn, client, settings)
        if not merger.vector_ready:
            raise ReviewError(merger.vector_error or "向量检索不可用")

        _notify(progress, "补全向量", 0, 1)
        embeddings = merger.backfill()
        _notify(progress, "补全向量", 1, 1)
        if not merger.vector_ready:
            raise ReviewError(merger.vector_error or "向量检索不可用")
        if merger.alias_error:
            errors.append(f"别名向量补全失败: {merger.alias_error}")

        rows = conn.execute(
            "SELECT id, front_md, group_id FROM knowledge_point "
            "WHERE status != 'archived' ORDER BY id"
        ).fetchall()
        fronts = {row["id"]: row["front_md"] for row in rows}
        excluded = _active_exclusion_pairs(conn)
        owner_of = _build_owner_resolver(conn, set(fronts))

        if np is not None:
            scored, alias_scored, pairs, total_rows, total_aliases = _scan_vectors_numpy(
                conn, merger, rows, owner_of, excluded, threshold, progress
            )
        else:
            scored, alias_scored, pairs, total_rows, total_aliases = _scan_vectors_python(
                conn, merger, rows, owner_of, excluded, threshold, progress
            )
        above = len(scored)
        alias_above = len(alias_scored)

        existing = {
            frozenset((row["left_kp_id"], row["right_kp_id"]))
            for row in conn.execute(
                "SELECT left_kp_id, right_kp_id FROM dup_candidate "
                "WHERE status = 'pending'"
            )
        }
        created_pairs = set(existing)
        card_eligible = [
            item
            for item in scored
            if frozenset((item[1], item[2])) not in existing
            and _pair_key(item[1], item[2]) not in excluded
        ]
        alias_eligible = [
            item
            for item in alias_scored
            if frozenset((item[1], item[2])) not in existing
            and _pair_key(item[1], item[2]) not in excluded
        ]
        shortlist = card_eligible[:SCAN_VERIFY_LIMIT]
        alias_shortlist = alias_eligible[:SCAN_VERIFY_LIMIT]
        truncated = (len(card_eligible) - len(shortlist)) + (
            len(alias_eligible) - len(alias_shortlist)
        )

        if vector_only:
            total_to_write = len(shortlist) + len(alias_shortlist)
            now = utc_now()
            rows_to_insert: list[tuple] = []
            for index, (score, left_id, right_id) in enumerate(shortlist, start=1):
                rows_to_insert.append(
                    (left_id, right_id, score, f"相似度 {score:.2f}（未 AI 复核）", None, score, None, now)
                )
                inserted += 1
                created_pairs.add(frozenset((left_id, right_id)))
                if index % 10 == 0:
                    _notify(progress, "写入候选", index, total_to_write)
            for index, (score, owner_id, active_id, alias_front, alias_id, sim_p) in enumerate(
                alias_shortlist, start=1
            ):
                pair = frozenset((owner_id, active_id))
                if pair in created_pairs:
                    continue
                if is_alias_suspect(sim_p, score):
                    reason_text = format_suspect_reason(alias_front, score, sim_p or 0.0)
                else:
                    reason_text = f"相似度 {score:.2f}（未 AI 复核；与已合并来源「{alias_front[:60]}」相似）"
                rows_to_insert.append((owner_id, active_id, score, reason_text, alias_id, sim_p, score, now))
                created_pairs.add(pair)
                alias_inserted += 1
                if index % 10 == 0:
                    _notify(progress, "写入候选", len(shortlist) + index, total_to_write)
            if rows_to_insert:
                conn.executemany(
                    "INSERT INTO dup_candidate"
                    "(left_kp_id, right_kp_id, mention_id, score, reason, "
                    " trigger_alias_id, sim_primary, sim_alias, created_at) "
                    "VALUES(?, ?, NULL, ?, ?, ?, ?, ?, ?)",
                    rows_to_insert,
                )
                conn.commit()
            _notify(progress, "写入候选", total_to_write, total_to_write)
        else:
            for index, (score, left_id, right_id) in enumerate(shortlist, start=1):
                _notify(progress, "LLM 复核", index - 1, len(shortlist))
                try:
                    same, reason = _verify_same(client, fronts[left_id], fronts[right_id])
                except AIError as exc:
                    errors.append(f"{left_id}-{right_id}: {exc}")
                    continue
                reviewed += 1
                if not same:
                    continue
                conn.execute(
                    "INSERT INTO dup_candidate"
                    "(left_kp_id, right_kp_id, mention_id, score, reason, sim_primary, created_at) "
                    "VALUES(?, ?, NULL, ?, ?, ?, ?)",
                    (left_id, right_id, score, reason or f"相似度 {score:.2f}", score, utc_now()),
                )
                conn.commit()
                inserted += 1
                created_pairs.add(frozenset((left_id, right_id)))
            _notify(progress, "LLM 复核", len(shortlist), len(shortlist))

            for index, (score, owner_id, active_id, alias_front, alias_id, sim_p) in enumerate(
                alias_shortlist, start=1
            ):
                pair = frozenset((owner_id, active_id))
                if pair in created_pairs:
                    continue
                _notify(progress, "别名复核", index - 1, len(alias_shortlist))
                if is_alias_suspect(sim_p, score):
                    reason_text = format_suspect_reason(alias_front, score, sim_p or 0.0)
                else:
                    try:
                        # 传主卡正面而非别名，防止脏别名误导复核
                        same, reason = _verify_same(client, fronts[active_id], fronts[owner_id])
                    except AIError as exc:
                        errors.append(f"alias {owner_id}-{active_id}: {exc}")
                        continue
                    alias_reviewed += 1
                    if not same or pair in created_pairs:
                        continue
                    reason_text = f"{reason or f'相似度 {score:.2f}'}（与已合并来源「{alias_front[:60]}」相似）"
                conn.execute(
                    "INSERT INTO dup_candidate"
                    "(left_kp_id, right_kp_id, mention_id, score, reason, "
                    " trigger_alias_id, sim_primary, sim_alias, created_at) "
                    "VALUES(?, ?, NULL, ?, ?, ?, ?, ?, ?)",
                    (owner_id, active_id, score, reason_text, alias_id, sim_p, score, utc_now()),
                )
                conn.commit()
                created_pairs.add(pair)
                alias_inserted += 1
            _notify(progress, "别名复核", len(alias_shortlist), len(alias_shortlist))

    return {
        "mode": mode,
        "threshold": round(threshold, 4),
        "truncated": truncated,
        "knowledge_points": total_rows,
        "pairs": pairs,
        "above_threshold": above,
        "reviewed": reviewed,
        "candidates": inserted,
        "aliases": total_aliases,
        "alias_above_threshold": alias_above,
        "alias_reviewed": alias_reviewed,
        "alias_candidates": alias_inserted,
        "embeddings": embeddings,
        "errors": errors,
        "elapsed_ms": int((time.time() - started) * 1000),
    }
