"""Phase 2 对齐：基于 Top-5 唯一主卡正面执行四分类关系判定与差集抽离。"""

from __future__ import annotations

import json

from ..ai import AIClient
from ..db import utc_now
from ..importer.textfmt import normalize_front

MAX_ALIGN_CANDIDATES = 5
MAX_RESIDUALS = 6

RELATIONS = (
    "EQUIVALENT",
    "NEW_CONTAINS_EXISTING",
    "EXISTING_CONTAINS_NEW",
    "DISTINCT",
)

ALIGN_SYSTEM = """你是面试题库对齐助手。用户会给出 1 道「新问题」和最多 5 道库内「已有卡片」（均为各自唯一主卡正面）。
请判断新问题与这批已有卡片的精确关系，只选择以下四类之一：

1. EQUIVALENT（严格等价）：新问题与其中某 1 张已有卡片考察**完全相同**的单一考点，只是问法不同。
   - matched_ids 填该 1 张卡的 id；residual_questions 为空数组。
2. NEW_CONTAINS_EXISTING（新问题包含已有卡）：新问题是复合问句，已经包含了 1 张或多张已有卡片的考点，并且可能还带有额外未覆盖的新考点。
   - matched_ids 填被覆盖的全部已有卡 id；
   - residual_questions 填扣除这些已有卡后**尚未被覆盖**的剩余原子问句（每句必须补全主语、自包含、可独立成卡）；若已全部被覆盖则输出空数组。
3. EXISTING_CONTAINS_NEW（已有卡包含新问题）：某 1 张已有卡是复合卡或对比超集（如 HTTP/1.0、1.1、2 对比包含 HTTP/1.0、1.1 对比），范围严格大于新问题。
   - matched_ids 填该 1 张已有卡的 id；residual_questions 为空数组。
4. DISTINCT（主题相近但考点独立）：虽然都属于同一技术域，但既不等价也没有包含关系。
   - matched_ids 和 residual_questions 均为空数组。

严格规则：
- matched_ids 只能填输入候选列表里真实存在的整数 id，禁止编造。
- 仅当两个问句考察范围严格一致时才判 EQUIVALENT；凡是多一个或少一个独立考察维度，必须判 NEW_CONTAINS_EXISTING / EXISTING_CONTAINS_NEW / DISTINCT。
- reason 用简短中文说明判定依据（不超过 120 字）。

只输出 JSON：
{"relation":"DISTINCT","matched_ids":[],"residual_questions":[],"reason":"..."}"""

ALIGN_SCHEMA = {
    "type": "object",
    "properties": {
        "relation": {
            "type": "string",
            "enum": list(RELATIONS),
        },
        "matched_ids": {
            "type": "array",
            "items": {"type": "integer"},
        },
        "residual_questions": {
            "type": "array",
            "items": {"type": "string"},
        },
        "reason": {"type": "string"},
    },
    "required": ["relation", "matched_ids", "residual_questions", "reason"],
    "additionalProperties": False,
}


def _clean_residuals(raw, source_front: str) -> list[str]:
    if not isinstance(raw, list):
        return []
    source_norm = normalize_front(source_front)
    seen: set[str] = set()
    items: list[str] = []
    for entry in raw:
        text = str(entry or "").strip()
        if len(text) < 2:
            continue
        norm = normalize_front(text)
        if not norm or norm == source_norm or norm in seen:
            continue
        seen.add(norm)
        items.append(text[:500])
        if len(items) >= MAX_RESIDUALS:
            break
    return items


