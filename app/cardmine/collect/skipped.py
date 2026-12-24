"""不可复用提问的未成卡提及落库。"""

from ..db import utc_now
from .extract import SKIP_REASONS


def store_skipped_mention(conn, post_id, unit_no, seq, raw_text, item, report) -> None:
    """按 (post_id, unit_no, raw_text) 原地写入或更新被跳过的提及。"""
    skip_reason = item.get("skip_reason")
    if skip_reason not in SKIP_REASONS:
        skip_reason = "other"
    skip_detail = item.get("skip_detail") or None
    existing = conn.execute(
        "SELECT id FROM mention WHERE post_id = ? AND unit_no = ? AND raw_text = ? "
        "AND status = 'skipped' AND kp_id IS NULL",
        (post_id, unit_no, raw_text),
    ).fetchone()
    if existing is not None:
        conn.execute(
            "UPDATE mention SET seq = ?, context_md = ?, skip_reason = ?, "
            "skip_detail = ? WHERE id = ?",
            (seq, item.get("context"), skip_reason, skip_detail, int(existing["id"])),
        )
    else:
        conn.execute(
            "INSERT INTO mention(post_id, unit_no, seq, raw_text, context_md, status, "
            "skip_reason, skip_detail, created_at) "
            "VALUES(?, ?, ?, ?, ?, 'skipped', ?, ?, ?)",
            (
                post_id,
                unit_no,
                seq,
                raw_text,
                item.get("context"),
                skip_reason,
                skip_detail,
                utc_now(),
            ),
        )
    conn.commit()
    report.skipped += 1
