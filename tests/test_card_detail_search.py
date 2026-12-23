import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db, search  # noqa: E402
from cardmine.main import app  # noqa: E402


class CardDetailSearchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self._patches = [
            mock.patch.object(config, "DATA_DIR", root),
            mock.patch.object(config, "DB_PATH", root / "cardmine.db"),
            mock.patch.object(config, "MEDIA_DIR", root / "media"),
            mock.patch.object(config, "SCHEDULER_ENABLED", False),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        db.init_db()

    def _insert_group(self, conn, name: str, path: str) -> int:
        return int(
            conn.execute(
                "INSERT INTO module(parent_id, name, path, created_by) VALUES(NULL, ?, ?, 'manual')",
                (name, path),
            ).lastrowid
        )

    def _insert_card(
        self,
        conn,
        front: str,
        back: str,
        group_id: int | None,
        status: str = "ready",
    ) -> int:
        now = db.utc_now()
        return int(
            conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, back_md, front_norm, module_id, group_id, status, origin, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, 'manual', ?, ?)",
                (front, back, front.lower(), group_id, group_id, status, now, now),
            ).lastrowid
        )

    def test_search_group_cards_scoped_and_multi_term(self):
        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            g2 = self._insert_group(conn, "前端", "前端")
            cur_id = self._insert_card(
                conn, "当前无向量题", "Redis 100%_test", g1, status="ready"
            )
            hit_cross = self._insert_card(
                conn, "Redis 持久化策略", "包含 AOF 和 RDB 机制", g1, status="ready"
            )
            hit_draft = self._insert_card(
                conn, "Redis 100%_test 草稿", "   \n\t ", g1, status="draft"
            )
            archived_id = self._insert_card(
                conn, "Redis 归档卡", "AOF 已归档", g1, status="archived"
            )
            other_group_id = self._insert_card(
                conn, "Redis 跨组卡", "AOF 跨组", g2, status="ready"
            )
            ungrouped_1 = self._insert_card(
                conn, "未分组源卡", "内容", None, status="ready"
            )
            ungrouped_2 = self._insert_card(
                conn, "未分组目标卡", "包含 Redis AOF", None, status="ready"
            )

            conn.execute(
                "UPDATE knowledge_point SET updated_at = ? WHERE id = ?",
                ("2026-12-20T00:00:00", hit_cross),
            )
            conn.execute(
                "UPDATE knowledge_point SET updated_at = ? WHERE id = ?",
                ("2026-12-21T00:00:00", hit_draft),
            )

        client = TestClient(app)

        # 全角空格多词跨字段 AND，排除自身、归档与跨组
        resp = client.get(f"/api/cards/{cur_id}/search", params={"q": "Redis\u3000AOF"})
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertEqual(body["total"], 1)
        self.assertFalse(body["has_more"])
        self.assertEqual(body["max_limit"], search.MAX_SEARCH_LIMIT)
        self.assertEqual([i["id"] for i in body["items"]], [hit_cross])
        self.assertTrue(body["items"][0]["has_back"])
        self.assertNotIn(cur_id, [i["id"] for i in body["items"]])
        self.assertNotIn(archived_id, [i["id"] for i in body["items"]])
        self.assertNotIn(other_group_id, [i["id"] for i in body["items"]])

        # LIKE 通配符 % _ 必须被转义
        esc_resp = client.get(f"/api/cards/{cur_id}/search", params={"q": "100%_test"})
        self.assertEqual(esc_resp.status_code, 200)
        self.assertEqual([i["id"] for i in esc_resp.json()["items"]], [hit_draft])
        self.assertFalse(esc_resp.json()["items"][0]["has_back"])

        # 按 updated_at DESC 排序
        all_redis = client.get(f"/api/cards/{cur_id}/search", params={"q": "Redis"})
        self.assertEqual(all_redis.status_code, 200)
        self.assertEqual(
            [i["id"] for i in all_redis.json()["items"]], [hit_draft, hit_cross]
        )

        # 未分组只匹配同属未分组的卡片
        ug_resp = client.get(f"/api/cards/{ungrouped_1}/search", params={"q": "Redis"})
        self.assertEqual(ug_resp.status_code, 200)
        self.assertEqual([i["id"] for i in ug_resp.json()["items"]], [ungrouped_2])

        # status 筛选
        ready_only = client.get(
            f"/api/cards/{cur_id}/search", params={"q": "Redis", "status": "ready"}
        )
        self.assertEqual(ready_only.status_code, 200)
        self.assertEqual([i["id"] for i in ready_only.json()["items"]], [hit_cross])

        # 校验空 q、非法 status、不存在卡片
        for empty_q in ("", "   \u3000\t "):
            bad_q = client.get(f"/api/cards/{cur_id}/search", params={"q": empty_q})
            self.assertEqual(bad_q.status_code, 400)
            self.assertIn("请输入搜索关键词", bad_q.json()["detail"])

        for bad_status in ("archived", "invalid"):
            bad_st = client.get(
                f"/api/cards/{cur_id}/search",
                params={"q": "Redis", "status": bad_status},
            )
            self.assertEqual(bad_st.status_code, 400)
            self.assertIn("不支持的状态筛选", bad_st.json()["detail"])

        missing = client.get("/api/cards/999999/search", params={"q": "Redis"})
        self.assertEqual(missing.status_code, 404)
        self.assertIn("卡片不存在", missing.json()["detail"])

    def test_search_group_cards_pagination_total_and_has_more(self):
        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            cur_id = self._insert_card(conn, "源卡", "", g1, status="ready")
            for idx in range(25):
                self._insert_card(conn, f"索引优化 {idx}", "B+ 树", g1, status="ready")

        client = TestClient(app)
        first = client.get(f"/api/cards/{cur_id}/search", params={"q": "索引"})
        self.assertEqual(first.status_code, 200)
        body = first.json()
        self.assertEqual(len(body["items"]), 20)
        self.assertEqual(body["total"], 25)
        self.assertTrue(body["has_more"])
        self.assertEqual(body["limit"], 20)

        expanded = client.get(
            f"/api/cards/{cur_id}/search", params={"q": "索引", "limit": 25}
        )
        self.assertEqual(expanded.status_code, 200)
        self.assertEqual(len(expanded.json()["items"]), 25)
        self.assertEqual(expanded.json()["total"], 25)
        self.assertFalse(expanded.json()["has_more"])


if __name__ == "__main__":
    unittest.main()
