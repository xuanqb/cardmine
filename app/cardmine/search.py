"""卡片搜索：空白分隔的多个关键词，全部命中才算命中。"""

import re
from typing import Iterable, Sequence

_SEPARATOR = re.compile(r"\s+")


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
