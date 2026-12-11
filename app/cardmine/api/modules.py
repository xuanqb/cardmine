"""组与子模块结构管理：新建、重命名、同组移动或合并、删空节点。"""

import sqlite3
from contextlib import closing

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import groups
from ..db import connect, utc_now

router = APIRouter(prefix="/api", tags=["modules"])

MAX_NAME_LEN = 40


class ModuleIn(BaseModel):
    name: str
    parent_id: int | None = None


class ModuleMove(BaseModel):
    target_parent_id: int = Field(ge=1)
    dry_run: bool = False


class ModuleMerge(BaseModel):
    target_id: int = Field(ge=1)
    dry_run: bool = False


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean_name(conn, raw: str, parent_id: int | None, exclude_id: int = 0) -> str:
    """校验名称：非空、长度、分隔符与同父重名。"""
    name = (raw or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="名称不能为空")
    if len(name) > MAX_NAME_LEN:
        raise HTTPException(
            status_code=400, detail=f"名称不能超过 {MAX_NAME_LEN} 个字符"
        )
    if "/" in name or "::" in name:
        raise HTTPException(status_code=400, detail="名称不能包含 / 或 ::")
    duplicate = conn.execute(
        "SELECT 1 FROM module WHERE name = ? AND parent_id IS ? AND id != ?",
        (name, parent_id, exclude_id),
    ).fetchone()
    if duplicate is not None:
        raise HTTPException(status_code=409, detail="同一父级下已有同名模块")
    return name


def _get_module(conn: sqlite3.Connection, module_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, parent_id, name, path, sort FROM module WHERE id = ?",
        (module_id,),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="模块不存在")
    return row


def _subtree_ids(conn: sqlite3.Connection, path: str) -> list[int]:
    rows = conn.execute(
        "SELECT id FROM module WHERE path = ? OR path LIKE ? ESCAPE '\\'",
        (path, _escape_like(path) + "/%"),
    ).fetchall()
    return [int(row["id"]) for row in rows]


# 无帖子的手动导入占位来源：来源列表不展示，也不应阻塞删除；删组时一并清理。
_MANUAL_PLACEHOLDER_FEED = (
    "url LIKE 'manual://%' "
    "AND NOT EXISTS (SELECT 1 FROM post p WHERE p.feed_id = feed.id)"
)


def _blocking_feeds(conn: sqlite3.Connection, group_id: int) -> int:
    """统计组上真正会阻塞删除的来源；无帖子的手动导入占位来源不算。"""
    return int(
        conn.execute(
            f"SELECT COUNT(*) AS value FROM feed WHERE group_id = ? "
            f"AND NOT ({_MANUAL_PLACEHOLDER_FEED})",
            (group_id,),
        ).fetchone()["value"]
    )


