from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import threading

from fastapi import APIRouter

from .. import config
from ..anki import AnkiClient, AnkiError, targets
from ..anki.service import pending_push_count
from ..collect import is_running
from ..db import connect
from ..export import local_media_refs
from .settings import load_settings

router = APIRouter(prefix="/api/stats", tags=["stats"])

_media_lock = threading.Lock()
_media_cache: dict[str, tuple[tuple, dict]] = {}


def _db_identity(conn) -> str:
    row = conn.execute("PRAGMA database_list").fetchone()
    if row is not None and row["file"]:
        return str(row["file"])
    return str(config.DB_PATH)


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _elapsed_ms(started: str | None, finished: str | None) -> int | None:
    start = _parse_time(started)
    end = _parse_time(finished)
    if start is None or end is None:
        return None
    return max(0, int((end - start).total_seconds() * 1000))


def _probe_target(row: dict, guard: bool) -> dict:
    client = AnkiClient(row["base_url"], conflict_guard=guard)
    item = {
        "id": int(row["id"]),
        "name": row["name"],
        "base_url": row["base_url"],
        "connected": False,
        "version": None,
        "error": None,
    }
    try:
        item["version"] = client.ping(timeout=1.5)
        item["connected"] = True
    except (AnkiError, OSError, ValueError) as exc:
        item["error"] = str(exc)
    return item


@router.get("/anki")
def anki_probe() -> dict:
    """轻量并发探测所有已启用的 Anki 同步目标，只校验连通性。"""
    settings = load_settings()
    guard = bool(settings.get("anki_conflict_guard", True))
    with closing(connect()) as conn:
        rows = targets.list_targets(conn, enabled_only=True)

    if not rows:
        return {
            "state": "unconfigured",
            "connected": False,
            "connected_count": 0,
            "total": 0,
            "version": None,
            "model": settings["anki_model"],
            "url": None,
            "error": "未配置启用的同步目标",
            "targets": [],
        }

    if len(rows) == 1:
        results = [_probe_target(rows[0], guard)]
    else:
        with ThreadPoolExecutor(max_workers=min(len(rows), 8)) as pool:
            results = list(pool.map(lambda row: _probe_target(row, guard), rows))

    total = len(results)
    connected = [item for item in results if item["connected"]]
    failed = [item for item in results if not item["connected"]]
    connected_count = len(connected)

    if connected_count == total:
        state = "connected"
    elif connected_count > 0:
        state = "partial"
    else:
        state = "disconnected"

    version = connected[0]["version"] if connected else None
    url = rows[0]["base_url"] if total == 1 else f"共 {total} 个启用目标"
    error = (
        None
        if not failed
        else (
            failed[0]["error"]
            if total == 1
            else "；".join(f"{item['name']}: {item['error']}" for item in failed)
        )
    )

    return {
        "state": state,
        "connected": connected_count == total,
        "connected_count": connected_count,
        "total": total,
        "version": version,
        "model": settings["anki_model"],
        "url": url,
        "error": error,
        "targets": results,
    }


def _fetch_status(conn) -> dict:
    feeds = conn.execute(
        """
        SELECT f.id, f.name, f.url, f.interval_minutes, f.last_fetched_at,
               (SELECT fl.id FROM fetch_log fl WHERE fl.feed_id = f.id
                ORDER BY fl.id DESC LIMIT 1) AS latest_log_id
        FROM feed f
        WHERE f.url NOT LIKE 'manual://%'
        ORDER BY f.id
        """
    ).fetchall()

    log_ids = [row["latest_log_id"] for row in feeds if row["latest_log_id"]]
    logs: dict[int, dict] = {}
    if log_ids:
        placeholders = ",".join("?" for _ in log_ids)
        for row in conn.execute(
            f"SELECT * FROM fetch_log WHERE id IN ({placeholders})", log_ids
        ):
            logs[row["id"]] = dict(row)

    recent = [
        dict(row)
        for row in conn.execute(
            """
            SELECT fl.id, fl.feed_id, fl.started_at, fl.finished_at, fl.items,
                   fl.new_posts, fl.all_new, fl.error, f.name AS feed_name
            FROM fetch_log fl JOIN feed f ON f.id = fl.feed_id
            ORDER BY fl.id DESC LIMIT 8
            """
        )
    ]
    for row in recent:
        row["elapsed_ms"] = _elapsed_ms(row["started_at"], row["finished_at"])

    now = datetime.now(timezone.utc)
    items = []
    for feed in feeds:
        latest = logs.get(feed["latest_log_id"])
        interval = max(5, int(feed["interval_minutes"] or 60))
        last = _parse_time(feed["last_fetched_at"])
        stale = last is None or (now - last).total_seconds() > interval * 120
        items.append(
            {
                "id": feed["id"],
                "name": feed["name"],
                "url": feed["url"],
                "interval_minutes": interval,
                "last_fetched_at": feed["last_fetched_at"],
                "stale": stale,
                "latest": latest,
            }
        )

    last_success = conn.execute(
        "SELECT MAX(finished_at) AS value FROM fetch_log "
        "WHERE finished_at IS NOT NULL AND error IS NULL"
    ).fetchone()["value"]

    return {
        "running": is_running(),
        "feeds": items,
        "recent": recent,
        "last_success_at": last_success,
    }


