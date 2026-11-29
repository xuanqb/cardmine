"""审核队列：合并 / 保持独立 / 忽略，操作留痕与撤销，全库语义去重扫描。"""

import json
import re
import sqlite3
import threading
import time
from contextlib import closing
from typing import Any, Callable

from . import aliases
from .ai import AIClient, AIError
from .collect.merge import Merger, _verify_same
from .db import connect, utc_now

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


_ALIAS_REASON_RE = re.compile(r"与已合并来源「(.*?)」(?:相似度|相似）)")
_ALIAS_FALLBACK_RE = re.compile(r"与已合并来源「([^」]+)」")


def _extract_alias_snippet(reason: str | None) -> str | None:
    if not reason:
        return None
    match = _ALIAS_REASON_RE.search(reason) or _ALIAS_FALLBACK_RE.search(reason)
    return match.group(1) if match else None


def _load_aliases_for_owners(conn, target_owners: set[int]) -> dict[int, list[sqlite3.Row]]:
    edges = {
        int(row["source_kp_id"]): int(row["survivor_kp_id"])
        for row in conn.execute("SELECT source_kp_id, survivor_kp_id FROM kp_merge_edge")
    }
    cache: dict[int, int | None] = {}

    def owner_of(kp_id: int) -> int | None:
        if kp_id in cache:
            return cache[kp_id]
        current = kp_id
        seen: set[int] = set()
        while current in edges and current not in seen and len(seen) < aliases.MAX_CHAIN:
            seen.add(current)
            current = edges[current]
        resolved = None if current in seen else current
        cache[kp_id] = resolved
        return resolved

    by_owner: dict[int, list[sqlite3.Row]] = {}
    for row in conn.execute(
        "SELECT owner_kp_id, front_md, merge_action_id FROM kp_alias ORDER BY id"
    ):
        resolved = owner_of(int(row["owner_kp_id"]))
        if resolved in target_owners:
            by_owner.setdefault(resolved, []).append(row)
    return by_owner


def _pick_alias_row(rows: list[sqlite3.Row], snippet: str) -> sqlite3.Row | None:
    for row in rows:
        if (row["front_md"] or "")[:60] == snippet:
            return row
    for row in rows:
        if (row["front_md"] or "").startswith(snippet):
            return row
    return None


def _mention_ids_from_action(
    payload: dict | None, front_md: str, snippet: str
) -> list[int]:
    if not isinstance(payload, dict):
        return []
    mentions = payload.get("mentions") or []
    if not mentions:
        return []
    mention_kp_ids = {m.get("kp_id") for m in mentions if m.get("kp_id") is not None}
    kps = payload.get("kps") or []
    source_kp_id = None
    for kp in kps:
        if kp.get("id") not in mention_kp_ids:
            continue
        if (kp.get("front_md") or "") == front_md:
            source_kp_id = kp.get("id")
            break
    if source_kp_id is None:
        for kp in kps:
            if kp.get("id") in mention_kp_ids and (kp.get("front_md") or "").startswith(
                snippet
            ):
                source_kp_id = kp.get("id")
                break
    if source_kp_id is None:
        return []
    matched = [m for m in mentions if m.get("kp_id") == source_kp_id and m.get("id")]
    matched.sort(
        key=lambda m: (
            0 if (m.get("raw_text") or "") == front_md else 1,
            m.get("seq") or 0,
            m.get("id") or 0,
        )
    )
    return [int(m["id"]) for m in matched]


