"""AI 拆卡建议、已有卡候选匹配与 API 透传测试。"""

import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db  # noqa: E402
from cardmine.ai import AIError, split as ai_split  # noqa: E402
from cardmine.collect.merge import VectorStore  # noqa: E402
from cardmine.importer.textfmt import normalize_front  # noqa: E402
from cardmine.main import app  # noqa: E402

TS = "2026-12-21T00:00:00+00:00"


class FakeClient:
    def __init__(
        self,
        *,
        configured: bool = True,
        embeddings_configured: bool = False,
        split_response: dict | None = None,
        align_responses: dict[str, dict | Exception] | None = None,
        embed_map: dict[str, list[float]] | None = None,
        embed_error: Exception | None = None,
    ):
        self.configured = configured
        self.embeddings_configured = embeddings_configured
        self.split_response = split_response or {"items": [], "reason": ""}
        self.align_responses = align_responses or {}
        self.embed_map = embed_map or {}
        self.embed_error = embed_error
        self.chat_calls: list[tuple[str, str, str]] = []
        self.embed_calls: list[list[str]] = []

    def chat_json(
        self,
        system: str,
        user: str,
        *,
        retries: int = 2,
        schema: dict | None = None,
        schema_name: str = "response",
        max_tokens: int = 1024,
    ) -> dict:
        self.chat_calls.append((schema_name, system, user))
        if schema_name == "split_suggestion":
            return self.split_response
        if schema_name == "align_result":
            for key, resp in self.align_responses.items():
                if key in user:
                    if isinstance(resp, Exception):
                        raise resp
                    return resp
            return {
                "relation": "DISTINCT",
                "matched_ids": [],
                "residual_questions": [],
                "reason": "默认不匹配",
            }
        raise AssertionError(f"unexpected schema_name: {schema_name}")

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.embed_calls.append(list(texts))
        if self.embed_error is not None:
            raise self.embed_error
        return [self.embed_map.get(text, [1.0, 0.0, 0.0]) for text in texts]