def _front_preview(text: str | None) -> str:
    plain = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", plain).strip()[:120]


def _media_dir_mtime_ns() -> int:
    try:
        return config.MEDIA_DIR.stat().st_mtime_ns
    except OSError:
        return -1


def _existing_media_files() -> set[str]:
    try:
        with os.scandir(config.MEDIA_DIR) as entries:
            return {entry.name for entry in entries if entry.is_file()}
    except OSError:
        return set()


def _file_stat(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _wal_stat(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size) if st.st_size > 0 else None
    except OSError:
        return None


def _media_fingerprint(db_path: str) -> tuple:
    return (
        _file_stat(Path(db_path)),
        _wal_stat(Path(f"{db_path}-wal")),
        _media_dir_mtime_ns(),
        str(config.MEDIA_DIR),
    )


def _media_status(conn) -> dict:
    db_key = _db_identity(conn)
    use_cache = bool(db_key) and not conn.in_transaction and conn.total_changes == 0
    fingerprint = _media_fingerprint(db_key) if use_cache else None
    if use_cache:
        with _media_lock:
            cached = _media_cache.get(db_key)
            if cached is not None and cached[0] == fingerprint:
                return cached[1]

    rows = conn.execute(
        "SELECT k.id, k.front_md, k.back_md, m.path AS module_path "
        "FROM knowledge_point k LEFT JOIN module m ON m.id = k.module_id "
        "ORDER BY k.id"
    ).fetchall()

    refs: set[str] = set()
    cards: list[tuple] = []
    for row in rows:
        front_refs = local_media_refs(row["front_md"])
        back_refs = local_media_refs(row["back_md"])
        names = front_refs | back_refs
        if not names:
            continue
        refs |= names
        cards.append((row, front_refs, back_refs, names))

    existing = _existing_media_files()
    missing = sorted(refs - existing)
    missing_set = set(missing)
    details: dict[str, dict] = {
        name: {"name": name, "card_count": 0, "cards": []} for name in missing
    }
    for row, front_refs, back_refs, names in cards:
        for name in names & missing_set:
            item = details[name]
            item["card_count"] += 1
            if len(item["cards"]) >= 5:
                continue
            item["cards"].append(
                {
                    "id": row["id"],
                    "front": _front_preview(row["front_md"]),
                    "module": row["module_path"] or "",
                    "where": [
                        label
                        for label, values in (
                            ("front", front_refs),
                            ("back", back_refs),
                        )
                        if name in values
                    ],
                }
            )

    total = conn.execute("SELECT COUNT(*) AS value FROM media").fetchone()["value"]
    result = {
        "referenced": len(refs),
        "stored": total,
        "missing_count": len(missing),
        "missing": missing,
        "missing_items": [details[name] for name in missing],
        "sample": missing[:20],
    }
    if use_cache:
        with _media_lock:
            if len(_media_cache) > 16:
                _media_cache.clear()
            _media_cache[db_key] = (fingerprint, result)
    return result


def _alerts(
    fetch: dict, cards: dict, review: dict, sync: dict, ai: dict, media: dict
) -> list[dict]:
    alerts: list[dict] = []

    for feed in fetch["feeds"]:
        if feed["stale"]:
            alerts.append(
                {
                    "level": "warning",
                    "text": f"{feed['name'] or feed['url']} 已超过两个抓取周期未成功抓取",
                    "href": "/posts",
                }
            )

    for log in fetch["recent"]:
        if log["error"]:
            alerts.append(
                {
                    "level": "danger",
                    "text": f"抓取失败（{log['feed_name']}，{log['started_at']}）：{log['error']}",
                    "href": "/posts",
                }
            )
            break

    for log in fetch["recent"]:
        if log["all_new"]:
            alerts.append(
                {
                    "level": "warning",
                    "text": (
                        f"抓取窗口疑似整体滚动，可能漏抓：{log['feed_name']} "
                        f"在 {log['started_at']} 抓到的 {log['items']} 条全部为新条目"
                    ),
                    "href": "/posts",
                }
            )
            break

    if review["pending_candidates"]:
        alerts.append(
            {
                "level": "info",
                "text": f"有 {review['pending_candidates']} 条待确认重复，请前往审核页处理",
                "href": "/review",
            }
        )
    if sync["failed"]:
        alerts.append(
            {
                "level": "warning",
                "text": f"{sync['failed']} 张卡片上次推送失败",
                "href": "/settings#sync",
            }
        )
    if sync.get("conflicts"):
        alerts.append(
            {
                "level": "warning",
                "text": f"有 {sync['conflicts']} 条 Anki 同步冲突待处理",
                "href": "/settings#conflicts",
            }
        )
    if ai["failed_posts"]:
        alerts.append(
            {
                "level": "warning",
                "text": f"{ai['failed_posts']} 篇面经切题失败，仍在自动重试",
                "href": "/posts?ai_status=failed",
            }
        )
    if ai.get("abandoned_posts"):
        alerts.append(
            {
                "level": "warning",
                "text": (
                    f"{ai['abandoned_posts']} 篇面经已放弃切题，"
                    "需查看原因后手动重试"
                ),
                "href": "/posts?ai_status=abandoned",
            }
        )
    if media["missing_count"]:
        alerts.append(
            {
                "level": "warning",
                "text": f"{media['missing_count']} 个被引用的媒体文件缺失",
                "items": media.get("missing_items") or [],
            }
        )
    if not cards["draft"] and not cards["ready"] and not cards["archived"]:
        alerts.append(
            {
                "level": "info",
                "text": "卡片库为空，可先导入 apkg 或前往面经页抓取",
                "href": "/import",
            }
        )
    return alerts


@router.get("/sync")
def sync_brief() -> dict:
    """导出页使用的轻量本地同步计数摘要，不触发外部容器探测与媒体扫描。"""
    with closing(connect()) as conn:
        pending_push = pending_push_count(conn)
        failed = conn.execute(
            "SELECT COUNT(*) AS value FROM anki_sync WHERE last_error IS NOT NULL"
        ).fetchone()["value"]
        last_push_at = conn.execute(
            "SELECT MAX(pushed_at) AS value FROM anki_sync"
        ).fetchone()["value"]

    return {
        "cards": {"pending_push": pending_push},
        "sync": {"failed": failed, "last_push_at": last_push_at},
    }


@router.get("/dashboard")
def dashboard() -> dict:
    """纯本地仪表盘统计数据，不等待外部 Anki 网络探测。"""
    with closing(connect()) as conn:
        fetch = _fetch_status(conn)
        review = {
            "pending_candidates": conn.execute(
                "SELECT COUNT(*) AS value FROM dup_candidate WHERE status = 'pending'"
            ).fetchone()["value"]
        }
        ai_rows = conn.execute(
            "SELECT id, title, fetched_at, ai_error, ai_attempts FROM post "
            "WHERE ai_status IN ('failed', 'abandoned') "
            "ORDER BY id DESC LIMIT 10"
        ).fetchall()
        ai = {
            "failed_posts": conn.execute(
                "SELECT COUNT(*) AS value FROM post WHERE ai_status = 'failed'"
            ).fetchone()["value"],
            "abandoned_posts": conn.execute(
                "SELECT COUNT(*) AS value FROM post WHERE ai_status = 'abandoned'"
            ).fetchone()["value"],
            "recent": [dict(row) for row in ai_rows],
        }

        counts = {
            row["status"]: row["count"]
            for row in conn.execute(
                "SELECT status, COUNT(*) AS count FROM knowledge_point GROUP BY status"
            )
        }
        matched = conn.execute(
            "SELECT COUNT(DISTINCT kp_id) AS value FROM anki_sync "
            "WHERE anki_note_id IS NOT NULL AND detached = 0"
        ).fetchone()["value"]
        last_push_at = conn.execute(
            "SELECT MAX(pushed_at) AS value FROM anki_sync"
        ).fetchone()["value"]
        pending_push = pending_push_count(conn)

        cards = {
            "draft": counts.get("draft", 0),
            "ready": counts.get("ready", 0),
            "archived": counts.get("archived", 0),
            "total": sum(
                counts.get(key, 0) for key in ("draft", "ready", "archived")
            ),
            "pending_push": pending_push,
            "matched": matched,
        }

        sync = {
            "failed": conn.execute(
                "SELECT COUNT(*) AS value FROM anki_sync WHERE last_error IS NOT NULL"
            ).fetchone()["value"],
            "conflicts": conn.execute(
                "SELECT COUNT(*) AS value FROM sync_conflict WHERE status = 'pending'"
            ).fetchone()["value"],
            "failed_items": [
                dict(row)
                for row in conn.execute(
                    """
                    SELECT s.kp_id, s.last_error, kp.front_md
                    FROM anki_sync s JOIN knowledge_point kp ON kp.id = s.kp_id
                    WHERE s.last_error IS NOT NULL ORDER BY s.kp_id LIMIT 10
                    """
                )
            ],
            "pending_push": pending_push,
            "last_push_at": last_push_at,
        }
        media = _media_status(conn)

    return {
        "fetch": fetch,
        "cards": cards,
        "review": review,
        "sync": sync,
        "ai": ai,
        "media": media,
        "alerts": _alerts(fetch, cards, review, sync, ai, media),
    }