def _attach_alias_sources(conn, items: list[dict]) -> None:
    targets: list[tuple[dict, str]] = []
    for item in items:
        snippet = _extract_alias_snippet(item.get("reason"))
        item["alias_snippet"] = snippet
        item["alias_post_id"] = None
        item["alias_post_title"] = None
        item["alias_mention_id"] = None
        if snippet:
            targets.append((item, snippet))
    if not targets:
        return

    left_ids = {int(item["left_kp_id"]) for item, _ in targets}
    by_owner = _load_aliases_for_owners(conn, left_ids)

    matched_aliases: list[tuple[dict, str, sqlite3.Row | None]] = []
    action_ids: set[int] = set()
    for item, snippet in targets:
        alias_row = _pick_alias_row(
            by_owner.get(int(item["left_kp_id"]), []), snippet
        )
        matched_aliases.append((item, snippet, alias_row))
        if alias_row is not None and alias_row["merge_action_id"] is not None:
            action_ids.add(int(alias_row["merge_action_id"]))

    payloads: dict[int, dict] = {}
    if action_ids:
        placeholders = ", ".join("?" for _ in action_ids)
        for row in conn.execute(
            f"SELECT id, payload FROM review_action WHERE id IN ({placeholders})",
            tuple(action_ids),
        ):
            try:
                payloads[int(row["id"])] = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue

    candidate_mentions: list[tuple[dict, list[int]]] = []
    mention_id_pool: set[int] = set()
    for item, snippet, alias_row in matched_aliases:
        ids: list[int] = []
        if alias_row is not None and alias_row["merge_action_id"] is not None:
            ids = _mention_ids_from_action(
                payloads.get(int(alias_row["merge_action_id"])),
                alias_row["front_md"] or "",
                snippet,
            )
        if not ids:
            front_full = alias_row["front_md"] if alias_row is not None else None
            if front_full:
                rows = conn.execute(
                    "SELECT id FROM mention WHERE kp_id = ? AND raw_text = ? ORDER BY id LIMIT 1",
                    (item["left_kp_id"], front_full),
                ).fetchall()
            else:
                escaped = (
                    snippet.replace("\\", "\\\\")
                    .replace("%", "\\%")
                    .replace("_", "\\_")
                )
                rows = conn.execute(
                    "SELECT id FROM mention WHERE kp_id = ? AND raw_text LIKE ? ESCAPE '\\' ORDER BY id LIMIT 1",
                    (item["left_kp_id"], f"{escaped}%"),
                ).fetchall()
            ids = [int(row["id"]) for row in rows]
        candidate_mentions.append((item, ids))
        mention_id_pool.update(ids)

    if not mention_id_pool:
        return
    placeholders = ", ".join("?" for _ in mention_id_pool)
    mention_info = {
        int(row["id"]): row
        for row in conn.execute(
            f"SELECT m.id, m.post_id, p.title AS post_title "
            f"FROM mention m JOIN post p ON p.id = m.post_id "
            f"WHERE m.id IN ({placeholders})",
            tuple(mention_id_pool),
        )
    }
    for item, ids in candidate_mentions:
        for mention_id in ids:
            info = mention_info.get(mention_id)
            if info is not None:
                item["alias_mention_id"] = int(info["id"])
                item["alias_post_id"] = int(info["post_id"])
                item["alias_post_title"] = info["post_title"]
                break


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
        f"SELECT m.id AS mention_id, m.kp_id, m.raw_text, m.section, m.created_at, "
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
                    "section": r["section"],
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
) -> dict:
    page = max(1, page)
    page_size = min(100, max(1, page_size))
    conditions: list[str] = []
    params: list[Any] = []
    if status and status != "all":
        conditions.append("c.status = ?")
        params.append(status)
    if q and q.strip():
        escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append(
            "(lk.front_md LIKE ? ESCAPE '\\' OR rk.front_md LIKE ? ESCAPE '\\')"
        )
        params.extend([f"%{escaped}%", f"%{escaped}%"])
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
                   c.reason, c.status, c.created_at, c.resolved_at,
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
                   me.raw_text AS mention_text, me.section AS mention_section,
                   p.id AS post_id, p.title AS post_title
            FROM dup_candidate c
            JOIN knowledge_point lk ON lk.id = c.left_kp_id
            JOIN knowledge_point rk ON rk.id = c.right_kp_id
            LEFT JOIN module lm ON lm.id = lk.module_id
            LEFT JOIN module rm ON rm.id = rk.module_id
            LEFT JOIN mention me ON me.id = c.mention_id
            LEFT JOIN post p ON p.id = me.post_id
            WHERE {where}
            ORDER BY c.score DESC, c.created_at DESC, c.id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, page_size, (page - 1) * page_size),
        ).fetchall()

        items = [dict(row) for row in rows]
        _attach_alias_sources(conn, items)
        _attach_card_sources(conn, items)

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


def _restore(conn, table: str, row: dict, key: str) -> None:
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
    names = list(row)
    conn.execute(
        f"INSERT INTO {table}({', '.join(names)}) "
        f"VALUES({', '.join('?' for _ in names)})",
        [row[name] for name in names],
    )