class AiSplitTest(unittest.TestCase):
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
        self.client = TestClient(app)

    def _restore_config(self):
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        ) = self._saved

    def _set_settings(self, **values):
        with closing(db.connect()) as conn, conn:
            for key, value in values.items():
                conn.execute(
                    "INSERT INTO setting(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(value, ensure_ascii=False)),
                )

    def _seed_group(self, name: str = "Java") -> int:
        with closing(db.connect()) as conn, conn:
            return int(
                conn.execute(
                    "INSERT INTO module(parent_id, name, path) VALUES(NULL, ?, ?)",
                    (name, name),
                ).lastrowid
            )

    def _seed_card(
        self,
        group_id: int,
        front: str,
        back: str = "",
        status: str = "draft",
        *,
        mention: bool = False,
        anki_note_id: int | None = None,
        vector: list[float] | None = None,
    ) -> int:
        with closing(db.connect()) as conn, conn:
            kp_id = int(
                conn.execute(
                    "INSERT INTO knowledge_point"
                    "(front_md, back_md, front_norm, module_id, group_id, status, "
                    " origin, created_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, 'crawl', ?, ?)",
                    (front, back, normalize_front(front), group_id, group_id, status, TS, TS),
                ).lastrowid
            )
            if mention:
                feed_row = conn.execute(
                    "SELECT id FROM feed WHERE group_id = ?", (group_id,)
                ).fetchone()
                if feed_row is None:
                    feed_id = int(
                        conn.execute(
                            "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
                            "VALUES(?, 'F', 0, 60, ?)",
                            (f"manual://group/{group_id}", group_id),
                        ).lastrowid
                    )
                else:
                    feed_id = int(feed_row["id"])
                post_id = int(
                    conn.execute(
                        "INSERT INTO post(guid, feed_id, title, fetched_at) VALUES(?, ?, ?, ?)",
                        (f"{kp_id}-{front}", feed_id, front, TS),
                    ).lastrowid
                )
                conn.execute(
                    "INSERT INTO mention(post_id, seq, raw_text, kp_id, status, created_at) "
                    "VALUES(?, 1, ?, ?, 'attached', ?)",
                    (post_id, front, kp_id, TS),
                )
            if anki_note_id is not None:
                conn.execute(
                    "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, ?)",
                    (kp_id, anki_note_id),
                )
            if vector is not None:
                store = VectorStore(conn, len(vector))
                store.store(kp_id, vector, normalize_front(front))
        return kp_id

    def _seed_alias(self, group_id: int, owner_id: int, front: str) -> int:
        with closing(db.connect()) as conn, conn:
            return int(
                conn.execute(
                    "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, group_id, "
                    "match_mode, created_at) VALUES(?, ?, ?, ?, 'full', ?)",
                    (owner_id, front, normalize_front(front), group_id, TS),
                ).lastrowid
            )

    def test_normalize_split_payload_respects_back_and_dedups(self):
        items, reason = ai_split.normalize_split_payload(
            {
                "items": [
                    {"front_md": "线程池核心参数有哪些？", "back_md": "核心线程数等"},
                    {"front_md": "线程池核心参数有哪些", "back_md": "重复项"},
                    {"front_md": "线程池拒绝策略有哪些？", "back_md": "AbortPolicy"},
                ],
                "reason": "参数与策略正交",
            },
            "原题",
            "",
        )
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0]["back_md"], "")
        self.assertEqual(items[1]["back_md"], "")
        self.assertEqual(reason, "参数与策略正交")

        items_with_back, _ = ai_split.normalize_split_payload(
            {"items": [{"front_md": "Q1", "back_md": "A1"}], "reason": ""},
            "原题",
            "原有答案 A1",
        )
        self.assertEqual(items_with_back[0]["back_md"], "A1")

        fallback, _ = ai_split.normalize_split_payload(
            {"items": [], "reason": "空"}, "原题", "原答案"
        )
        self.assertEqual(fallback, [{"front_md": "原题", "back_md": "原答案"}])

    def test_suggest_split_single_item_skips_matching(self):
        group_id = self._seed_group()
        card_id = self._seed_card(group_id, "A 和 B 有什么区别？")
        fake = FakeClient(
            embeddings_configured=True,
            split_response={
                "items": [{"front_md": "A 和 B 有什么区别？", "back_md": ""}],
                "reason": "对比题本身是一个考点",
            },
        )
        result = ai_split.suggest_split(
            card_id=card_id,
            group_id=group_id,
            front_md="A 和 B 有什么区别？",
            back_md="",
            client=fake,
            settings={"ai_embedding_dim": 3},
        )
        self.assertFalse(result["needs_split"])
        self.assertEqual(result["reason"], "对比题本身是一个考点")
        self.assertEqual(fake.embed_calls, [])

    def test_suggest_split_matches_exact_alias_vector_and_respects_group_and_archive(self):
        group_id = self._seed_group("Java")
        other_group = self._seed_group("Go")
        source_id = self._seed_card(
            group_id, "线程池原理、参数、拒绝策略和监控分别是什么？"
        )
        exact_id = self._seed_card(group_id, "线程池核心参数有哪些？")
        alias_owner_id = self._seed_card(group_id, "线程池拒绝策略有哪些？")
        self._seed_alias(group_id, alias_owner_id, "线程池饱和策略有哪些？")
        vec_match_id = self._seed_card(
            group_id,
            "线程池执行流程是什么？",
            anki_note_id=9901,
            vector=[1.0, 0.0, 0.0],
        )
        self._seed_card(
            group_id,
            "线程池监控指标归档卡？",
            status="archived",
            vector=[0.99, 0.1, 0.0],
        )
        self._seed_card(
            other_group,
            "跨组线程池执行流程是什么？",
            vector=[1.0, 0.0, 0.0],
        )

        fake = FakeClient(
            embeddings_configured=True,
            split_response={
                "items": [
                    {"front_md": "线程池核心参数有哪些？", "back_md": ""},
                    {"front_md": "线程池饱和策略有哪些？", "back_md": ""},
                    {"front_md": "线程池是如何执行任务的？", "back_md": ""},
                    {"front_md": "线程池监控怎么实现？", "back_md": ""},
                ],
                "reason": "四个独立考点",
            },
            embed_map={
                "线程池是如何执行任务的？": [0.98, 0.05, 0.0],
                "线程池监控怎么实现？": [0.98, 0.05, 0.0],
            },
            align_responses={
                "线程池是如何执行任务的？": {
                    "relation": "EQUIVALENT",
                    "matched_ids": [vec_match_id],
                    "residual_questions": [],
                    "reason": "都问执行流程",
                },
                "线程池监控怎么实现？": {
                    "relation": "EXISTING_CONTAINS_NEW",
                    "matched_ids": [vec_match_id],
                    "residual_questions": [],
                    "reason": "已有卡范围更大",
                },
            },
        )
        result = ai_split.suggest_split(
            card_id=source_id,
            group_id=group_id,
            front_md="线程池原理、参数、拒绝策略和监控分别是什么？",
            back_md="",
            client=fake,
            settings={
                "ai_embedding_dim": 3,
                "dup_high_threshold": 0.92,
                "dup_low_threshold": 0.82,
            },
        )
        self.assertTrue(result["needs_split"])
        self.assertEqual(len(result["items"]), 4)
        # 精确主卡与精确别名不重复走 align_question
        align_calls = [c for c in fake.chat_calls if c[0] == "align_result"]
        self.assertEqual(len(align_calls), 2)

        item_exact, item_alias, item_vec, item_contains = result["items"]
        self.assertEqual(item_exact["recommended_target_id"], exact_id)
        self.assertEqual(item_alias["recommended_target_id"], alias_owner_id)
        self.assertEqual(item_vec["recommended_target_id"], vec_match_id)
        self.assertTrue(item_vec["candidates"][0]["has_anki_note"])
        # EXISTING_CONTAINS_NEW 仅展示候选，不自动推荐并入
        self.assertIsNone(item_contains["recommended_target_id"])
        self.assertEqual(item_contains["match_relation"], "EXISTING_CONTAINS_NEW")
        # 归档卡和跨组卡不出现在向量候选里
        returned_ids = {c["kp_id"] for c in item_vec["candidates"]}
        self.assertEqual(returned_ids, {vec_match_id})

    def test_suggest_split_degrades_on_embed_and_align_errors(self):
        group_id = self._seed_group()
        source_id = self._seed_card(group_id, "Q1 和 Q2")
        exact_id = self._seed_card(group_id, "Q1 是什么？")
        fake = FakeClient(
            embeddings_configured=True,
            embed_error=AIError("embedding down"),
            split_response={
                "items": [
                    {"front_md": "Q1 是什么？", "back_md": ""},
                    {"front_md": "Q2 是什么？", "back_md": ""},
                ],
                "reason": "拆分",
            },
        )
        result = ai_split.suggest_split(
            card_id=source_id,
            group_id=group_id,
            front_md="Q1 和 Q2",
            back_md="",
            client=fake,
            settings={"ai_embedding_dim": 3},
        )
        self.assertEqual(result["vector_error"], "embedding down")
        self.assertEqual(result["items"][0]["recommended_target_id"], exact_id)
        self.assertEqual(result["items"][1]["candidates"], [])

        vec_id = self._seed_card(group_id, "Q2 相似卡", vector=[1.0, 0.0, 0.0])
        fake_align_fail = FakeClient(
            embeddings_configured=True,
            embed_map={"Q2 是什么？": [1.0, 0.0, 0.0]},
            align_responses={"Q2 是什么？": AIError("align timeout")},
            split_response={
                "items": [
                    {"front_md": "Q1 是什么？", "back_md": ""},
                    {"front_md": "Q2 是什么？", "back_md": ""},
                ],
                "reason": "拆分",
            },
        )
        result2 = ai_split.suggest_split(
            card_id=source_id,
            group_id=group_id,
            front_md="Q1 和 Q2",
            back_md="",
            client=fake_align_fail,
            settings={"ai_embedding_dim": 3},
        )
        self.assertIsNone(result2["items"][1]["recommended_target_id"])
        self.assertEqual(
            [c["kp_id"] for c in result2["items"][1]["candidates"]], [vec_id]
        )

    def test_api_suggest_errors_and_target_kp_id_split(self):
        group_id = self._seed_group()
        card_id = self._seed_card(group_id, "复合题 A 和 B", "旧背面", mention=True)
        existing_id = self._seed_card(group_id, "已有 B 卡")
        pushed_id = self._seed_card(group_id, "已推送复合题", anki_note_id=1234)

        # 未配置 AI 时 detail 返回 false，suggest 返回 400
        detail = self.client.get(f"/api/cards/{card_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertFalse(detail.json()["ai_configured"])

        resp_missing = self.client.post("/api/cards/99999/split/suggest", json={})
        self.assertEqual(resp_missing.status_code, 404)
        self.assertEqual(resp_missing.json()["detail"], "卡片不存在")

        resp_pushed = self.client.post(f"/api/cards/{pushed_id}/split/suggest", json={})
        self.assertEqual(resp_pushed.status_code, 409)
        self.assertEqual(resp_pushed.json()["detail"], "这张卡已推送到 Anki，不能拆")

        resp_unconf = self.client.post(f"/api/cards/{card_id}/split/suggest", json={})
        self.assertEqual(resp_unconf.status_code, 400)
        self.assertEqual(
            resp_unconf.json()["detail"], "未配置 AI 模型，请先在设置页填写"
        )

        # 配置 AI 后，detail 返回 true，suggest 使用编辑器传入的新内容
        self._set_settings(
            ai_base_url="http://localhost:9999/v1",
            ai_chat_model="fake-model",
        )
        detail2 = self.client.get(f"/api/cards/{card_id}")
        self.assertTrue(detail2.json()["ai_configured"])

        fake = FakeClient(
            split_response={
                "items": [
                    {"front_md": "子题 A", "back_md": "A 段"},
                    {"front_md": "子题 B", "back_md": "B 段"},
                ],
                "reason": "拆成两题",
            }
        )
        with mock.patch("cardmine.ai.split.client_for", return_value=fake):
            resp = self.client.post(
                f"/api/cards/{card_id}/split/suggest",
                json={"front_md": "编辑后的正面", "back_md": "A 段\nB 段"},
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["needs_split"])
        self.assertIn("编辑后的正面", fake.chat_calls[0][2])
        self.assertIn("A 段\nB 段", fake.chat_calls[0][2])
        self.assertEqual(body["items"][0]["back_md"], "A 段")

        # POST /api/cards/{id}/split 透传 target_kp_id 并并入已有卡
        split_resp = self.client.post(
            f"/api/cards/{card_id}/split",
            json={
                "bind_index": 0,
                "items": [
                    {"front_md": "子题 A", "back_md": "A 段"},
                    {
                        "front_md": "子题 B 改写",
                        "back_md": "",
                        "target_kp_id": existing_id,
                    },
                ],
            },
        )
        self.assertEqual(split_resp.status_code, 200)
        split_body = split_resp.json()
        self.assertEqual(split_body["created_ids"], [])
        self.assertEqual(
            split_body["merged_into"],
            [{"front_md": "子题 B 改写", "kp_id": existing_id}],
        )
        self.assertEqual(split_body["copied_mentions"], 1)

    def test_split_prompt_forbids_adding_unrequested_dimensions(self):
        self.assertIn("严禁擅自给子卡添加原题未提及的新维度词", ai_split.SPLIT_SYSTEM)

    def test_api_refine_and_match_endpoints(self):
        group_id = self._seed_group()
        card_id = self._seed_card(
            group_id,
            "MyBatis的一级缓存和二级缓存以及懒加载机制是如何工作的？",
            "",
        )
        cache_id = self._seed_card(group_id, "MyBatis 一级缓存是如何工作的？")
        pushed_id = self._seed_card(group_id, "已推送卡", anki_note_id=5566)

        # 未配置 AI 时 refine 报 400，match 仍可跑精确匹配
        resp_refine_unconf = self.client.post(
            f"/api/cards/{card_id}/split/refine",
            json={
                "items": [{"front_md": "A", "back_md": ""}],
                "instruction": "去掉作用范围",
            },
        )
        self.assertEqual(resp_refine_unconf.status_code, 400)
        self.assertEqual(
            resp_refine_unconf.json()["detail"], "未配置 AI 模型，请先在设置页填写"
        )

        resp_match_unconf = self.client.post(
            f"/api/cards/{card_id}/split/match",
            json={
                "items": [
                    {"front_md": "MyBatis 一级缓存是如何工作的？", "back_md": ""},
                    {"front_md": "  ", "back_md": ""},
                ]
            },
        )
        self.assertEqual(resp_match_unconf.status_code, 200)
        matched_items = resp_match_unconf.json()["items"]
        self.assertEqual(matched_items[0]["recommended_target_id"], cache_id)
        self.assertEqual(matched_items[1]["candidates"], [])

        # 已推送卡同样拒绝 refine 与 match
        resp_pushed_refine = self.client.post(
            f"/api/cards/{pushed_id}/split/refine",
            json={"items": [], "instruction": "合并"},
        )
        self.assertEqual(resp_pushed_refine.status_code, 409)
        self.assertEqual(
            resp_pushed_refine.json()["detail"], "这张卡已推送到 Anki，不能拆"
        )
        resp_pushed_match = self.client.post(
            f"/api/cards/{pushed_id}/split/match",
            json={"items": [{"front_md": "x", "back_md": ""}]},
        )
        self.assertEqual(resp_pushed_match.status_code, 409)
        self.assertEqual(
            resp_pushed_match.json()["detail"], "这张卡已推送到 Anki，不能拆"
        )

        # 配置 AI 后 refine 携带草稿与历史指令，并自动重匹配已有卡
        self._set_settings(
            ai_base_url="http://localhost:9999/v1",
            ai_chat_model="fake-model",
        )
        fake = FakeClient(
            split_response={
                "items": [
                    {"front_md": "MyBatis 一级缓存是如何工作的？", "back_md": ""},
                    {"front_md": "MyBatis 二级缓存是如何工作的？", "back_md": ""},
                ],
                "reason": "已去掉作用范围并合并无关项",
            }
        )
        with mock.patch("cardmine.ai.split.client_for", return_value=fake):
            resp = self.client.post(
                f"/api/cards/{card_id}/split/refine",
                json={
                    "items": [
                        {
                            "front_md": "MyBatis 一级缓存的作用范围和工作机制是什么？",
                            "back_md": "",
                        },
                        {
                            "front_md": "MyBatis 二级缓存的作用范围和工作机制是什么？",
                            "back_md": "",
                        },
                    ],
                    "history": [
                        {"role": "assistant", "content": "初次拆分 3 条"},
                    ],
                    "instruction": "去掉「作用范围」",
                },
            )
        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["needs_split"])
        self.assertEqual(body["reason"], "已去掉作用范围并合并无关项")
        self.assertEqual(body["items"][0]["recommended_target_id"], cache_id)
        user_prompt = fake.chat_calls[0][2]
        self.assertIn("当前拆卡草稿", user_prompt)
        self.assertIn("此前沟通", user_prompt)
        self.assertIn("去掉「作用范围」", user_prompt)


if __name__ == "__main__":
    unittest.main()
