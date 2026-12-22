"""审核关系专项动作：挂靠拆差集 / 保持独立并降级别名 / 仅精确静默吸收。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

from . import aliases
from .alias_quality import parse_json_list as _parse_json_list
from .collect.merge import drop_vectors
from .db import connect, utc_now
from .importer.textfmt import normalize_front
from .review import (
    ReviewError,
    _attach_orphan_pending_mentions,
    _move_mentions,
    _resolve,
    _restore,
    _snapshot,
)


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


def combine_merge_back(
    survivor_back: str | None,
    source_backs: list[str | None],
    back_mode: str = "merge",
) -> str:
    """按合并策略计算保留卡背面：拼接、仅保留保留卡或仅保留被合并卡。"""
    if back_mode not in ("merge", "survivor", "source"):
        raise ReviewError("无效的背面合并方式")
    if back_mode == "source" and len(source_backs) != 1:
        raise ReviewError("仅合并两张卡时才支持保留被合并卡背面")
    if back_mode == "survivor":
        return (survivor_back or "").strip()
    if back_mode == "source":
        return (source_backs[0] or "").strip()
    merged = (survivor_back or "").strip()
    sections = {merged} if merged else set()
    for raw in source_backs:
        part = (raw or "").strip()
        if not part or part in sections:
            continue
        sections.add(part)
        merged = f"{merged}\n\n---\n\n{part}" if merged else part
    return merged


def invalidate_pending_candidates(conn, card_id: int) -> tuple[list[dict], list[dict]]:
    """删除涉及指定卡片的待审核重复候选，并收敛失去候选的 pending 提及。

    返回 (被删候选快照, 受影响的 pending 提及快照)，供拆卡等可撤销动作写入 review_action。
    """
    pending = _snapshot(
        conn,
        "dup_candidate",
        "WHERE status = 'pending' AND (left_kp_id = ? OR right_kp_id = ?)",
        (card_id, card_id),
    )
    if not pending:
        return [], []
    mention_ids = sorted(
        {int(cand["mention_id"]) for cand in pending if cand.get("mention_id") is not None}
    )
    pending_mentions = (
        _snapshot(
            conn,
            "mention",
            f"WHERE status = 'pending' AND id IN ({', '.join('?' for _ in mention_ids)})",
            tuple(mention_ids),
        )
        if mention_ids
        else []
    )
    conn.execute(
        "DELETE FROM dup_candidate "
        "WHERE status = 'pending' AND (left_kp_id = ? OR right_kp_id = ?)",
        (card_id, card_id),
    )
    _attach_orphan_pending_mentions(conn)
    return pending, pending_mentions


def restore_candidate_if_valid(conn, snapshot: dict) -> None:
    """仅当两端卡片仍存在时恢复候选；引用提及已被删时置空 mention_id。"""
    restored = dict(snapshot)
    for col in ("left_kp_id", "right_kp_id"):
        kp_id = restored.get(col)
        if kp_id is not None and not conn.execute(
            "SELECT 1 FROM knowledge_point WHERE id = ?", (kp_id,)
        ).fetchone():
            return
    mention_id = restored.get("mention_id")
    if mention_id is not None and not conn.execute(
        "SELECT 1 FROM mention WHERE id = ?", (mention_id,)
    ).fetchone():
        restored["mention_id"] = None
    _restore(conn, "dup_candidate", restored, "id")


def attach_and_split(
    candidate_id: int,
    residual_questions: list[str] | None = None,
    target_kp_ids: list[int] | None = None,
) -> dict:
    """NEW_CONTAINS_EXISTING：把新复合卡的提及挂靠到已有卡并拆出差集新卡，绝不写复合别名。"""
    cleaned_residuals: list[str] = []
    seen_norms: set[str] = set()
    for raw in residual_questions or []:
        text = str(raw or "").strip()
        norm = normalize_front(text)
        if not norm or norm in seen_norms:
            continue
        seen_norms.add(norm)
        cleaned_residuals.append(text[:500])

    with closing(connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            candidate = conn.execute(
                "SELECT * FROM dup_candidate WHERE id = ?", (candidate_id,)
            ).fetchone()
            if candidate is None:
                raise ReviewError("候选不存在", 404)
            if candidate["status"] != "pending":
                raise ReviewError("该候选已处理")

            right_id = int(candidate["right_kp_id"])
            right = conn.execute(
                "SELECT * FROM knowledge_point WHERE id = ?", (right_id,)
            ).fetchone()
            if right is None:
                raise ReviewError("候选关联的新卡已不存在", 409)
            pushed = conn.execute(
                "SELECT 1 FROM anki_sync WHERE kp_id = ? AND anki_note_id IS NOT NULL LIMIT 1",
                (right_id,),
            ).fetchone()
            if pushed is not None:
                raise ReviewError("右侧新卡已推送到 Anki，请改用卡片详情页处理", 409)

            raw_targets = target_kp_ids
            if not raw_targets:
                stored = _parse_json_list(candidate["matched_kp_ids_json"])
                raw_targets = [int(x) for x in stored] if stored else [int(candidate["left_kp_id"])]
            targets: list[int] = []
            group_id = right["group_id"]
            for tid in raw_targets:
                tid_int = int(tid)
                if tid_int == right_id or tid_int in targets:
                    continue
                target_row = conn.execute(
                    "SELECT id, group_id FROM knowledge_point WHERE id = ?",
                    (tid_int,),
                ).fetchone()
                if target_row is None:
                    raise ReviewError(f"目标卡片 {tid_int} 不存在", 404)
                if target_row["group_id"] != group_id:
                    raise ReviewError("不能跨组挂靠卡片")
                targets.append(tid_int)
            if not targets:
                raise ReviewError("至少需要一张已有目标卡")

            mentions = _snapshot(conn, "mention", "WHERE kp_id = ?", (right_id,))
            now = utc_now()
            copied_mention_ids: list[int] = []
            created_ids: list[int] = []
            reused_ids: list[int] = []

            for tid in targets:
                copied_mention_ids.extend(_copy_mentions(conn, mentions, tid))

            for text in cleaned_residuals:
                norm = normalize_front(text)
                existing = conn.execute(
                    "SELECT id FROM knowledge_point WHERE front_norm = ? AND group_id IS ?",
                    (norm, group_id),
                ).fetchone()
                if existing is not None:
                    res_id = int(existing["id"])
                    if res_id == right_id:
                        continue
                    reused_ids.append(res_id)
                else:
                    res_id = int(
                        conn.execute(
                            "INSERT INTO knowledge_point"
                            "(front_md, back_md, front_norm, module_id, group_id, status, "
                            " origin, created_at, updated_at) "
                            "VALUES(?, '', ?, ?, ?, 'draft', ?, ?, ?)",
                            (
                                text,
                                norm,
                                right["module_id"],
                                group_id,
                                right["origin"],
                                now,
                                now,
                            ),
                        ).lastrowid
                    )
                    aliases.clear_stale_card_refs(conn, res_id)
                    drop_vectors(conn, res_id)
                    created_ids.append(res_id)
                copied_mention_ids.extend(_copy_mentions(conn, mentions, res_id))

            can_delete_right = not (right["back_md"] or "").strip()
            syncs = _snapshot(conn, "anki_sync", "WHERE kp_id = ?", (right_id,))
            related_aliases = (
                _snapshot(conn, "kp_alias", "WHERE owner_kp_id = ?", (right_id,))
                if can_delete_right
                else []
            )
            merge_edges = (
                _snapshot(
                    conn,
                    "kp_merge_edge",
                    "WHERE source_kp_id = ? OR survivor_kp_id = ?",
                    (right_id, right_id),
                )
                if can_delete_right
                else []
            )
            other_candidates = (
                _snapshot(
                    conn,
                    "dup_candidate",
                    "WHERE (left_kp_id = ? OR right_kp_id = ?) AND id != ?",
                    (right_id, right_id, candidate_id),
                )
                if can_delete_right
                else []
            )
            payload = {
                "action": "attach_and_split",
                "candidate": dict(candidate),
                "kps": [dict(right)],
                "aliases": related_aliases,
                "merge_edges": merge_edges,
                "candidates": other_candidates,
                "mentions": mentions,
                "syncs": syncs,
                "created_ids": created_ids,
                "reused_ids": reused_ids,
                "targets": targets,
                "copied_mention_ids": copied_mention_ids,
                "deleted_right": can_delete_right,
                "summary": {
                    "left_front": f"挂靠 {len(targets)} 张卡",
                    "right_front": right["front_md"],
                    "mention_text": f"差集 {len(cleaned_residuals)} 条" if cleaned_residuals else None,
                },
            }
            action_id = int(
                conn.execute(
                    "INSERT INTO review_action(candidate_id, action, payload, created_at) "
                    "VALUES(?, ?, ?, ?)",
                    (candidate_id, "attach_and_split", json.dumps(payload, ensure_ascii=False), now),
                ).lastrowid
            )

            if can_delete_right:
                # 绝不调用 record_merge，避免原复合正面污染任何子卡的 kp_alias
                drop_vectors(conn, right_id)
                conn.execute("DELETE FROM knowledge_point WHERE id = ?", (right_id,))
            elif conn.execute("SELECT 1 FROM dup_candidate WHERE id = ?", (candidate_id,)).fetchone():
                conn.execute(
                    "UPDATE dup_candidate SET status = 'ignored', resolved_at = ? WHERE id = ?",
                    (now, candidate_id),
                )
            _attach_orphan_pending_mentions(conn)

    return {
        "candidate_id": candidate_id,
        "action": "attach_and_split",
        "action_id": action_id,
        "targets": targets,
        "created_ids": created_ids,
        "reused_ids": reused_ids,
        "deleted_right": can_delete_right,
    }


def keep_and_demote_alias(candidate_id: int) -> dict:
    """ALIAS_SUSPECT：保持独立并把触发误召回的别名一键降级为 audit_only。"""
    with closing(connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            candidate = conn.execute(
                "SELECT * FROM dup_candidate WHERE id = ?", (candidate_id,)
            ).fetchone()
            if candidate is None:
                raise ReviewError("候选不存在", 404)
            if candidate["status"] != "pending":
                raise ReviewError("该候选已处理")

            result = _resolve(conn, candidate, "keep")
            action_id = int(result["action_id"])
            demoted: list[dict] = []
            trigger_alias_id = candidate["trigger_alias_id"]
            if trigger_alias_id is not None:
                alias_row = conn.execute(
                    "SELECT id, match_mode FROM kp_alias WHERE id = ?",
                    (int(trigger_alias_id),),
                ).fetchone()
                if alias_row is not None and alias_row["match_mode"] != "audit_only":
                    conn.execute(
                        "UPDATE kp_alias SET match_mode = 'audit_only' WHERE id = ?",
                        (int(alias_row["id"]),),
                    )
                    demoted.append(
                        {"id": int(alias_row["id"]), "prev_match_mode": alias_row["match_mode"]}
                    )

            row = conn.execute(
                "SELECT payload FROM review_action WHERE id = ?", (action_id,)
            ).fetchone()
            payload = json.loads(row["payload"]) if row else {}
            payload["action"] = "keep_and_demote_alias"
            if demoted:
                payload["demoted_aliases"] = demoted
            conn.execute(
                "UPDATE review_action SET action = 'keep_and_demote_alias', payload = ? "
                "WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), action_id),
            )

    return {
        "candidate_id": candidate_id,
        "action": "keep_and_demote_alias",
        "action_id": action_id,
        "demoted_aliases": demoted,
    }


def absorb_exact_only(candidate_id: int) -> dict:
    """EXISTING_CONTAINS_NEW（左卡已推 Anki 不可拆）：仅以 exact_only 别名静默吸收新子卡。"""
    with closing(connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            candidate = conn.execute(
                "SELECT * FROM dup_candidate WHERE id = ?", (candidate_id,)
            ).fetchone()
            if candidate is None:
                raise ReviewError("候选不存在", 404)
            if candidate["status"] != "pending":
                raise ReviewError("该候选已处理")

            left_id = int(candidate["left_kp_id"])
            right_id = int(candidate["right_kp_id"])
            left = conn.execute(
                "SELECT * FROM knowledge_point WHERE id = ?", (left_id,)
            ).fetchone()
            right = conn.execute(
                "SELECT * FROM knowledge_point WHERE id = ?", (right_id,)
            ).fetchone()
            if left is None or right is None:
                raise ReviewError("候选关联的卡片已不存在", 409)
            if left["group_id"] != right["group_id"]:
                raise ReviewError("不能跨组吸收卡片")
            if (right["back_md"] or "").strip():
                raise ReviewError("右侧新卡已有背面内容，请改用合并或手动处理", 409)
            pushed = conn.execute(
                "SELECT 1 FROM anki_sync WHERE kp_id = ? AND anki_note_id IS NOT NULL LIMIT 1",
                (right_id,),
            ).fetchone()
            if pushed is not None:
                raise ReviewError("右侧新卡已推送到 Anki，不能静默吸收", 409)

            mentions = _snapshot(conn, "mention", "WHERE kp_id = ?", (right_id,))
            syncs = _snapshot(conn, "anki_sync", "WHERE kp_id = ?", (right_id,))
            related_aliases = _snapshot(
                conn, "kp_alias", "WHERE owner_kp_id = ?", (right_id,)
            )
            merge_edges = _snapshot(
                conn,
                "kp_merge_edge",
                "WHERE source_kp_id = ? OR survivor_kp_id = ?",
                (right_id, right_id),
            )
            other_candidates = _snapshot(
                conn,
                "dup_candidate",
                "WHERE (left_kp_id = ? OR right_kp_id = ?) AND id != ?",
                (right_id, right_id, candidate_id),
            )
            now = utc_now()
            _move_mentions(conn, [right_id], left_id)

            inserted_alias_id: int | None = None
            front_md = (right["front_md"] or "").strip()
            front_norm = right["front_norm"] or normalize_front(front_md)
            if front_md and front_norm and front_norm != left["front_norm"]:
                existing = conn.execute(
                    "SELECT id FROM kp_alias WHERE front_norm = ? AND group_id IS ?",
                    (front_norm, left["group_id"]),
                ).fetchone()
                if existing is None:
                    inserted_alias_id = int(
                        conn.execute(
                            "INSERT INTO kp_alias"
                            "(owner_kp_id, front_md, front_norm, module_id, group_id, "
                            " merge_action_id, match_mode, created_at) "
                            "VALUES(?, ?, ?, ?, ?, NULL, 'exact_only', ?)",
                            (
                                left_id,
                                front_md,
                                front_norm,
                                right["module_id"],
                                left["group_id"],
                                now,
                            ),
                        ).lastrowid
                    )

            payload = {
                "action": "absorb_exact_only",
                "candidate": dict(candidate),
                "kps": [dict(right)],
                "aliases": related_aliases,
                "merge_edges": merge_edges,
                "candidates": other_candidates,
                "mentions": mentions,
                "syncs": syncs,
                "absorbed_alias_id": inserted_alias_id,
                "summary": {
                    "left_front": left["front_md"],
                    "right_front": right["front_md"],
                    "mention_text": None,
                },
            }
            action_id = int(
                conn.execute(
                    "INSERT INTO review_action(candidate_id, action, payload, created_at) "
                    "VALUES(?, ?, ?, ?)",
                    (candidate_id, "absorb_exact_only", json.dumps(payload, ensure_ascii=False), now),
                ).lastrowid
            )
            drop_vectors(conn, right_id)
            conn.execute("DELETE FROM knowledge_point WHERE id = ?", (right_id,))
            _attach_orphan_pending_mentions(conn)

    return {
        "candidate_id": candidate_id,
        "action": "absorb_exact_only",
        "action_id": action_id,
        "absorbed_alias_id": inserted_alias_id,
    }


def undo_relation_action(
    conn: sqlite3.Connection, action_id: int, action: str, payload: dict
) -> None:
    """回滚 attach_and_split / keep_and_demote_alias / absorb_exact_only 的专属副作用。"""
    if action == "keep_and_demote_alias":
        conn.execute(
            "DELETE FROM dup_exclusion WHERE action_id = ?", (action_id,)
        )
        aliases.restore_match_modes(conn, payload.get("demoted_aliases") or [])
        return

    if action == "absorb_exact_only":
        alias_id = payload.get("absorbed_alias_id")
        if alias_id is not None:
            conn.execute("DELETE FROM kp_alias WHERE id = ?", (int(alias_id),))
        return

    if action == "attach_and_split":
        created_ids = [int(x) for x in payload.get("created_ids") or []]
        mention_ids = [int(x) for x in payload.get("copied_mention_ids") or []]
        target_pool = [
            *created_ids,
            *[int(x) for x in payload.get("targets") or []],
            *[int(x) for x in payload.get("reused_ids") or []],
        ]
        if created_ids:
            placeholders = ", ".join("?" for _ in created_ids)
            pushed = conn.execute(
                "SELECT 1 FROM anki_sync WHERE anki_note_id IS NOT NULL "
                f"AND kp_id IN ({placeholders}) LIMIT 1",
                created_ids,
            ).fetchone()
            if pushed is not None:
                raise ReviewError("拆出的差集卡片已推送到 Anki，不能撤销")
        if mention_ids and target_pool:
            conn.execute(
                f"DELETE FROM mention WHERE id IN ({', '.join('?' for _ in mention_ids)}) "
                f"AND kp_id IN ({', '.join('?' for _ in target_pool)})",
                [*mention_ids, *target_pool],
            )
        if created_ids:
            for created_id in created_ids:
                drop_vectors(conn, created_id)
            conn.execute(
                f"DELETE FROM knowledge_point WHERE id IN ({', '.join('?' for _ in created_ids)})",
                created_ids,
            )