def _restore_sync(conn, row: dict) -> None:
    key = (row["kp_id"], row["target_id"])
    exists = conn.execute(
        "SELECT 1 FROM anki_sync WHERE kp_id = ? AND target_id = ?", key
    ).fetchone()
    columns = [
        column for column in row if column not in ("kp_id", "target_id")
    ]
    if exists:
        conn.execute(
            f"UPDATE anki_sync SET "
            f"{', '.join(f'{column} = ?' for column in columns)} "
            f"WHERE kp_id = ? AND target_id = ?",
            [row[column] for column in columns] + list(key),
        )
        return
    names = list(row)
    conn.execute(
        f"INSERT INTO anki_sync({', '.join(names)}) "
        f"VALUES({', '.join('?' for _ in names)})",
        [row[name] for name in names],
    )


def _resolve(conn, candidate, action: str, keep_side: str = "left") -> dict:
    if keep_side not in ("left", "right"):
        raise ReviewError("不支持的保留方向")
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
        mentions = _snapshot(conn, "mention", "WHERE kp_id = ?", (discarded_id,))
        syncs = _snapshot(
            conn, "anki_sync", "WHERE kp_id IN (?, ?)", (left_id, right_id)
        )
    elif action == "keep":
        kps = []
        mentions = (
            _snapshot(conn, "mention", "WHERE id = ?", (mention_id,))
            if mention_id is not None
            else []
        )
        syncs = []
    else:
        kps = [dict(right)]
        mentions = _snapshot(conn, "mention", "WHERE kp_id = ?", (right_id,))
        syncs = _snapshot(conn, "anki_sync", "WHERE kp_id = ?", (right_id,))

    now = utc_now()

    payload = {
        "action": action,
        "candidate": dict(candidate),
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

    if action == "merge":
        merged_back = survivor["back_md"] or ""
        if discarded["back_md"] and discarded["back_md"].strip() != merged_back.strip():
            merged_back = (
                f"{merged_back.rstrip()}\n\n---\n\n{discarded['back_md'].strip()}"
                if merged_back.strip()
                else discarded["back_md"].strip()
            )

        conn.execute(
            "UPDATE mention SET kp_id = ?, status = 'attached' WHERE kp_id = ?",
            (survivor_id, discarded_id),
        )

        survivor_targets = {
            int(row["target_id"])
            for row in conn.execute(
                "SELECT target_id FROM anki_sync WHERE kp_id = ?", (survivor_id,)
            )
        }
        for row in conn.execute(
            "SELECT * FROM anki_sync WHERE kp_id = ?", (discarded_id,)
        ).fetchall():
            target_id = int(row["target_id"])
            if target_id not in survivor_targets:
                conn.execute(
                    "UPDATE anki_sync SET kp_id = ? WHERE kp_id = ? AND target_id = ?",
                    (survivor_id, discarded_id, target_id),
                )
            else:
                conn.execute(
                    "DELETE FROM anki_sync WHERE kp_id = ? AND target_id = ?",
                    (discarded_id, target_id),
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
        aliases.record_merge(conn, action_id, survivor_id, [discarded])
        conn.execute("DELETE FROM knowledge_point WHERE id = ?", (discarded_id,))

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
                conn.execute("DELETE FROM knowledge_point WHERE id = ?", (right_id,))
        if conn.execute(
            "SELECT 1 FROM dup_candidate WHERE id = ?", (candidate["id"],)
        ).fetchone():
            conn.execute(
                "UPDATE dup_candidate SET status = 'ignored', resolved_at = ? WHERE id = ?",
                (now, candidate["id"]),
            )

    return {"action_id": action_id}


def resolve_candidate(
    candidate_id: int, action: str, keep_side: str = "left"
) -> dict:
    if action not in ACTIONS:
        raise ReviewError("不支持的操作")
    with closing(connect()) as conn, conn:
        candidate = conn.execute(
            "SELECT * FROM dup_candidate WHERE id = ?", (candidate_id,)
        ).fetchone()
        if candidate is None:
            raise ReviewError("候选不存在", 404)
        if candidate["status"] != "pending":
            raise ReviewError("该候选已处理")
        result = _resolve(conn, candidate, action, keep_side)
    return {"candidate_id": candidate_id, "action": action, **result}


def resolve_batch(
    candidate_ids: list[int], action: str, keep_side: str = "left"
) -> dict:
    if action not in ACTIONS:
        raise ReviewError("不支持的操作")
    resolved: list[int] = []
    errors: list[dict] = []
    seen: set[int] = set()
    for candidate_id in candidate_ids:
        if candidate_id in seen:
            continue
        seen.add(candidate_id)
        try:
            resolve_candidate(candidate_id, action, keep_side)
            resolved.append(candidate_id)
        except ReviewError as exc:
            errors.append({"id": candidate_id, "error": str(exc)})
    return {"resolved": resolved, "errors": errors}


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
            conn, "mention", f"WHERE kp_id IN ({source_placeholders})", tuple(sources)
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

        conn.execute(
            f"UPDATE mention SET kp_id = ?, status = 'attached' "
            f"WHERE kp_id IN ({source_placeholders})",
            (survivor_id, *sources),
        )
        conn.execute(
            "UPDATE knowledge_point SET back_md = ?, updated_at = ? WHERE id = ?",
            (merged_back, now, survivor_id),
        )
        aliases.record_merge(conn, action_id, survivor_id, source_rows)
        conn.execute(
            f"DELETE FROM knowledge_point WHERE id IN ({source_placeholders})",
            tuple(sources),
        )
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
            kp_ids = [snapshot["id"] for snapshot in payload.get("kps") or []]
            if kp_ids:
                conn.execute(
                    "DELETE FROM anki_sync WHERE kp_id IN "
                    f"({', '.join('?' for _ in kp_ids)})",
                    kp_ids,
                )
        elif row["action"] == "keep":
            conn.execute(
                "DELETE FROM dup_exclusion WHERE action_id = ?", (action_id,)
            )

        for snapshot in payload.get("kps") or []:
            _restore(conn, "knowledge_point", snapshot, "id")
        for snapshot in payload.get("mentions") or []:
            _restore(conn, "mention", snapshot, "id")
        for snapshot in payload.get("syncs") or []:
            _restore_sync(conn, snapshot)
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

        vectors = merger.store.load_all()
        rows = conn.execute(
            "SELECT id, front_md, module_id, group_id FROM knowledge_point ORDER BY id"
        ).fetchall()
        items = [
            (row["id"], vectors[row["id"]])
            for row in rows
            if row["id"] in vectors
        ]
        fronts = {row["id"]: row["front_md"] for row in rows}
        group_of = {row["id"]: row["group_id"] for row in rows}
        alias_rows = aliases.load_all(conn, merger.dim)
        excluded = _active_exclusion_pairs(conn)

        scored: list[tuple[float, int, int]] = []
        seen: set[tuple[int, int]] = set()
        total_rows = len(items)
        scan_k = 50
        for index, (left_id, left_vector) in enumerate(items):
            try:
                hits = merger.store.search(left_vector, k=scan_k)
            except sqlite3.Error as exc:
                errors.append(f"相似度检索失败: {exc}")
                break
            for right_id, score in hits:
                if right_id == left_id or right_id not in fronts:
                    continue
                if group_of.get(right_id) != group_of.get(left_id):
                    continue
                key = _pair_key(left_id, right_id)
                if key in seen:
                    continue
                seen.add(key)
                if key in excluded or score < threshold:
                    continue
                scored.append((score, key[0], key[1]))
            if index % 20 == 0:
                _notify(progress, "相似度检索", index, total_rows)

        pairs = len(seen)
        above = len(scored)
        scored.sort(key=lambda item: item[0], reverse=True)
        _notify(progress, "相似度检索", total_rows, total_rows)

        alias_best: dict[tuple[int, int], tuple[float, int, int, str]] = {}
        for index, alias_row in enumerate(alias_rows, start=1):
            owner = aliases.resolve_owner(conn, alias_row["owner_kp_id"])
            if owner is None or owner not in fronts:
                continue
            try:
                alias_hits = merger.store.search(alias_row["vector"], k=30)
            except sqlite3.Error as exc:
                errors.append(f"别名检索失败: {exc}")
                break
            for active_id, score in alias_hits:
                if active_id == owner or active_id not in fronts or score < threshold:
                    continue
                if alias_row["group_id"] != group_of.get(active_id):
                    continue
                if _pair_key(owner, active_id) in excluded:
                    continue
                key = (owner, active_id)
                current = alias_best.get(key)
                if current is None or score > current[0]:
                    alias_best[key] = (
                        score,
                        owner,
                        active_id,
                        alias_row["front_md"],
                    )
            if index % 20 == 0:
                _notify(progress, "别名比对", index, len(alias_rows))
        alias_scored = sorted(
            alias_best.values(), key=lambda item: item[0], reverse=True
        )
        alias_above = len(alias_scored)
        _notify(progress, "别名比对", len(alias_rows), len(alias_rows))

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
            for index, (score, left_id, right_id) in enumerate(shortlist, start=1):
                conn.execute(
                    "INSERT INTO dup_candidate"
                    "(left_kp_id, right_kp_id, mention_id, score, reason, created_at) "
                    "VALUES(?, ?, NULL, ?, ?, ?)",
                    (
                        left_id,
                        right_id,
                        score,
                        f"相似度 {score:.2f}（未 AI 复核）",
                        utc_now(),
                    ),
                )
                conn.commit()
                inserted += 1
                created_pairs.add(frozenset((left_id, right_id)))
                if index % 10 == 0:
                    _notify(progress, "写入候选", index, total_to_write)
            for index, (score, owner_id, active_id, alias_front) in enumerate(
                alias_shortlist, start=1
            ):
                pair = frozenset((owner_id, active_id))
                if pair in created_pairs:
                    continue
                reason_text = (
                    f"相似度 {score:.2f}（未 AI 复核；与已合并来源"
                    f"「{alias_front[:60]}」相似）"
                )
                conn.execute(
                    "INSERT INTO dup_candidate"
                    "(left_kp_id, right_kp_id, mention_id, score, reason, created_at) "
                    "VALUES(?, ?, NULL, ?, ?, ?)",
                    (owner_id, active_id, score, reason_text, utc_now()),
                )
                conn.commit()
                created_pairs.add(pair)
                alias_inserted += 1
                if index % 10 == 0:
                    _notify(
                        progress,
                        "写入候选",
                        len(shortlist) + index,
                        total_to_write,
                    )
            _notify(progress, "写入候选", total_to_write, total_to_write)
        else:
            for index, (score, left_id, right_id) in enumerate(shortlist, start=1):
                _notify(progress, "LLM 复核", index - 1, len(shortlist))
                try:
                    same, reason = _verify_same(
                        client, fronts[left_id], fronts[right_id]
                    )
                except AIError as exc:
                    errors.append(f"{left_id}-{right_id}: {exc}")
                    continue
                reviewed += 1
                if not same:
                    continue
                conn.execute(
                    "INSERT INTO dup_candidate"
                    "(left_kp_id, right_kp_id, mention_id, score, reason, created_at) "
                    "VALUES(?, ?, NULL, ?, ?, ?)",
                    (
                        left_id,
                        right_id,
                        score,
                        reason or f"相似度 {score:.2f}",
                        utc_now(),
                    ),
                )
                conn.commit()
                inserted += 1
                created_pairs.add(frozenset((left_id, right_id)))
            _notify(progress, "LLM 复核", len(shortlist), len(shortlist))

            for index, (score, owner_id, active_id, alias_front) in enumerate(
                alias_shortlist, start=1
            ):
                pair = frozenset((owner_id, active_id))
                if pair in created_pairs:
                    continue
                _notify(progress, "别名复核", index - 1, len(alias_shortlist))
                try:
                    same, reason = _verify_same(
                        client, fronts[active_id], alias_front
                    )
                except AIError as exc:
                    errors.append(f"alias {owner_id}-{active_id}: {exc}")
                    continue
                alias_reviewed += 1
                if not same:
                    continue
                if pair in created_pairs:
                    continue
                reason_text = (
                    f"{reason or f'相似度 {score:.2f}'}（与已合并来源"
                    f"「{alias_front[:60]}」相似）"
                )
                conn.execute(
                    "INSERT INTO dup_candidate"
                    "(left_kp_id, right_kp_id, mention_id, score, reason, created_at) "
                    "VALUES(?, ?, NULL, ?, ?, ?)",
                    (owner_id, active_id, score, reason_text, utc_now()),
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
        "aliases": len(alias_rows),
        "alias_above_threshold": alias_above,
        "alias_reviewed": alias_reviewed,
        "alias_candidates": alias_inserted,
        "embeddings": embeddings,
        "errors": errors,
        "elapsed_ms": int((time.time() - started) * 1000),
    }
