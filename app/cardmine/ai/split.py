"""卡片详情页 AI 拆卡建议、多轮微调与已有卡候选匹配。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing

from .. import aliases
from ..collect.align import MAX_ALIGN_CANDIDATES, align_question
from ..collect.merge import VectorStore
from ..db import connect
from ..importer.textfmt import normalize_front
from . import AIClient, AIError

SPLIT_MAX_ITEMS = 10
MAX_HISTORY_MESSAGES = 12

SPLIT_SYSTEM = """你是面经题库整理助手。用户会给出一张可能包含多个考点的卡片（正面 + 可选的现有背面），请判断它是否需要拆成多张单考点闪卡，并给出拆法。

拆分边界（复用两层原子考点规则）：
1. 测试 A（考点维度正交）：按 5 个正交考察维度划分——
   (1) 概念与用途（是什么 / 解决什么问题 / 适用场景）
   (2) 原理与实现（底层数据结构 / 执行流程 / 源码机制）
   (3) 对比与选型（A 与 B 的区别 / 优缺点）
   (4) 异常与边界（失效场景 / 死锁条件 / OOM 区域 / 常见坑）
   (5) 排查与优化（如何定位 / 怎么调优 / 怎么解决）
   - 跨越 2 个及以上维度必须拆：例如「JVM 内存区域划分、哪些区域会 OOM、如何排查」→ 拆 3 条；「Zookeeper 的用途和选举原理」→ 拆 2 条。
   - 并列多个独立知识点/机制必须拆：例如「synchronized、volatile、ThreadLocal 分别是什么」→ 拆 3 条；「消息的顺序性和幂等性如何保证」→ 拆 2 条。
   - 同一实体在同一维度下的铺垫句或是非引导句应合并。
2. 测试 B（独立抽考测试）：若只问子问题 B、完全不提 A，补全主语后是否仍是一道有明确标准答案的完整面试题？
   - 是 → 拆；否 → 并入原题。
3. 特殊情况：
   - 对比题（「A 和 B 有什么区别」）保持 1 条；多版本演进对比（如 HTTP/1.0、1.1、2）优先按相邻演进增量拆（HTTP/1.1 相比 1.0、HTTP/2 相比 1.1），仅两版本对比时保持 1 条。
   - 长场景题按考点数拆开，但场景前提压缩成一句话前缀保留在每张子卡正面。
   - 算法题及其复杂度要求保持 1 条。

输出要求：
- 忠实原题考察维度：严禁擅自给子卡添加原题未提及的新维度词或额外问法（例如原题只问「如何工作」，不要自行扩写成「作用范围和工作机制是什么」）；仅做主语补全、指代消解与必要的语序整理。
- 每张子卡的 front_md 必须自包含、补全主语，禁止出现「它 / 上述 / 这种情况」等未补全代词。
- 若原卡本身已是单一考点，items 只返回 1 条（保留原意或仅规范化问法）。
- 若原卡有背面（back_md 非空）：只按子考点**切分、分配已有背面内容**，禁止编造原背面里没有的新答案或新知识点；某条子卡在原背面没有对应内容时，其 back_md 输出空字符串 ""。
- 若原卡背面为空：所有子卡的 back_md 统一输出空字符串 ""。
- 最多输出 10 条，禁止输出语义重复的条目。
- reason 用简短中文说明拆分依据或无需拆分的理由（不超过 120 字）。

只输出 JSON：
{"items":[{"front_md":"...","back_md":""}],"reason":"..."}"""

SPLIT_REFINE_SYSTEM = """你是面经题库拆卡助手。用户正在基于一张原卡和当前的拆分草稿，通过指令多轮调整拆法。

请严格按以下优先级执行：
1. 优先落实用户最新指令（例如：合并指定条目、继续细拆某条、去掉多余修饰词、调整问法等）。
2. 未被指令涉及的条目尽量保持与当前草稿一致，不要无故改写或擅自添加原题未提及的新维度词。
3. 每条 front_md 必须自包含、补全主语，禁止重复。
4. 若原卡有背面（back_md 非空）：只切分或重组已有背面内容，禁止编造新答案；原卡背面为空时，所有子卡 back_md 输出 ""。
5. 输出 1–10 条；若用户要求合并到只剩 1 条，如实输出 1 条并在 reason 中说明。
6. reason 用简短中文说明本次按指令做了什么调整（不超过 120 字）。

