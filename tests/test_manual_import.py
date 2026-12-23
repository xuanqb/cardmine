import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db  # noqa: E402
from cardmine.ai import AIError  # noqa: E402
from cardmine.collect.chunk import ChunkLimitError  # noqa: E402
from cardmine.collect.service import (  # noqa: E402
    FetchReport,
    _post_seen,
    _process_post,
    delete_manual_post,
    retry_post,
    run_manual_post,
)

SETTINGS = {
    "ai_base_url": "",
    "ai_api_key": "",
    "ai_chat_model": "",
    "ai_embedding_model": "",
    "ai_embedding_base_url": "",
    "ai_embedding_api_key": "",
    "dup_high_threshold": 0.9,
    "dup_low_threshold": 0.8,
    "ai_embedding_dim": 4,
}

AI_SETTINGS = {
    **SETTINGS,
    "ai_base_url": "http://127.0.0.1:1/v1",
    "ai_api_key": "test",
    "ai_chat_model": "test",
}


def mention(question, module="Backend/MySQL"):
    return {
        "question": question,
        "context": "",
        "module": module,
    }


class ManualImportTest(unittest.TestCase):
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
            self.group_id = conn.execute(
                "INSERT INTO module(parent_id, name, path) "
                "VALUES(NULL, 'Backend', 'Backend')"
            ).lastrowid

    def _restore_config(self):
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        ) = self._saved

    def run_import(self, title, text, mentions, settings=None):
        with mock.patch(
            "cardmine.collect.service.extract_mentions", return_value=mentions
        ):
            return run_manual_post(
                settings or AI_SETTINGS, title, text, self.group_id
            )

    def test_import_counts_mentions_and_attaches(self):
        question = "MySQL 索引为什么用 B+ 树"
        first = self.run_import("字节一面", "整篇面经文字", [mention(question)])
        self.assertEqual(first["mentions"], 1)
        self.assertEqual(first["created"], 1)
        self.assertEqual(first["items"][0]["action"], "created")

        second = self.run_import("字节二面", "另一整篇面经文字", [mention(question)])
        self.assertEqual(second["mentions"], 1)
        self.assertEqual(second["attached"], 1)
        self.assertEqual(second["items"][0]["action"], "attached")
        self.assertEqual(second["items"][0]["kp_front"], question)

        with closing(db.connect()) as conn:
            cards = conn.execute(
                "SELECT id FROM knowledge_point WHERE group_id = ?",
                (self.group_id,),
            ).fetchall()
            self.assertEqual(len(cards), 1)
            mentions = conn.execute(
                "SELECT COUNT(*) AS value FROM mention WHERE kp_id = ?",
                (cards[0]["id"],),
            ).fetchone()["value"]
            self.assertEqual(mentions, 2)

            posts = conn.execute(
                "SELECT title, clean_md, ai_status FROM post ORDER BY id"
            ).fetchall()
            self.assertEqual([row["title"] for row in posts], ["字节一面", "字节二面"])
            self.assertTrue(all(row["ai_status"] == "done" for row in posts))
            feed = conn.execute(
                "SELECT url, enabled, group_id FROM feed"
            ).fetchone()
            self.assertEqual(feed["url"], f"manual://group/{self.group_id}")
            self.assertEqual(feed["enabled"], 0)

    def test_delete_post_removes_its_draft_cards(self):
        result = self.run_import(
            "标题", "正文", [mention("第一个问题"), mention("第二个问题")]
        )
        deleted = delete_manual_post(result["post_id"])
        self.assertEqual(deleted["removed_cards"], 2)

        with closing(db.connect()) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS value FROM post").fetchone()["value"],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS value FROM mention").fetchone()["value"],
                0,
            )
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS value FROM knowledge_point"
                ).fetchone()["value"],
                0,
            )

    def test_delete_keeps_answered_cards(self):
        result = self.run_import("标题", "正文", [mention("第一个问题")])
        with closing(db.connect()) as conn, conn:
            conn.execute(
                "UPDATE knowledge_point SET status = 'ready', back_md = '答案'"
            )
        deleted = delete_manual_post(result["post_id"])
        self.assertEqual(deleted["removed_cards"], 0)
        with closing(db.connect()) as conn:
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS value FROM knowledge_point"
                ).fetchone()["value"],
                1,
            )

    def test_delete_rejects_regular_feed_post(self):
        with closing(db.connect()) as conn, conn:
            feed_id = conn.execute(
                "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
                "VALUES('https://example.com/rss.xml', 'RSS', 1, 60, ?)",
                (self.group_id,),
            ).lastrowid
            post_id = conn.execute(
                "INSERT INTO post(guid, feed_id, title, fetched_at) "
                "VALUES('g1', ?, 'RSS 面经', '2026-11-25T00:00:00+00:00')",
                (feed_id,),
            ).lastrowid
        with self.assertRaises(ValueError):
            delete_manual_post(post_id)

    def test_manual_feed_hidden_from_fetch_status(self):
        self.run_import("标题", "正文", [mention("第一个问题")])
        with closing(db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO feed(url, name, enabled, interval_minutes) "
                "VALUES('https://example.com/rss.xml', 'RSS', 1, 60)"
            )
        from cardmine.api.stats import _fetch_status

        with closing(db.connect()) as conn:
            feeds = _fetch_status(conn)["feeds"]
        self.assertEqual([feed["url"] for feed in feeds], ["https://example.com/rss.xml"])

    def test_title_defaults_to_first_line(self):
        self.run_import(None, "\n# 2024 秋招 字节一面\n\n面试正文", [mention("第一个问题")])
        self.run_import("手动标题", "正文", [mention("第二个问题")])
        with closing(db.connect()) as conn:
            titles = [
                row["title"]
                for row in conn.execute("SELECT title FROM post ORDER BY id")
            ]
        self.assertEqual(titles, ["2024 秋招 字节一面", "手动标题"])

    def test_requires_group_text_and_ai(self):
        with self.assertRaises(ValueError):
            run_manual_post(AI_SETTINGS, None, "text", 999)
        with self.assertRaises(ValueError):
            run_manual_post(AI_SETTINGS, None, "   ", self.group_id)
        with self.assertRaises(ValueError):
            run_manual_post(SETTINGS, None, "text", self.group_id)

    def test_rejects_overlong_text(self):
        with self.assertRaises(ValueError):
            run_manual_post(AI_SETTINGS, None, "x" * 60001, self.group_id)

    def test_ai_failure_marks_post_failed(self):
        with mock.patch(
            "cardmine.collect.service.extract_mentions",
            side_effect=AIError("boom"),
        ):
            result = run_manual_post(AI_SETTINGS, None, "text", self.group_id)
        self.assertEqual(result["ai_failed"], 1)
        self.assertEqual(result["mentions"], 0)
        self.assertEqual(result["items"], [])
        self.assertIn("boom", result["errors"][0])
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT id, ai_status, ai_error, ai_attempts, ai_last_attempt_at "
                "FROM post"
            ).fetchone()
        self.assertEqual(row["ai_status"], "failed")
        self.assertEqual(row["ai_error"], "boom")
        self.assertEqual(row["ai_attempts"], 1)
        self.assertIsNotNone(row["ai_last_attempt_at"])

    def test_ai_failure_abandons_after_three_attempts(self):
        with mock.patch(
            "cardmine.collect.service.extract_mentions",
            side_effect=AIError("boom"),
        ):
            result = run_manual_post(AI_SETTINGS, None, "text", self.group_id)
            # 自动重试不走 retry_post（不清零次数），这里直接驱动两轮
            client = mock.Mock(configured=True)
            with closing(db.connect()) as conn:
                for _ in range(2):
                    _process_post(
                        conn, None, client, result["post_id"], FetchReport()
                    )
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT ai_status, ai_attempts FROM post WHERE id = ?",
                (result["post_id"],),
            ).fetchone()
        self.assertEqual(row["ai_status"], "abandoned")
        self.assertEqual(row["ai_attempts"], 3)

    def test_retry_post_resets_attempts_and_extracts(self):
        with mock.patch(
            "cardmine.collect.service.extract_mentions",
            side_effect=AIError("boom"),
        ):
            result = run_manual_post(AI_SETTINGS, None, "text", self.group_id)
        with mock.patch(
            "cardmine.collect.service.extract_mentions",
            return_value=[mention("重新切出来的问题")],
        ):
            retried = retry_post(AI_SETTINGS, result["post_id"])
        self.assertEqual(retried["mentions"], 1)
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT ai_status, ai_error, ai_attempts FROM post WHERE id = ?",
                (result["post_id"],),
            ).fetchone()
        self.assertEqual(row["ai_status"], "done")
        self.assertIsNone(row["ai_error"])
        self.assertEqual(row["ai_attempts"], 0)

    def test_missing_ai_config_does_not_count_as_failure(self):
        with mock.patch(
            "cardmine.collect.service.extract_mentions",
            side_effect=AIError("boom"),
        ):
            result = run_manual_post(AI_SETTINGS, None, "text", self.group_id)
        retried = retry_post(SETTINGS, result["post_id"])
        self.assertEqual(retried["ai_failed"], 1)
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT ai_status, ai_error, ai_attempts FROM post WHERE id = ?",
                (result["post_id"],),
            ).fetchone()
        self.assertEqual(row["ai_status"], "failed")
        self.assertIn("未配置 AI", row["ai_error"])
        self.assertEqual(row["ai_attempts"], 0)

    def test_post_seen_matches_same_url_with_new_guid(self):
        with closing(db.connect()) as conn, conn:
            feed_id = conn.execute(
                "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
                "VALUES('https://example.com/rss', 'F', 1, 60, ?)",
                (self.group_id,),
            ).lastrowid
            conn.execute(
                "INSERT INTO post(guid, feed_id, title, url, fetched_at, ai_status) "
                "VALUES('g1', ?, 'T', 'https://example.com/a', ?, 'done')",
                (feed_id, "2026-01-01T00:00:00+00:00"),
            )
            seen = _post_seen(
                conn,
                "https://example.com/rss",
                mock.Mock(guid="g2", link="https://example.com/a"),
            )
            unseen = _post_seen(
                conn,
                "https://example.com/rss",
                mock.Mock(guid="g3", link="https://example.com/b"),
            )
        self.assertTrue(seen)
        self.assertFalse(unseen)

    def test_progress_reports_phases(self):
        phases = []
        with mock.patch(
            "cardmine.collect.service.extract_mentions",
            return_value=[mention("第一个问题")],
        ):
            run_manual_post(
                AI_SETTINGS,
                None,
                "text",
                self.group_id,
                lambda phase, done, total: phases.append(phase),
            )
        self.assertIn("补全向量", phases)
        self.assertIn("AI 切题", phases)
        self.assertIn("归并题目", phases)

    def test_get_post_returns_mention_count_and_omits_dropped_fields(self):
        from cardmine.api.collect import get_post

        q_hot = "MySQL 索引为什么用 B+ 树"
        q_once = "Redis 持久化机制有哪些"
        first = self.run_import("字节一面", "原文1", [mention(q_hot), mention(q_once)])
        self.run_import("字节二面", "原文2", [mention(q_hot)])

        with closing(db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 0, 3, '未关联题', NULL, 'pending', '2026-12-11T00:00:00+00:00')",
                (first["post_id"],),
            )

        detail = get_post(first["post_id"])
        by_text = {item["raw_text"]: item for item in detail["mentions"]}
        self.assertEqual(by_text[q_hot]["mention_count"], 2)
        self.assertEqual(by_text[q_once]["mention_count"], 1)
        self.assertIsNone(by_text["未关联题"]["kp_id"])
        self.assertIsNone(by_text["未关联题"]["mention_count"])
        for item in detail["mentions"]:
            self.assertNotIn("topic", item)
            self.assertNotIn("subtype", item)
            self.assertNotIn("section", item)

    def test_chunk_limit_error_abandons_on_first_attempt(self):
        with mock.patch(
            "cardmine.collect.service.build_extract_chunks",
            side_effect=ChunkLimitError("切分块数超过 50 块上限（当前 66 块）"),
        ):
            result = run_manual_post(AI_SETTINGS, None, "text", self.group_id)
        self.assertEqual(result["ai_failed"], 1)
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT ai_status, ai_error, ai_attempts FROM post WHERE id = ?",
                (result["post_id"],),
            ).fetchone()
        self.assertEqual(row["ai_status"], "abandoned")
        self.assertEqual(row["ai_attempts"], 1)
        self.assertIn("66 块", row["ai_error"])

    def test_ignore_and_unignore_post_lifecycle(self):
        from fastapi import HTTPException

        from cardmine.api.collect import (
            get_post,
            ignore_post,
            list_posts,
            unignore_post,
        )
        from cardmine.api.stats import dashboard

        manual = self.run_import("手动篇", "原文", [mention("手动问题")])
        self.assertTrue(get_post(manual["post_id"])["is_manual"])

        with closing(db.connect()) as conn, conn:
            feed_id = conn.execute(
                "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
                "VALUES('https://example.com/rss', 'RSS', 1, 60, ?)",
                (self.group_id,),
            ).lastrowid
            rss_id = conn.execute(
                "INSERT INTO post(guid, feed_id, title, url, fetched_at, "
                "ai_status, ai_error, ai_attempts, ai_last_attempt_at) "
                "VALUES('rss-1', ?, '超长合集', 'https://example.com/241', ?, "
                "'abandoned', '切分块数超过 50 块上限（当前 66 块）', 1, ?)",
                (
                    feed_id,
                    "2026-12-23T00:00:00+00:00",
                    "2026-12-23T00:01:00+00:00",
                ),
            ).lastrowid

        self.assertFalse(get_post(rss_id)["is_manual"])
        self.assertEqual(dashboard()["ai"]["abandoned_posts"], 1)

        with self.assertRaises(HTTPException) as ctx:
            ignore_post(manual["post_id"])
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("仅切题失败或已放弃", ctx.exception.detail)

        with self.assertRaises(HTTPException) as ctx:
            unignore_post(rss_id)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertIn("仅已忽略", ctx.exception.detail)

        ignored = ignore_post(rss_id)
        self.assertEqual(ignored, {"post_id": rss_id, "ai_status": "ignored"})
        detail = get_post(rss_id)
        self.assertEqual(detail["ai_status"], "ignored")
        self.assertEqual(detail["ai_attempts"], 1)
        self.assertIn("66 块", detail["ai_error"])
        self.assertEqual(dashboard()["ai"]["abandoned_posts"], 0)
        self.assertEqual(dashboard()["ai"]["failed_posts"], 0)
        self.assertEqual([item["id"] for item in list_posts(ai_status="ignored")["items"]], [rss_id])

        with closing(db.connect()) as conn:
            self.assertTrue(
                _post_seen(
                    conn,
                    "https://example.com/rss",
                    mock.Mock(guid="rss-new", link="https://example.com/241"),
                )
            )

        restored = unignore_post(rss_id)
        self.assertEqual(restored, {"post_id": rss_id, "ai_status": "abandoned"})
        self.assertEqual(dashboard()["ai"]["abandoned_posts"], 1)
        self.assertEqual(get_post(rss_id)["ai_attempts"], 1)

        with self.assertRaises(HTTPException) as ctx:
            ignore_post(999999)
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertIn("不存在", ctx.exception.detail)


if __name__ == "__main__":
    unittest.main()
