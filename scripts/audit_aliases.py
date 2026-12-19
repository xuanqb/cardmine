#!/usr/bin/env python3
"""别名质量审计与清洗脚本（默认 --dry-run 只读，显式 --apply 才写库）。

示例：
    .venv/bin/python scripts/audit_aliases.py --db data/cardmine.db
    .venv/bin/python scripts/audit_aliases.py --db /path/to/prod.db --apply --overrides overrides.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from cardmine.alias_quality import (  # noqa: E402
    ALIAS_MATCH_MODES,
    LOW_SIM_MANUAL_CUTOFF,
    classify_alias_mode,
    cosine,
    is_alias_suspect,
    load_all_card_vectors,
    structural_signals,
    unblob,
)

MAX_CHAIN = 32
BUCKET_ORDER = (
    "<0.70",
    "0.70-0.75",
    "0.75-0.80",
    "0.80-0.82",
    "0.82-0.85",
    "0.85-0.88",
    "0.88-0.92",
    ">=0.92",
    "no_vec",
)


def _sim_bucket(score: float | None) -> str:
    if score is None:
        return "no_vec"
    for edge, label in (
        (0.70, "<0.70"),
        (0.75, "0.70-0.75"),
        (0.80, "0.75-0.80"),
        (0.82, "0.80-0.82"),
        (0.85, "0.82-0.85"),
        (0.88, "0.85-0.88"),
        (0.92, "0.88-0.92"),
    ):
        if score < edge:
            return label
    return ">=0.92"


def _print_table(title: str, rows: list[tuple], headers: list[str]) -> None:
    print(f"\n### {title}")
    if not rows:
        print("(none)")
        return
    widths = [len(str(h)) for h in headers]
    for row in rows:
        for idx, val in enumerate(row):
            widths[idx] = max(widths[idx], len(str(val)))
    fmt = " | ".join(f"{{:<{w}}}" for w in widths)
    print(fmt.format(*headers))
    print("-+-".join("-" * w for w in widths))
    for row in rows:
        print(fmt.format(*[str(v) for v in row]))


def _has_match_mode_col(conn: sqlite3.Connection) -> bool:
    cols = {row[1] for row in conn.execute("PRAGMA table_info(kp_alias)")}
    return "match_mode" in cols


def _open_conn(db_path: Path, apply: bool) -> sqlite3.Connection:
    if apply:
        conn = sqlite3.connect(str(db_path), timeout=30)
    else:
        uri = f"file:{quote(str(db_path.resolve()))}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _load_overrides(path: str | None) -> dict[int, str]:
    if not path:
        return {}
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("overrides JSON 必须是 {alias_id: match_mode} 对象")
    result: dict[int, str] = {}
    for key, mode in raw.items():
        if mode not in ALIAS_MATCH_MODES:
            raise ValueError(f"不支持的 match_mode: {mode}（alias_id={key}）")
        result[int(key)] = str(mode)
    return result


def analyze(conn: sqlite3.Connection, overrides: dict[int, str]) -> dict:
    kp_rows = {
        int(row["id"]): dict(row)
        for row in conn.execute(
            "SELECT id, front_md, front_norm, status, group_id FROM knowledge_point"
        )
    }
    edges = {
        int(row["source_kp_id"]): int(row["survivor_kp_id"])
        for row in conn.execute("SELECT source_kp_id, survivor_kp_id FROM kp_merge_edge")
    }
    vectors, dim, stale_ids = load_all_card_vectors(conn, allow_shadow=True)
    has_mode_col = _has_match_mode_col(conn)

    def resolve_owner(kp_id: int | None) -> tuple[int | None, int]:
        if kp_id is None:
            return None, 0
        current = int(kp_id)
        seen: set[int] = set()
        hops = 0
        while current in edges and current not in seen and len(seen) < MAX_CHAIN:
            seen.add(current)
            current = edges[current]
            hops += 1
        if current in seen or current not in kp_rows:
            return None, hops
        return current, hops

    alias_rows = [dict(row) for row in conn.execute("SELECT * FROM kp_alias ORDER BY id")]
    alias_by_owner: dict[int, list[dict]] = defaultdict(list)
    records: list[dict] = []
    orphans = 0
    for row in alias_rows:
        owner_id, hops = resolve_owner(row["owner_kp_id"])
        if owner_id is None:
            orphans += 1
            continue
        owner_kp = kp_rows[owner_id]
        a_vec = None
        if (
            dim > 0
            and row["embedding"] is not None
            and row["embed_dim"] == dim
            and len(row["embedding"]) == dim * 4
        ):
            a_vec = unblob(row["embedding"], dim)
        p_vec = vectors.get(owner_id) if owner_id not in stale_ids else None
        sim_p = cosine(a_vec, p_vec) if (a_vec is not None and p_vec is not None) else None
        signals = structural_signals(row["front_md"], owner_kp["front_md"])
        current_mode = row["match_mode"] if has_mode_col else "full"
        proposed_mode = overrides.get(
            int(row["id"]),
            classify_alias_mode(row["front_md"], owner_kp["front_md"], sim_p),
        )
        rec = {
            "id": int(row["id"]),
            "owner_id": owner_id,
            "group_id": owner_kp["group_id"],
            "status": owner_kp["status"],
            "hops": hops,
            "auto": row["merge_action_id"] is None,
            "current_mode": current_mode,
            "proposed_mode": proposed_mode,
            "sim_primary": sim_p,
            "bucket": _sim_bucket(sim_p),
            "alias_md": row["front_md"] or "",
            "primary_md": owner_kp["front_md"] or "",
            "signals": signals,
            "a_vec": a_vec,
        }
        records.append(rec)
        alias_by_owner[owner_id].append(rec)

    # dup_candidate 审计
    cand_items = []
    for row in conn.execute("SELECT * FROM dup_candidate ORDER BY id"):
        lid = int(row["left_kp_id"])
        rid = int(row["right_kp_id"])
        if lid not in kp_rows or rid not in kp_rows:
            continue
        l_vec = vectors.get(lid)
        r_vec = vectors.get(rid)
        sim_p = cosine(l_vec, r_vec) if (l_vec is not None and r_vec is not None) else None
        best_alias_sim = None
        if r_vec is not None:
            for ar in alias_by_owner.get(lid, []):
                if ar["a_vec"] is None:
                    continue
                score = cosine(r_vec, ar["a_vec"])
                if best_alias_sim is None or score > best_alias_sim:
                    best_alias_sim = score
        if best_alias_sim is None:
            continue
        cand_items.append(
            {
                "id": int(row["id"]),
                "status": row["status"],
                "sim_primary": sim_p,
                "sim_alias": best_alias_sim,
                "delta": (best_alias_sim - sim_p) if sim_p is not None else None,
                "suspect": is_alias_suspect(sim_p, best_alias_sim),
                "reason_alias": "别名" in (row["reason"] or "")
                or "已合并来源" in (row["reason"] or ""),
            }
        )

    return {
        "has_mode_col": has_mode_col,
        "cards": len(kp_rows),
        "archived_cards": sum(1 for k in kp_rows.values() if k["status"] == "archived"),
        "card_vectors": len(vectors),
        "dim": dim,
        "stale_meta": len(stale_ids),
        "merge_edges": len(edges),
        "aliases_total": len(alias_rows),
        "orphans": orphans,
        "records": records,
        "candidates": cand_items,
    }


def _print_report(result: dict) -> None:
    print(
        f"Cards: {result['cards']} (archived: {result['archived_cards']}) | "
        f"Vectors: {result['card_vectors']} (dim={result['dim']}, stale={result['stale_meta']}) | "
        f"Edges: {result['merge_edges']} | Aliases: {result['aliases_total']} (orphan={result['orphans']})"
    )
    records = result["records"]
    for label, pred in (
        ("LIVE 主卡别名分布与建议 match_mode", lambda r: r["status"] != "archived"),
        ("ARCHIVED 主卡别名分布与建议 match_mode", lambda r: r["status"] == "archived"),
    ):
        stats: dict[str, Counter] = defaultdict(Counter)
        for rec in records:
            if not pred(rec):
                continue
            c = stats[rec["bucket"]]
            c["total"] += 1
            c[rec["proposed_mode"]] += 1
            if rec["hops"] > 0:
                c["inherited"] += 1
            if rec["signals"]["extra_dims"]:
                c["extra_dim"] += 1
        rows = [
            (
                b,
                stats[b]["total"],
                stats[b]["full"],
                stats[b]["exact_only"],
                stats[b]["audit_only"],
                stats[b]["extra_dim"],
                stats[b]["inherited"],
            )
            for b in BUCKET_ORDER
            if stats[b]["total"]
        ]
        _print_table(
            label,
            rows,
            ["sim_primary", "total", "full", "exact_only", "audit_only", "extra_dim", "inherited"],
        )

    totals = Counter(rec["proposed_mode"] for rec in records)
    changes = [rec for rec in records if rec["proposed_mode"] != rec["current_mode"]]
    print(
        f"\n建议分布: full={totals['full']}, exact_only={totals['exact_only']}, "
        f"audit_only={totals['audit_only']} | 需变更: {len(changes)}"
    )

    low_review = sorted(
        [
            rec
            for rec in records
            if rec["sim_primary"] is not None
            and rec["sim_primary"] < LOW_SIM_MANUAL_CUTOFF
            and rec["proposed_mode"] == "exact_only"
        ],
        key=lambda r: r["sim_primary"],
    )
    print(f"\n### 人工复核区：sim_primary < {LOW_SIM_MANUAL_CUTOFF} 且暂归 exact_only ({len(low_review)} 条)")
    for rec in low_review:
        tag = "ARCH" if rec["status"] == "archived" else "LIVE"
        print(
            f"- alias#{rec['id']} [{tag}] -> kp#{rec['owner_id']} "
            f"(sim={rec['sim_primary']:.3f}, hops={rec['hops']})"
        )
        print(f"    主卡: {rec['primary_md']}")
        print(f"    别名: {rec['alias_md']}")

    no_vec = [rec for rec in records if rec["sim_primary"] is None]
    print(f"\n### 人工复核区：no_vec ({len(no_vec)} 条)")
    for rec in no_vec:
        print(f"- alias#{rec['id']} -> kp#{rec['owner_id']} [{rec['proposed_mode']}]")
        print(f"    主卡: {rec['primary_md']}")
        print(f"    别名: {rec['alias_md']}")

    suspect_cands = [c for c in result["candidates"] if c["reason_alias"]]
    caught = sum(1 for c in suspect_cands if c["suspect"])
    print(
        f"\n### dup_candidate 两段式锚定校验预览: "
        f"reason 含别名的 {len(suspect_cands)} 条中命中 suspect = {caught} 条"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="审计或清洗 kp_alias.match_mode")
    parser.add_argument("--db", default="data/cardmine.db", help="SQLite 数据库路径")
    parser.add_argument("--apply", action="store_true", help="真正写入 kp_alias.match_mode")
    parser.add_argument("--dry-run", action="store_true", help="仅统计预览（默认）")
    parser.add_argument("--overrides", default=None, help="人工覆盖 JSON 路径")
    parser.add_argument("--report-json", default=None, help="可选：导出待变更清单 JSON")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.exists():
        print(f"数据库不存在: {db_path}", file=sys.stderr)
        return 1

    overrides = _load_overrides(args.overrides)
    apply_mode = bool(args.apply) and not bool(args.dry_run)
    conn = _open_conn(db_path, apply=apply_mode)
    try:
        result = analyze(conn, overrides)
        _print_report(result)
        changes = [
            rec for rec in result["records"] if rec["proposed_mode"] != rec["current_mode"]
        ]
        if args.report_json:
            export = [
                {
                    "id": rec["id"],
                    "owner_id": rec["owner_id"],
                    "status": rec["status"],
                    "sim_primary": rec["sim_primary"],
                    "hops": rec["hops"],
                    "current_mode": rec["current_mode"],
                    "proposed_mode": rec["proposed_mode"],
                    "primary_md": rec["primary_md"],
                    "alias_md": rec["alias_md"],
                    "extra_dims": rec["signals"]["extra_dims"],
                }
                for rec in changes
            ]
            Path(args.report_json).write_text(
                json.dumps(export, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"\n已导出待变更清单: {args.report_json} ({len(export)} 条)")

        if not apply_mode:
            print("\n（--dry-run 模式，未写入数据库；确认后加 --apply 执行）")
            return 0

        if not result["has_mode_col"]:
            print(
                "错误：kp_alias 缺少 match_mode 列，请先运行应用启动迁移（022）。",
                file=sys.stderr,
            )
            return 2

        with conn:
            conn.executemany(
                "UPDATE kp_alias SET match_mode = ? WHERE id = ?",
                [(rec["proposed_mode"], rec["id"]) for rec in changes],
            )
        print(f"\n已更新 {len(changes)} 条 kp_alias.match_mode（embedding BLOB 全部保留）。")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
