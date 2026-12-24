"""Phase 2 Top-5 四分类对齐、split_card target_kp_id 与审核关系专项动作测试。"""

import math
import shutil
import struct
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from cardmine import config, db, review, review_relations  # noqa: E402
from cardmine.collect.align import MAX_RESIDUALS, normalize_align_payload  # noqa: E402
from cardmine.collect.merge import Merger, VectorStore  # noqa: E402
from cardmine.collect.service import FetchReport, _store_mentions  # noqa: E402
from cardmine.importer.textfmt import normalize_front  # noqa: E402

TS = "2026-12-19T00:00:00+00:00"
DIM = 4


def _pack(vec: list[float]) -> bytes:
    return struct.pack(f"{len(vec)}f", *vec)


def _unit_vec(a: float, b: float, c: float = 0.0, d: float = 0.0) -> list[float]:
    norm = math.sqrt(a * a + b * b + c * c + d * d)
    return [a / norm, b / norm, c / norm, d / norm]


class _AlignFakeClient:
    def __init__(self, embed_map: dict[str, list[float]], response: dict | None = None):
        self.embed_map = embed_map
        self.response = response or {"relation": "DISTINCT", "matched_ids": [], "residual_questions": [], "reason": "distinct"}
        self.configured = True
        self.embeddings_configured = True
        self.chat_calls = 0
        self.last_user = ""

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_map.get(t, [1.0, 0.0, 0.0, 0.0]) for t in texts]

    def chat_json(self, system: str, user: str, **_kwargs) -> dict:
        self.chat_calls += 1
        self.last_user = user
        return self.response


class AlignPayloadTest(unittest.TestCase):
    def test_normalize_align_payload_filters_invalid_ids_and_caps_residuals(self):
        out = normalize_align_payload(
            {
                "relation": "NEW_CONTAINS_EXISTING",
                "matched_ids": [1, 999, 1, "2"],
                "residual_questions": [
                    "原复合问句",
                    "残差题A？",
                    "残差题A",
                    *[f"新题{i}？" for i in range(10)],
                ],
                "reason": "覆盖 1 和 2",
            },
            "原复合问句",
            [1, 2, 3],
        )
        self.assertEqual(out["relation"], "NEW_CONTAINS_EXISTING")
        self.assertEqual(out["matched_ids"], [1, 2])
        self.assertEqual(len(out["residual_questions"]), MAX_RESIDUALS)
        self.assertNotIn("原复合问句", out["residual_questions"])

        # EQUIVALENT 只有幻觉 id 时降级为 DISTINCT
        fallback = normalize_align_payload(
            {
                "relation": "EQUIVALENT",
                "matched_ids": [999],
                "residual_questions": [],
                "reason": "bad",
            },
            "问题",
            [1, 2],
        )
        self.assertEqual(fallback["relation"], "DISTINCT")
        self.assertEqual(fallback["matched_ids"], [])


class AlignAndRelationsIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="cardmine-align-")
        self.orig_db = config.DB_PATH
        self.orig_data = config.DATA_DIR
        config.DATA_DIR = Path(self.tmpdir)
        config.DB_PATH = Path(self.tmpdir) / "cardmine.db"
        db.init_db()
        with closing(db.connect()) as conn, conn:
            self.gid = conn.execute(
                "INSERT INTO module(name, path, created_by) VALUES('Java', 'Java', 'user')"
            ).lastrowid
            self.other_gid = conn.execute(
                "INSERT INTO module(name, path, created_by) VALUES('Web', 'Web', 'user')"
            ).lastrowid
            self.feed_id = conn.execute(
                "INSERT INTO feed(url, name, group_id) VALUES('https://example.com/r', 'F', ?)",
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

    def _insert_card(
        self, conn, front: str, vec: list[float] | None = None, *, group_id: int | None = None, status: str = "draft"
    ) -> int:
        gid = self.gid if group_id is None else group_id
        kp_id = conn.execute(
            "INSERT INTO knowledge_point(front_md, back_md, front_norm, group_id, status, created_at, updated_at) "
            "VALUES(?, '', ?, ?, ?, ?, ?)",
            (front, front, gid, status, TS, TS),
        ).lastrowid
        if vec is not None:
            VectorStore(conn, DIM).store(kp_id, vec, front)
        return kp_id

    def _insert_mention(self, conn, raw_text: str, seq: int = 1, kp_id: int | None = None, status: str = "pending") -> int:
        return int(
            conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 0, ?, ?, ?, ?, ?)",
                (self.post_id, seq, raw_text, kp_id, status, TS),
            ).lastrowid
        )

    def _settings(self) -> dict:
        return {
            "dup_high_threshold": 0.90,
            "dup_low_threshold": 0.75,
            "ai_embedding_dim": DIM,
        }

    def test_merger_new_contains_existing_full_coverage_attaches_multi_cards(self):
        with closing(db.connect()) as conn, conn:
            k1 = self._insert_card(conn, "消息顺序性怎么保证？", _unit_vec(1.0, 0.0))
            k2 = self._insert_card(conn, "消息幂等性怎么保证？", _unit_vec(0.95, 0.312))
            q = "消息顺序性和幂等性怎么保证？"
            m1 = self._insert_mention(conn, q, 1)
            client = _AlignFakeClient(
                {q: _unit_vec(0.98, 0.199)},
                response={
                    "relation": "NEW_CONTAINS_EXISTING",
                    "matched_ids": [k1, k2],
                    "residual_questions": [],
                    "reason": "两张卡已完全覆盖",
                },
            )
            merger = Merger(conn, client, self._settings())
            action, kp_id = merger.resolve(q, None, m1, self.gid)
            self.assertEqual((action, kp_id), ("attached", k1))
            # k2 也应新增一条关联提及，且不能把复合问法写进 kp_alias
            k2_cnt = conn.execute(
                "SELECT COUNT(*) FROM mention WHERE kp_id = ? AND raw_text = ?", (k2, q)
            ).fetchone()[0]
            self.assertEqual(k2_cnt, 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM kp_alias").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dup_candidate").fetchone()[0], 0)

    def test_merger_new_contains_existing_with_residuals_and_distinct(self):
        with closing(db.connect()) as conn, conn:
            k1 = self._insert_card(conn, "synchronized 和 ReentrantLock 区别？", _unit_vec(1.0, 0.0))
            q1 = "synchronized 与 ReentrantLock 区别及锁升级过程是什么？"
            m1 = self._insert_mention(conn, q1, 1)
            client = _AlignFakeClient(
                {q1: _unit_vec(0.96, 0.28)},
                response={
                    "relation": "NEW_CONTAINS_EXISTING",
                    "matched_ids": [k1],
                    "residual_questions": ["synchronized 的锁升级过程是怎样的？"],
                    "reason": "多了锁升级",
                },
            )
            merger = Merger(conn, client, self._settings())
            action, new_id = merger.resolve(q1, None, m1, self.gid)
            self.assertEqual(action, "candidate")
            self.assertIn(f"id={k1}", client.last_user)

            cand = conn.execute(
                "SELECT relation, residual_json, matched_kp_ids_json FROM dup_candidate WHERE right_kp_id = ?",
                (new_id,),
            ).fetchone()
            self.assertEqual(cand["relation"], "new_contains_existing")
            self.assertIn("锁升级", cand["residual_json"])

            # DISTINCT 直接建新卡，不制造噪声审核候选
            q2 = "数据库索引的原理是什么？"
            m2 = self._insert_mention(conn, q2, 2)
            client.embed_map[q2] = _unit_vec(0.95, 0.312)
            client.response = {
                "relation": "DISTINCT",
                "matched_ids": [],
                "residual_questions": [],
                "reason": "独立考点",
            }
            action2, _ = merger.resolve(q2, None, m2, self.gid)
            self.assertEqual(action2, "created")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dup_candidate").fetchone()[0], 1)

    def test_merger_existing_contains_new_silently_attaches_without_candidate_or_alias(self):
        with closing(db.connect()) as conn, conn:
            k1 = self._insert_card(conn, "什么是数据库的主从延迟，如何解决？", _unit_vec(1.0, 0.0))
            q = "MySQL 主从延迟如何解决？"
            m1 = self._insert_mention(conn, q, 1)
            client = _AlignFakeClient(
                {q: _unit_vec(0.98, 0.199)},
                response={
                    "relation": "EXISTING_CONTAINS_NEW",
                    "matched_ids": [k1],
                    "residual_questions": [],
                    "reason": "已有卡已覆盖解决方法",
                },
            )
            merger = Merger(conn, client, self._settings())
            action, kp_id = merger.resolve(q, None, m1, self.gid)
            self.assertEqual((action, kp_id), ("attached", k1))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM kp_alias").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dup_candidate").fetchone()[0], 0)

    def test_attach_and_split_action_and_undo_never_writes_compound_alias(self):
        with closing(db.connect()) as conn, conn:
            left_id = self._insert_card(conn, "Spring AOP 的实现原理是什么？")
            right_id = self._insert_card(conn, "Spring AOP 原理与核心术语是什么？")
            m_id = self._insert_mention(conn, "Spring AOP 原理与核心术语是什么？", 1, right_id, "pending")
            cand_id = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, mention_id, score, relation, residual_json, matched_kp_ids_json, created_at) "
                "VALUES(?, ?, ?, 0.93, 'new_contains_existing', '[\"Spring AOP 的核心术语有哪些？\"]', ?, ?)",
                (left_id, right_id, m_id, f"[{left_id}]", TS),
            ).lastrowid

        res = review_relations.attach_and_split(cand_id, ["Spring AOP 的核心术语有哪些？"])
        self.assertTrue(res["deleted_right"])
        self.assertEqual(len(res["created_ids"]), 1)
        new_child_id = res["created_ids"][0]
        with closing(db.connect()) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM knowledge_point WHERE id = ?", (right_id,)).fetchone())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mention WHERE kp_id = ?", (left_id,)).fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mention WHERE kp_id = ?", (new_child_id,)).fetchone()[0], 1)
            # 复合正面绝对不能进入 kp_alias
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM kp_alias").fetchone()[0], 0)

        review.undo_action(res["action_id"])
        with closing(db.connect()) as conn:
            self.assertIsNotNone(conn.execute("SELECT 1 FROM knowledge_point WHERE id = ?", (right_id,)).fetchone())
            self.assertIsNone(conn.execute("SELECT 1 FROM knowledge_point WHERE id = ?", (new_child_id,)).fetchone())
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mention WHERE kp_id = ?", (left_id,)).fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT status FROM dup_candidate WHERE id = ?", (cand_id,)).fetchone()[0], "pending")

    def test_keep_and_demote_alias_and_undo(self):
        with closing(db.connect()) as conn, conn:
            left_id = self._insert_card(conn, "MySQL 索引如何优化？")
            right_id = self._insert_card(conn, "数据库索引的原理是什么？")
            alias_id = conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, match_mode, created_at) "
                "VALUES(?, '数据库索引的原理及优化方式是什么？', '数据库索引的原理及优化方式是什么', ?, 'full', ?)",
                (left_id, self.gid, TS),
            ).lastrowid
            cand_id = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, trigger_alias_id, sim_primary, sim_alias, relation, reason, created_at) "
                "VALUES(?, ?, 0.93, ?, 0.715, 0.93, 'alias_suspect', '疑似别名污染', ?)",
                (left_id, right_id, alias_id, TS),
            ).lastrowid

        listed = review.list_candidates(status="pending")
        self.assertEqual(listed["items"][0]["trigger_alias_front"], "数据库索引的原理及优化方式是什么？")

        res = review_relations.keep_and_demote_alias(cand_id)
        with closing(db.connect()) as conn:
            self.assertEqual(conn.execute("SELECT match_mode FROM kp_alias WHERE id = ?", (alias_id,)).fetchone()[0], "audit_only")
            self.assertEqual(conn.execute("SELECT status FROM dup_candidate WHERE id = ?", (cand_id,)).fetchone()[0], "kept")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dup_exclusion").fetchone()[0], 1)

        review.undo_action(res["action_id"])
        with closing(db.connect()) as conn:
            self.assertEqual(conn.execute("SELECT match_mode FROM kp_alias WHERE id = ?", (alias_id,)).fetchone()[0], "full")
            self.assertEqual(conn.execute("SELECT status FROM dup_candidate WHERE id = ?", (cand_id,)).fetchone()[0], "pending")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dup_exclusion").fetchone()[0], 0)

    def test_absorb_exact_only_and_undo(self):
        with closing(db.connect()) as conn, conn:
            target_id = conn.execute(
                "INSERT INTO anki_target(name, base_url, created_at) VALUES('T', 'http://127.0.0.1:8765', ?)", (TS,)
            ).lastrowid
            left_id = self._insert_card(conn, "HTTP/1.0、HTTP/1.1 和 HTTP/2 有什么区别？")
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id, detached) VALUES(?, ?, 501, 0)",
                (left_id, target_id),
            )
            right_id = self._insert_card(conn, "HTTP 1.0 和 HTTP 1.1 有什么区别？")
            self._insert_mention(conn, "HTTP 1.0 和 HTTP 1.1 有什么区别？", 1, right_id, "pending")
            cand_id = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, relation, created_at) "
                "VALUES(?, ?, 0.92, 'existing_contains_new', ?)",
                (left_id, right_id, TS),
            ).lastrowid

        listed = review.list_candidates(status="pending")
        self.assertTrue(listed["items"][0]["left_has_anki"])

        res = review_relations.absorb_exact_only(cand_id)
        with closing(db.connect()) as conn:
            alias_row = conn.execute(
                "SELECT match_mode, owner_kp_id FROM kp_alias WHERE id = ?",
                (res["absorbed_alias_id"],),
            ).fetchone()
            self.assertEqual(alias_row["match_mode"], "exact_only")
            self.assertEqual(alias_row["owner_kp_id"], left_id)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM mention WHERE kp_id = ?", (left_id,)).fetchone()[0], 1)

        review.undo_action(res["action_id"])
        with closing(db.connect()) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM kp_alias WHERE id = ?", (res["absorbed_alias_id"],)).fetchone())
            self.assertIsNotNone(conn.execute("SELECT 1 FROM knowledge_point WHERE id = ?", (right_id,)).fetchone())
            self.assertEqual(conn.execute("SELECT status FROM dup_candidate WHERE id = ?", (cand_id,)).fetchone()[0], "pending")

    def test_split_card_supports_explicit_target_kp_id_and_blocks_cross_group(self):
        with closing(db.connect()) as conn, conn:
            compound_id = self._insert_card(conn, "旧复合卡A和B")
            existing_target = self._insert_card(conn, "已有A卡")
            other_group_card = self._insert_card(conn, "跨组卡", group_id=self.other_gid)
            self._insert_mention(conn, "旧复合卡A和B", 1, compound_id, "attached")

        with self.assertRaises(review.ReviewError):
            review.split_card(
                compound_id,
                [
                    {"front_md": "子卡B"},
                    {"front_md": "挂靠跨组", "target_kp_id": other_group_card},
                ],
                bind_index=0,
            )

        res = review.split_card(
            compound_id,
            [
                {"front_md": "子卡B"},
                {"front_md": "已有A卡", "target_kp_id": existing_target},
            ],
            bind_index=0,
        )
        self.assertEqual(res["merged_into"], [{"front_md": "已有A卡", "kp_id": existing_target}])
        with closing(db.connect()) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM mention WHERE kp_id = ?", (existing_target,)).fetchone()[0], 1
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM kp_alias").fetchone()[0], 0)

    def test_store_mentions_keeps_non_reusable_as_skipped_unattached_mention(self):
        with closing(db.connect()) as conn, conn:
            group = conn.execute("SELECT * FROM module WHERE id = ?", (self.gid,)).fetchone()
            raw = "请介绍你的实习经历，另外 Redis 持久化有哪些方式？"
            q_keep = "Redis 持久化有哪些方式？"
            client = _AlignFakeClient({q_keep: _unit_vec(1.0, 0.0)})
            merger = Merger(conn, client, self._settings())
            report = FetchReport()
            skipped_item = {
                "unit_no": 0,
                "raw_question": raw,
                "question": "请介绍你的实习经历。",
                "module": None,
                "context": None,
                "reusable": False,
                "skip_reason": "personal",
                "skip_detail": "候选人个人经历",
            }
            kept_item = {
                "unit_no": 0,
                "raw_question": raw,
                "question": q_keep,
                "module": None,
                "context": None,
                "reusable": True,
            }
            items = _store_mentions(
                conn, merger, self.post_id, group, self.gid, [skipped_item, kept_item], report
            )
            self.assertEqual([item["action"] for item in items], ["created"])
            self.assertEqual(report.skipped, 1)
            self.assertEqual(report.mentions, 1)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM knowledge_point").fetchone()[0], 1
            )
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dup_candidate").fetchone()[0], 0)
            rows = conn.execute(
                "SELECT raw_text, kp_id, status, skip_reason, skip_detail FROM mention "
                "WHERE post_id = ? ORDER BY status",
                (self.post_id,),
            ).fetchall()
            self.assertEqual(len(rows), 2)
            skipped_row = next(row for row in rows if row["status"] == "skipped")
            self.assertIsNone(skipped_row["kp_id"])
            self.assertEqual(skipped_row["raw_text"], raw)
            self.assertEqual(skipped_row["skip_reason"], "personal")
            self.assertEqual(skipped_row["skip_detail"], "候选人个人经历")
            attached_row = next(row for row in rows if row["status"] == "attached")
            self.assertIsNotNone(attached_row["kp_id"])

            # 重跑同一篇时跳过提及按 (post_id, unit_no, raw_text) 原地更新，不重复插入
            conn.execute("DELETE FROM mention WHERE post_id = ? AND status = 'attached'", (self.post_id,))
            conn.commit()
            _store_mentions(
                conn,
                merger,
                self.post_id,
                group,
                self.gid,
                [{**skipped_item, "skip_reason": "project", "skip_detail": "改为项目追问"}],
                report,
            )
            skipped_rows = conn.execute(
                "SELECT skip_reason, skip_detail FROM mention WHERE post_id = ? AND status = 'skipped'",
                (self.post_id,),
            ).fetchall()
            self.assertEqual(len(skipped_rows), 1)
            self.assertEqual(skipped_rows[0]["skip_reason"], "project")
            self.assertEqual(skipped_rows[0]["skip_detail"], "改为项目追问")

    def test_store_mentions_skips_same_raw_new_siblings_but_keeps_existing_card(self):
        with closing(db.connect()) as conn, conn:
            group = conn.execute("SELECT * FROM module WHERE id = ?", (self.gid,)).fetchone()
            existing_old = self._insert_card(
                conn, "Redis 持久化机制及如何选择？", _unit_vec(0.0, 1.0)
            )
            conn.execute(
                "UPDATE knowledge_point SET front_norm = ? WHERE id = ?",
                (normalize_front("Redis 持久化机制及如何选择？"), existing_old),
            )
            raw_new = "RDB 和 AOF 的区别与优缺点？"
            raw_old = "Redis 持久化机制和淘汰策略？"
            q_a = "RDB 和 AOF 的工作原理是什么？"
            q_b = "RDB 和 AOF 的区别及优缺点是什么？"
            q_c = "Redis 持久化机制是什么？"
            client = _AlignFakeClient(
                {
                    # 两个同句新建兄弟卡向量高度相近（模拟 AQS 加锁/解锁、RDB/AOF 互撞）
                    q_a: _unit_vec(1.0, 0.0),
                    q_b: _unit_vec(0.98, 0.199),
                    # 精确命中老卡后，同句第二条仍应看到老卡并触发对齐
                    q_c: _unit_vec(0.05, 0.9987),
                },
                response={
                    "relation": "NEW_CONTAINS_EXISTING",
                    "matched_ids": [existing_old],
                    "residual_questions": ["Redis 淘汰策略有哪些？"],
                    "reason": "新问句含老卡并多出淘汰策略",
                },
            )
            merger = Merger(conn, client, self._settings())
            report = FetchReport()
            mentions = [
                {"unit_no": 0, "raw_question": raw_new, "question": q_a, "module": None, "context": None},
                {"unit_no": 0, "raw_question": raw_new, "question": q_b, "module": None, "context": None},
                {"unit_no": 0, "raw_question": raw_old, "question": "Redis 持久化机制及如何选择？", "module": None, "context": None},
                {"unit_no": 0, "raw_question": raw_old, "question": q_c, "module": None, "context": None},
            ]
            items = _store_mentions(conn, merger, self.post_id, group, self.gid, mentions, report)
            self.assertEqual([item["action"] for item in items], ["created", "created", "attached", "candidate"])
            cands = conn.execute(
                "SELECT left_kp_id, right_kp_id, relation FROM dup_candidate"
            ).fetchall()
            # 只有 q_c 与既有老卡产生候选，q_a 与 q_b 绝不互撞
            self.assertEqual(len(cands), 1)
            self.assertEqual(cands[0]["left_kp_id"], existing_old)
            self.assertEqual(cands[0]["relation"], "new_contains_existing")

    def test_store_mentions_exact_duplicate_within_same_raw_still_dedups(self):
        with closing(db.connect()) as conn, conn:
            group = conn.execute("SELECT * FROM module WHERE id = ?", (self.gid,)).fetchone()
            raw = "什么是 AQS？"
            q = "AQS 的原理是什么？"
            client = _AlignFakeClient({q: _unit_vec(1.0, 0.0)})
            merger = Merger(conn, client, self._settings())
            report = FetchReport()
            items = _store_mentions(
                conn,
                merger,
                self.post_id,
                group,
                self.gid,
                [
                    {"unit_no": 0, "raw_question": raw, "question": q, "module": None, "context": None},
                    {"unit_no": 0, "raw_question": raw, "question": q, "module": None, "context": None},
                ],
                report,
            )
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["action"], "created")
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM mention WHERE post_id = ?", (self.post_id,)).fetchone()[0],
                1,
            )

    def test_merger_exclude_kp_ids_skips_alias_vector_hit(self):
        with closing(db.connect()) as conn, conn:
            sibling_id = self._insert_card(conn, "兄弟卡A", _unit_vec(1.0, 0.0))
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, embed_dim, embedding, created_at, match_mode) "
                "VALUES(?, '兄弟卡A别名', '兄弟卡a别名', ?, ?, ?, ?, 'full')",
                (sibling_id, self.gid, DIM, _pack(_unit_vec(0.99, 0.141)), TS),
            )
            m1 = self._insert_mention(conn, "原话", 1)
            client = _AlignFakeClient({"兄弟卡B": _unit_vec(0.99, 0.141)})
            merger = Merger(conn, client, self._settings())
            action, _ = merger.resolve(
                "兄弟卡B", None, m1, self.gid, exclude_kp_ids={sibling_id}
            )
            self.assertEqual(action, "created")
            self.assertEqual(client.chat_calls, 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM dup_candidate").fetchone()[0], 0)

    def test_store_mentions_preserves_failed_row_when_sibling_succeeds(self):
        with closing(db.connect()) as conn, conn:
            group = conn.execute("SELECT * FROM module WHERE id = ?", (self.gid,)).fetchone()
            raw = "什么是 AQS 以及它的加锁流程？"
            q_fail = "AQS 是什么？"
            q_ok = "AQS 的加锁流程是怎样的？"
            q_cand = "AQS 的解锁流程是怎样的？"
            left_id = self._insert_card(conn, "AQS 核心流程？")
            cand_kp_id = self._insert_card(conn, q_cand)
            call_count = 0

            class _SeqMerger:
                def resolve(self, front, module_id, mention_id, group_id, exclude_kp_ids=()):
                    nonlocal call_count
                    call_count += 1
                    if front == q_fail:
                        return "failed", None
                    if front == q_cand:
                        conn.execute(
                            "INSERT INTO dup_candidate(left_kp_id, right_kp_id, mention_id, score, reason, created_at) "
                            "VALUES(?, ?, ?, 0.90, 'test', ?)",
                            (left_id, cand_kp_id, mention_id, TS),
                        )
                        return "candidate", cand_kp_id
                    created_id = conn.execute(
                        "INSERT INTO knowledge_point(front_md, back_md, front_norm, group_id, status, origin, created_at, updated_at) "
                        "VALUES(?, '', ?, ?, 'draft', 'crawl', ?, ?)",
                        (front, normalize_front(front), group_id, TS, TS),
                    ).lastrowid
                    return "created", created_id

            report = FetchReport()
            _store_mentions(
                conn,
                _SeqMerger(),
                self.post_id,
                group,
                self.gid,
                [
                    {"unit_no": 0, "raw_question": raw, "question": q_fail, "module": None, "context": None},
                    {"unit_no": 0, "raw_question": raw, "question": q_ok, "module": None, "context": None},
                    {"unit_no": 0, "raw_question": raw, "question": q_cand, "module": None, "context": None},
                ],
                report,
            )
            rows = conn.execute(
                "SELECT id, kp_id, status FROM mention WHERE post_id = ? ORDER BY id",
                (self.post_id,),
            ).fetchall()
            self.assertEqual(len(rows), 3)
            self.assertIsNone(rows[0]["kp_id"])
            self.assertEqual(rows[0]["status"], "pending")
            self.assertIsNotNone(rows[1]["kp_id"])
            self.assertEqual(rows[1]["status"], "attached")
            self.assertEqual(rows[2]["kp_id"], cand_kp_id)
            self.assertEqual(rows[2]["status"], "pending")
            cand_mid = conn.execute(
                "SELECT mention_id FROM dup_candidate WHERE right_kp_id = ?",
                (cand_kp_id,),
            ).fetchone()[0]
            self.assertEqual(cand_mid, rows[2]["id"])

    def test_relation_undo_restores_other_candidates_and_blocks_cross_group_absorb(self):
        with closing(db.connect()) as conn, conn:
            left_id = self._insert_card(conn, "左卡主问题")
            other_id = self._insert_card(conn, "第三张卡")
            right_id = self._insert_card(conn, "右卡复合问题")
            cross_id = self._insert_card(conn, "跨组卡", group_id=self.other_gid)
            c1 = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, relation, matched_kp_ids_json, created_at) "
                "VALUES(?, ?, 0.92, 'new_contains_existing', ?, ?)",
                (left_id, right_id, f"[{left_id}]", TS),
            ).lastrowid
            c2 = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.88, ?)",
                (other_id, right_id, TS),
            ).lastrowid
            c_cross = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, relation, created_at) "
                "VALUES(?, ?, 0.90, 'existing_contains_new', ?)",
                (cross_id, right_id, TS),
            ).lastrowid

        with self.assertRaises(review.ReviewError) as ctx:
            review_relations.absorb_exact_only(c_cross)
        self.assertIn("跨组", str(ctx.exception))

        res = review_relations.attach_and_split(c1, ["差集新问题？"])
        with closing(db.connect()) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM dup_candidate WHERE id = ?", (c2,)).fetchone())
        review.undo_action(res["action_id"])
        with closing(db.connect()) as conn:
            self.assertIsNotNone(conn.execute("SELECT 1 FROM dup_candidate WHERE id = ?", (c2,)).fetchone())
            self.assertEqual(conn.execute("SELECT status FROM dup_candidate WHERE id = ?", (c1,)).fetchone()[0], "pending")

        res2 = review_relations.absorb_exact_only(c2)
        with closing(db.connect()) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM dup_candidate WHERE id = ?", (c1,)).fetchone())
        review.undo_action(res2["action_id"])
        with closing(db.connect()) as conn:
            self.assertIsNotNone(conn.execute("SELECT 1 FROM dup_candidate WHERE id = ?", (c1,)).fetchone())
            self.assertEqual(conn.execute("SELECT status FROM dup_candidate WHERE id = ?", (c2,)).fetchone()[0], "pending")

    def test_move_mentions_preserves_distinct_unit_no_with_same_raw_text(self):
        with closing(db.connect()) as conn, conn:
            survivor = self._insert_card(conn, "存活卡")
            source = self._insert_card(conn, "被合并卡")
            conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 1, 1, '同一原话', ?, 'attached', ?)",
                (self.post_id, survivor, TS),
            )
            conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 2, 1, '同一原话', ?, 'attached', ?)",
                (self.post_id, source, TS),
            )
            review._move_mentions(conn, [source], survivor)
            units = [
                row[0]
                for row in conn.execute(
                    "SELECT unit_no FROM mention WHERE kp_id = ? ORDER BY unit_no",
                    (survivor,),
                ).fetchall()
            ]
            self.assertEqual(units, [1, 2])

    def test_process_post_releases_write_lock_during_embed_and_align(self):
        import sqlite3
        from unittest.mock import patch

        from cardmine import aliases
        from cardmine.collect.service import _process_post

        def _assert_other_writer_unlocked(tag: str) -> None:
            other = sqlite3.connect(config.DB_PATH, timeout=0.05)
            try:
                other.execute("PRAGMA busy_timeout = 50")
                other.execute(
                    "UPDATE knowledge_point SET back_md = ? WHERE id = ?",
                    (tag, existing_id),
                )
                other.commit()
            finally:
                other.close()

        with closing(db.connect()) as conn:
            existing_id = self._insert_card(conn, "旧卡", _unit_vec(1.0, 0.0))
            # 预先放一条旧 mention，复现重切时 DELETE FROM mention 的写事务场景
            conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 0, 1, '旧原话', ?, 'attached', ?)",
                (self.post_id, existing_id, TS),
            )
            conn.execute(
                "UPDATE post SET clean_md = '新问题？' WHERE id = ?",
                (self.post_id,),
            )
            conn.commit()

            calls: list[str] = []

            class _LockCheckClient:
                configured = True
                embeddings_configured = True

                def embed(self, texts: list[str]) -> list[list[float]]:
                    calls.append("embed")
                    _assert_other_writer_unlocked("during-embed")
                    return [_unit_vec(0.99, 0.141) for _ in texts]

                def chat_json(self, system: str, user: str, **_kwargs) -> dict:
                    calls.append("chat_json")
                    _assert_other_writer_unlocked("during-align")
                    return {
                        "relation": "DISTINCT",
                        "matched_ids": [],
                        "residual_questions": [],
                        "reason": "distinct",
                    }

            client = _LockCheckClient()
            merger = Merger(conn, client, self._settings())
            report = FetchReport()
            extracted = [
                {"unit_no": 0, "raw_question": "新原话", "question": "新问题？", "module": None, "context": None},
            ]
            with patch(
                "cardmine.collect.service._extract_with_checkpoints",
                return_value=extracted,
            ):
                _process_post(conn, merger, client, self.post_id, report)

            self.assertEqual(calls, ["embed", "chat_json"])
            back_md = conn.execute(
                "SELECT back_md FROM knowledge_point WHERE id = ?", (existing_id,)
            ).fetchone()[0]
            self.assertEqual(back_md, "during-align")

            # aliases.backfill_embeddings 在首批 UPDATE 清除旧维度后也必须释放写锁
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, embed_dim, embedding, created_at, match_mode) "
                "VALUES(?, '旧维度别名', '旧维度别名', ?, 2, ?, ?, 'full')",
                (existing_id, self.gid, _pack([1.0, 0.0]), TS),
            )
            conn.commit()
            alias_calls = 0

            class _AliasClient:
                def embed(self, texts: list[str]) -> list[list[float]]:
                    nonlocal alias_calls
                    alias_calls += 1
                    _assert_other_writer_unlocked("during-alias-backfill")
                    return [_unit_vec(1.0, 0.0) for _ in texts]

            updated = aliases.backfill_embeddings(conn, _AliasClient(), DIM)
            self.assertEqual(updated, 1)
            self.assertEqual(alias_calls, 1)


if __name__ == "__main__":
    unittest.main()