def normalize_align_payload(
    payload: dict,
    front: str,
    candidate_ids: list[int],
) -> dict:
    """规整四分类对齐响应（同时兼容旧单测里的 {same, reason} 响应）。"""
    valid_set = set(candidate_ids)
    reason = str(payload.get("reason") or "").strip()[:200]

    # 兼容旧夹具返回的二值 {same: bool, reason: str}
    if "relation" not in payload and "same" in payload:
        if payload.get("same") and candidate_ids:
            return {
                "relation": "EQUIVALENT",
                "matched_ids": [candidate_ids[0]],
                "residual_questions": [],
                "reason": reason,
            }
        return {
            "relation": "DISTINCT",
            "matched_ids": [],
            "residual_questions": [],
            "reason": reason,
        }

    relation = str(payload.get("relation") or "").strip().upper()
    if relation not in RELATIONS:
        relation = "DISTINCT"

    raw_ids = payload.get("matched_ids") if isinstance(payload.get("matched_ids"), list) else []
    matched_ids: list[int] = []
    for raw_id in raw_ids:
        try:
            cid = int(raw_id)
        except (TypeError, ValueError):
            continue
        if cid in valid_set and cid not in matched_ids:
            matched_ids.append(cid)

    residuals = _clean_residuals(payload.get("residual_questions"), front)

    if relation in ("EQUIVALENT", "EXISTING_CONTAINS_NEW"):
        if not matched_ids:
            return {
                "relation": "DISTINCT",
                "matched_ids": [],
                "residual_questions": [],
                "reason": reason,
            }
        return {
            "relation": relation,
            "matched_ids": [matched_ids[0]],
            "residual_questions": [],
            "reason": reason,
        }

    if relation == "NEW_CONTAINS_EXISTING":
        if not matched_ids:
            return {
                "relation": "DISTINCT",
                "matched_ids": [],
                "residual_questions": [],
                "reason": reason,
            }
        return {
            "relation": relation,
            "matched_ids": matched_ids,
            "residual_questions": residuals,
            "reason": reason,
        }

    return {
        "relation": "DISTINCT",
        "matched_ids": [],
        "residual_questions": [],
        "reason": reason,
    }


def align_question(
    client: AIClient,
    front: str,
    candidates: list[dict],
) -> dict:
    """用 Top-5 唯一主卡正面调用 LLM 执行四分类对齐。"""
    limited = candidates[:MAX_ALIGN_CANDIDATES]
    cand_ids = [int(item["kp_id"]) for item in limited]
    if not limited:
        return {
            "relation": "DISTINCT",
            "matched_ids": [],
            "residual_questions": [],
            "reason": "",
        }
    lines = [
        f"- id={item['kp_id']}｜{item['primary_front']}"
        for item in limited
    ]
    user = f"新问题：{front}\n\n已有卡片：\n" + "\n".join(lines)
    payload = client.chat_json(
        ALIGN_SYSTEM,
        user,
        retries=2,
        schema=ALIGN_SCHEMA,
        schema_name="align_result",
        max_tokens=1024,
    )
    return normalize_align_payload(payload, front, cand_ids)


def copy_mention_to_cards(conn, mention_id: int, kp_ids: list[int]) -> None:
    """新复合问句被多张已有卡完全覆盖时，把当前提及一并挂靠到其余卡。"""
    row = conn.execute(
        "SELECT post_id, unit_no, seq, raw_text, context_md, created_at "
        "FROM mention WHERE id = ?",
        (mention_id,),
    ).fetchone()
    if row is None:
        return
    unit_no = int(row["unit_no"] or 0)
    for kp_id in kp_ids:
        exists = conn.execute(
            "SELECT 1 FROM mention WHERE post_id = ? AND unit_no = ? "
            "AND raw_text = ? AND kp_id = ?",
            (row["post_id"], unit_no, row["raw_text"], kp_id),
        ).fetchone()
        if exists is not None:
            continue
        conn.execute(
            "INSERT INTO mention"
            "(post_id, unit_no, seq, raw_text, context_md, kp_id, status, created_at) "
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


def insert_dup_candidate(
    conn,
    *,
    left_kp_id: int,
    right_kp_id: int,
    mention_id: int,
    score: float,
    reason: str,
    trigger_alias_id: int | None = None,
    sim_primary: float | None = None,
    sim_alias: float | None = None,
    relation: str | None = None,
    residual_questions: list[str] | None = None,
    matched_kp_ids: list[int] | None = None,
) -> None:
    residual_json = (
        json.dumps(residual_questions, ensure_ascii=False)
        if residual_questions is not None
        else None
    )
    matched_json = (
        json.dumps(matched_kp_ids, ensure_ascii=False)
        if matched_kp_ids is not None
        else None
    )
    conn.execute(
        "INSERT INTO dup_candidate"
        "(left_kp_id, right_kp_id, mention_id, score, reason, "
        " trigger_alias_id, sim_primary, sim_alias, "
        " relation, residual_json, matched_kp_ids_json, created_at) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            left_kp_id,
            right_kp_id,
            mention_id,
            score,
            reason,
            trigger_alias_id,
            sim_primary,
            sim_alias,
            relation,
            residual_json,
            matched_json,
            utc_now(),
        ),
    )
