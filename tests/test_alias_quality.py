"""别名质量门禁、主卡锚定校验、撤销恢复与 mention_count 去重测试。"""

import json
import math
import shutil
import struct
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from cardmine import aliases, config, db, review  # noqa: E402
from cardmine.alias_quality import classify_alias_mode, is_alias_suspect  # noqa: E402
from cardmine.anki import service as anki_service  # noqa: E402
from cardmine.api import cards as cards_api, collect as collect_api  # noqa: E402
from cardmine.collect.merge import Merger  # noqa: E402

TS = "2026-12-19T00:00:00+00:00"
DIM = 4


def _pack(vec: list[float]) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def _unit_vec(a: float, b: float, c: float = 0.0, d: float = 0.0) -> list[float]:
    norm = math.sqrt(a * a + b * b + c * c + d * d)
    return [a / norm, b / norm, c / norm, d / norm]


class _FakeAIClient:
    def __init__(self, embed_map: dict[str, list[float]], same: bool = True):
        self.embed_map = embed_map
        self.same = same
        self.configured = True
        self.embeddings_configured = True
        self.chat_calls = 0
        self.chat_users: list[str] = []
        self.embed_calls = 0

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls += 1
        return [self.embed_map.get(t, [1.0, 0.0, 0.0, 0.0]) for t in texts]

    def chat_json(self, system: str, user: str, **_kwargs) -> dict:
        self.chat_calls += 1
        self.chat_users.append(user)
        return {"same": self.same, "reason": "fake"}


class AliasQualityRulesTest(unittest.TestCase):
    def test_two_stage_anchor_suspect_rule(self):
        self.assertTrue(is_alias_suspect(0.79, 0.90))
        self.assertTrue(is_alias_suspect(0.83, 0.92))
        # 主卡本身 >= 0.86 时不再因为 delta >= 0.08 误杀真等价问法
        self.assertFalse(is_alias_suspect(0.87, 0.97))
        self.assertFalse(is_alias_suspect(0.82, 0.88))
        self.assertFalse(is_alias_suspect(None, 0.95))

    def test_classify_alias_mode(self):
        # 0.82-0.88 区间内但出现维度扩张 + 变长/增问号 → 直接 audit_only
        self.assertEqual(
            classify_alias_mode(
                "数据库索引的原理及优化方式是什么？为什么这么快？",
                "MySQL 索引如何优化？",
                0.85,
            ),
            "audit_only",
        )
        # 低分但结构干净（真短同义词） → exact_only
        self.assertEqual(
            classify_alias_mode(
                "@Transactional 注解在哪些情况下会失效？",
                "Spring事务失效可能是哪些原因？",
                0.65,
            ),
            "exact_only",
        )
        # 高分且同结构复合卡近义改写 → 保留 full
        self.assertEqual(
            classify_alias_mode(
                "Redis 常见的性能问题有哪些？分别该如何解决？",
                "Redis 常见的性能问题有哪些？分别如何解决？",
                0.98,
            ),
            "full",
        )


class AliasQualityIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="cardmine-alias-q-")
        self.db_path = Path(self.tmpdir) / "cardmine.db"
        self.orig_db = config.DB_PATH
        self.orig_data = config.DATA_DIR
        config.DATA_DIR = Path(self.tmpdir)
        config.DB_PATH = self.db_path
        db.init_db()
        with closing(db.connect()) as conn, conn:
            self.gid = conn.execute(
                "INSERT INTO module(name, path, created_by) VALUES('Java', 'Java', 'user')"
            ).lastrowid
            self.feed_id = conn.execute(
                "INSERT INTO feed(url, name, group_id) VALUES('https://example.com/rss', 'F', ?)",
                (self.gid,),
            ).lastrowid
            self.post_id = conn.execute(
                "INSERT INTO post(guid, feed_id, title, fetched_at) VALUES('g1', ?, 'P1', ?)",
                (self.feed_id, TS),
            ).lastrowid

    def tearDown(self):
        config.DB_PATH = self.orig_db
        config.DATA_DIR = self.orig_data
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _insert_card(self, conn, front: str, vec: list[float] | None = None, status: str = "draft") -> int:
        kp_id = conn.execute(
            "INSERT INTO knowledge_point(front_md, back_md, front_norm, group_id, status, created_at, updated_at) "
            "VALUES(?, '', ?, ?, ?, ?, ?)",
            (front, front, self.gid, status, TS, TS),
        ).lastrowid
        if vec is not None:
            conn.execute(
                "INSERT INTO kp_embedding(kp_id, dim, vector) VALUES(?, ?, ?)",
                (kp_id, DIM, _pack(vec)),
            )
            conn.execute(
                "INSERT INTO kp_embedding_meta(kp_id, front_norm) VALUES(?, ?)",
                (kp_id, front),
            )
        return kp_id

    def test_match_mode_filters_exact_search_and_backfill(self):
        with closing(db.connect()) as conn, conn:
            kp_id = self._insert_card(conn, "主卡问题", _unit_vec(1, 0))
            full_id = conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, match_mode, embed_dim, embedding, created_at) "
                "VALUES(?, '全量别名', '全量别名', ?, 'full', ?, ?, ?)",
                (kp_id, self.gid, DIM, _pack(_unit_vec(1, 0)), TS),
            ).lastrowid
            exact_id = conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, match_mode, embed_dim, embedding, created_at) "
                "VALUES(?, '仅精确别名', '仅精确别名', ?, 'exact_only', ?, ?, ?)",
                (kp_id, self.gid, DIM, _pack(_unit_vec(1, 0)), TS),
            ).lastrowid
            audit_id = conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, match_mode, embed_dim, embedding, created_at) "
                "VALUES(?, '仅审计别名', '仅审计别名', ?, 'audit_only', ?, ?, ?)",
                (kp_id, self.gid, DIM, _pack(_unit_vec(1, 0)), TS),
            ).lastrowid
            # 缺向量但非 full 的别名，backfill 不得调用 embed
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, match_mode, created_at) "
                "VALUES(?, '无向量仅审计', '无向量仅审计', ?, 'audit_only', ?)",
                (kp_id, self.gid, TS),
            )

            self.assertIsNotNone(aliases.find_exact(conn, "全量别名", self.gid))
            self.assertIsNotNone(aliases.find_exact(conn, "仅精确别名", self.gid))
            self.assertIsNone(aliases.find_exact(conn, "仅审计别名", self.gid))

            vec_ids = [int(row["id"]) for row, _ in aliases.search(conn, _unit_vec(1, 0), DIM)]
            self.assertEqual(vec_ids, [full_id])
            self.assertEqual([row["id"] for row in aliases.load_blobs(conn, DIM)], [full_id])
            self.assertEqual([row["id"] for row in aliases.load_all(conn, DIM)], [full_id])

            client = _FakeAIClient({})
            self.assertEqual(aliases.backfill_embeddings(conn, client, DIM), 0)
            self.assertEqual(client.embed_calls, 0)
            # 非 full 别名的既有 embedding BLOB 必须保留
            for aid in (exact_id, audit_id):
                raw = conn.execute("SELECT embedding FROM kp_alias WHERE id = ?", (aid,)).fetchone()[0]
                self.assertIsNotNone(raw)

    def test_record_auto_alias_blocks_compound_and_respects_existing_audit_only(self):
        with closing(db.connect()) as conn, conn:
            kp_id = self._insert_card(conn, "MySQL 索引如何优化？", _unit_vec(1, 0))
            # 复合扩张直接跳过不写
            written = aliases.record_auto_alias(
                conn,
                kp_id,
                "数据库索引的原理及优化方式是什么？为什么这么快？",
                group_id=self.gid,
                vector=_unit_vec(0.9, 0.43),
                dim=DIM,
                sim_primary=0.90,
            )
            self.assertFalse(written)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM kp_alias").fetchone()[0], 0)

            # 撞上已有 audit_only 行时不得激活或覆盖
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, match_mode, created_at) "
                "VALUES(?, '已冻结脏别名', '已冻结脏别名', ?, 'audit_only', ?)",
                (kp_id, self.gid, TS),
            )
            self.assertFalse(
                aliases.record_auto_alias(
                    conn,
                    kp_id,
                    "已冻结脏别名",
                    group_id=self.gid,
                    vector=_unit_vec(1, 0),
                    dim=DIM,
                    sim_primary=0.99,
                )
            )
            mode = conn.execute(
                "SELECT match_mode FROM kp_alias WHERE front_norm = '已冻结脏别名'"
            ).fetchone()[0]
            self.assertEqual(mode, "audit_only")

    def test_merge_demotes_inherited_alias_and_undo_restores_prev_mode(self):
        with closing(db.connect()) as conn, conn:
            left_id = self._insert_card(conn, "MySQL 索引为什么用 B+ 树？", _unit_vec(1.0, 0.0))
            right_id = self._insert_card(conn, "B+ 树索引优点是什么？", _unit_vec(0.92, 0.39))
            # 挂在右卡上的存量 full 别名，与左卡相似度 ~0.50 (< 0.82) 且含新增维度词「内部结构」→ audit_only
            inherited_id = conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, match_mode, embed_dim, embedding, created_at) "
                "VALUES(?, 'InnoDB 内部结构是什么', 'InnoDB内部结构是什么', ?, 'full', ?, ?, ?)",
                (right_id, self.gid, DIM, _pack(_unit_vec(0.5, 0.866)), TS),
            ).lastrowid

        result = review.merge_cards(left_id, [right_id])
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT match_mode, embedding FROM kp_alias WHERE id = ?",
                (inherited_id,),
            ).fetchone()
            self.assertEqual(row["match_mode"], "audit_only")
            self.assertIsNotNone(row["embedding"])
            payload = json.loads(
                conn.execute(
                    "SELECT payload FROM review_action WHERE id = ?",
                    (result["action_id"],),
                ).fetchone()[0]
            )
            self.assertEqual(
                payload["demoted_aliases"],
                [{"id": inherited_id, "prev_match_mode": "full"}],
            )

        review.undo_action(result["action_id"])
        with closing(db.connect()) as conn:
            restored = conn.execute(
                "SELECT match_mode FROM kp_alias WHERE id = ?",
                (inherited_id,),
            ).fetchone()[0]
            self.assertEqual(restored, "full")

    def test_backfill_history_skips_vector_quality_checks(self):
        with closing(db.connect()) as conn, conn:
            left_id = self._insert_card(conn, "主卡A", _unit_vec(1.0, 0.0))
            right_id = self._insert_card(conn, "旧卡B", _unit_vec(0.92, 0.39))
        review.merge_cards(left_id, [right_id])
        with closing(db.connect()) as conn:
            with patch("cardmine.aliases.read_card_vector") as mock_read:
                aliases.backfill_history(conn)
            mock_read.assert_not_called()

    def test_ensure_history_backfilled_runs_once(self):
        with closing(db.connect()) as conn:
            with patch("cardmine.aliases.backfill_history", return_value=3) as mock_bf:
                self.assertEqual(aliases.ensure_history_backfilled(conn), 3)
                self.assertEqual(mock_bf.call_count, 1)
                self.assertEqual(aliases.ensure_history_backfilled(conn), 0)
                self.assertEqual(mock_bf.call_count, 1)

    def test_check_css_catches_duplicate_selector_and_undefined_var(self):
        scripts_dir = ROOT / "scripts"
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        import check_css  # noqa: E402

        css_path = Path(self.tmpdir) / "test.css"
        base_path = Path(self.tmpdir) / "baseline.txt"
        base_path.write_text("", encoding="utf-8")
        css_path.write_text(
            ":root { --ok: #111; }\n"
            ".button-link { color: var(--ok); }\n"
            ".button-link { color: var(--missing); background: var(--opt, #fff); }\n"
            "@media (prefers-color-scheme: dark) { .button-link { color: #eee; } }\n",
            encoding="utf-8",
        )
        errors = check_css.find_violations(css_path, base_path)
        self.assertTrue(any("--missing" in e for e in errors))
        self.assertFalse(any("--opt" in e for e in errors))
        self.assertTrue(any("root :: .button-link" in e for e in errors))

    def test_merger_anchor_verifies_suspect_with_primary_front(self):
        primary_vec = _unit_vec(1.0, 0.0)
        alias_vec = _unit_vec(0.5, 0.866)
        query_suspect = _unit_vec(0.52, 0.854)  # 与别名 ~0.999，与主卡 ~0.52 (< 0.80)
        query_ok = _unit_vec(0.95, 0.312)  # 与主卡 ~0.95 (>= 0.86)
        with closing(db.connect()) as conn, conn:
            kp_id = self._insert_card(conn, "主卡问题A", primary_vec)
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, match_mode, embed_dim, embedding, created_at) "
                "VALUES(?, '脏别名B', '脏别名B', ?, 'full', ?, ?, ?)",
                (kp_id, self.gid, DIM, _pack(alias_vec), TS),
            )
            m1 = conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, status, created_at) VALUES(?, 0, 1, '查询X', 'pending', ?)",
                (self.post_id, TS),
            ).lastrowid
            m2 = conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, status, created_at) VALUES(?, 0, 2, '查询Y', 'pending', ?)",
                (self.post_id, TS),
            ).lastrowid
            # suspect 也交由 LLM 对着主卡正面判定；判为不同问题时直接建新卡，不进审核队列
            client = _FakeAIClient({"查询X": query_suspect, "查询Y": query_ok}, same=False)
            settings = {
                "dup_high_threshold": 0.90,
                "dup_low_threshold": 0.75,
                "ai_embedding_dim": DIM,
            }
            merger = Merger(conn, client, settings)
            action1, _ = merger.resolve("查询X", None, m1, self.gid)
            self.assertEqual(action1, "created")
            self.assertEqual(client.chat_calls, 1)
            self.assertIn("主卡问题A", client.chat_users[0])
            self.assertNotIn("脏别名B", client.chat_users[0])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dup_candidate").fetchone()[0], 0)

            # LLM 判等价时直接挂靠
            client.same = True
            action2, got2 = merger.resolve("查询Y", None, m2, self.gid)
            self.assertEqual((action2, got2), ("attached", kp_id))
            self.assertEqual(client.chat_calls, 2)
            self.assertIn("主卡问题A", client.chat_users[1])
            self.assertNotIn("脏别名B", client.chat_users[1])

    def test_scan_verify_uses_primary_front_for_suspect(self):
        with closing(db.connect()) as conn, conn:
            left_id = self._insert_card(conn, "主卡L", _unit_vec(1.0, 0.0))
            _right_id = self._insert_card(conn, "新卡R", _unit_vec(0.52, 0.854))
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, match_mode, embed_dim, embedding, created_at) "
                "VALUES(?, '污染别名', '污染别名', ?, 'full', ?, ?, ?)",
                (left_id, self.gid, DIM, _pack(_unit_vec(0.5, 0.866)), TS),
            )

        settings = {
            "ai_base_url": "https://example.com/v1",
            "ai_api_key": "k",
            "ai_chat_model": "m",
            "ai_embedding_model": "e",
            "ai_embedding_base_url": "",
            "ai_embedding_api_key": "",
            "ai_embedding_dim": DIM,
            "dup_high_threshold": 0.90,
            "dup_low_threshold": 0.80,
            "dup_vector_threshold": 0.85,
        }
        with patch("cardmine.review._verify_same", return_value=(False, "主卡不同")) as mock_verify:
            report = review.scan(settings, mode="verify")
        mock_verify.assert_called_once()
        # 第 2、3 个参数必须是新卡正面与主卡正面，而非污染别名
        self.assertEqual(mock_verify.call_args[0][1:], ("新卡R", "主卡L"))
        self.assertEqual(report["alias_reviewed"], 1)
        self.assertEqual(report["alias_candidates"], 0)
        with closing(db.connect()) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dup_candidate").fetchone()[0], 0)

    def test_mention_count_dedups_by_post_and_unit_no(self):
        with closing(db.connect()) as conn, conn:
            target_id = conn.execute(
                "INSERT INTO anki_target(name, base_url, created_at) VALUES('T', 'http://127.0.0.1:8765', ?)",
                (TS,),
            ).lastrowid
            conn.execute(
                "INSERT INTO group_target(group_id, target_id) VALUES(?, ?)",
                (self.gid, target_id),
            )
            kp1 = self._insert_card(conn, "热点题", status="ready")
            kp2 = self._insert_card(conn, "常规题", status="ready")
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id, detached) VALUES(?, ?, 101, 0)",
                (kp1, target_id),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id, detached) VALUES(?, ?, 102, 0)",
                (kp2, target_id),
            )
            # 同篇同 unit_no 出现两条不同表述（如拆分/重问）只应计 1 次
            conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 0, 1, '表述1', ?, 'attached', ?)",
                (self.post_id, kp1, TS),
            )
            conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 0, 2, '表述2', ?, 'attached', ?)",
                (self.post_id, kp1, TS),
            )
            # 同篇不同 unit_no 计第 2 次
            conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 1, 3, '子篇表述', ?, 'attached', ?)",
                (self.post_id, kp1, TS),
            )
            # kp2 只有 1 次
            conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 0, 4, '常规问法', ?, 'attached', ?)",
                (self.post_id, kp2, TS),
            )
            desired = anki_service._high_freq_desired(conn, target_id)
            self.assertIn(anki_service.HIGH_FREQ_TOP50, desired[101])

        listed = cards_api.list_cards()
        by_id = {item["id"]: item for item in listed["items"]}
        self.assertEqual(by_id[kp1]["mention_count"], 2)
        self.assertEqual(by_id[kp2]["mention_count"], 1)

        detail = cards_api.get_card(kp1)
        self.assertEqual(detail["mention_count"], 2)

        post = collect_api.get_post(self.post_id)
        counts = {m["kp_id"]: m["mention_count"] for m in post["mentions"]}
        self.assertEqual(counts[kp1], 2)
        self.assertEqual(counts[kp2], 1)

    def test_audit_script_dry_run_and_apply_with_overrides(self):
        script = ROOT / "scripts" / "audit_aliases.py"
        with closing(db.connect()) as conn, conn:
            kp_id = self._insert_card(conn, "MySQL 索引如何优化？", _unit_vec(1.0, 0.0))
            a1 = conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, match_mode, embed_dim, embedding, created_at) "
                "VALUES(?, 'Spring 事务隔离级别', 'Spring事务隔离级别', ?, 'full', ?, ?, ?)",
                (kp_id, self.gid, DIM, _pack(_unit_vec(0.6, 0.8)), TS),
            ).lastrowid
            overrides_path = Path(self.tmpdir) / "overrides.json"
            overrides_path.write_text(json.dumps({str(a1): "audit_only"}), encoding="utf-8")

        import subprocess

        dry = subprocess.run(
            [sys.executable, str(script), "--db", str(self.db_path), "--dry-run"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("人工复核区", dry.stdout)
        with closing(db.connect()) as conn:
            self.assertEqual(
                conn.execute("SELECT match_mode FROM kp_alias WHERE id = ?", (a1,)).fetchone()[0],
                "full",
            )

        subprocess.run(
            [
                sys.executable,
                str(script),
                "--db",
                str(self.db_path),
                "--apply",
                "--overrides",
                str(overrides_path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT match_mode, embedding FROM kp_alias WHERE id = ?", (a1,)
            ).fetchone()
            self.assertEqual(row["match_mode"], "audit_only")
            self.assertIsNotNone(row["embedding"])

    def test_record_merge_does_not_reactivate_or_steal_existing_live_alias(self):
        with closing(db.connect()) as conn, conn:
            survivor_id = self._insert_card(conn, "主卡问题", _unit_vec(1.0, 0.0))
            source_id = self._insert_card(conn, "已有停用别名问法", _unit_vec(0.99, 0.141))
            other_live_id = self._insert_card(conn, "另一存活卡", _unit_vec(0.0, 1.0))
            alias_id = conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, match_mode, merge_action_id, created_at) "
                "VALUES(?, '已有停用别名问法', '已有停用别名问法', ?, 'audit_only', NULL, ?)",
                (other_live_id, self.gid, TS),
            ).lastrowid

        result = review.merge_cards(survivor_id, [source_id])
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT owner_kp_id, match_mode, merge_action_id FROM kp_alias WHERE id = ?",
                (alias_id,),
            ).fetchone()
            self.assertEqual(row["owner_kp_id"], other_live_id)
            self.assertEqual(row["match_mode"], "audit_only")
            self.assertIsNone(row["merge_action_id"])

        review.undo_action(result["action_id"])
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT match_mode FROM kp_alias WHERE id = ?", (alias_id,)
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["match_mode"], "audit_only")


if __name__ == "__main__":
    unittest.main()
