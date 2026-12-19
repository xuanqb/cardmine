import struct
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import aliases, config, db, review  # noqa: E402
from cardmine.ai import AIClient, AIError  # noqa: E402
from cardmine.anki.client import AnkiError  # noqa: E402
from cardmine.api import cards as api_cards  # noqa: E402
from cardmine.api import review as api_review  # noqa: E402
from cardmine.collect import merge as collect_merge  # noqa: E402
from cardmine.collect.merge import Merger, VectorStore, drop_vectors  # noqa: E402
from cardmine.importer import markdown as md_importer  # noqa: E402
from cardmine.importer import service as apkg_importer  # noqa: E402
from cardmine.importer.apkg import Note, Package  # noqa: E402

TS = "2026-11-26T00:00:00+00:00"


class SamePostFlagTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        data_dir = Path(self.tmp.name)
        self._saved = (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        )
        config.DATA_DIR = data_dir
        config.DB_PATH = data_dir / "cardmine.db"
        config.MEDIA_DIR = data_dir / "media"
        config.BACKUP_DIR = data_dir / "backups"
        self.addCleanup(self._restore_config)
        db.init_db()

    def _restore_config(self):
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        ) = self._saved

    def _seed(self, conn, title: str, questions: list[str]) -> dict[str, int]:
        row = conn.execute(
            "SELECT id FROM module WHERE parent_id IS NULL LIMIT 1"
        ).fetchone()
        group_id = (
            row["id"]
            if row is not None
            else conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, 'G', 'G')"
            ).lastrowid
        )
        feed_id = conn.execute(
            "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
            "VALUES(?, 'F', 0, 60, ?)",
            (f"manual://group/{group_id}/{title}", group_id),
        ).lastrowid
        post_id = conn.execute(
            "INSERT INTO post(guid, feed_id, title, fetched_at) VALUES(?, ?, ?, ?)",
            (title, feed_id, title, TS),
        ).lastrowid
        kps = {}
        for seq, question in enumerate(questions, 1):
            kp_id = conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?)",
                (question, question, group_id, TS, TS),
            ).lastrowid
            conn.execute(
                "INSERT INTO mention(post_id, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, ?, ?, ?, 'attached', ?)",
                (post_id, seq, question, kp_id, TS),
            )
            kps[question] = kp_id
        return kps

    def test_flags_only_pairs_sharing_a_post(self):
        with closing(db.connect()) as conn, conn:
            same = self._seed(conn, "同一篇", ["左侧", "右侧"])
            other = self._seed(conn, "另一篇", ["右外"])
            conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.85, ?)",
                (same["左侧"], same["右侧"], "2026-11-26T00:00:01+00:00"),
            )
            conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.85, ?)",
                (same["左侧"], other["右外"], "2026-11-26T00:00:02+00:00"),
            )

        data = review.list_candidates("pending", 1, 10)
        flags = {
            (item["left_kp_id"], item["right_kp_id"]): item["same_post"]
            for item in data["items"]
        }
        self.assertEqual(flags[(same["左侧"], same["右侧"])], 1)
        self.assertEqual(flags[(same["左侧"], other["右外"])], 0)

    def test_orders_candidates_by_score_desc_then_recent(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "面经A", ["问题1", "问题2", "问题3", "问题4"])
            conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.72, ?)",
                (kps["问题1"], kps["问题2"], "2026-11-26T00:00:03+00:00"),
            )
            conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.91, ?)",
                (kps["问题1"], kps["问题3"], "2026-11-26T00:00:01+00:00"),
            )
            conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.91, ?)",
                (kps["问题2"], kps["问题4"], "2026-11-26T00:00:02+00:00"),
            )

        data = review.list_candidates("pending", 1, 10)
        ordered = [(item["score"], item["created_at"]) for item in data["items"]]
        self.assertEqual(
            ordered,
            [
                (0.91, "2026-11-26T00:00:02+00:00"),
                (0.91, "2026-11-26T00:00:01+00:00"),
                (0.72, "2026-11-26T00:00:03+00:00"),
            ],
        )

    def test_candidate_search_requires_all_terms_across_both_sides(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "面经C", ["梯度下降 学习率", "梯度爆炸"])
            conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.8, ?)",
                (kps["梯度下降 学习率"], kps["梯度爆炸"], "2026-12-15T00:00:00+00:00"),
            )

        self.assertEqual(review.list_candidates("pending", 1, 10, "梯度")["total"], 1)
        # 两个词分别落在左侧与右侧正面，仍算命中
        self.assertEqual(review.list_candidates("pending", 1, 10, "学习率 爆炸")["total"], 1)
        self.assertEqual(review.list_candidates("pending", 1, 10, "学习率 不存在")["total"], 0)

    def test_candidate_group_filter_uses_top_level_group_of_either_side(self):
        with closing(db.connect()) as conn, conn:
            g1 = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, 'G1', 'G1')"
            ).lastrowid
            sub = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(?, 'Sub', 'G1/Sub')",
                (g1,),
            ).lastrowid
            g2 = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, 'G2', 'G2')"
            ).lastrowid

            def card(front, module_id, group_id):
                return conn.execute(
                    "INSERT INTO knowledge_point"
                    "(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?)",
                    (front, front, module_id, group_id, TS, TS),
                ).lastrowid

            a1 = card("G1子模块卡", sub, g1)
            a2 = card("G1顶卡", g1, g1)
            b1 = card("G2卡1", g2, g2)
            b2 = card("G2卡2", g2, g2)
            u1 = card("未分组卡1", None, None)
            u2 = card("未分组卡2", None, None)
            for left, right, score in (
                (a1, a2, 0.95),
                (b1, b2, 0.93),
                (a1, b1, 0.91),
                (u1, u2, 0.89),
            ):
                conn.execute(
                    "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                    "VALUES(?, ?, ?, ?)",
                    (left, right, score, TS),
                )

        def pairs(**kwargs):
            data = review.list_candidates("pending", 1, 10, **kwargs)
            return data["total"], {
                (item["left_kp_id"], item["right_kp_id"]) for item in data["items"]
            }

        self.assertEqual(pairs()[0], 4)
        # 子模块卡片按所属顶层组过滤；跨组候选在任一侧所属组下都可见
        self.assertEqual(pairs(group_id=g1), (2, {(a1, a2), (a1, b1)}))
        self.assertEqual(pairs(group_id=g2), (2, {(b1, b2), (a1, b1)}))
        self.assertEqual(pairs(group_id=999999), (0, set()))

    def test_attaches_left_and_right_sources_when_mention_is_null(self):
        with closing(db.connect()) as conn, conn:
            left = self._seed(conn, "左面经", ["左卡"])
            right = self._seed(conn, "右面经", ["右卡"])
            left_mention = conn.execute(
                "SELECT id, post_id FROM mention WHERE kp_id = ?",
                (left["左卡"],),
            ).fetchone()
            right_mention = conn.execute(
                "SELECT id, post_id FROM mention WHERE kp_id = ?",
                (right["右卡"],),
            ).fetchone()
            conn.execute(
                "INSERT INTO dup_candidate"
                "(left_kp_id, right_kp_id, mention_id, score, reason, created_at) "
                "VALUES(?, ?, NULL, 0.87, ?, ?)",
                (
                    left["左卡"],
                    right["右卡"],
                    "相似度 0.87（未 AI 复核）",
                    TS,
                ),
            )

        data = review.list_candidates("pending", 1, 10)
        self.assertEqual(len(data["items"]), 1)
        item = data["items"][0]
        self.assertEqual(
            item["left_sources"],
            [
                {
                    "post_id": left_mention["post_id"],
                    "post_title": "左面经",
                    "mention_id": left_mention["id"],
                }
            ],
        )
        self.assertEqual(
            item["right_sources"],
            [
                {
                    "post_id": right_mention["post_id"],
                    "post_title": "右面经",
                    "mention_id": right_mention["id"],
                }
            ],
        )

    def test_verify_scan_requires_chat_model_upfront(self):
        settings = {
            "ai_base_url": "https://example.com/v1",
            "ai_api_key": "k",
            "ai_chat_model": "",
            "ai_embedding_model": "text-embedding",
            "ai_embedding_base_url": "",
            "ai_embedding_api_key": "",
            "ai_embedding_dim": 4,
            "dup_high_threshold": 0.9,
            "dup_low_threshold": 0.75,
            "dup_vector_threshold": 0.85,
        }
        with self.assertRaises(review.ReviewError) as ctx:
            review.scan(settings, mode="verify")
        self.assertIn("Chat", str(ctx.exception))

    def test_vector_scan_matches_within_group_and_alias_without_cross_group_eviction(self):
        import math

        dim = 64

        def pack(vec):
            return struct.pack(f"{dim}f", *vec)

        def basis(idx, primary=0.0):
            vec = [0.0] * dim
            if primary:
                vec[0] = primary
                vec[idx] = math.sqrt(1.0 - primary * primary)
            else:
                vec[idx] = 1.0
            return vec

        with closing(db.connect()) as conn, conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS kp_embedding "
                "(kp_id INTEGER PRIMARY KEY REFERENCES knowledge_point(id) ON DELETE CASCADE, "
                "dim INTEGER NOT NULL, vector BLOB NOT NULL)"
            )
            g1 = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, 'G1', 'G1')"
            ).lastrowid
            g2 = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, 'G2', 'G2')"
            ).lastrowid

            # G1: k1-k2 相似度 0.96；k3 与指向 k1 的别名相似
            k1 = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('G1卡A', 'G1卡A', ?, ?, ?)",
                (g1, TS, TS),
            ).lastrowid
            k2 = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('G1卡B', 'G1卡B', ?, ?, ?)",
                (g1, TS, TS),
            ).lastrowid
            k3 = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('G1卡C', 'G1卡C', ?, ?, ?)",
                (g1, TS, TS),
            ).lastrowid
            conn.execute(
                "INSERT INTO kp_embedding(kp_id, dim, vector) VALUES(?, ?, ?)",
                (k1, dim, pack(basis(0))),
            )
            conn.execute(
                "INSERT INTO kp_embedding_meta(kp_id, front_norm) VALUES(?, ?)",
                (k1, "G1卡A"),
            )
            conn.execute(
                "INSERT INTO kp_embedding(kp_id, dim, vector) VALUES(?, ?, ?)",
                (k2, dim, pack(basis(1, primary=0.96))),
            )
            conn.execute(
                "INSERT INTO kp_embedding_meta(kp_id, front_norm) VALUES(?, ?)",
                (k2, "G1卡B"),
            )
            conn.execute(
                "INSERT INTO kp_embedding(kp_id, dim, vector) VALUES(?, ?, ?)",
                (k3, dim, pack(basis(63))),
            )
            conn.execute(
                "INSERT INTO kp_embedding_meta(kp_id, front_norm) VALUES(?, ?)",
                (k3, "G1卡C"),
            )
            conn.execute(
                "INSERT INTO kp_merge_edge(source_kp_id, survivor_kp_id, action_id, created_at) "
                "VALUES(9999, ?, 1, ?)",
                (k1, TS),
            )
            alias_vec = [0.0] * dim
            alias_vec[63] = 0.99
            alias_vec[62] = math.sqrt(1.0 - 0.99 * 0.99)
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, embed_dim, embedding, created_at) "
                "VALUES(9999, 'G1别名源', 'G1别名源', ?, ?, ?, ?)",
                (g1, dim, pack(alias_vec), TS),
            )

            # G2: 60 张卡，每张与 k1 相似度 0.97（> 0.96），彼此间相似度 0.9409（< 0.96）
            # 若跨组做 Top-50 检索会把 k2 挤出 Top-50；按组内扫描则 (k1, k2) 必然命中
            for idx in range(60):
                kid = conn.execute(
                    "INSERT INTO knowledge_point(front_md, front_norm, group_id, created_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?)",
                    (f"G2卡{idx}", f"G2卡{idx}", g2, TS, TS),
                ).lastrowid
                conn.execute(
                    "INSERT INTO kp_embedding(kp_id, dim, vector) VALUES(?, ?, ?)",
                    (kid, dim, pack(basis(idx + 2, primary=0.97))),
                )
                conn.execute(
                    "INSERT INTO kp_embedding_meta(kp_id, front_norm) VALUES(?, ?)",
                    (kid, f"G2卡{idx}"),
                )

        settings = {
            "ai_base_url": "https://example.com/v1",
            "ai_api_key": "k",
            "ai_chat_model": "gpt",
            "ai_embedding_model": "text-embedding",
            "ai_embedding_base_url": "",
            "ai_embedding_api_key": "",
            "ai_embedding_dim": dim,
            "dup_high_threshold": 0.9,
            "dup_low_threshold": 0.75,
            "dup_vector_threshold": 0.85,
        }
        report = review.scan(settings, mode="vector")
        self.assertEqual(report["candidates"], 60)
        self.assertEqual(report["alias_candidates"], 1)
        self.assertGreater(report["truncated"], 0)

        with closing(db.connect()) as conn:
            g1_pairs = {
                (r["left_kp_id"], r["right_kp_id"], r["reason"])
                for r in conn.execute(
                    "SELECT left_kp_id, right_kp_id, reason FROM dup_candidate "
                    "WHERE left_kp_id IN (?, ?, ?) OR right_kp_id IN (?, ?, ?)",
                    (k1, k2, k3, k1, k2, k3),
                )
            }
        self.assertTrue(any(left == k1 and right == k2 for left, right, _ in g1_pairs))
        self.assertTrue(
            any(left == k1 and right == k3 and "G1别名源" in reason for left, right, reason in g1_pairs)
        )
        for left, right, _ in g1_pairs:
            self.assertIn(left, {k1, k2, k3})
            self.assertIn(right, {k1, k2, k3})

    def test_python_fallback_matches_numpy_scan(self):
        saved_np = review.np
        review.np = None
        try:
            self.test_vector_scan_matches_within_group_and_alias_without_cross_group_eviction()
        finally:
            review.np = saved_np

    def test_merge_concatenates_backs_by_default(self):
        cand_id, kps = self._seed_back_pair()
        review.resolve_candidate(cand_id, "merge", keep_side="left")
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT back_md FROM knowledge_point WHERE id = ?", (kps["左卡"],)
            ).fetchone()
        self.assertEqual(row["back_md"], "左侧答案\n\n---\n\n右侧答案")

    def test_merge_keeps_back_of_chosen_side_only(self):
        cand_id, kps = self._seed_back_pair()
        review.resolve_candidate(cand_id, "merge", keep_side="left", back_mode="right")
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT back_md FROM knowledge_point WHERE id = ?", (kps["左卡"],)
            ).fetchone()
            discarded = conn.execute(
                "SELECT 1 FROM knowledge_point WHERE id = ?", (kps["右卡"],)
            ).fetchone()
        self.assertEqual(row["back_md"], "右侧答案")
        self.assertIsNone(discarded)

    def test_merge_deduplicates_sentence_shared_by_both_cards(self):
        cand_id, kps = self._seed_back_pair()
        with closing(db.connect()) as conn, conn:
            original = conn.execute(
                "SELECT post_id, seq, raw_text FROM mention WHERE kp_id = ?",
                (kps["右卡"],),
            ).fetchone()
            conn.execute(
                "INSERT INTO mention(post_id, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, ?, ?, ?, 'attached', ?)",
                (
                    original["post_id"],
                    original["seq"],
                    original["raw_text"],
                    kps["左卡"],
                    TS,
                ),
            )

        review.resolve_candidate(cand_id, "merge", keep_side="left")

        with closing(db.connect()) as conn:
            rows = conn.execute(
                "SELECT kp_id FROM mention WHERE post_id = ? AND raw_text = ?",
                (original["post_id"], original["raw_text"]),
            ).fetchall()
        self.assertEqual([row["kp_id"] for row in rows], [kps["左卡"]])

    def test_merge_cards_deduplicates_sentence_shared_by_sources(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "手工合并", ["存活卡", "来源卡"])
            original = conn.execute(
                "SELECT post_id, seq, raw_text FROM mention WHERE kp_id = ?",
                (kps["来源卡"],),
            ).fetchone()
            conn.execute(
                "INSERT INTO mention(post_id, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, ?, ?, ?, 'attached', ?)",
                (
                    original["post_id"],
                    original["seq"],
                    original["raw_text"],
                    kps["存活卡"],
                    TS,
                ),
            )

        review.merge_cards(kps["存活卡"], [kps["来源卡"]])

        with closing(db.connect()) as conn:
            rows = conn.execute(
                "SELECT kp_id FROM mention WHERE post_id = ? AND raw_text = ?",
                (original["post_id"], original["raw_text"]),
            ).fetchall()
        self.assertEqual([row["kp_id"] for row in rows], [kps["存活卡"]])

    def _seed_back_pair(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "背面取舍", ["左卡", "右卡"])
            for question, back in (("左卡", "左侧答案"), ("右卡", "右侧答案")):
                conn.execute(
                    "UPDATE knowledge_point SET back_md = ? WHERE id = ?",
                    (back, kps[question]),
                )
            cand_id = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.9, ?)",
                (kps["左卡"], kps["右卡"], TS),
            ).lastrowid
        return cand_id, kps

    def test_merge_transfers_unique_target_sync_and_reports_unclaimed_notes(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "同步合并", ["保留卡", "被合并卡"])
            survivor_id = kps["保留卡"]
            discarded_id = kps["被合并卡"]
            target2_id = conn.execute(
                "INSERT INTO anki_target(name, base_url, enabled, sort, created_at) "
                "VALUES('副账号', 'http://anki-2:8765/api', 1, 1, ?)",
                (TS,),
            ).lastrowid
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 101)",
                (survivor_id,),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id, last_error) "
                "VALUES(?, ?, NULL, 'pending')",
                (survivor_id, target2_id),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 201)",
                (discarded_id,),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, ?, 202)",
                (discarded_id, target2_id),
            )
            cand_id = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.95, ?)",
                (survivor_id, discarded_id, TS),
            ).lastrowid

        result = review.resolve_candidate(cand_id, "merge", keep_side="left")
        self.assertEqual(len(result["unclaimed_notes"]), 1)
        self.assertEqual(result["unclaimed_notes"][0]["target_id"], 1)
        self.assertEqual(result["unclaimed_notes"][0]["note_id"], 201)

        with closing(db.connect()) as conn:
            rows = {
                int(r["target_id"]): r["anki_note_id"]
                for r in conn.execute(
                    "SELECT target_id, anki_note_id FROM anki_sync WHERE kp_id = ?",
                    (survivor_id,),
                )
            }
        self.assertEqual(rows, {1: 101, target2_id: 202})

    def test_resolve_api_deletes_unclaimed_notes_and_undo_clears_deleted_note_id(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "API合并", ["存活", "冗余"])
            survivor_id = kps["存活"]
            discarded_id = kps["冗余"]
            target2_id = conn.execute(
                "INSERT INTO anki_target(name, base_url, enabled, sort, created_at) "
                "VALUES('副账号', 'http://anki-2:8765/api', 1, 1, ?)",
                (TS,),
            ).lastrowid
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 301)",
                (survivor_id,),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 401)",
                (discarded_id,),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, ?, 402)",
                (discarded_id, target2_id),
            )
            cand_id = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.96, ?)",
                (survivor_id, discarded_id, TS),
            ).lastrowid

        deleted_calls: list[tuple[str, list[int]]] = []

        class FakeAnkiClient:
            def __init__(self, base_url, **kwargs):
                self.base_url = base_url

            def call(self, action, timeout=60, **params):
                self.action = action
                deleted_calls.append((self.base_url, list(params["notes"])))
                return None

        with mock.patch("cardmine.anki.service.AnkiClient", FakeAnkiClient):
            res = api_review.resolve_candidate(
                cand_id, api_review.ResolveIn(action="merge", keep_side="left")
            )

        self.assertEqual(res["deleted_notes"], [401])
        self.assertEqual(res["note_delete_errors"], [])
        self.assertEqual(len(deleted_calls), 1)
        self.assertEqual(deleted_calls[0][1], [401])

        review.undo_action(res["action_id"])
        with closing(db.connect()) as conn:
            restored_syncs = {
                int(r["target_id"]): dict(r)
                for r in conn.execute(
                    "SELECT target_id, anki_note_id, force_push FROM anki_sync WHERE kp_id = ?",
                    (discarded_id,),
                )
            }
        self.assertIsNone(restored_syncs[1]["anki_note_id"])
        self.assertEqual(restored_syncs[1]["force_push"], 1)
        self.assertEqual(restored_syncs[target2_id]["anki_note_id"], 402)

    def test_resolve_api_survives_anki_delete_failure(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "离线删除", ["主卡", "旧卡"])
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 501)",
                (kps["主卡"],),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 601)",
                (kps["旧卡"],),
            )
            cand_id = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.96, ?)",
                (kps["主卡"], kps["旧卡"], TS),
            ).lastrowid

        class OfflineAnkiClient:
            def __init__(self, base_url, **kwargs):
                pass

            def call(self, action, timeout=60, **params):
                raise AnkiError("connection refused")

        with mock.patch("cardmine.anki.service.AnkiClient", OfflineAnkiClient):
            res = api_review.resolve_candidate(
                cand_id, api_review.ResolveIn(action="merge", keep_side="left")
            )

        self.assertEqual(res["deleted_notes"], [])
        self.assertEqual(len(res["note_delete_errors"]), 1)
        self.assertIn("601", res["note_delete_errors"][0])

        review.undo_action(res["action_id"])
        with closing(db.connect()) as conn:
            note_id = conn.execute(
                "SELECT anki_note_id FROM anki_sync WHERE kp_id = ? AND target_id = 1",
                (kps["旧卡"],),
            ).fetchone()["anki_note_id"]
        self.assertEqual(note_id, 601)

    def test_apkg_and_markdown_importers_skip_merged_aliases(self):
        with closing(db.connect()) as conn, conn:
            g_id = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, '前端', '前端')"
            ).lastrowid
            owner_id = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                "VALUES('攻击--web前端有哪些常见的攻击方式', '攻击--web前端有哪些常见的攻击方式', ?, ?, ?, ?)",
                (g_id, g_id, TS, TS),
            ).lastrowid
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, module_id, group_id, merge_action_id, created_at) "
                "VALUES(?, 'web前端有哪些常见的攻击方式', 'web前端有哪些常见的攻击方式', ?, ?, 1, ?)",
                (owner_id, g_id, g_id, TS),
            )

        class DummyModel:
            def __init__(self):
                self.fields = ["Front", "Back"]
                self.name = "Basic"

        pkg_file = Path(self.tmp.name) / "empty.apkg"
        import zipfile

        with zipfile.ZipFile(pkg_file, "w"):
            pass
        pkg = Package(
            path=pkg_file,
            workdir=Path(self.tmp.name),
            models={1: DummyModel()},
            decks={1: "前端"},
            notes=[
                Note(id=1, model_id=1, deck="前端", fields=["web前端有哪些常见的攻击方式", "ans"]),
            ],
            media={},
        )
        apkg_report = apkg_importer._import_package(pkg, lambda *_: None)
        self.assertEqual(apkg_report.cards_new, 0)
        self.assertEqual(apkg_report.cards_skipped, 1)

        md_bytes = "## 安全\n\n### web前端有哪些常见的攻击方式\n\n答案\n".encode("utf-8")
        md_report = md_importer.run_markdown_import(
            "notes.md", md_bytes, module_path="前端"
        )
        self.assertEqual(md_report.cards_new, 0)
        self.assertEqual(md_report.cards_skipped, 1)


