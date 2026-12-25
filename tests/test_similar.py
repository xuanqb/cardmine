import struct
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db, similar  # noqa: E402
from cardmine.collect.merge import VectorStore  # noqa: E402
from cardmine.main import app  # noqa: E402


def _vec(values: list[float]) -> bytes:
    return struct.pack(f"{len(values)}f", *values)


def _fake_settings(embedding_configured: bool = True, dim: int = 4) -> dict:
    return {
        "ai_base_url": "http://127.0.0.1:9/v1",
        "ai_api_key": "k",
        "ai_chat_model": "m",
        "ai_embedding_base_url": "http://127.0.0.1:9/v1" if embedding_configured else "",
        "ai_embedding_api_key": "k" if embedding_configured else "",
        "ai_embedding_model": "emb" if embedding_configured else "",
        "ai_embedding_dim": dim,
        "ai_disable_thinking": True,
        "ai_thinking_param_mode": "chat_template_kwargs",
    }


class SimilarCardTest(unittest.TestCase):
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
        group_id: int,
        status: str = "ready",
        front_vec: list[float] | None = None,
    ) -> int:
        now = db.utc_now()
        kp_id = int(
            conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, back_md, front_norm, module_id, group_id, status, origin, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, 'manual', ?, ?)",
                (front, back, front.lower(), group_id, group_id, status, now, now),
            ).lastrowid
        )
        if front_vec is not None:
            VectorStore(conn, len(front_vec)).store(kp_id, front_vec, front.lower())
        return kp_id

    def test_split_back_chunks_handles_headings_html_and_code(self):
        back = (
            "# 典型回答\n\n"
            "<font style='color:red'>B+ 树所有数据都在叶子节点，且叶子节点之间用双向链表相连。</font>\n\n"
            "![](abc.png)\n\n"
            "```sql\n# not a heading\nSELECT * FROM t;\n```\n\n"
            "---\n\n"
            "## 为什么不用红黑树\n\n"
            "红黑树是二叉树，数据量大会导致树高过高、磁盘随机 IO 次数增多，不利于磁盘预读。"
        )
        chunks = similar.split_back_chunks("MySQL 为什么用 B+ 树？", back)
        self.assertGreaterEqual(len(chunks), 2)
        self.assertEqual(chunks[0]["heading"], "典型回答")
        self.assertNotIn("<font", chunks[0]["text"])
        self.assertNotIn("abc.png", chunks[0]["text"])
        self.assertIn("# not a heading", chunks[0]["text"])
        self.assertEqual(chunks[-1]["heading"], "为什么不用红黑树")
        self.assertEqual(similar.split_back_chunks("空题", "   \n  "), [])

    def test_sync_back_index_incremental_and_cleanup(self):
        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            kp1 = self._insert_card(
                conn, "Q1", "# 原理\n\nB+ 树叶子节点通过双向链表相连，范围查询无需回溯。", g1
            )
            kp2 = self._insert_card(
                conn, "Q2", "已归档卡的内容，不应该进入索引。", g1, status="archived"
            )
            self._insert_card(conn, "Q3", "", g1, status="draft")

        calls = []

        def fake_embed(texts):
            calls.append(list(texts))
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

        fake_client = mock.Mock(embeddings_configured=True)
        fake_client.embed.side_effect = fake_embed

        settings = _fake_settings(dim=4)
        with mock.patch.object(similar, "_build_client", return_value=fake_client):
            res1 = similar.sync_back_index(settings)
            self.assertEqual(res1["answered_cards"], 1)
            self.assertEqual(res1["indexed_cards"], 1)
            self.assertEqual(res1["stale_cards"], 0)
            self.assertEqual(res1["chunked_cards"], 1)
            self.assertEqual(res1["embedded_chunks"], 1)
            self.assertEqual(len(calls), 1)

            # 无变更再次刷新不应重算 embedding
            res2 = similar.sync_back_index(settings)
            self.assertEqual(res2["chunked_cards"], 0)
            self.assertEqual(res2["embedded_chunks"], 0)
            self.assertEqual(len(calls), 1)

            # 修改 Q1 背面后应被标记待更新并只重算 Q1
            with closing(db.connect()) as conn, conn:
                conn.execute(
                    "UPDATE knowledge_point SET back_md = ? WHERE id = ?",
                    ("# 新原理\n\n改写后的完整答案内容，长度超过二十个字符。", kp1),
                )
                status = similar.back_index_status(conn, 4)
            self.assertEqual(status["stale_cards"], 1)
            res3 = similar.sync_back_index(settings)
            self.assertEqual(res3["chunked_cards"], 1)
            self.assertEqual(res3["stale_cards"], 0)
            self.assertEqual(len(calls), 2)

            # 清空 Q1 背面后索引应自动清除
            with closing(db.connect()) as conn, conn:
                conn.execute("UPDATE knowledge_point SET back_md = '' WHERE id = ?", (kp1,))
                # 同时验证归档卡 kp2 从未入索引
                kp2_chunks = conn.execute(
                    "SELECT COUNT(*) FROM kp_back_chunk WHERE kp_id = ?", (kp2,)
                ).fetchone()[0]
            self.assertEqual(kp2_chunks, 0)
            res4 = similar.sync_back_index(settings)
            self.assertEqual(res4["answered_cards"], 0)
            self.assertEqual(res4["chunks"], 0)

    def test_sync_back_index_requires_embedding_config(self):
        with self.assertRaises(similar.SimilarError) as ctx:
            similar.sync_back_index(_fake_settings(embedding_configured=False))
        self.assertIn("未配置 Embedding", str(ctx.exception))

    def test_find_similar_merges_front_and_back_respects_group_and_archive(self):
        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            g2 = self._insert_group(conn, "前端", "前端")
            # 当前查询卡（向量沿 x 轴）
            query_id = self._insert_card(
                conn,
                "B+ 树索引为什么适合范围查询？",
                "",
                g1,
                status="draft",
                front_vec=[1.0, 0.0, 0.0, 0.0],
            )
            # 正面不相似（y 轴），但背面分块高度相似（x 轴）
            back_only_id = self._insert_card(
                conn,
                "MySQL 索引为什么不用红黑树？",
                "# 范围查询\n\nB+ 树叶子节点通过双向链表连接，范围查询无需回溯非叶子节点。",
                g1,
                front_vec=[0.0, 1.0, 0.0, 0.0],
            )
            # 正面相似且背面也相似（双命中）
            both_id = self._insert_card(
                conn,
                "B+ 树为什么支持范围查找？",
                "# 结论\n\n所有关键字按序存储在叶子节点且双向链表相连。",
                g1,
                front_vec=[0.8, 0.6, 0.0, 0.0],
            )
            # 另一组高相似卡（必须被组隔离排除）
            cross_group_id = self._insert_card(
                conn,
                "跨组 B+ 树范围查询",
                "# 结论\n\n跨组卡片不应出现。",
                g2,
                front_vec=[1.0, 0.0, 0.0, 0.0],
            )
            # 同组已归档卡（必须被排除）
            archived_id = self._insert_card(
                conn,
                "已归档 B+ 树范围查询",
                "# 结论\n\n归档卡片不应出现。",
                g1,
                status="archived",
                front_vec=[1.0, 0.0, 0.0, 0.0],
            )
            # 不相关卡（低于阈值）
            low_id = self._insert_card(
                conn,
                "什么是线程池？",
                "# 概念\n\n线程复用池化技术，避免频繁创建销毁线程。",
                g1,
                front_vec=[0.0, 0.0, 1.0, 0.0],
            )

            # 手动插入背面分块与向量
            def add_chunk(kp_id: int, heading: str, text: str, vec: list[float]):
                cid = int(
                    conn.execute(
                        "INSERT INTO kp_back_chunk(kp_id, chunk_index, heading, text, back_hash) "
                        "VALUES(?, 0, ?, ?, 'h')",
                        (kp_id, heading, text),
                    ).lastrowid
                )
                conn.execute(
                    "INSERT INTO kp_back_embedding(chunk_id, dim, vector) VALUES(?, ?, ?)",
                    (cid, len(vec), _vec(vec)),
                )

            add_chunk(back_only_id, "范围查询", "B+ 树叶子节点双向链表", [0.95, 0.31, 0.0, 0.0])
            add_chunk(both_id, "结论", "按键有序存放", [0.7, 0.7, 0.0, 0.0])
            add_chunk(cross_group_id, "结论", "跨组", [1.0, 0.0, 0.0, 0.0])
            add_chunk(archived_id, "结论", "归档", [1.0, 0.0, 0.0, 0.0])
            add_chunk(low_id, "概念", "线程池", [0.0, 0.0, 1.0, 0.0])

        result = similar.find_similar_cards(
            query_id, _fake_settings(embedding_configured=False, dim=4), threshold=0.65
        )
        self.assertFalse(result["missing_front_vector"])
        ids = [item["id"] for item in result["items"]]
        self.assertEqual(ids, [back_only_id, both_id])

        first = result["items"][0]
        self.assertIsNone(first["front_score"])
        self.assertAlmostEqual(first["back_score"], 0.9506, places=2)
        self.assertEqual(first["matched_heading"], "范围查询")
        self.assertIn("双向链表", first["matched_text"])

        second = result["items"][1]
        self.assertAlmostEqual(second["front_score"], 0.8, places=2)
        self.assertAlmostEqual(second["back_score"], 0.7071, places=2)

    def test_find_similar_skips_missing_query_front_without_embedding_and_api_contract(self):
        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            q_id = self._insert_card(conn, "新问题", "", g1, status="draft", front_vec=None)
            self._insert_card(
                conn,
                "老问题",
                "# 答\n\n老问题答案内容足够长，用来验证分块向量索引可以正常建出至少一个分块。",
                g1,
                front_vec=[1.0, 0.0, 0.0, 0.0],
            )

        fake_client = mock.Mock(embeddings_configured=True)
        fake_client.embed.return_value = [[1.0, 0.0, 0.0, 0.0]]

        with (
            mock.patch("cardmine.api.card_similar.load_settings", return_value=_fake_settings(dim=4)),
            mock.patch.object(similar, "_build_client", return_value=fake_client),
        ):
            client = TestClient(app)
            resp = client.get(f"/api/cards/{q_id}/similar")
            self.assertEqual(resp.status_code, 200)
            payload = resp.json()
            self.assertEqual(payload["items"], [])
            self.assertTrue(payload["missing_front_vector"])
            self.assertFalse(payload["has_more"])
            self.assertEqual(payload["max_limit"], similar.MAX_LIMIT)
            self.assertEqual(payload["index"]["answered_cards"], 1)
            fake_client.embed.assert_not_called()

            status_resp = client.get("/api/similar/index-status")
            self.assertEqual(status_resp.status_code, 200)
            status_body = status_resp.json()
            self.assertEqual(status_body["answered_cards"], 1)
            self.assertFalse(status_body["indexing"])
            self.assertEqual(status_body["front"]["total_cards"], 2)
            self.assertEqual(status_body["front"]["indexed_cards"], 1)
            self.assertEqual(status_body["front"]["missing_cards"], 1)

            front_refresh = client.post("/api/similar/front-index-refresh")
            self.assertEqual(front_refresh.status_code, 200)
            self.assertEqual(front_refresh.json()["embedded_cards"], 1)
            self.assertEqual(front_refresh.json()["missing_cards"], 0)
            fake_client.embed.assert_called_once()

            refresh_resp = client.post("/api/similar/index-refresh")
            self.assertEqual(refresh_resp.status_code, 200)
            self.assertEqual(refresh_resp.json()["indexed_cards"], 1)

            missing_resp = client.get("/api/cards/999999/similar")
            self.assertEqual(missing_resp.status_code, 404)
            self.assertIn("卡片不存在", missing_resp.json()["detail"])

    def test_find_similar_backfills_front_score_for_back_promoted_card(self):
        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            q_id = self._insert_card(
                conn, "查询题", "", g1, status="draft", front_vec=[1.0, 0.0, 0.0, 0.0]
            )
            # 正面相似度前二（0.95 / 0.85），占满 limit=1 时探针 limit+1=2 的正面 KNN 名额
            front_top_id = self._insert_card(
                conn, "正面第一", "", g1, front_vec=[0.95, 0.3122, 0.0, 0.0]
            )
            self._insert_card(
                conn, "正面第二", "", g1, front_vec=[0.85, 0.5268, 0.0, 0.0]
            )
            # 正面相似度第三（0.70 ≥ 0.65，未进正面 Top-2），但背面高达 0.99
            promoted_id = self._insert_card(
                conn,
                "背面反超",
                "# 详情\n\n背面直接回答了问题。",
                g1,
                front_vec=[0.70, 0.7141, 0.0, 0.0],
            )
            cid = int(
                conn.execute(
                    "INSERT INTO kp_back_chunk(kp_id, chunk_index, heading, text, back_hash) "
                    "VALUES(?, 0, '详情', '背面直接回答了问题。', 'h')",
                    (promoted_id,),
                ).lastrowid
            )
            conn.execute(
                "INSERT INTO kp_back_embedding(chunk_id, dim, vector) VALUES(?, 4, ?)",
                (cid, _vec([0.99, 0.141, 0.0, 0.0])),
            )

        res = similar.find_similar_cards(
            q_id, _fake_settings(embedding_configured=False, dim=4), threshold=0.65, limit=1
        )
        self.assertEqual([item["id"] for item in res["items"]], [promoted_id])
        self.assertTrue(res["has_more"])
        self.assertNotEqual(res["items"][0]["id"], front_top_id)
        # 即使未进入正面 KNN Top-1，仍应补查并回填正面分数
        self.assertAlmostEqual(res["items"][0]["front_score"], 0.7, places=2)
        self.assertAlmostEqual(res["items"][0]["back_score"], 0.99, places=2)
        self.assertEqual(res["items"][0]["matched_heading"], "详情")

    def test_patch_card_refreshes_vectors_best_effort(self):
        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            card_id = self._insert_card(
                conn,
                "旧问题",
                "# 答案\n\n初始回答内容足够长，确保能够切分出一个完整的分块。",
                g1,
                front_vec=[1.0, 0.0, 0.0, 0.0],
            )

        calls = []

        def fake_embed(texts):
            calls.append(list(texts))
            return [[0.0, 1.0, 0.0, 0.0] for _ in texts]

        fake_client = mock.Mock(embeddings_configured=True)
        fake_client.embed.side_effect = fake_embed

        with (
            mock.patch("cardmine.api.cards.load_settings", return_value=_fake_settings(dim=4)),
            mock.patch.object(similar, "_build_client", return_value=fake_client),
        ):
            client = TestClient(app)
            # 1) 仅修改背面 -> 后台刷新背面分块
            resp = client.patch(
                f"/api/cards/{card_id}",
                json={"back_md": "# 新答案\n\n更新后的完整答案内容，长度超过二十个字符。"},
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(len(calls), 1)
            with closing(db.connect()) as conn:
                back_status = similar.back_index_status(conn, 4)
            self.assertEqual(back_status["indexed_cards"], 1)
            self.assertEqual(back_status["stale_cards"], 0)

            # 2) 修改正面 -> 同时重算正面向量与背面分块（哈希含正面）
            resp = client.patch(f"/api/cards/{card_id}", json={"front_md": "新问题"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(len(calls), 3)
            with closing(db.connect()) as conn:
                self.assertEqual(similar.front_index_status(conn, 4)["missing_cards"], 0)
                self.assertEqual(similar.back_index_status(conn, 4)["stale_cards"], 0)

            # 3) 清空背面 -> 同步删除背面分块且不调 Embedding API
            resp = client.patch(f"/api/cards/{card_id}", json={"back_md": ""})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(len(calls), 3)
            with closing(db.connect()) as conn:
                chunks = conn.execute(
                    "SELECT COUNT(*) FROM kp_back_chunk WHERE kp_id = ?", (card_id,)
                ).fetchone()[0]
            self.assertEqual(chunks, 0)

            # 4) Embedding 抛出异常 -> 保存仍应返回 200（best-effort）
            fake_client.embed.side_effect = similar.AIError("boom")
            resp = client.patch(
                f"/api/cards/{card_id}",
                json={"back_md": "# 故障测试\n\n即使向量化失败，保存本身也必须成功。"},
            )
            self.assertEqual(resp.status_code, 200)
            with closing(db.connect()) as conn:
                saved = conn.execute(
                    "SELECT back_md FROM knowledge_point WHERE id = ?", (card_id,)
                ).fetchone()["back_md"]
                self.assertIn("故障测试", saved)

    def test_merge_cards_back_mode_and_background_refresh(self):
        from cardmine import review

        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            k1 = self._insert_card(
                conn,
                "B+ 树适合范围查询吗？",
                "保留卡初始答案，长度超过二十个字符以便切分。",
                g1,
                status="ready",
                front_vec=[1.0, 0.0, 0.0, 0.0],
            )
            k2 = self._insert_card(
                conn,
                "为什么 B+ 树范围查询快？",
                "来源卡答案：叶子节点有双向链表，顺序扫描高效。",
                g1,
                status="draft",
                front_vec=[0.9, 0.1, 0.0, 0.0],
            )
            k3 = self._insert_card(
                conn,
                "第三张相似卡",
                "第三张卡片的答案内容。",
                g1,
                status="draft",
                front_vec=[0.85, 0.15, 0.0, 0.0],
            )

        calls = []

        def fake_embed(texts):
            calls.append(list(texts))
            return [[0.0, 1.0, 0.0, 0.0] for _ in texts]

        fake_client = mock.Mock(embeddings_configured=True)
        fake_client.embed.side_effect = fake_embed

        with (
            mock.patch("cardmine.api.cards.load_settings", return_value=_fake_settings(dim=4)),
            mock.patch.object(similar, "_build_client", return_value=fake_client),
        ):
            client = TestClient(app)
            # 1) 多卡时不允许 back_mode="source"
            bad = client.post(
                "/api/cards/merge",
                json={
                    "survivor_id": k1,
                    "source_ids": [k2, k3],
                    "back_mode": "source",
                },
            )
            self.assertEqual(bad.status_code, 400)
            self.assertIn("仅合并两张卡", bad.json()["detail"])

            # 2) 单对合并 back_mode="source" -> 只留来源卡背面、保留卡维持 ready、后台刷新背面分块
            merged = client.post(
                "/api/cards/merge",
                json={
                    "survivor_id": k1,
                    "source_ids": [k2],
                    "back_mode": "source",
                },
            )
            self.assertEqual(merged.status_code, 200)
            card = merged.json()["card"]
            self.assertEqual(card["status"], "ready")
            self.assertEqual(card["back_md"], "来源卡答案：叶子节点有双向链表，顺序扫描高效。")
            self.assertEqual(len(calls), 1)
            with closing(db.connect()) as conn:
                status = similar.back_index_status(conn, 4)
                k1_chunks = conn.execute(
                    "SELECT COUNT(*) FROM kp_back_chunk WHERE kp_id = ?", (k1,)
                ).fetchone()[0]
                k2_chunks = conn.execute(
                    "SELECT COUNT(*) FROM kp_back_chunk WHERE kp_id = ?", (k2,)
                ).fetchone()[0]
            self.assertEqual(status["indexed_cards"], 1)
            self.assertEqual(status["stale_cards"], 1)  # 仅剩未合并的 k3
            self.assertGreaterEqual(k1_chunks, 1)
            self.assertEqual(k2_chunks, 0)

            # 3) 撤销后双方原背面恢复
            review.undo_action(merged.json()["action_id"])
            with closing(db.connect()) as conn:
                r1 = conn.execute(
                    "SELECT back_md FROM knowledge_point WHERE id = ?", (k1,)
                ).fetchone()["back_md"]
                r2 = conn.execute(
                    "SELECT back_md FROM knowledge_point WHERE id = ?", (k2,)
                ).fetchone()["back_md"]
            self.assertIn("保留卡初始答案", r1)
            self.assertIn("来源卡答案", r2)

            # 4) back_mode="survivor" -> 丢弃来源卡背面，不拼接
            surv_only = client.post(
                "/api/cards/merge",
                json={
                    "survivor_id": k1,
                    "source_ids": [k3],
                    "back_mode": "survivor",
                },
            )
            self.assertEqual(surv_only.status_code, 200)
            self.assertEqual(
                surv_only.json()["card"]["back_md"],
                "保留卡初始答案，长度超过二十个字符以便切分。",
            )
            self.assertNotIn("第三张卡片", surv_only.json()["card"]["back_md"])

    def test_find_similar_filters_status_before_limit_and_validates(self):
        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            q_id = self._insert_card(
                conn, "查询题", "", g1, status="draft", front_vec=[1.0, 0.0, 0.0, 0.0]
            )
            draft_top_1 = self._insert_card(
                conn, "草稿一", "", g1, status="draft", front_vec=[0.99, 0.141, 0.0, 0.0]
            )
            draft_top_2 = self._insert_card(
                conn, "草稿二", "", g1, status="draft", front_vec=[0.95, 0.3122, 0.0, 0.0]
            )
            ready_lower = self._insert_card(
                conn,
                "已整理题",
                "完整答案内容。",
                g1,
                status="ready",
                front_vec=[0.8, 0.6, 0.0, 0.0],
            )
            # 背面高分草稿，应被 status=ready 排除
            draft_back_id = self._insert_card(
                conn,
                "有背面草稿",
                "草稿答案内容。",
                g1,
                status="draft",
                front_vec=[0.0, 1.0, 0.0, 0.0],
            )
            cid = int(
                conn.execute(
                    "INSERT INTO kp_back_chunk(kp_id, chunk_index, heading, text, back_hash) "
                    "VALUES(?, 0, '答', '草稿答案内容。', 'h')",
                    (draft_back_id,),
                ).lastrowid
            )
            conn.execute(
                "INSERT INTO kp_back_embedding(chunk_id, dim, vector) VALUES(?, 4, ?)",
                (cid, _vec([0.98, 0.199, 0.0, 0.0])),
            )
            self._insert_card(
                conn, "归档题", "归档答案", g1, status="archived", front_vec=[1.0, 0.0, 0.0, 0.0]
            )

        with mock.patch(
            "cardmine.api.card_similar.load_settings",
            return_value=_fake_settings(embedding_configured=False, dim=4),
        ):
            client = TestClient(app)
            # limit=2 时，全部视图被两张更高分草稿占满，且仍有更多达标卡片
            all_resp = client.get(f"/api/cards/{q_id}/similar?limit=2")
            self.assertEqual(all_resp.status_code, 200)
            self.assertEqual([i["id"] for i in all_resp.json()["items"]], [draft_top_1, draft_back_id])
            self.assertTrue(all_resp.json()["has_more"])

            # 过滤 ready 在 limit 截断前生效，能完整捞出已整理卡片且排除高分草稿
            ready_resp = client.get(f"/api/cards/{q_id}/similar?limit=2&status=ready")
            self.assertEqual(ready_resp.status_code, 200)
            self.assertEqual([i["id"] for i in ready_resp.json()["items"]], [ready_lower])
            self.assertTrue(ready_resp.json()["items"][0]["has_back"])
            self.assertFalse(ready_resp.json()["has_more"])

            draft_resp = client.get(f"/api/cards/{q_id}/similar?limit=2&status=draft")
            self.assertEqual(draft_resp.status_code, 200)
            self.assertEqual(
                [i["id"] for i in draft_resp.json()["items"]], [draft_top_1, draft_back_id]
            )
            self.assertTrue(draft_resp.json()["has_more"])
            self.assertNotIn(draft_top_2, [i["id"] for i in draft_resp.json()["items"]])

            # 非法或 archived 状态返回 400 并带明确原因
            for bad in ("archived", "invalid"):
                bad_resp = client.get(f"/api/cards/{q_id}/similar?status={bad}")
                self.assertEqual(bad_resp.status_code, 400)
                self.assertIn("不支持的状态筛选", bad_resp.json()["detail"])

    def test_similar_default_status_setting_and_card_detail(self):
        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            card_id = self._insert_card(
                conn, "测试题", "答案", g1, status="ready", front_vec=[1.0, 0.0, 0.0, 0.0]
            )

        client = TestClient(app)
        self.assertEqual(client.get("/api/settings").json()["similar_default_status"], "ready")
        self.assertEqual(
            client.get(f"/api/cards/{card_id}").json()["similar_default_status"], "ready"
        )

        for value in ("", "draft", "ready"):
            updated = client.put("/api/settings", json={"similar_default_status": value})
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(updated.json()["similar_default_status"], value)
            self.assertEqual(
                client.get(f"/api/cards/{card_id}").json()["similar_default_status"], value
            )

        for bad in ("archived", "unknown"):
            resp = client.put("/api/settings", json={"similar_default_status": bad})
            self.assertEqual(resp.status_code, 400)
            self.assertIn("不支持的相似卡默认状态", resp.json()["detail"])

    def test_similar_threshold_setting_and_override(self):
        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            q_id = self._insert_card(
                conn, "查询题", "", g1, status="ready", front_vec=[1.0, 0.0, 0.0, 0.0]
            )
            hit_id = self._insert_card(
                conn, "中等相似题", "答案", g1, status="ready", front_vec=[0.7, 0.71414284, 0.0, 0.0]
            )

        client = TestClient(app)
        self.assertEqual(client.get("/api/settings").json()["similar_threshold"], 0.65)

        with mock.patch(
            "cardmine.api.card_similar.load_settings",
            wraps=lambda: {
                **_fake_settings(embedding_configured=False, dim=4),
                "similar_threshold": client.get("/api/settings").json()["similar_threshold"],
            },
        ):
            # 默认阈值 0.65 下命中 0.70 相似度卡片
            default_resp = client.get(f"/api/cards/{q_id}/similar")
            self.assertEqual(default_resp.status_code, 200)
            self.assertEqual(default_resp.json()["threshold"], 0.65)
            self.assertEqual([item["id"] for item in default_resp.json()["items"]], [hit_id])

            # 提高设置阈值至 0.80 后，省略参数时应按 0.80 过滤
            updated = client.put("/api/settings", json={"similar_threshold": 0.8})
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(updated.json()["similar_threshold"], 0.8)

            high_resp = client.get(f"/api/cards/{q_id}/similar")
            self.assertEqual(high_resp.status_code, 200)
            self.assertEqual(high_resp.json()["threshold"], 0.8)
            self.assertEqual(high_resp.json()["items"], [])

            # 查询参数显式传入 threshold 时应覆盖设置值
            override_resp = client.get(f"/api/cards/{q_id}/similar?threshold=0.6")
            self.assertEqual(override_resp.status_code, 200)
            self.assertEqual(override_resp.json()["threshold"], 0.6)
            self.assertEqual([item["id"] for item in override_resp.json()["items"]], [hit_id])

            # 边界值 0.0 应正常生效（不能被 falsy 逻辑回退到 0.65）
            zero_saved = client.put("/api/settings", json={"similar_threshold": 0.0})
            self.assertEqual(zero_saved.status_code, 200)
            self.assertEqual(zero_saved.json()["similar_threshold"], 0.0)
            zero_resp = client.get(f"/api/cards/{q_id}/similar")
            self.assertEqual(zero_resp.status_code, 200)
            self.assertEqual(zero_resp.json()["threshold"], 0.0)

        for bad in (-0.01, 1.01):
            resp = client.put("/api/settings", json={"similar_threshold": bad})
            self.assertEqual(resp.status_code, 422)

    def test_find_similar_supports_load_more_and_exact_has_more(self):
        with closing(db.connect()) as conn, conn:
            g1 = self._insert_group(conn, "后端", "后端")
            q_id = self._insert_card(
                conn, "查询题", "", g1, status="ready", front_vec=[1.0, 0.0, 0.0, 0.0]
            )
            for idx in range(35):
                self._insert_card(
                    conn,
                    f"相似题 {idx}",
                    f"答案 {idx}",
                    g1,
                    status="ready",
                    front_vec=[1.0, 0.0, 0.0, 0.0],
                )

        with mock.patch(
            "cardmine.api.card_similar.load_settings",
            return_value=_fake_settings(embedding_configured=False, dim=4),
        ):
            client = TestClient(app)
            first = client.get(f"/api/cards/{q_id}/similar?status=ready")
            self.assertEqual(first.status_code, 200)
            self.assertEqual(len(first.json()["items"]), 10)
            self.assertTrue(first.json()["has_more"])
            self.assertEqual(first.json()["max_limit"], similar.MAX_LIMIT)

            expanded = client.get(f"/api/cards/{q_id}/similar?status=ready&limit=34")
            self.assertEqual(expanded.status_code, 200)
            self.assertEqual(len(expanded.json()["items"]), 34)
            self.assertTrue(expanded.json()["has_more"])

            exact = client.get(f"/api/cards/{q_id}/similar?status=ready&limit=35")
            self.assertEqual(exact.status_code, 200)
            self.assertEqual(len(exact.json()["items"]), 35)
            self.assertFalse(exact.json()["has_more"])

            too_large = client.get(
                f"/api/cards/{q_id}/similar?status=ready&limit={similar.MAX_LIMIT + 1}"
            )
            self.assertEqual(too_large.status_code, 422)


if __name__ == "__main__":
    unittest.main()