def _impact(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    """返回该节点子树的卡片、子模块与已同步 Anki 卡片数。"""
    ids = _subtree_ids(conn, row["path"])
    placeholders = ",".join("?" for _ in ids)
    cards = conn.execute(
        f"SELECT COUNT(*) AS value FROM knowledge_point "
        f"WHERE module_id IN ({placeholders})",
        ids,
    ).fetchone()["value"]
    synced = conn.execute(
        f"SELECT COUNT(DISTINCT s.kp_id) AS value FROM anki_sync s "
        f"JOIN knowledge_point kp ON kp.id = s.kp_id "
        f"WHERE s.anki_note_id IS NOT NULL AND kp.module_id IN ({placeholders})",
        ids,
    ).fetchone()["value"]
    is_group = row["parent_id"] is None
    data = {
        "id": row["id"],
        "name": row["name"],
        "path": row["path"],
        "parent_id": row["parent_id"],
        "group_id": groups.root_of(conn, row["id"]),
        "is_group": is_group,
        "cards": int(cards),
        "submodules": len(ids) - 1,
        "synced_cards": int(synced),
        "feeds": 0,
        "blocking_feeds": 0,
        "targets": 0,
    }
    if is_group:
        data["feeds"] = int(
            conn.execute(
                "SELECT COUNT(*) AS value FROM feed WHERE group_id = ?", (row["id"],)
            ).fetchone()["value"]
        )
        data["blocking_feeds"] = _blocking_feeds(conn, row["id"])
        data["targets"] = int(
            conn.execute(
                "SELECT COUNT(*) AS value FROM group_target WHERE group_id = ?",
                (row["id"],),
            ).fetchone()["value"]
        )
    return data


def _merge_counts(source: dict, target: dict) -> dict:
    return {
        "cards": source["cards"] + target["cards"],
        "submodules": source["submodules"] + target["submodules"],
        "synced_cards": source["synced_cards"] + target["synced_cards"],
    }


def _move_subtree_path(
    conn: sqlite3.Connection, old_path: str, new_path: str
) -> None:
    """把节点及其所有子孙的 path 前缀从 old_path 替换为 new_path。"""
    conn.execute(
        "UPDATE module SET path = ? || substr(path, ?) "
        "WHERE path = ? OR path LIKE ? ESCAPE '\\'",
        (new_path, len(old_path) + 1, old_path, _escape_like(old_path) + "/%"),
    )


def _next_sort(conn: sqlite3.Connection, parent_id: int | None) -> int:
    return int(
        conn.execute(
            "SELECT COALESCE(MAX(sort), 0) + 1 AS value FROM module "
            "WHERE parent_id IS ?",
            (parent_id,),
        ).fetchone()["value"]
    )


def _merge_into(
    conn: sqlite3.Connection,
    source: sqlite3.Row,
    target: sqlite3.Row,
    now: str,
) -> None:
    """把 source 递归并入同组的 target，最后删除被清空的 source。"""
    target_id = int(target["id"])
    conn.execute(
        "UPDATE knowledge_point SET module_id = ?, updated_at = ? "
        "WHERE module_id = ?",
        (target_id, now, source["id"]),
    )
    conn.execute(
        "UPDATE kp_alias SET module_id = ? WHERE module_id = ?",
        (target_id, source["id"]),
    )
    children = conn.execute(
        "SELECT id, parent_id, name, path, sort FROM module WHERE parent_id = ?",
        (source["id"],),
    ).fetchall()
    for child in children:
        collision = conn.execute(
            "SELECT id, parent_id, name, path, sort FROM module "
            "WHERE parent_id = ? AND name = ?",
            (target_id, child["name"]),
        ).fetchone()
        if collision is not None:
            _merge_into(conn, child, collision, now)
            continue
        new_path = f"{target['path']}/{child['name']}"
        _move_subtree_path(conn, child["path"], new_path)
        conn.execute(
            "UPDATE module SET parent_id = ?, sort = ? WHERE id = ?",
            (target_id, _next_sort(conn, target_id), child["id"]),
        )
    conn.execute("DELETE FROM module WHERE id = ?", (source["id"],))


def _sibling_by_name(
    conn: sqlite3.Connection, parent_id: int, name: str, exclude_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT id, parent_id, name, path, sort FROM module "
        "WHERE parent_id = ? AND name = ? AND id != ?",
        (parent_id, name, exclude_id),
    ).fetchone()


@router.post("/modules")
def create_module(payload: ModuleIn) -> dict:
    """新建顶层组（不传 parent_id）或组内子模块。"""
    with closing(connect()) as conn, conn:
        parent_id = payload.parent_id
        parent = _get_module(conn, parent_id) if parent_id is not None else None
        name = _clean_name(conn, payload.name, parent_id)
        path = name if parent is None else f"{parent['path']}/{name}"
        if conn.execute("SELECT 1 FROM module WHERE path = ?", (path,)).fetchone():
            raise HTTPException(status_code=409, detail="同名模块已存在")
        sort = _next_sort(conn, parent_id)
        cursor = conn.execute(
            "INSERT INTO module(parent_id, name, path, sort, created_by) "
            "VALUES(?, ?, ?, ?, 'manual')",
            (parent_id, name, path, sort),
        )
    return {
        "id": cursor.lastrowid,
        "parent_id": parent_id,
        "name": name,
        "path": path,
    }


@router.get("/modules")
def list_modules() -> list[dict]:
    with closing(connect()) as conn:
        rows = conn.execute(
            "SELECT id, parent_id, name, path, sort, created_by FROM module"
        ).fetchall()
        counts = dict(
            conn.execute(
                "SELECT module_id, COUNT(*) FROM knowledge_point "
                "WHERE module_id IS NOT NULL GROUP BY module_id"
            )
        )

    nodes: dict[int, dict] = {
        row["id"]: {
            "id": row["id"],
            "parent_id": row["parent_id"],
            "name": row["name"],
            "path": row["path"],
            "sort": row["sort"],
            "created_by": row["created_by"],
            "card_count": counts.get(row["id"], 0),
            "children": [],
        }
        for row in rows
    }

    roots: list[dict] = []
    for node in nodes.values():
        parent = nodes.get(node["parent_id"])
        if parent is None:
            roots.append(node)
        else:
            parent["children"].append(node)

    def finish(node: dict) -> int:
        node["children"].sort(key=lambda item: (item["sort"], item["name"]))
        total = node["card_count"] + sum(finish(child) for child in node["children"])
        node["card_count"] = total
        return total

    roots.sort(key=lambda item: (item["sort"], item["name"]))
    for root in roots:
        finish(root)
    return roots


@router.get("/modules/{module_id}/impact")
def module_impact(module_id: int) -> dict:
    """查询节点子树的影响面：卡片、子模块、已同步 Anki 卡片与组绑定。"""
    with closing(connect()) as conn:
        return _impact(conn, _get_module(conn, module_id))


@router.patch("/modules/{module_id}")
def rename_module(module_id: int, payload: ModuleIn) -> dict:
    """重命名节点，并级联更新所有子孙路径。"""
    with closing(connect()) as conn, conn:
        row = _get_module(conn, module_id)
        name = _clean_name(conn, payload.name, row["parent_id"], module_id)
        parent = (
            _get_module(conn, row["parent_id"])
            if row["parent_id"] is not None
            else None
        )
        new_path = name if parent is None else f"{parent['path']}/{name}"
        previous_path = row["path"]
        if new_path != previous_path:
            if conn.execute(
                "SELECT 1 FROM module WHERE path = ?", (new_path,)
            ).fetchone():
                raise HTTPException(status_code=409, detail="同名模块已存在")
            _move_subtree_path(conn, previous_path, new_path)
        conn.execute("UPDATE module SET name = ? WHERE id = ?", (name, module_id))
        impact = _impact(conn, _get_module(conn, module_id))
    return {
        **impact,
        "name": name,
        "path": new_path,
        "previous_path": previous_path,
    }


@router.post("/modules/{module_id}/move")
def move_module(module_id: int, payload: ModuleMove) -> dict:
    """在同组内移动子模块；目标父级已有同名子模块时递归合并。"""
    with closing(connect()) as conn, conn:
        row = _get_module(conn, module_id)
        if row["parent_id"] is None:
            raise HTTPException(status_code=400, detail="顶层组不能移动")
        target = _get_module(conn, payload.target_parent_id)
        if groups.root_of(conn, module_id) != groups.root_of(conn, target["id"]):
            raise HTTPException(
                status_code=400, detail="只能在同一组内移动子模块"
            )
        if target["id"] == module_id or target["id"] in _subtree_ids(
            conn, row["path"]
        ):
            raise HTTPException(
                status_code=400, detail="不能把子模块移动到自身或其子模块下"
            )

        source_impact = _impact(conn, row)
        sibling = _sibling_by_name(
            conn, target["id"], row["name"], module_id
        )
        if sibling is not None:
            merged = _merge_counts(source_impact, _impact(conn, sibling))
            result = {
                "dry_run": payload.dry_run,
                "merge": True,
                "target_id": sibling["id"],
                "target_path": sibling["path"],
                **merged,
            }
            if not payload.dry_run:
                _merge_into(conn, row, sibling, utc_now())
                result["merged_into"] = sibling["id"]
            return result

        target_path = f"{target['path']}/{row['name']}"
        result = {
            "dry_run": payload.dry_run,
            "merge": False,
            "target_id": target["id"],
            "target_path": target_path,
            **source_impact,
        }
        if not payload.dry_run:
            _move_subtree_path(conn, row["path"], target_path)
            conn.execute(
                "UPDATE module SET parent_id = ?, sort = ? WHERE id = ?",
                (target["id"], _next_sort(conn, target["id"]), module_id),
            )
            result["path"] = target_path
        return result


@router.post("/modules/{module_id}/merge")
def merge_module(module_id: int, payload: ModuleMerge) -> dict:
    """把同组子模块递归合并到目标子模块，并删除被清空的源节点。"""
    with closing(connect()) as conn, conn:
        source = _get_module(conn, module_id)
        target = _get_module(conn, payload.target_id)
        if source["parent_id"] is None or target["parent_id"] is None:
            raise HTTPException(
                status_code=400, detail="顶层组之间不能合并"
            )
        if source["id"] == target["id"]:
            raise HTTPException(status_code=400, detail="不能与自身合并")
        if groups.root_of(conn, source["id"]) != groups.root_of(conn, target["id"]):
            raise HTTPException(
                status_code=400, detail="只能合并同一组内的子模块"
            )
        if target["id"] in _subtree_ids(conn, source["path"]):
            raise HTTPException(
                status_code=400, detail="不能合并到自身的子模块"
            )

        result = {
            "dry_run": payload.dry_run,
            "merge": True,
            "target_id": target["id"],
            "target_path": target["path"],
            **_merge_counts(_impact(conn, source), _impact(conn, target)),
        }
        if not payload.dry_run:
            _merge_into(conn, source, target, utc_now())
            result["merged_into"] = target["id"]
        return result


@router.delete("/modules/{module_id}")
def delete_module(module_id: int) -> dict:
    """只允许删除空节点：无子模块、无卡片；顶层组还不能被来源或同步目标引用。

    无帖子的手动导入占位来源（`manual://`）不阻塞删除，会随组一并清理。
    """
    with closing(connect()) as conn, conn:
        row = _get_module(conn, module_id)
        children = int(
            conn.execute(
                "SELECT COUNT(*) AS value FROM module WHERE parent_id = ?",
                (module_id,),
            ).fetchone()["value"]
        )
        if children:
            raise HTTPException(
                status_code=409, detail=f"还有 {children} 个子模块，不能删除"
            )
        cards = int(
            conn.execute(
                "SELECT COUNT(*) AS value FROM knowledge_point WHERE module_id = ?",
                (module_id,),
            ).fetchone()["value"]
        )
        if cards:
            raise HTTPException(
                status_code=409, detail=f"还有 {cards} 张卡片，不能删除"
            )
        if row["parent_id"] is None:
            feeds = _blocking_feeds(conn, module_id)
            if feeds:
                raise HTTPException(
                    status_code=409, detail=f"还有 {feeds} 个 RSS 来源，不能删除组"
                )
            targets = int(
                conn.execute(
                    "SELECT COUNT(*) AS value FROM group_target WHERE group_id = ?",
                    (module_id,),
                ).fetchone()["value"]
            )
            if targets:
                raise HTTPException(
                    status_code=409,
                    detail=f"还有 {targets} 个同步目标映射，不能删除组",
                )
            removed_feeds = conn.execute(
                f"DELETE FROM feed WHERE group_id = ? AND {_MANUAL_PLACEHOLDER_FEED}",
                (module_id,),
            ).rowcount
        else:
            removed_feeds = 0
        detached = conn.execute(
            "UPDATE kp_alias SET module_id = NULL WHERE module_id = ?",
            (module_id,),
        ).rowcount
        conn.execute("DELETE FROM module WHERE id = ?", (module_id,))
    return {
        "id": module_id,
        "deleted": True,
        "detached_aliases": detached,
        "removed_manual_feeds": removed_feeds,
    }
