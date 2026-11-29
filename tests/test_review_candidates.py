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

    def test_resolves_alias_source_post_and_mention_across_chain_merge(self):
        with closing(db.connect()) as conn, conn:
            first = self._seed(conn, "目标面经", ["Spring事务失效场景"])
            second = self._seed(conn, "另一面经", ["Spring代理与事务"])
            final = self._seed(conn, "第三面经", ["Spring核心问题", "待对比问题"])
            mention_row = conn.execute(
                "SELECT m.id, m.post_id FROM mention m WHERE m.kp_id = ?",
                (first["Spring事务失效场景"],),
            ).fetchone()

        # 第一次合并：second 保留，first 被合并成 alias
        review.merge_cards(
            second["Spring代理与事务"],
            [first["Spring事务失效场景"]],
        )
        # 第二次链式合并：final 保留，second 被合并（first 的 alias 需经 kp_merge_edge 追到 final）
        review.merge_cards(
            final["Spring核心问题"],
            [second["Spring代理与事务"]],
        )

        with closing(db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO dup_candidate"
                "(left_kp_id, right_kp_id, mention_id, score, reason, created_at) "
                "VALUES(?, ?, NULL, 0.90, ?, ?)",
                (
                    final["Spring核心问题"],
                    final["待对比问题"],
                    "相似度 0.90（未 AI 复核；与已合并来源「Spring事务失效场景」相似）",
                    TS,
                ),
            )

        data = review.list_candidates("pending", 1, 10)
        self.assertEqual(len(data["items"]), 1)
        item = data["items"][0]
        self.assertEqual(item["alias_snippet"], "Spring事务失效场景")
        self.assertEqual(item["alias_post_id"], mention_row["post_id"])
        self.assertEqual(item["alias_post_title"], "目标面经")
        self.assertEqual(item["alias_mention_id"], mention_row["id"])

    def test_alias_without_mention_returns_snippet_only(self):
        with closing(db.connect()) as conn, conn:
            seeded = self._seed(conn, "普通面经", ["保留卡", "待对比卡"])
            group_id = conn.execute(
                "SELECT group_id FROM knowledge_point WHERE id = ?",
                (seeded["保留卡"],),
            ).fetchone()["group_id"]
            manual_id = conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, front_norm, group_id, origin, created_at, updated_at) "
                "VALUES('手工来源卡', '手工来源卡', ?, 'manual', ?, ?)",
                (group_id, TS, TS),
            ).lastrowid

        review.merge_cards(seeded["保留卡"], [manual_id])

        with closing(db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO dup_candidate"
                "(left_kp_id, right_kp_id, mention_id, score, reason, created_at) "
                "VALUES(?, ?, NULL, 0.88, ?, ?)",
                (
                    seeded["保留卡"],
                    seeded["待对比卡"],
                    "与已合并来源「手工来源卡」相似度 0.88",
                    TS,
                ),
            )

        data = review.list_candidates("pending", 1, 10)
        item = data["items"][0]
        self.assertEqual(item["alias_snippet"], "手工来源卡")
        self.assertIsNone(item["alias_post_id"])
        self.assertIsNone(item["alias_mention_id"])
        self.assertEqual(len(item["left_sources"]), 1)
        self.assertEqual(item["left_sources"][0]["post_title"], "普通面经")
        self.assertEqual(len(item["right_sources"]), 1)
        self.assertEqual(item["right_sources"][0]["post_title"], "普通面经")


if __name__ == "__main__":
    unittest.main()
