import struct
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db, review  # noqa: E402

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
                "INSERT INTO mention(post_id, seq, raw_text, topic, kp_id, status, created_at) "
                "VALUES(?, ?, ?, 'tech', ?, 'attached', ?)",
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
                    "section": None,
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
                    "section": None,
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
                "INSERT INTO kp_embedding(kp_id, dim, vector) VALUES(?, ?, ?)",
                (k2, dim, pack(basis(1, primary=0.96))),
            )
            conn.execute(
                "INSERT INTO kp_embedding(kp_id, dim, vector) VALUES(?, ?, ?)",
                (k3, dim, pack(basis(63))),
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


if __name__ == "__main__":
    unittest.main()
