import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db, review  # noqa: E402
from cardmine.api import review as api_review  # noqa: E402

TS = "2026-12-23T00:00:00+00:00"


class ReviewBatchKeepSidesTest(unittest.TestCase):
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

    def _make_card(self, conn, group_id: int, front: str, back: str, status: str) -> int:
        return conn.execute(
            "INSERT INTO knowledge_point("
            "group_id, module_id, front_md, front_norm, back_md, status, created_at, updated_at"
            ") VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
            (group_id, group_id, front, front.lower(), back, status, TS, TS),
        ).lastrowid

    def _make_candidate(self, conn, left_id: int, right_id: int) -> int:
        return conn.execute(
            "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, status, created_at) "
            "VALUES(?, ?, 0.9, 'pending', ?)",
            (left_id, right_id, TS),
        ).lastrowid

    def test_batch_respects_per_candidate_keep_sides_and_fallback(self):
        with closing(db.connect()) as conn, conn:
            group_id = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, 'G', 'G')"
            ).lastrowid
            c1_left = self._make_card(conn, group_id, "草稿问法1", "", "draft")
            c1_right = self._make_card(conn, group_id, "已整理1", "答案1", "ready")
            cand1 = self._make_candidate(conn, c1_left, c1_right)

            c2_left = self._make_card(conn, group_id, "已整理2", "答案2", "ready")
            c2_right = self._make_card(conn, group_id, "草稿问法2", "", "draft")
            cand2 = self._make_candidate(conn, c2_left, c2_right)

            c3_left = self._make_card(conn, group_id, "默认左3", "答案3", "ready")
            c3_right = self._make_card(conn, group_id, "默认右3", "", "draft")
            cand3 = self._make_candidate(conn, c3_left, c3_right)

            c4_left = self._make_card(conn, group_id, "非法左4", "答案4", "ready")
            c4_right = self._make_card(conn, group_id, "非法右4", "答案4b", "ready")
            cand4 = self._make_candidate(conn, c4_left, c4_right)

        payload = api_review.BatchIn(
            ids=[cand1, cand2, cand3, cand4],
            action="merge",
            keep_side="left",
            keep_sides={cand1: "right", cand2: "left", cand4: "invalid"},
            delete_unclaimed_notes=False,
        )
        res = api_review.resolve_batch(payload)
        self.assertEqual(res["resolved"], [cand1, cand2, cand3])
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["id"], cand4)
        self.assertIn("不支持的保留方向", res["errors"][0]["error"])

        with closing(db.connect()) as conn:
            remaining = {
                row["id"]
                for row in conn.execute("SELECT id FROM knowledge_point").fetchall()
            }
        self.assertIn(c1_right, remaining)
        self.assertNotIn(c1_left, remaining)
        self.assertIn(c2_left, remaining)
        self.assertNotIn(c2_right, remaining)
        self.assertIn(c3_left, remaining)
        self.assertNotIn(c3_right, remaining)
        self.assertIn(c4_left, remaining)
        self.assertIn(c4_right, remaining)

    def test_resolve_batch_direct_default_compatibility(self):
        with closing(db.connect()) as conn, conn:
            group_id = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, 'G', 'G')"
            ).lastrowid
            left_id = self._make_card(conn, group_id, "左", "A", "draft")
            right_id = self._make_card(conn, group_id, "右", "B", "ready")
            cand = self._make_candidate(conn, left_id, right_id)

        res = review.resolve_batch([cand], "merge", keep_side="left")
        self.assertEqual(res["resolved"], [cand])
        self.assertEqual(res["errors"], [])
        with closing(db.connect()) as conn:
            ids = {r["id"] for r in conn.execute("SELECT id FROM knowledge_point")}
        self.assertEqual(ids, {left_id})


if __name__ == "__main__":
    unittest.main()
