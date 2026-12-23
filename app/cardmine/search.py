"""卡片搜索：空白分隔的多个关键词，全部命中才算命中。"""

import re
from contextlib import closing
from typing import Iterable, Sequence

from .db import connect

_SEPARATOR = re.compile(r"\s+")

DEFAULT_SEARCH_LIMIT = 20
MAX_SEARCH_LIMIT = 200
DETAIL_SEARCH_STATUSES = ("draft", "ready")


class SearchError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def split_terms(q: str | None) -> list[str]:
    """按任意空白（含全角空格与制表符）切分关键词，不限制关键词数量。"""
    if not q:
        return []
    return [term for term in _SEPARATOR.split(q) if term]


def term_filter(terms: Sequence[str], columns: Iterable[str]) -> tuple[str, list[str]]:
    """生成子句：每个关键词可在任一列中出现，关键词之间取 AND。"""
    cols = tuple(columns)
    if not terms:
        return "", []
    clauses: list[str] = []
    params: list[str] = []
    for term in terms:
        pattern = f"%{like_escape(term)}%"
        ors = " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for col in cols)
        clauses.append(f"({ors})")
        params.extend([pattern] * len(cols))
    return "(" + " AND ".join(clauses) + ")", params


def search_group_cards(
    card_id: int,
    q: str,
    limit: int = DEFAULT_SEARCH_LIMIT,
    status: str | None = None,
) -> dict:
    """只读关键词搜索同组未归档卡片（复用多词 AND LIKE 语义）。"""
    if status is not None and status not in DETAIL_SEARCH_STATUSES:
        raise SearchError("不支持的状态筛选", 400)
    terms = split_terms(q)
    if not terms:
        raise SearchError("请输入搜索关键词", 400)
    limit = max(1, min(MAX_SEARCH_LIMIT, int(limit)))

    with closing(connect()) as conn:
        target = conn.execute(
            "SELECT id, group_id FROM knowledge_point WHERE id = ?",
            (card_id,),
        ).fetchone()
        if target is None:
            raise SearchError("卡片不存在", 404)

        status_sql, status_params = (
            ("kp.status = ?", (status,)) if status else ("kp.status != 'archived'", ())
        )
        term_sql, term_params = term_filter(terms, ("kp.front_md", "kp.back_md"))
        where_sql = f"kp.group_id IS ? AND {status_sql} AND kp.id != ? AND {term_sql}"
        params = [target["group_id"], *status_params, card_id, *term_params]

        total = int(
            conn.execute(
                f"SELECT COUNT(*) FROM knowledge_point kp WHERE {where_sql}",
                params,
            ).fetchone()[0]
        )
        rows = conn.execute(
            "SELECT kp.id, kp.front_md, kp.status, kp.updated_at, "
            "TRIM(COALESCE(kp.back_md, ''), char(9, 10, 13, 32)) != '' AS has_back, "
            "m.path AS module_path, "
            "(SELECT COUNT(DISTINCT me.post_id || char(0) || COALESCE(me.unit_no, 0)) "
            " FROM mention me WHERE me.kp_id = kp.id) AS mention_count "
            "FROM knowledge_point kp "
            "LEFT JOIN module m ON m.id = kp.module_id "
            f"WHERE {where_sql} "
            "ORDER BY kp.updated_at DESC, kp.id DESC "
            "LIMIT ?",
            [*params, limit],
        ).fetchall()

    items = [
        {
            "id": int(row["id"]),
            "front_md": row["front_md"],
            "status": row["status"],
            "module_path": row["module_path"],
            "has_back": bool(row["has_back"]),
            "mention_count": int(row["mention_count"] or 0),
            "updated_at": row["updated_at"],
        }
        for row in rows
    ]
    return {
        "items": items,
        "total": total,
        "limit": limit,
        "has_more": total > limit,
        "max_limit": MAX_SEARCH_LIMIT,
    }
