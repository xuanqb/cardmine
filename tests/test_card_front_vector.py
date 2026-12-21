import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db  # noqa: E402
from cardmine.api.cards import CardUpdate, update_card  # noqa: E402
from cardmine.collect.merge import VectorStore  # noqa: E402

TS = "2026-11-26T00:00:00+00:00"


class FrontVectorTest(unittest.TestCase):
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
        with closing(db.connect()) as conn, conn:
            group_id = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, 'G', 'G')"
            ).lastrowid
            self.kp_id = conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('原正面', '原正面', ?, ?, ?)",
                (group_id, TS, TS),
            ).lastrowid
            VectorStore(conn, 4).store(self.kp_id, [0.1, 0.2, 0.3, 0.4], "原正面")

    def _restore_config(self):
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        ) = self._saved

    def _embedding_rows(self) -> int:
        with closing(db.connect()) as conn:
            store = VectorStore(conn, 4)
            table = "vec_kp" if store.kind == "vec" else "kp_embedding"
            return conn.execute(
                f"SELECT COUNT(*) AS value FROM {table} WHERE kp_id = ?",
                (self.kp_id,),
            ).fetchone()["value"]

    def _meta_rows(self) -> int:
        with closing(db.connect()) as conn:
            return conn.execute(
                "SELECT COUNT(*) AS value FROM kp_embedding_meta WHERE kp_id = ?",
                (self.kp_id,),
            ).fetchone()["value"]

    def test_front_change_drops_vectors(self):
        update_card(self.kp_id, CardUpdate(front_md="新正面"))
        self.assertEqual(self._embedding_rows(), 0)
        self.assertEqual(self._meta_rows(), 0)
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT front_md, front_norm FROM knowledge_point WHERE id = ?",
                (self.kp_id,),
            ).fetchone()
        self.assertEqual(row["front_md"], "新正面")
        self.assertEqual(row["front_norm"], "新正面")

    def test_back_change_keeps_vectors(self):
        update_card(self.kp_id, CardUpdate(back_md="新背面"))
        self.assertEqual(self._embedding_rows(), 1)

    def test_unchanged_front_keeps_vectors(self):
        update_card(self.kp_id, CardUpdate(front_md="原正面 ", back_md="新背面"))
        self.assertEqual(self._embedding_rows(), 1)

    def test_missing_reports_vector_with_other_front(self):
        from cardmine.collect.merge import VectorStore

        with closing(db.connect()) as conn, conn:
            conn.execute(
                "UPDATE kp_embedding_meta SET front_norm = ? WHERE kp_id = ?",
                ("别的正面", self.kp_id),
            )
            ids = [row["id"] for row in VectorStore(conn, 4).missing(10)]
        self.assertIn(self.kp_id, ids)

    def test_missing_skips_vector_with_matching_front(self):
        from cardmine.collect.merge import VectorStore

        with closing(db.connect()) as conn:
            ids = [row["id"] for row in VectorStore(conn, 4).missing(10)]
        self.assertNotIn(self.kp_id, ids)

    def test_front_change_invalidates_pending_candidates(self):
        with closing(db.connect()) as conn, conn:
            group_id = conn.execute(
                "SELECT group_id FROM knowledge_point WHERE id = ?", (self.kp_id,)
            ).fetchone()["group_id"]
            other_id = conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('对照卡', '对照卡', ?, ?, ?)",
                (group_id, TS, TS),
            ).lastrowid
            feed_id = conn.execute(
                "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
                "VALUES('manual://group/test', 'F', 0, 60, ?)",
                (group_id,),
            ).lastrowid
            post_id = conn.execute(
                "INSERT INTO post(guid, feed_id, title, fetched_at) VALUES('g1', ?, 't1', ?)",
                (feed_id, TS),
            ).lastrowid
            mention_id = conn.execute(
                "INSERT INTO mention(post_id, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 1, '原话', ?, 'pending', ?)",
                (post_id, self.kp_id, TS),
            ).lastrowid
            pending_cand = conn.execute(
                "INSERT INTO dup_candidate"
                "(left_kp_id, right_kp_id, mention_id, score, reason, status, created_at) "
                "VALUES(?, ?, ?, 0.9, '待审', 'pending', ?)",
                (self.kp_id, other_id, mention_id, TS),
            ).lastrowid
            kept_cand = conn.execute(
                "INSERT INTO dup_candidate"
                "(left_kp_id, right_kp_id, mention_id, score, reason, status, created_at) "
                "VALUES(?, ?, NULL, 0.88, '已保留', 'kept', ?)",
                (self.kp_id, other_id, TS),
            ).lastrowid

        update_card(self.kp_id, CardUpdate(front_md="改写后的正面"))

        with closing(db.connect()) as conn:
            self.assertIsNone(
                conn.execute("SELECT 1 FROM dup_candidate WHERE id = ?", (pending_cand,)).fetchone()
            )
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM dup_candidate WHERE id = ?", (kept_cand,)).fetchone()
            )
            self.assertEqual(
                conn.execute("SELECT status FROM mention WHERE id = ?", (mention_id,)).fetchone()["status"],
                "attached",
            )

    def test_unchanged_front_keeps_pending_candidates(self):
        with closing(db.connect()) as conn, conn:
            group_id = conn.execute(
                "SELECT group_id FROM knowledge_point WHERE id = ?", (self.kp_id,)
            ).fetchone()["group_id"]
            other_id = conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('对照卡', '对照卡', ?, ?, ?)",
                (group_id, TS, TS),
            ).lastrowid
            pending_cand = conn.execute(
                "INSERT INTO dup_candidate"
                "(left_kp_id, right_kp_id, mention_id, score, reason, status, created_at) "
                "VALUES(?, ?, NULL, 0.9, '待审', 'pending', ?)",
                (self.kp_id, other_id, TS),
            ).lastrowid

        update_card(self.kp_id, CardUpdate(front_md="原正面 ", back_md="新背面"))

        with closing(db.connect()) as conn:
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM dup_candidate WHERE id = ?", (pending_cand,)).fetchone()
            )


if __name__ == "__main__":
    unittest.main()