只输出 JSON：
{"items":[{"front_md":"...","back_md":""}],"reason":"..."}"""

SPLIT_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "front_md": {"type": "string"},
                    "back_md": {"type": "string"},
                },
                "required": ["front_md", "back_md"],
                "additionalProperties": False,
            },
        },
        "reason": {"type": "string"},
    },
    "required": ["items", "reason"],
    "additionalProperties": False,
}


def client_for(settings: dict) -> AIClient:
    """拆卡是结构化抽取任务，复用通用的 Chat 与 Embedding 配置。"""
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


def normalize_split_payload(
    payload: dict, source_front: str, source_back: str
) -> tuple[list[dict], str]:
    raw_items = payload.get("items") if isinstance(payload, dict) else None
    reason = str((payload or {}).get("reason") or "").strip()[:200]
    has_back = bool((source_back or "").strip())

    seen: set[str] = set()
    cleaned: list[dict] = []
    if isinstance(raw_items, list):
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            front = str(entry.get("front_md") or "").strip()[:500]
            norm = normalize_front(front)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            back = str(entry.get("back_md") or "").strip() if has_back else ""
            cleaned.append({"front_md": front, "back_md": back})
            if len(cleaned) >= SPLIT_MAX_ITEMS:
                break

    if not cleaned:
        cleaned.append(
            {
                "front_md": source_front.strip(),
                "back_md": (source_back or "").strip(),
            }
        )
    return cleaned, reason


def _has_anki_note(conn, kp_id: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM anki_sync WHERE kp_id = ? AND anki_note_id IS NOT NULL LIMIT 1",
            (kp_id,),
        ).fetchone()
        is not None
    )


def _card_candidate_dict(
    conn,
    kp_id: int,
    *,
    score: float,
    source: str,
    alias_front: str | None = None,
) -> dict | None:
    row = conn.execute(
        "SELECT id, front_md, status FROM knowledge_point WHERE id = ?", (kp_id,)
    ).fetchone()
    if row is None:
        return None
    return {
        "kp_id": int(row["id"]),
        "front_md": row["front_md"],
        "primary_front": row["front_md"],
        "score": round(float(score), 4),
        "source": source,
        "alias_front": alias_front,
        "archived": row["status"] == "archived",
        "has_anki_note": _has_anki_note(conn, int(row["id"])),
        "relation": None,
    }


def _recall_candidates(
    conn,
    *,
    items: list[dict],
    vectors: list[list[float]] | None,
    group_id: int | None,
    exclude_kp_id: int,
    dim: int,
    low: float,
) -> list[list[dict]]:
    store: VectorStore | None = None
    if vectors is not None:
        try:
            store = VectorStore(conn, dim)
        except sqlite3.Error:
            store = None

    results: list[list[dict]] = []
    for index, item in enumerate(items):
        front = item["front_md"]
        norm = normalize_front(front)
        if not norm:
            results.append([])
            continue
        merged: dict[int, dict] = {}

        # 1. 同组主卡精确匹配（包含已归档卡，确保与 split_card() 去重行为一致）
        exact_row = conn.execute(
            "SELECT id, front_md, status FROM knowledge_point "
            "WHERE front_norm = ? AND group_id IS ? AND id != ?",
            (norm, group_id, exclude_kp_id),
        ).fetchone()
        if exact_row is not None:
            exact_id = int(exact_row["id"])
            merged[exact_id] = {
                "kp_id": exact_id,
                "front_md": exact_row["front_md"],
                "primary_front": exact_row["front_md"],
                "score": 1.0,
                "source": "exact",
                "alias_front": None,
                "archived": exact_row["status"] == "archived",
                "has_anki_note": _has_anki_note(conn, exact_id),
                "relation": None,
            }

        # 2. 同组别名精确匹配
        alias_hit = aliases.find_exact(conn, norm, group_id)
        if alias_hit is not None:
            alias_row, owner_id = alias_hit
            owner_id = int(owner_id)
            if owner_id != exclude_kp_id and owner_id not in merged:
                cand = _card_candidate_dict(
                    conn,
                    owner_id,
                    score=1.0,
                    source="alias_exact",
                    alias_front=alias_row["front_md"],
                )
                if cand is not None:
                    merged[owner_id] = cand

        # 3. 向量召回（仅在有 Embedding 且 Store 可用时执行；归档卡不进语义召回）
        if store is not None and vectors is not None and index < len(vectors):
            vector = vectors[index]
            try:
                hits = store.search(vector)
            except sqlite3.Error:
                hits = []
            for kp_id, score in hits:
                kp_id = int(kp_id)
                if score < low or kp_id == exclude_kp_id or kp_id in merged:
                    continue
                row = conn.execute(
                    "SELECT id, front_md, group_id, status FROM knowledge_point "
                    "WHERE id = ?",
                    (kp_id,),
                ).fetchone()
                if row is None or row["group_id"] != group_id or row["status"] == "archived":
                    continue
                merged[kp_id] = {
                    "kp_id": kp_id,
                    "front_md": row["front_md"],
                    "primary_front": row["front_md"],
                    "score": round(float(score), 4),
                    "source": "vector",
                    "alias_front": None,
                    "archived": False,
                    "has_anki_note": _has_anki_note(conn, kp_id),
                    "relation": None,
                }

            try:
                alias_hits = aliases.search(conn, vector, dim)
            except sqlite3.Error:
                alias_hits = []
            for alias_row, score in alias_hits:
                if score < low or alias_row["group_id"] != group_id:
                    continue
                owner = aliases.resolve_owner(conn, alias_row["owner_kp_id"])
                if owner is None or int(owner) == exclude_kp_id:
                    continue
                owner = int(owner)
                if owner in merged and merged[owner]["score"] >= score:
                    continue
                cand = _card_candidate_dict(
                    conn,
                    owner,
                    score=score,
                    source="alias_vector",
                    alias_front=alias_row["front_md"],
                )
                if cand is None or cand["archived"]:
                    continue
                merged[owner] = cand

        ordered = sorted(
            merged.values(),
            key=lambda cand: (
                0 if cand["source"] == "exact" else 1 if cand["source"] == "alias_exact" else 2,
                -cand["score"],
                cand["kp_id"],
            ),
        )[:MAX_ALIGN_CANDIDATES]
        results.append(ordered)

    return results


def _attach_matches(
    *,
    items: list[dict],
    card_id: int,
    group_id: int | None,
    client: AIClient,
    settings: dict,
    run_semantic: bool,
) -> tuple[list[dict], str | None]:
    vector_error: str | None = None
    vectors: list[list[float]] | None = None
    if run_semantic and client.embeddings_configured:
        non_empty = [item["front_md"][:2000] for item in items if item["front_md"].strip()]
        if non_empty:
            try:
                raw_vectors = client.embed(non_empty)
                vec_iter = iter(raw_vectors)
                vectors = [
                    next(vec_iter) if item["front_md"].strip() else []
                    for item in items
                ]
            except AIError as exc:
                vector_error = str(exc)

    high = float(settings.get("dup_high_threshold") or 0.92)
    low = min(high, float(settings.get("dup_low_threshold") or 0.82))
    dim = int(settings.get("ai_embedding_dim") or 1024)

    candidate_lists: list[list[dict]] = [[] for _ in items]
    if items:
        with closing(connect()) as conn:
            candidate_lists = _recall_candidates(
                conn,
                items=items,
                vectors=vectors,
                group_id=group_id,
                exclude_kp_id=card_id,
                dim=dim,
                low=low,
            )

    enriched: list[dict] = []
    for item, candidates in zip(items, candidate_lists):
        recommended_target_id: int | None = None
        match_relation: str | None = None
        match_reason = ""

        exact_primary = next((c for c in candidates if c["source"] == "exact"), None)
        exact_alias = next(
            (c for c in candidates if c["source"] == "alias_exact" and not c["archived"]),
            None,
        )

        if exact_primary is not None:
            recommended_target_id = exact_primary["kp_id"]
            exact_primary["relation"] = "EQUIVALENT"
            match_relation = "EQUIVALENT"
            match_reason = "与已有卡正面完全一致"
        elif exact_alias is not None:
            recommended_target_id = exact_alias["kp_id"]
            exact_alias["relation"] = "EQUIVALENT"
            match_relation = "EQUIVALENT"
            match_reason = "与已有卡合并别名完全一致"
        elif run_semantic and candidates and client.configured:
            try:
                aligned = align_question(client, item["front_md"], candidates)
            except AIError:
                aligned = None
            if aligned is not None:
                relation = aligned["relation"]
                matched_set = set(aligned["matched_ids"])
                match_relation = relation if relation != "DISTINCT" else None
                match_reason = aligned["reason"]
                for cand in candidates:
                    if cand["kp_id"] in matched_set:
                        cand["relation"] = relation
                if relation == "EQUIVALENT" and len(aligned["matched_ids"]) == 1:
                    target = next(
                        (
                            c
                            for c in candidates
                            if c["kp_id"] == aligned["matched_ids"][0]
                            and not c["archived"]
                        ),
                        None,
                    )
                    if target is not None:
                        recommended_target_id = target["kp_id"]

        public_candidates = [
            {
                "kp_id": c["kp_id"],
                "front_md": c["front_md"],
                "score": c["score"],
                "source": c["source"],
                "alias_front": c["alias_front"],
                "archived": c["archived"],
                "has_anki_note": c["has_anki_note"],
                "relation": c["relation"],
            }
            for c in candidates
        ]
        enriched.append(
            {
                "front_md": item["front_md"],
                "back_md": item["back_md"],
                "recommended_target_id": recommended_target_id,
                "match_relation": match_relation,
                "match_reason": match_reason,
                "candidates": public_candidates,
            }
        )
    return enriched, vector_error


def _source_block(front_md: str, back_md: str) -> str:
    parts = [f"原卡正面：{front_md.strip()}"]
    if (back_md or "").strip():
        parts.append(f"原卡现有背面：\n{back_md.strip()}")
    else:
        parts.append("原卡现有背面：（空）")
    return "\n\n".join(parts)


def suggest_split(
    *,
    card_id: int,
    group_id: int | None,
    front_md: str,
    back_md: str,
    client: AIClient,
    settings: dict,
) -> dict:
    """调用 LLM 生成首次拆卡建议，并为每条子考点召回同组已有卡候选。"""
    if not client.configured:
        raise ValueError("未配置 AI 模型，请先在设置页填写")

    payload = client.chat_json(
        SPLIT_SYSTEM,
        _source_block(front_md, back_md),
        retries=2,
        schema=SPLIT_SCHEMA,
        schema_name="split_suggestion",
        max_tokens=2048,
    )
    items, reason = normalize_split_payload(payload, front_md, back_md)
    needs_split = len(items) >= 2
    enriched, vector_error = _attach_matches(
        items=items,
        card_id=card_id,
        group_id=group_id,
        client=client,
        settings=settings,
        run_semantic=needs_split,
    )
    return {
        "card_id": card_id,
        "needs_split": needs_split,
        "reason": reason,
        "items": enriched,
        "vector_error": vector_error,
    }


def refine_split(
    *,
    card_id: int,
    group_id: int | None,
    front_md: str,
    back_md: str,
    current_items: list[dict],
    history: list[dict],
    instruction: str,
    client: AIClient,
    settings: dict,
) -> dict:
    """基于原卡、当前草稿与历史指令做多轮调整，并重新匹配同组已有卡。"""
    if not client.configured:
        raise ValueError("未配置 AI 模型，请先在设置页填写")
    cleaned_instruction = (instruction or "").strip()
    if not cleaned_instruction:
        raise ValueError("请输入调整指令")

    draft_lines = json.dumps(
        [
            {
                "front_md": str(item.get("front_md") or "").strip(),
                "back_md": str(item.get("back_md") or ""),
            }
            for item in current_items
            if str(item.get("front_md") or "").strip()
        ],
        ensure_ascii=False,
        indent=2,
    )
    parts = [
        _source_block(front_md, back_md),
        f"当前拆卡草稿：\n{draft_lines}",
    ]
    recent_history = [
        item
        for item in history[-MAX_HISTORY_MESSAGES:]
        if str(item.get("content") or "").strip()
    ]
    if recent_history:
        history_text = "\n".join(
            f"{'用户' if msg.get('role') == 'user' else 'AI'}：{str(msg.get('content')).strip()}"
            for msg in recent_history
        )
        parts.append(f"此前沟通：\n{history_text}")
    parts.append(f"本次调整指令：{cleaned_instruction}")

    payload = client.chat_json(
        SPLIT_REFINE_SYSTEM,
        "\n\n".join(parts),
        retries=2,
        schema=SPLIT_SCHEMA,
        schema_name="split_suggestion",
        max_tokens=2048,
    )
    items, reason = normalize_split_payload(payload, front_md, back_md)
    needs_split = len(items) >= 2
    enriched, vector_error = _attach_matches(
        items=items,
        card_id=card_id,
        group_id=group_id,
        client=client,
        settings=settings,
        run_semantic=needs_split,
    )
    return {
        "card_id": card_id,
        "needs_split": needs_split,
        "reason": reason,
        "items": enriched,
        "vector_error": vector_error,
    }


def match_split_items(
    *,
    card_id: int,
    group_id: int | None,
    items: list[dict],
    client: AIClient,
    settings: dict,
) -> dict:
    """不重新拆句，仅针对当前行表重跑同组已有卡召回与对齐。"""
    cleaned = [
        {
            "front_md": str(item.get("front_md") or "").strip()[:500],
            "back_md": str(item.get("back_md") or ""),
        }
        for item in items[:SPLIT_MAX_ITEMS]
    ]
    enriched, vector_error = _attach_matches(
        items=cleaned,
        card_id=card_id,
        group_id=group_id,
        client=client,
        settings=settings,
        run_semantic=True,
    )
    return {
        "card_id": card_id,
        "items": enriched,
        "vector_error": vector_error,
    }
