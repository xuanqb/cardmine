"""卡片列表游标分页编码/解码与 SQL 条件生成。"""

import base64
import json
import sqlite3

from fastapi import HTTPException


def encode_cursor(sort: str, row: sqlite3.Row | dict) -> str:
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


def decode_cursor(token: str, expected_sort: str) -> dict:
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


def cursor_condition(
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
