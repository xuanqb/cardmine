import struct
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db, review  # noqa: E402
from cardmine.importer.textfmt import normalize_front  # noqa: E402

TS = "2026-12-04T00:00:00+00:00"


class SplitCardTest(unittest.TestCase):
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

    def _seed(self, front: str, questions: list[str] | None = None) -> dict[str, int]:
        questions = questions or [front]
        with closing(db.connect()) as conn, conn:
            group_id = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, 'G', 'G')"
            ).lastrowid
            feed_id = conn.execute(
                "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
                "VALUES(?, 'F', 0, 60, ?)",
                (f"manual://group/{group_id}", group_id),
            ).lastrowid
            post_id = conn.execute(
                "INSERT INTO post(guid, feed_id, title, fetched_at) VALUES(?, ?, ?, ?)",
                (front, feed_id, front, TS),
            ).lastrowid
            kp_id = conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, back_md, front_norm, group_id, status, origin, "
                " created_at, updated_at) "
                "VALUES(?, '原背面', ?, ?, 'draft', 'crawl', ?, ?)",
                (front, normalize_front(front), group_id, TS, TS),
            ).lastrowid
            for seq, question in enumerate(questions, 1):
                conn.execute(
                    "INSERT INTO mention"
                    "(post_id, seq, raw_text, kp_id, status, created_at) "
                    "VALUES(?, ?, ?, ?, 'attached', ?)",
                    (post_id, seq, question, kp_id, TS),
                )
        return {"group_id": group_id, "post_id": post_id, "kp_id": kp_id}

    def test_split_does_not_inherit_refs_of_reused_card_id(self):
        seed = self._seed("SSE 与 WebSocket 有什么区别？AI 应用为什么选择 SSE 而不是 WebSocket？")
        with closing(db.connect()) as conn, conn:
            dead = conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, front_norm, group_id, status, origin, created_at, updated_at) "
                "VALUES('旧卡', '旧卡', ?, 'draft', 'crawl', ?, ?)",
                (seed["group_id"], TS, TS),
            ).lastrowid
            conn.execute(
                "INSERT INTO kp_merge_edge(source_kp_id, survivor_kp_id, action_id, created_at) "
                "VALUES(?, ?, 1, ?)",
                (dead, seed["kp_id"], TS),
            )
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, created_at) "
                "VALUES(?, '旧卡别名', '旧卡别名', ?, ?)",
                (dead, seed["group_id"], TS),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 4242)",
                (dead,),
            )
            # 删掉当前最大 id，下一次插入会复用这个 rowid
            conn.execute("DELETE FROM knowledge_point WHERE id = ?", (dead,))

        result = review.split_card(
            seed["kp_id"],
            [
                {"front_md": "SSE 与 WebSocket 有什么区别？", "back_md": None},
                {"front_md": "为什么大模型流式输出用 SSE？", "back_md": None},
            ],
            bind_index=0,
        )
        reused = result["created_ids"][0]
        self.assertEqual(reused, dead, "用例前提：拆出的卡片复用了已删除卡片的 rowid")

        with closing(db.connect()) as conn:
            self.assertIsNone(
                conn.execute(
                    "SELECT 1 FROM kp_merge_edge "
                    "WHERE source_kp_id = ? OR survivor_kp_id = ?",
                    (reused, reused),
                ).fetchone(),
                "新卡片不能继承已删除卡片的合并链",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS value FROM kp_alias WHERE owner_kp_id = ?",
                    (reused,),
                ).fetchone()["value"],
                0,
                "新卡片不能继承已删除卡片的别名",
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS value FROM anki_sync WHERE kp_id = ?",
                    (reused,),
                ).fetchone()["value"],
                0,
                "新卡片不能继承已删除卡片的 Anki 同步状态",
            )

    def test_split_creates_children_and_copies_mentions(self):
        seed = self._seed("线程池的工作原理、核心参数及拒绝策略是什么？")
        result = review.split_card(
            seed["kp_id"],
            [
                {"front_md": "线程池的工作流程是什么？", "back_md": None},
                {"front_md": "线程池的核心参数有哪些？", "back_md": ""},
                {"front_md": "线程池的拒绝策略有哪些？"},
            ],
            0,
        )

        self.assertEqual(len(result["created_ids"]), 2)
        self.assertEqual(result["merged_into"], [])

        with closing(db.connect()) as conn:
            original = conn.execute(
                "SELECT * FROM knowledge_point WHERE id = ?", (seed["kp_id"],)
            ).fetchone()
            self.assertEqual(original["front_md"], "线程池的工作流程是什么？")
            self.assertEqual(original["back_md"], "原背面")
            self.assertEqual(original["status"], "draft")

            for kp_id in result["created_ids"]:
                child = conn.execute(
                    "SELECT * FROM knowledge_point WHERE id = ?", (kp_id,)
                ).fetchone()
                self.assertEqual(child["status"], "draft")
                self.assertEqual(child["origin"], "crawl")
                self.assertEqual(child["group_id"], seed["group_id"])
                count = conn.execute(
                    "SELECT COUNT(*) AS value FROM mention WHERE kp_id = ?", (kp_id,)
                ).fetchone()["value"]
                self.assertEqual(count, 1)

            # 同一句话现在同时挂在原卡与两张子卡上
            total = conn.execute(
                "SELECT COUNT(*) AS value FROM mention WHERE post_id = ?",
                (seed["post_id"],),
            ).fetchone()["value"]
            self.assertEqual(total, 3)

    def test_split_rejects_card_with_anki_note(self):
        seed = self._seed("线程池的工作原理、核心参数及拒绝策略是什么？")
        with closing(db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 99)",
                (seed["kp_id"],),
            )

        with self.assertRaises(review.ReviewError) as ctx:
            review.split_card(
                seed["kp_id"],
                [{"front_md": "甲？"}, {"front_md": "乙？"}],
                0,
            )
        self.assertEqual(ctx.exception.status, 409)

    def test_split_merges_into_existing_card(self):
        seed = self._seed("线程池的工作原理、核心参数及拒绝策略是什么？")
        existing_front = "线程池的核心参数应如何设置？"
        with closing(db.connect()) as conn, conn:
            existing_id = conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, front_norm, group_id, status, created_at, updated_at) "
                "VALUES(?, ?, ?, 'ready', ?, ?)",
                (existing_front, normalize_front(existing_front), seed["group_id"], TS, TS),
            ).lastrowid

        result = review.split_card(
            seed["kp_id"],
            [
                {"front_md": "线程池的工作流程是什么？"},
                {"front_md": existing_front},
            ],
            0,
        )

        self.assertEqual(len(result["created_ids"]), 0)
        self.assertEqual(result["merged_into"][0]["kp_id"], existing_id)
        with closing(db.connect()) as conn:
            count = conn.execute(
                "SELECT COUNT(*) AS value FROM mention WHERE kp_id = ?",
                (existing_id,),
            ).fetchone()["value"]
            self.assertEqual(count, 1)

    def test_split_rejects_duplicate_fronts(self):
        seed = self._seed("线程池的工作原理、核心参数及拒绝策略是什么？")
        with self.assertRaises(review.ReviewError):
            review.split_card(
                seed["kp_id"],
                [{"front_md": "线程池的工作流程是什么？"},
                 {"front_md": "线程池的工作流程是什么?"}],
                0,
            )

    def test_undo_split_restores_card(self):
        seed = self._seed("线程池的工作原理、核心参数及拒绝策略是什么？")
        result = review.split_card(
            seed["kp_id"],
            [
                {"front_md": "线程池的工作流程是什么？"},
                {"front_md": "线程池的核心参数有哪些？"},
                {"front_md": "线程池的拒绝策略有哪些？"},
            ],
            0,
        )

        review.undo_action(result["action_id"])

        with closing(db.connect()) as conn:
            original = conn.execute(
                "SELECT * FROM knowledge_point WHERE id = ?", (seed["kp_id"],)
            ).fetchone()
            self.assertEqual(
                original["front_md"], "线程池的工作原理、核心参数及拒绝策略是什么？"
            )
            for kp_id in result["created_ids"]:
                self.assertIsNone(
                    conn.execute(
                        "SELECT 1 FROM knowledge_point WHERE id = ?", (kp_id,)
                    ).fetchone()
                )
            total = conn.execute(
                "SELECT COUNT(*) AS value FROM mention WHERE post_id = ?",
                (seed["post_id"],),
            ).fetchone()["value"]
            self.assertEqual(total, 1)
            action = conn.execute(
                "SELECT undone_at FROM review_action WHERE id = ?",
                (result["action_id"],),
            ).fetchone()
            self.assertIsNotNone(action["undone_at"])


    def test_split_clears_aliases_and_undo_restores_them(self):
        seed = self._seed("线程池的工作原理、核心参数及拒绝策略是什么？")
        with closing(db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, embed_dim, "
                " embedding, created_at) "
                "VALUES(?, '线程池使用的是哪一种拒绝策略？', "
                " '线程池使用的是哪一种拒绝策略', 2, ?, ?)",
                (seed["kp_id"], struct.pack("2f", 0.1, 0.2), TS),
            )
            conn.execute(
                "INSERT INTO kp_merge_edge(source_kp_id, survivor_kp_id, action_id, created_at) "
                "VALUES(999, ?, 1, ?)",
                (seed["kp_id"], TS),
            )

        result = review.split_card(
            seed["kp_id"],
            [{"front_md": "线程池的工作流程是什么？"},
             {"front_md": "线程池的拒绝策略有哪些？"}],
            0,
        )

        with closing(db.connect()) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS value FROM kp_alias WHERE owner_kp_id = ?",
                    (seed["kp_id"],),
                ).fetchone()["value"],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS value FROM kp_merge_edge WHERE survivor_kp_id = ?",
                    (seed["kp_id"],),
                ).fetchone()["value"],
                0,
            )

        review.undo_action(result["action_id"])

        with closing(db.connect()) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS value FROM kp_alias WHERE owner_kp_id = ?",
                    (seed["kp_id"],),
                ).fetchone()["value"],
                1,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS value FROM kp_merge_edge WHERE survivor_kp_id = ?",
                    (seed["kp_id"],),
                ).fetchone()["value"],
                1,
            )
            alias = conn.execute(
                "SELECT embedding FROM kp_alias WHERE owner_kp_id = ?",
                (seed["kp_id"],),
            ).fetchone()
            self.assertIsNone(alias["embedding"])

    def test_undo_rejects_when_child_was_pushed(self):
        seed = self._seed("线程池的工作原理、核心参数及拒绝策略是什么？")
        result = review.split_card(
            seed["kp_id"],
            [{"front_md": "线程池的工作流程是什么？"},
             {"front_md": "线程池的拒绝策略有哪些？"}],
            0,
        )
        with closing(db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 77)",
                (result["created_ids"][0],),
            )

        with self.assertRaises(review.ReviewError):
            review.undo_action(result["action_id"])

        with closing(db.connect()) as conn:
            self.assertIsNotNone(
                conn.execute(
                    "SELECT 1 FROM knowledge_point WHERE id = ?",
                    (result["created_ids"][0],),
                ).fetchone()
            )

    def test_undo_keeps_mentions_moved_to_other_card(self):
        seed = self._seed("线程池的工作原理、核心参数及拒绝策略是什么？")
        result = review.split_card(
            seed["kp_id"],
            [{"front_md": "线程池的工作流程是什么？"},
             {"front_md": "线程池的拒绝策略有哪些？"}],
            0,
        )
        with closing(db.connect()) as conn, conn:
            other_id = conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('另一张卡？', '另一张卡', ?, ?, ?)",
                (seed["group_id"], TS, TS),
            ).lastrowid
            copied = conn.execute(
                "SELECT id FROM mention WHERE kp_id = ? LIMIT 1",
                (result["created_ids"][0],),
            ).fetchone()["id"]
            conn.execute(
                "UPDATE mention SET kp_id = ? WHERE id = ?", (other_id, copied)
            )

        review.undo_action(result["action_id"])

        with closing(db.connect()) as conn:
            self.assertIsNotNone(
                conn.execute("SELECT 1 FROM mention WHERE id = ?", (copied,)).fetchone()
            )


if __name__ == "__main__":
    unittest.main()