class ArchivedDuplicateRulesTest(unittest.TestCase):
    DIM = 8

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        data_dir = Path(self.tmp.name)
        self._saved = (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        )
        config.DATA_DIR = data_dir
        config.DB_PATH = data_dir / "cardmine.db"
        config.MEDIA_DIR = data_dir / "media"
        config.BACKUP_DIR = data_dir / "backups"
        self.addCleanup(self._restore_config)
        db.init_db()

    def _restore_config(self):
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        ) = self._saved

    def _vec(self, primary: float, idx: int = 1) -> list[float]:
        import math

        vec = [0.0] * self.DIM
        if idx == 0:
            vec[0] = primary
        else:
            vec[0] = primary
            vec[idx] = math.sqrt(max(0.0, 1.0 - primary * primary))
        return vec

    def _pack(self, vec: list[float]) -> bytes:
        return struct.pack(f"{self.DIM}f", *vec)

    def _settings(self) -> dict:
        return {
            "ai_base_url": "https://example.com/v1",
            "ai_api_key": "k",
            "ai_chat_model": "gpt",
            "ai_embedding_model": "text-embedding",
            "ai_embedding_base_url": "",
            "ai_embedding_api_key": "",
            "ai_embedding_dim": self.DIM,
            "dup_high_threshold": 0.9,
            "dup_low_threshold": 0.75,
            "dup_vector_threshold": 0.85,
        }

    def _seed_env(self):
        with closing(db.connect()) as conn, conn:
            group_id = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, 'Backend', 'Backend')"
            ).lastrowid
            feed_id = conn.execute(
                "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
                "VALUES('manual://backend', 'F', 0, 60, ?)",
                (group_id,),
            ).lastrowid
            post_id = conn.execute(
                "INSERT INTO post(guid, feed_id, title, fetched_at) VALUES('p1', ?, '面经', ?)",
                (feed_id, TS),
            ).lastrowid
        return group_id, post_id

    def _insert_card(
        self, conn, group_id: int, front: str, status: str, vec: list[float]
    ) -> int:
        kp_id = conn.execute(
            "INSERT INTO knowledge_point"
            "(front_md, front_norm, group_id, status, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?)",
            (front, front, group_id, status, TS, TS),
        ).lastrowid
        VectorStore(conn, self.DIM).store(kp_id, vec, front)
        return kp_id

    def _insert_mention(self, conn, post_id: int, seq: int, text: str) -> int:
        return conn.execute(
            "INSERT INTO mention(post_id, seq, raw_text, status, created_at) "
            "VALUES(?, ?, ?, 'pending', ?)",
            (post_id, seq, text, TS),
        ).lastrowid

    def test_scan_excludes_archived_cards_and_aliases(self):
        group_id, _ = self._seed_env()
        with closing(db.connect()) as conn, conn:
            active_a = self._insert_card(conn, group_id, "活跃卡A", "ready", self._vec(1.0, 0))
            active_b = self._insert_card(conn, group_id, "活跃卡B", "draft", self._vec(0.95, 1))
            archived = self._insert_card(conn, group_id, "已归档卡", "archived", self._vec(0.99, 2))
            active_c = self._insert_card(conn, group_id, "活跃卡C", "ready", self._vec(0.0, 7))
            # 通过合并链指向已归档卡的别名不应参与扫描
            conn.execute(
                "INSERT INTO kp_merge_edge(source_kp_id, survivor_kp_id, action_id, created_at) "
                "VALUES(8888, ?, 1, ?)",
                (archived, TS),
            )
            alias_vec = [0.0] * self.DIM
            alias_vec[7] = 1.0
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, embed_dim, embedding, created_at) "
                "VALUES(8888, '归档卡别名', '归档卡别名', ?, ?, ?, ?)",
                (group_id, self.DIM, self._pack(alias_vec), TS),
            )

        for use_numpy in (True, False):
            saved_np = review.np
            if not use_numpy:
                review.np = None
            try:
                with closing(db.connect()) as conn, conn:
                    conn.execute("DELETE FROM dup_candidate")
                report = review.scan(self._settings(), mode="vector")
                self.assertEqual(report["knowledge_points"], 3)
                self.assertEqual(report["candidates"], 1)
                self.assertEqual(report["alias_candidates"], 0)
                with closing(db.connect()) as conn:
                    rows = [
                        (r["left_kp_id"], r["right_kp_id"])
                        for r in conn.execute("SELECT left_kp_id, right_kp_id FROM dup_candidate")
                    ]
                self.assertEqual(rows, [(active_a, active_b)])
                for pair in rows:
                    self.assertNotIn(archived, pair)
                    self.assertNotIn(active_c, pair)
            finally:
                review.np = saved_np

        with closing(db.connect()) as conn, conn:
            conn.execute("DELETE FROM dup_candidate")
        verify_prompts: list[str] = []

        def fake_chat_json(system, user, **kwargs):
            verify_prompts.append(user)
            return {"same": True, "reason": "同题"}

        with mock.patch("cardmine.ai.AIClient.chat_json", side_effect=fake_chat_json):
            verify_report = review.scan(self._settings(), mode="verify")
        self.assertEqual(verify_report["reviewed"], 1)
        self.assertEqual(verify_report["alias_reviewed"], 0)
        self.assertEqual(verify_report["candidates"], 1)
        self.assertEqual(len(verify_prompts), 1)
        self.assertNotIn("已归档卡", verify_prompts[0])
        self.assertNotIn("归档卡别名", verify_prompts[0])

    def _new_merger(self, conn, with_chat: bool = True) -> tuple[AIClient, Merger]:
        settings = self._settings()
        client = AIClient(
            settings["ai_base_url"] if with_chat else "",
            settings["ai_api_key"] if with_chat else "",
            settings["ai_chat_model"] if with_chat else "",
            settings["ai_embedding_model"],
            settings["ai_base_url"],
            settings["ai_api_key"],
        )
        return client, Merger(conn, client, settings)

    def test_collect_resolve_keeps_archived_silent_anchor(self):
        group_id, post_id = self._seed_env()
        with closing(db.connect()) as conn, conn:
            archived_id = self._insert_card(
                conn, group_id, "已归档问题", "archived", self._vec(1.0, 0)
            )
            alias_vec = [0.90] + [0.0] * 5 + [(1.0 - 0.90 * 0.90) ** 0.5] + [0.0] * (self.DIM - 7)
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, embed_dim, embedding, created_at) "
                "VALUES(?, '已归档精确别名', '已归档精确别名', ?, ?, ?, ?)",
                (archived_id, group_id, self.DIM, self._pack(alias_vec), TS),
            )
            client, merger = self._new_merger(conn, with_chat=True)

            m1 = self._insert_mention(conn, post_id, 1, "已归档问题")
            self.assertEqual(
                merger.resolve("已归档问题", None, m1, group_id),
                ("attached", archived_id),
            )
            m2 = self._insert_mention(conn, post_id, 2, "已归档精确别名")
            self.assertEqual(
                merger.resolve("已归档精确别名", None, m2, group_id),
                ("attached", archived_id),
            )

            with (
                mock.patch.object(client, "embed", return_value=[self._vec(0.96, 2)]),
                mock.patch.object(
                    client,
                    "chat_json",
                    return_value={"same": True, "reason": "同一问题"},
                ),
            ):
                m3 = self._insert_mention(conn, post_id, 3, "换个问法的归档问题")
                self.assertEqual(
                    merger.resolve("换个问法的归档问题", None, m3, group_id),
                    ("attached", archived_id),
                )

            alias_high = [0.88] + [0.0] * 5 + [(1.0 - 0.88 * 0.88) ** 0.5] + [0.0] * (self.DIM - 7)
            with (
                mock.patch.object(client, "embed", return_value=[alias_high]),
                mock.patch.object(
                    client,
                    "chat_json",
                    return_value={"same": True, "reason": "别名同题"},
                ),
            ):
                m4 = self._insert_mention(conn, post_id, 4, "高分命中归档卡别名")
                self.assertEqual(
                    merger.resolve("高分命中归档卡别名", None, m4, group_id),
                    ("attached", archived_id),
                )

            cands = conn.execute("SELECT COUNT(*) AS value FROM dup_candidate").fetchone()["value"]
            self.assertEqual(cands, 0)

    def test_collect_resolve_skips_archived_and_falls_back_to_active(self):
        group_id, post_id = self._seed_env()
        with closing(db.connect()) as conn, conn:
            archived_id = self._insert_card(
                conn, group_id, "已归档高分卡", "archived", self._vec(1.0, 0)
            )
            active_id = self._insert_card(
                conn, group_id, "活跃备选卡", "ready", self._vec(0.8, 1)
            )
            client, merger = self._new_merger(conn, with_chat=True)

            # 高分同时命中归档卡(0.95)与活跃卡(0.947)，AI 判否后跳过归档卡，落入活跃卡生成候选
            with (
                mock.patch.object(client, "embed", return_value=[self._vec(0.95, 1)]),
                mock.patch.object(
                    client,
                    "chat_json",
                    return_value={"same": False, "reason": "不是同一题"},
                ),
            ):
                m1 = self._insert_mention(conn, post_id, 1, "高分判否转活跃")
                action, new_id = merger.resolve("高分判否转活跃", None, m1, group_id)
            self.assertEqual(action, "candidate")
            cand = conn.execute(
                "SELECT left_kp_id, right_kp_id FROM dup_candidate WHERE right_kp_id = ?",
                (new_id,),
            ).fetchone()
            self.assertEqual((cand["left_kp_id"], cand["right_kp_id"]), (active_id, new_id))

            # 中分段同时命中归档卡(0.88)与活跃卡(0.88*0.9=0.792)，跳过归档卡只与活跃卡建候选
            drop_vectors(conn, new_id)
            conn.execute("DELETE FROM knowledge_point WHERE id = ?", (new_id,))
            drop_vectors(conn, active_id)
            VectorStore(conn, self.DIM).store(active_id, self._vec(0.9, 2), "活跃备选卡")
            with (
                mock.patch.object(client, "embed", return_value=[self._vec(0.88, 3)]),
                mock.patch.object(
                    client,
                    "chat_json",
                    side_effect=AssertionError("中分段不应调用 chat_json"),
                ),
            ):
                m2 = self._insert_mention(conn, post_id, 2, "中分优先跳过归档")
                action2, new2 = merger.resolve("中分优先跳过归档", None, m2, group_id)
            self.assertEqual(action2, "candidate")
            cand2 = conn.execute(
                "SELECT left_kp_id, right_kp_id FROM dup_candidate WHERE right_kp_id = ?",
                (new2,),
            ).fetchone()
            self.assertEqual((cand2["left_kp_id"], cand2["right_kp_id"]), (active_id, new2))

            archived_cands = conn.execute(
                "SELECT COUNT(*) AS value FROM dup_candidate "
                "WHERE left_kp_id = ? OR right_kp_id = ?",
                (archived_id, archived_id),
            ).fetchone()["value"]
            self.assertEqual(archived_cands, 0)

    def test_collect_resolve_never_creates_candidate_when_only_archived_matches(self):
        group_id, post_id = self._seed_env()
        with closing(db.connect()) as conn, conn:
            archived_id = self._insert_card(
                conn, group_id, "唯一归档卡", "archived", self._vec(1.0, 0)
            )
            alias_vec = [0.90] + [0.0] * 5 + [(1.0 - 0.90 * 0.90) ** 0.5] + [0.0] * (self.DIM - 7)
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, embed_dim, embedding, created_at) "
                "VALUES(?, '唯一归档别名', '唯一归档别名', ?, ?, ?, ?)",
                (archived_id, group_id, self.DIM, self._pack(alias_vec), TS),
            )
            client, merger = self._new_merger(conn, with_chat=True)

            # 1. 中分段只命中归档卡
            with mock.patch.object(client, "embed", return_value=[self._vec(0.84, 3)]):
                m1 = self._insert_mention(conn, post_id, 1, "中分段归档未进队列")
                action1, new1 = merger.resolve("中分段归档未进队列", None, m1, group_id)
            self.assertEqual(action1, "created")
            drop_vectors(conn, new1)
            conn.execute("DELETE FROM knowledge_point WHERE id = ?", (new1,))

            # 2. 高分命中归档卡但 AI 报错
            with (
                mock.patch.object(client, "embed", return_value=[self._vec(0.92, 4)]),
                mock.patch.object(client, "chat_json", side_effect=AIError("timeout")),
            ):
                m2 = self._insert_mention(conn, post_id, 2, "高分AI报错归档未进队列")
                action2, new2 = merger.resolve(
                    "高分AI报错归档未进队列", None, m2, group_id
                )
            self.assertEqual(action2, "created")
            drop_vectors(conn, new2)
            conn.execute("DELETE FROM knowledge_point WHERE id = ?", (new2,))

            # 3. 高分命中归档卡但未配置 Chat 模型
            no_chat_client, no_chat_merger = self._new_merger(conn, with_chat=False)
            with mock.patch.object(
                no_chat_client, "embed", return_value=[self._vec(0.92, 5)]
            ):
                m3 = self._insert_mention(conn, post_id, 3, "未配Chat高分归档未进队列")
                action3, new3 = no_chat_merger.resolve(
                    "未配Chat高分归档未进队列", None, m3, group_id
                )
            self.assertEqual(action3, "created")
            drop_vectors(conn, new3)
            conn.execute("DELETE FROM knowledge_point WHERE id = ?", (new3,))

            # 4. 别名高分命中归档卡但 AI 判否
            alias_query = [0.0] * self.DIM
            alias_query[6] = 0.95
            alias_query[7] = 0.3122498999
            with (
                mock.patch.object(client, "embed", return_value=[alias_query]),
                mock.patch.object(
                    client,
                    "chat_json",
                    return_value={"same": False, "reason": "别名判否"},
                ),
            ):
                m4 = self._insert_mention(conn, post_id, 4, "别名判否归档未进队列")
                action4, new4 = merger.resolve(
                    "别名判否归档未进队列", None, m4, group_id
                )
            self.assertEqual(action4, "created")

            cands = conn.execute("SELECT COUNT(*) AS value FROM dup_candidate").fetchone()["value"]
            self.assertEqual(cands, 0)
            self.assertIsNotNone(new4)


class DataHygieneFixesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        data_dir = Path(self.tmp.name)
        self._saved = (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        )
        config.DATA_DIR = data_dir
        config.DB_PATH = data_dir / "cardmine.db"
        config.MEDIA_DIR = data_dir / "media"
        config.BACKUP_DIR = data_dir / "backups"
        self.addCleanup(self._restore_config)
        db.init_db()

    def _restore_config(self):
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        ) = self._saved

    def _seed_group_and_post(self, conn, name: str = "Backend") -> tuple[int, int]:
        gid = conn.execute(
            "INSERT INTO module(parent_id, name, path) VALUES(NULL, ?, ?)",
            (name, name),
        ).lastrowid
        fid = conn.execute(
            "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
            "VALUES(?, ?, 0, 60, ?)",
            (f"manual://{name}", name, gid),
        ).lastrowid
        pid = conn.execute(
            "INSERT INTO post(guid, feed_id, title, fetched_at) VALUES(?, ?, ?, ?)",
            (f"p-{name}", fid, name, TS),
        ).lastrowid
        return gid, pid

    def test_merge_keep_right_and_cascade_update_pending_mentions_and_undo(self):
        with closing(db.connect()) as conn, conn:
            gid, pid = self._seed_group_and_post(conn)
            k_left = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('左卡', '左卡', ?, ?, ?)",
                (gid, TS, TS),
            ).lastrowid
            k_right = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('右卡', '右卡', ?, ?, ?)",
                (gid, TS, TS),
            ).lastrowid
            k_third = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('第三卡', '第三卡', ?, ?, ?)",
                (gid, TS, TS),
            ).lastrowid
            m_right = conn.execute(
                "INSERT INTO mention(post_id, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 1, '右卡', ?, 'pending', ?)",
                (pid, k_right, TS),
            ).lastrowid
            m_third = conn.execute(
                "INSERT INTO mention(post_id, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 2, '第三卡', ?, 'pending', ?)",
                (pid, k_third, TS),
            ).lastrowid
            cand1 = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, mention_id, score, created_at) "
                "VALUES(?, ?, ?, 0.91, ?)",
                (k_left, k_right, m_right, TS),
            ).lastrowid
            conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, mention_id, score, created_at) "
                "VALUES(?, ?, ?, 0.88, ?)",
                (k_left, k_third, m_third, TS),
            )

        res = review.resolve_candidate(cand1, "merge", keep_side="right")
        with closing(db.connect()) as conn:
            st_right = conn.execute(
                "SELECT status FROM mention WHERE id = ?", (m_right,)
            ).fetchone()["status"]
            st_third = conn.execute(
                "SELECT status FROM mention WHERE id = ?", (m_third,)
            ).fetchone()["status"]
        self.assertEqual(st_right, "attached")
        self.assertEqual(st_third, "attached")

        review.undo_action(res["action_id"])
        with closing(db.connect()) as conn:
            st_right_after = conn.execute(
                "SELECT status FROM mention WHERE id = ?", (m_right,)
            ).fetchone()["status"]
            cand_st = conn.execute(
                "SELECT status FROM dup_candidate WHERE id = ?", (cand1,)
            ).fetchone()["status"]
        self.assertEqual(st_right_after, "pending")
        self.assertEqual(cand_st, "pending")

    def test_alias_chain_backfill_group_move_and_front_rename(self):
        with closing(db.connect()) as conn, conn:
            g1, _ = self._seed_group_and_post(conn, "G1")
            g2, _ = self._seed_group_and_post(conn, "G2")
            sub_g2 = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(?, 'Sub', 'G2/Sub')",
                (g2,),
            ).lastrowid
            ka = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                "VALUES('问题A', '问题a', ?, ?, ?, ?)",
                (g1, g1, TS, TS),
            ).lastrowid
            kb = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                "VALUES('问题B', '问题b', ?, ?, ?, ?)",
                (g1, g1, TS, TS),
            ).lastrowid
            kc = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                "VALUES('问题C', '问题c', ?, ?, ?, ?)",
                (g1, g1, TS, TS),
            ).lastrowid
            # G2 已有同问法别名，验证跨组迁移时冲突清理不会触发唯一约束异常
            other_g2 = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                "VALUES('G2主卡', 'g2主卡', ?, ?, ?, ?)",
                (g2, g2, TS, TS),
            ).lastrowid
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, module_id, group_id, created_at) "
                "VALUES(?, '问题B', '问题b', ?, ?, ?)",
                (other_g2, g2, g2, TS),
            )

        review.merge_cards(kb, [ka])
        review.merge_cards(kc, [kb])

        with closing(db.connect()) as conn:
            aliases.backfill_history(conn)
            null_count = conn.execute(
                "SELECT COUNT(*) FROM kp_alias WHERE group_id IS NULL"
            ).fetchone()[0]
            self.assertEqual(null_count, 0)

        api_cards.update_card(kc, api_cards.CardUpdate(module_id=sub_g2))
        with closing(db.connect()) as conn:
            rows = conn.execute(
                "SELECT id, owner_kp_id, front_norm, group_id FROM kp_alias ORDER BY id"
            ).fetchall()
            self.assertTrue(all(r["group_id"] == g2 for r in rows))
            alias_a = [r for r in rows if r["front_norm"] == "问题a"]
            self.assertEqual(len(alias_a), 1)
            self.assertEqual(aliases.resolve_owner(conn, alias_a[0]["owner_kp_id"]), kc)

        api_cards.update_card(kc, api_cards.CardUpdate(front_md="问题A"))
        with closing(db.connect()) as conn:
            self_dup = conn.execute(
                "SELECT COUNT(*) FROM kp_alias WHERE front_norm = '问题a' AND owner_kp_id IN (?, ?, ?)",
                (ka, kb, kc),
            ).fetchone()[0]
            self.assertEqual(self_dup, 0)

    def test_migration_019_to_021_repairs_legacy_data_and_drops_mention_columns(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as mig_tmp:
            old_db = Path(mig_tmp) / "v18.db"
            saved_db = config.DB_PATH
            config.DB_PATH = old_db
            try:
                conn = sqlite3.connect(old_db)
                conn.row_factory = sqlite3.Row
                for path in sorted(db.MIGRATIONS_DIR.glob("*.sql")):
                    version = int(path.name.split("_", 1)[0])
                    if version <= 18:
                        conn.executescript(
                            f"BEGIN;\n{path.read_text(encoding='utf-8')}\n"
                            f"PRAGMA user_version = {version};\nCOMMIT;"
                        )
                g1, pid = self._seed_group_and_post(conn, "后端")
                k1 = conn.execute(
                    "INSERT INTO knowledge_point(front_md, front_norm, group_id, created_at, updated_at) "
                    "VALUES('主问题', '主问题', ?, ?, ?)",
                    (g1, TS, TS),
                ).lastrowid
                conn.execute(
                    "INSERT INTO kp_merge_edge(source_kp_id, survivor_kp_id, action_id, created_at) "
                    "VALUES(9001, ?, 1, ?)",
                    (k1, TS),
                )
                k2 = conn.execute(
                    "INSERT INTO knowledge_point(front_md, front_norm, group_id, created_at, updated_at) "
                    "VALUES('副问题', '副问题', ?, ?, ?)",
                    (g1, TS, TS),
                ).lastrowid
                # 5) source 卡片仍存在的过期合并链（id 被复用）-> 应清理
                conn.execute(
                    "INSERT INTO kp_merge_edge(source_kp_id, survivor_kp_id, action_id, created_at) "
                    "VALUES(?, ?, 2, ?)",
                    (k2, k1, TS),
                )
                # 1) 唯一直系但 group_id=NULL 的多级合并别名 -> 应修补回 g1
                conn.execute(
                    "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, created_at) "
                    "VALUES(9001, '历史别名1', '历史别名1', NULL, ?)",
                    (TS,),
                )
                # 2) 与 g1 已有别名重复的 group_id=NULL 脏行 -> 应删除重复行保留正式行
                conn.execute(
                    "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, created_at) "
                    "VALUES(?, '重复别名', '重复别名', ?, ?)",
                    (k1, g1, TS),
                )
                conn.execute(
                    "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, created_at) "
                    "VALUES(9001, '重复别名', '重复别名', NULL, ?)",
                    (TS,),
                )
                # 3) 自冲突别名 & 断链别名 -> 均应清理
                conn.execute(
                    "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, created_at) "
                    "VALUES(?, '主问题', '主问题', ?, ?)",
                    (k1, g1, TS),
                )
                conn.execute(
                    "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, created_at) "
                    "VALUES(99999, '断链别名', '断链别名', NULL, ?)",
                    (TS,),
                )
                # 4) 无待确认候选的孤立 pending 提及 -> 应收敛为 attached
                m_stuck = conn.execute(
                    "INSERT INTO mention(post_id, seq, raw_text, topic, subtype, section, kp_id, status, created_at) "
                    "VALUES(?, 1, '主问题', 'tech', NULL, '一面', ?, 'pending', ?)",
                    (pid, k1, TS),
                ).lastrowid
                conn.commit()
                conn.close()

                db.init_db()
                with closing(db.connect()) as upgraded:
                    self.assertGreaterEqual(upgraded.execute("PRAGMA user_version").fetchone()[0], 21)
                    self.assertIsNone(
                        upgraded.execute(
                            "SELECT 1 FROM kp_merge_edge WHERE source_kp_id = ?", (k2,)
                        ).fetchone(),
                        "source 卡片仍存在的过期合并链应被清理",
                    )
                    self.assertIsNotNone(
                        upgraded.execute(
                            "SELECT 1 FROM kp_merge_edge WHERE source_kp_id = 9001"
                        ).fetchone(),
                        "已删除卡片的合并链应保留",
                    )
                    cols = {
                        row[1]
                        for row in upgraded.execute("PRAGMA table_info(mention)").fetchall()
                    }
                    self.assertFalse({"section", "topic", "subtype"} & cols)
                    all_aliases = [
                        dict(r)
                        for r in upgraded.execute(
                            "SELECT front_norm, group_id FROM kp_alias ORDER BY id"
                        )
                    ]
                    self.assertEqual(
                        all_aliases,
                        [
                            {"front_norm": "历史别名1", "group_id": g1},
                            {"front_norm": "重复别名", "group_id": g1},
                        ],
                    )
                    self.assertEqual(
                        upgraded.execute("SELECT status FROM mention WHERE id = ?", (m_stuck,)).fetchone()[
                            "status"
                        ],
                        "attached",
                    )
            finally:
                config.DB_PATH = saved_db

    def test_undo_restores_legacy_mention_snapshot_ignoring_dropped_columns(self):
        with closing(db.connect()) as conn, conn:
            gid, pid = self._seed_group_and_post(conn, "后端")
            kp_id = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('保留卡', '保留卡', ?, ?, ?)",
                (gid, TS, TS),
            ).lastrowid
            snapshot = {
                "id": 777,
                "post_id": pid,
                "unit_no": 0,
                "seq": 1,
                "raw_text": "历史提及",
                "context_md": None,
                "section": "一面",
                "topic": "tech",
                "subtype": None,
                "kp_id": kp_id,
                "status": "attached",
                "created_at": TS,
            }
            review._restore(conn, "mention", snapshot, "id")
            row = conn.execute(
                "SELECT raw_text, kp_id, status FROM mention WHERE id = 777"
            ).fetchone()
        self.assertEqual(dict(row), {"raw_text": "历史提及", "kp_id": kp_id, "status": "attached"})

    def test_drop_vectors_handles_load_attribute_error_and_prune_vec_orphans(self):
        class FakeSqliteVec:
            @staticmethod
            def load(conn):
                raise AttributeError("no load_extension")

        with closing(db.connect()) as conn, conn:
            gid, _ = self._seed_group_and_post(conn)
            kp1 = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('卡1', '卡1', ?, ?, ?)",
                (gid, TS, TS),
            ).lastrowid
            conn.execute("CREATE TABLE vec_kp(kp_id INTEGER PRIMARY KEY, embedding BLOB)")
            with mock.patch.object(collect_merge, "sqlite_vec", FakeSqliteVec):
                drop_vectors(conn, kp1)
                self.assertEqual(
                    collect_merge.prune_vec_orphans(conn), {"removed": 0, "kept": 0}
                )

        # 用轻量代理连接验证 prune_vec_orphans 的暂存 -> 重建 -> 恢复 -> 清理流程
        class FakeVecConn:
            def __init__(self, inner):
                self._inner = inner
                self.rebuilt_sql = None

            def execute(self, sql, params=()):
                if sql.startswith("DROP TABLE vec_kp"):
                    return self._inner.execute("DROP TABLE vec_kp")
                if sql.startswith("CREATE VIRTUAL TABLE vec_kp USING vec0"):
                    self.rebuilt_sql = sql
                    return self._inner.execute(
                        "CREATE TABLE vec_kp(kp_id INTEGER PRIMARY KEY, embedding BLOB)"
                    )
                return self._inner.execute(sql, params)

            def executemany(self, sql, seq):
                return self._inner.executemany(sql, seq)

            def commit(self):
                return self._inner.commit()

            @property
            def in_transaction(self):
                return self._inner.in_transaction

        class PassSqliteVec:
            @staticmethod
            def load(conn):
                return None

        with closing(db.connect()) as raw_conn:
            raw_conn.execute("DROP TABLE vec_kp")
            raw_conn.execute(
                "CREATE TABLE vec_kp(/* float[4] */ kp_id INTEGER PRIMARY KEY, embedding BLOB)"
            )
            blob = struct.pack("4f", 1.0, 0.0, 0.0, 0.0)
            raw_conn.execute(
                "INSERT INTO vec_kp(kp_id, embedding) VALUES(?, ?), (99999, ?)",
                (kp1, blob, blob),
            )
            raw_conn.commit()
            proxy = FakeVecConn(raw_conn)
            with mock.patch.object(collect_merge, "sqlite_vec", PassSqliteVec):
                res = collect_merge.prune_vec_orphans(proxy)
            self.assertEqual(res, {"removed": 1, "kept": 1})
            self.assertIn("embedding float[4]", proxy.rebuilt_sql)
            self.assertEqual(
                [r[0] for r in raw_conn.execute("SELECT kp_id FROM vec_kp")],
                [kp1],
            )
            self.assertEqual(
                raw_conn.execute("SELECT COUNT(*) FROM kp_embedding").fetchone()[0],
                0,
            )


if __name__ == "__main__":
    unittest.main()
