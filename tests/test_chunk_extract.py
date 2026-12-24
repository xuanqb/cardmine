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
from cardmine.api.collect import list_posts  # noqa: E402
from cardmine.api.settings import SettingsIn, load_settings, update_settings  # noqa: E402
from cardmine.collect.chunk import (  # noqa: E402
    CHUNK_MAX_ITEMS,
    MAX_CHUNKS,
    MAX_INPUT_CHARS,
    ChunkLimitError,
    build_extract_chunks,
)
from cardmine.collect.extract import extract_mentions, normalize_mentions  # noqa: E402
from cardmine.collect.merge import Merger  # noqa: E402
from cardmine.collect.service import (  # noqa: E402
    FetchReport,
    _manual_client,
    _process_post,
    retry_post,
)
from cardmine.review import split_card  # noqa: E402
from fastapi import HTTPException  # noqa: E402


SETTINGS = {
    "ai_base_url": "http://127.0.0.1:1/v1",
    "ai_api_key": "test",
    "ai_chat_model": "test",
    "ai_disable_thinking": True,
    "ai_thinking_param_mode": "reasoning_effort_none",
    "ai_embedding_model": "",
    "ai_embedding_base_url": "",
    "ai_embedding_api_key": "",
    "dup_high_threshold": 0.9,
    "dup_low_threshold": 0.8,
    "ai_embedding_dim": 4,
}


class ChunkSplitterTest(unittest.TestCase):
    def test_single_post_splits_by_section_and_density(self):
        lines = ["一面："]
        lines.extend(f"- 一面问题 {i}？" for i in range(1, 16))
        lines.append("二面：")
        lines.extend(f"- 二面问题 {i}？" for i in range(1, 6))
        lines.append("三面：")
        lines.extend(f"- 三面问题 {i}？" for i in range(1, 15))

        chunks = build_extract_chunks("\n".join(lines))

        self.assertEqual(len(chunks), 5)
        self.assertTrue(all(chunk.unit_no == 0 for chunk in chunks))
        self.assertEqual(
            [chunk.section for chunk in chunks],
            ["一面", "一面", "二面", "三面", "三面"],
        )
        # 一面第 1 块上限 12 条，第 2 块继承同 section 的只读上文
        self.assertEqual(len(chunks[0].body.splitlines()), CHUNK_MAX_ITEMS)
        self.assertEqual(chunks[0].overlap_prefix, "")
        self.assertIn("一面问题 12", chunks[1].overlap_prefix)
        # 切换 section 不带入上一轮次的上文
        self.assertEqual(chunks[2].overlap_prefix, "")
        self.assertEqual(chunks[3].overlap_prefix, "")
        self.assertIn("三面问题 12", chunks[4].overlap_prefix)

    def test_compilation_units_and_single_header_guard(self):
        single = "面经 01\n- 问题 A\n- 问题 B"
        single_chunks = build_extract_chunks(single)
        self.assertEqual(len(single_chunks), 1)
        self.assertEqual(single_chunks[0].unit_no, 0)

        compilation = "\n".join(
            [
                "面经 01",
                "面试岗位：后端",
                "- Redis 持久化机制？",
                "- MySQL 索引？",
                "面经 02",
                "面试岗位：后端",
                "- Redis 持久化机制？",
                "- 线程池参数？",
            ]
        )
        comp_chunks = build_extract_chunks(compilation)
        self.assertEqual(len(comp_chunks), 2)
        self.assertEqual([c.unit_no for c in comp_chunks], [1, 2])
        self.assertEqual(comp_chunks[0].unit_title, "面经 01")
        self.assertEqual(comp_chunks[1].unit_title, "面经 02")
        self.assertEqual(comp_chunks[1].overlap_prefix, "")

    def test_indented_subitems_stay_bound_to_parent(self):
        lines = []
        for i in range(1, 14):
            lines.append(f"- 主问题 {i}")
            lines.append(f"  - 追问 {i}.1")
            lines.append(f"  - 追问 {i}.2")

        chunks = build_extract_chunks("\n".join(lines))
        self.assertEqual(len(chunks), 2)
        self.assertIn("主问题 12\n  - 追问 12.1\n  - 追问 12.2", chunks[0].body)
        self.assertTrue(chunks[1].body.startswith("- 主问题 13"))

    def test_limits_chars_and_chunk_count(self):
        with self.assertRaises(ChunkLimitError):
            build_extract_chunks("x" * (MAX_INPUT_CHARS + 1))

        too_many_lines = "\n".join(f"- 问题 {i}？" for i in range(MAX_CHUNKS * CHUNK_MAX_ITEMS + 1))
        with self.assertRaises(ChunkLimitError):
            build_extract_chunks(too_many_lines)

    def test_extract_mentions_builds_meta_context_target_and_max_tokens(self):
        chunk = build_extract_chunks(
            "一面：\n" + "\n".join(f"- 问题 {i}？" for i in range(1, 15))
        )[1]
        captured = {}

        class FakeClient:
            def chat_json(self, system, user, **kwargs):
                captured["user"] = user
                captured["kwargs"] = kwargs
                return {
                    "mentions": [
                        {
                            "raw_question": "问题 13 是什么？",
                            "atomic_questions": ["问题 13 是什么？"],
                            "context": "",
                            "module": "Backend/Java",
                        }
                    ]
                }

        items = extract_mentions(
            FakeClient(),
            {"title": "字节面经", "author": "测试"},
            ["Backend/Java"],
            "Backend",
            chunk=chunk,
        )
        self.assertEqual(captured["kwargs"]["max_tokens"], 8192)
        self.assertIn("<meta>", captured["user"])
        self.assertNotIn("当前环节", captured["user"])
        self.assertIn("<context_readonly>", captured["user"])
        self.assertIn("<target>", captured["user"])
        self.assertIn("问题 12", captured["user"])
        self.assertEqual(items[0]["unit_no"], 0)
        self.assertEqual(
            set(items[0].keys()),
            {"question", "raw_question", "context", "module", "unit_no", "reusable"},
        )
        self.assertTrue(items[0]["reusable"])
        self.assertEqual(items[0]["raw_question"], "问题 13 是什么？")

    def test_normalize_mentions_marks_non_reusable_and_defaults_missing_flag(self):
        legacy = normalize_mentions(
            {
                "mentions": [
                    {
                        "raw_question": "问题 1 是什么？",
                        "atomic_questions": ["问题 1 是什么？"],
                        "context": "",
                        "module": "Backend/Java",
                    }
                ]
            }
        )
        self.assertTrue(legacy[0]["reusable"])
        self.assertNotIn("skip_reason", legacy[0])

        skipped = normalize_mentions(
            {
                "mentions": [
                    {
                        "raw_question": "请介绍你的实习经历。",
                        "atomic_questions": ["请介绍你的实习经历。", "还拆了一条？"],
                        "context": "",
                        "module": "Backend/非技术问题",
                        "reusable": False,
                        "skip_reason": "personal",
                        "skip_detail": "候选人个人经历",
                    },
                    {
                        "raw_question": "这个 200ms 是 P95 吗？",
                        "atomic_questions": ["这个 200ms 是 P95 吗？"],
                        "context": "接口从 2s 降到 200ms",
                        "module": "Backend/MySQL",
                        "reusable": False,
                        "skip_reason": "unknown",
                        "skip_detail": "",
                    },
                    {
                        "raw_question": "什么是 AQS？",
                        "atomic_questions": ["AQS 的原理是什么？"],
                        "context": "",
                        "module": "Backend/Java并发",
                        "reusable": True,
                        "skip_reason": "personal",
                        "skip_detail": "应忽略",
                    },
                ]
            }
        )
        self.assertEqual(len(skipped), 3)
        self.assertFalse(skipped[0]["reusable"])
        self.assertEqual(skipped[0]["skip_reason"], "personal")
        self.assertEqual(skipped[0]["skip_detail"], "候选人个人经历")
        self.assertEqual(skipped[0]["question"], "请介绍你的实习经历。")
        self.assertEqual(skipped[1]["skip_reason"], "other")
        self.assertIsNone(skipped[1]["skip_detail"])
        self.assertTrue(skipped[2]["reusable"])
        self.assertNotIn("skip_reason", skipped[2])
        self.assertNotIn("skip_detail", skipped[2])


class CheckpointAndUnitNoTest(unittest.TestCase):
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
            self.feed_id = conn.execute(
                "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
                "VALUES('https://example.com/rss', '牛客', 1, 60, ?)",
                (self.group_id,),
            ).lastrowid
        sleep_patcher = mock.patch("cardmine.collect.service.time.sleep")
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def _restore_config(self):
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        ) = self._saved

    def _insert_post(self, title: str, clean_md: str) -> int:
        with closing(db.connect()) as conn, conn:
            return int(
                conn.execute(
                    "INSERT INTO post(guid, feed_id, title, clean_md, fetched_at, ai_status) "
                    "VALUES(?, ?, ?, ?, '2026-12-07T00:00:00+00:00', 'pending')",
                    (f"guid-{title}-{len(clean_md)}", self.feed_id, title, clean_md),
                ).lastrowid
            )

    def test_checkpoint_resumes_from_failed_chunk_without_recomputing_done(self):
        clean_md = "一面：\n" + "\n".join(f"- 一面问题 {i}？" for i in range(1, 16))
        post_id = self._insert_post("字节一面", clean_md)
        calls: list[int] = []

        def first_run(client, post, module_paths, group_path=None, chunk=None):
            calls.append(chunk.chunk_index)
            if chunk.chunk_index == 1:
                raise AIError("chunk 1 boom")
            return [
                {
                    "question": "一面问题 1？",
                    "context": None,
                    "module": "Backend/Java",
                    "unit_no": chunk.unit_no,
                }
            ]

        client = _manual_client(SETTINGS)
        self.assertTrue(client.disable_thinking)
        self.assertEqual(client.thinking_param_mode, "reasoning_effort_none")

        with (
            mock.patch("cardmine.collect.service.extract_mentions", side_effect=first_run),
            closing(db.connect()) as conn,
        ):
            merger = Merger(conn, client, SETTINGS)
            _process_post(conn, merger, client, post_id, FetchReport())

            post_row = conn.execute(
                "SELECT ai_status, ai_attempts, ai_error FROM post WHERE id = ?",
                (post_id,),
            ).fetchone()
            self.assertEqual(post_row["ai_status"], "failed")
            self.assertEqual(post_row["ai_attempts"], 1)
            self.assertIn("分块 2/2 失败", post_row["ai_error"])
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS v FROM mention WHERE post_id = ?", (post_id,)
                ).fetchone()["v"],
                0,
            )
            chunk_rows = conn.execute(
                "SELECT chunk_index, status FROM extract_chunk WHERE post_id = ? ORDER BY chunk_index",
                (post_id,),
            ).fetchall()
            self.assertEqual(
                [(r["chunk_index"], r["status"]) for r in chunk_rows],
                [(0, "done"), (1, "failed")],
            )

        calls.clear()

        def second_run(client, post, module_paths, group_path=None, chunk=None):
            calls.append(chunk.chunk_index)
            return [
                {
                    "question": "一面问题 13？",
                    "context": None,
                    "module": "Backend/Java",
                    "unit_no": chunk.unit_no,
                }
            ]

        with mock.patch("cardmine.collect.service.extract_mentions", side_effect=second_run):
            result = retry_post(SETTINGS, post_id)

        # chunk 0 已缓存 done，只跑了 chunk 1
        self.assertEqual(calls, [1])
        self.assertEqual(result["mentions"], 2)
        with closing(db.connect()) as conn:
            post_row = conn.execute(
                "SELECT ai_status, ai_error, ai_attempts FROM post WHERE id = ?",
                (post_id,),
            ).fetchone()
            self.assertEqual(post_row["ai_status"], "done")
            self.assertIsNone(post_row["ai_error"])
            self.assertEqual(post_row["ai_attempts"], 0)
            self.assertEqual(
                conn.execute(
                    "SELECT COUNT(*) AS v FROM extract_chunk WHERE post_id = ?",
                    (post_id,),
                ).fetchone()["v"],
                0,
            )

    def test_compilation_allows_same_question_across_units_and_keeps_split_units(self):
        clean_md = "\n".join(
            [
                "面经 01",
                "- Redis 持久化有哪些方式？",
                "面经 02",
                "- Redis 持久化有哪些方式？",
                "- A、B 分别是什么？",
            ]
        )
        post_id = self._insert_post("快手合集", clean_md)

        def fake_extract(client, post, module_paths, group_path=None, chunk=None):
            if chunk.unit_no == 1:
                return [
                    {
                        "question": "Redis 持久化有哪些方式？",
                        "context": None,
                        "module": "Backend/Redis",
                        "unit_no": 1,
                    },
                    {
                        "question": "Redis 持久化有哪些方式？",
                        "context": None,
                        "module": "Backend/Redis",
                        "unit_no": 1,
                    },
                ]
            return [
                {
                    "question": "Redis 持久化有哪些方式？",
                    "context": None,
                    "module": "Backend/Redis",
                    "unit_no": 2,
                },
                {
                    "question": "A、B 分别是什么？",
                    "context": None,
                    "module": "Backend/Redis",
                    "unit_no": 2,
                },
            ]

        with mock.patch("cardmine.collect.service.extract_mentions", side_effect=fake_extract):
            result = retry_post(SETTINGS, post_id)

        self.assertEqual(result["mentions"], 3)
        posts_resp = list_posts()
        self.assertEqual(posts_resp["items"][0]["mentions"], 3)

        with closing(db.connect()) as conn:
            redis_kp = conn.execute(
                "SELECT id FROM knowledge_point WHERE front_md = 'Redis 持久化有哪些方式？'"
            ).fetchone()
            self.assertIsNotNone(redis_kp)
            mention_units = [
                row["unit_no"]
                for row in conn.execute(
                    "SELECT unit_no FROM mention WHERE kp_id = ? ORDER BY unit_no",
                    (redis_kp["id"],),
                ).fetchall()
            ]
            self.assertEqual(mention_units, [1, 2])

            compound_kp = conn.execute(
                "SELECT id FROM knowledge_point WHERE front_md = 'A、B 分别是什么？'"
            ).fetchone()

        # 拆卡复制提及也要兼容 unit_no
        split_card(
            compound_kp["id"],
            [
                {"front_md": "A 是什么？", "back_md": ""},
                {"front_md": "B 是什么？", "back_md": ""},
            ],
        )

    def test_settings_validates_thinking_param_mode(self):
        updated = update_settings(SettingsIn(ai_thinking_param_mode="thinking_disabled"))
        self.assertEqual(updated["ai_thinking_param_mode"], "thinking_disabled")
        self.assertEqual(load_settings()["ai_thinking_param_mode"], "thinking_disabled")
        with self.assertRaises(HTTPException) as ctx:
            update_settings(SettingsIn(ai_thinking_param_mode="invalid_mode"))
        self.assertEqual(ctx.exception.status_code, 400)

    def test_migration_018_upgrades_existing_mentions_and_indexes(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as mig_tmp:
            old_db = Path(mig_tmp) / "v17.db"
            saved_db = config.DB_PATH
            config.DB_PATH = old_db
            try:
                conn = sqlite3.connect(old_db)
                for path in sorted(db.MIGRATIONS_DIR.glob("*.sql")):
                    version = int(path.name.split("_", 1)[0])
                    if version <= 17:
                        conn.executescript(
                            f"BEGIN;\n{path.read_text(encoding='utf-8')}\n"
                            f"PRAGMA user_version = {version};\nCOMMIT;"
                        )
                feed_id = conn.execute(
                    "INSERT INTO feed(url, name, enabled, interval_minutes) "
                    "VALUES('https://e.com/rss', 'RSS', 1, 60)"
                ).lastrowid
                post_id = conn.execute(
                    "INSERT INTO post(guid, feed_id, title, fetched_at) "
                    "VALUES('g1', ?, 'T', '2026-12-01T00:00:00+00:00')",
                    (feed_id,),
                ).lastrowid
                kp_id = conn.execute(
                    "INSERT INTO knowledge_point(front_md, back_md, front_norm, created_at, updated_at) "
                    "VALUES('Q1', '', 'q1', '2026-12-01T00:00:00+00:00', '2026-12-01T00:00:00+00:00')"
                ).lastrowid
                conn.execute(
                    "INSERT INTO mention(post_id, seq, raw_text, topic, kp_id, status, created_at) "
                    "VALUES(?, 1, 'Q1', 'tech', ?, 'attached', '2026-12-01T00:00:00+00:00')",
                    (post_id, kp_id),
                )
                conn.commit()
                conn.close()

                db.init_db()
                db.init_db()

                with closing(db.connect()) as check:
                    self.assertGreaterEqual(
                        check.execute("PRAGMA user_version").fetchone()[0], 18
                    )
                    row = check.execute("SELECT unit_no FROM mention").fetchone()
                    self.assertEqual(row["unit_no"], 0)
                    # 允许同一 post_id、同一 raw_text、同一 kp_id 在不同 unit_no 共存
                    check.execute(
                        "INSERT INTO mention(post_id, unit_no, seq, raw_text, kp_id, status, created_at) "
                        "VALUES(?, 1, 2, 'Q1', ?, 'attached', '2026-12-01T00:00:00+00:00')",
                        (post_id, kp_id),
                    )
                    with self.assertRaises(sqlite3.IntegrityError):
                        check.execute(
                            "INSERT INTO mention(post_id, unit_no, seq, raw_text, kp_id, status, created_at) "
                            "VALUES(?, 1, 3, 'Q1', ?, 'attached', '2026-12-01T00:00:00+00:00')",
                            (post_id, kp_id),
                        )
            finally:
                config.DB_PATH = saved_db

    def test_llm_verified_attach_records_alias_and_skips_repeat_llm(self):
        vec_settings = {
            **SETTINGS,
            "ai_embedding_model": "embed-test",
            "dup_high_threshold": 0.9,
            "dup_low_threshold": 0.8,
            "ai_embedding_dim": 4,
        }
        vectors = {
            "请做一下自我介绍": [1.0, 0.0, 0.0, 0.0],
            "简单自我介绍一下": [0.99, 0.14, 0.0, 0.0],
        }

        class FakeEmbedClient:
            configured = True
            embeddings_configured = True

            def __init__(self):
                self.embed_calls = 0
                self.chat_calls = 0

            def embed(self, texts):
                self.embed_calls += 1
                return [vectors[t] for t in texts]

            def chat_json(self, system, user, **kwargs):
                self.chat_calls += 1
                return {"same": True, "reason": "都是自我介绍"}

        fake_client = FakeEmbedClient()
        with closing(db.connect()) as conn, conn:
            kp_id = conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, back_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('请做一下自我介绍', '', '请做一下自我介绍', ?, "
                "'2026-12-07T00:00:00+00:00', '2026-12-07T00:00:00+00:00')",
                (self.group_id,),
            ).lastrowid
            post_id = conn.execute(
                "INSERT INTO post(guid, feed_id, title, fetched_at) "
                "VALUES('g-alias', ?, 'T', '2026-12-07T00:00:00+00:00')",
                (self.feed_id,),
            ).lastrowid

            merger = Merger(conn, fake_client, vec_settings)
            merger.backfill()
            fake_client.embed_calls = 0

            # 首次出现变体：计算向量并调 1 次 LLM 复核
            m1 = conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, status, created_at) "
                "VALUES(?, 1, 1, '简单自我介绍一下', 'pending', '2026-12-07T00:00:00+00:00')",
                (post_id,),
            ).lastrowid
            action1, got1 = merger.resolve(
                "简单自我介绍一下", None, m1, self.group_id
            )
            self.assertEqual((action1, got1), ("attached", kp_id))
            self.assertEqual(fake_client.embed_calls, 1)
            self.assertEqual(fake_client.chat_calls, 1)

            alias_row = conn.execute(
                "SELECT owner_kp_id, front_md, merge_action_id, embed_dim, embedding "
                "FROM kp_alias WHERE front_norm = '简单自我介绍一下' AND group_id = ?",
                (self.group_id,),
            ).fetchone()
            self.assertIsNotNone(alias_row)
            self.assertEqual(alias_row["owner_kp_id"], kp_id)
            self.assertIsNone(alias_row["merge_action_id"])
            self.assertEqual(alias_row["embed_dim"], 4)
            self.assertIsNotNone(alias_row["embedding"])

            # 再次出现同一变体：直接命中别名表，不调 embed、不调 LLM
            m2 = conn.execute(
                "INSERT INTO mention(post_id, unit_no, seq, raw_text, status, created_at) "
                "VALUES(?, 2, 2, '简单自我介绍一下', 'pending', '2026-12-07T00:00:00+00:00')",
                (post_id,),
            ).lastrowid
            action2, got2 = merger.resolve(
                "简单自我介绍一下", None, m2, self.group_id
            )
            self.assertEqual((action2, got2), ("attached", kp_id))
            self.assertEqual(fake_client.embed_calls, 1)
            self.assertEqual(fake_client.chat_calls, 1)

    def test_dedup_chunk_mentions_normalizes_punctuation_and_casing(self):
        from cardmine.collect.extract import normalize_mentions
        from cardmine.collect.service import _dedup_chunk_mentions

        raw = normalize_mentions(
            {
                "mentions": [
                    {
                        "question": "有 6 个作业如何调度？",
                        "context": "",
                        "module": "Backend/Java",
                    },
                    {
                        "question": "有6个作业如何调度?",
                        "context": "",
                        "module": "Backend/Java",
                    },
                ]
            },
            unit_no=0,
        )
        self.assertEqual(len(raw), 1)

        deduped = _dedup_chunk_mentions(
            [
                {"question": "Redis 持久化方式？", "unit_no": 0},
                {"question": "redis 持久化方式?", "unit_no": 0},
                {"question": "redis 持久化方式?", "unit_no": 1},
            ]
        )
        self.assertEqual(len(deduped), 2)
        self.assertEqual([item["unit_no"] for item in deduped], [0, 1])

    def test_two_layer_normalize_defenses_and_legacy_compat(self):
        from cardmine.collect.extract import MAX_ATOMIC_PER_MENTION, normalize_mentions

        raw_q = "synchronized 与 ReentrantLock 有什么区别？锁升级过程是什么？为什么废弃偏向锁？"
        items = normalize_mentions(
            {
                "mentions": [
                    {
                        "raw_question": raw_q,
                        "atomic_questions": [
                            "synchronized 与 ReentrantLock 有什么区别？",
                            "synchronized 的锁升级过程是怎样的？",
                            "synchronized 与 ReentrantLock 有什么区别?",  # 同条内重复
                            "a",  # 过短过滤
                            "为什么 JDK 15 中废弃了偏向锁？",
                        ],
                        "context": "",
                        "module": "Backend/Java并发",
                    },
                    {
                        # atomic_questions 为空 → 回退到 [raw_question]
                        "raw_question": "什么是 CAP 定理？",
                        "atomic_questions": [],
                        "context": "",
                        "module": "Backend/分布式",
                    },
                    {
                        # 超过单条上限 MAX_ATOMIC_PER_MENTION 截断
                        "raw_question": "超大合集问句",
                        "atomic_questions": [f"原子题 {i}？" for i in range(10)],
                        "context": "",
                        "module": "Backend/Java",
                    },
                    {
                        # 旧缓存扁平格式兼容
                        "question": "旧缓存问题？",
                        "context": None,
                        "module": "Backend/MySQL",
                    },
                ]
            },
            unit_no=2,
        )
        syn_items = [x for x in items if x["raw_question"] == raw_q]
        self.assertEqual(len(syn_items), 3)
        self.assertTrue(all(x["unit_no"] == 2 for x in syn_items))

        cap_items = [x for x in items if x["raw_question"] == "什么是 CAP 定理？"]
        self.assertEqual([x["question"] for x in cap_items], ["什么是 CAP 定理？"])

        capped = [x for x in items if x["raw_question"] == "超大合集问句"]
        self.assertEqual(len(capped), MAX_ATOMIC_PER_MENTION)

        legacy = [x for x in items if x["question"] == "旧缓存问题？"]
        self.assertEqual(len(legacy), 1)
        self.assertEqual(legacy[0]["raw_question"], "旧缓存问题？")

    def test_store_mentions_shares_seq_and_dedups_same_card_collision(self):
        from cardmine.collect.service import _store_mentions

        raw_q = "synchronized 区别与锁升级是什么？"
        post_id = self._insert_post("并发合集", raw_q)
        with closing(db.connect()) as conn, conn:
            group_row = conn.execute(
                "SELECT * FROM module WHERE id = ?", (self.group_id,)
            ).fetchone()
            # 预先建好已有卡，并让两条原子问句都精确命中同一张卡
            existing_kp = conn.execute(
                "INSERT INTO knowledge_point(front_md, back_md, front_norm, group_id, created_at, updated_at) "
                "VALUES('考点A', '', '考点a', ?, '2026-12-19T00:00:00+00:00', '2026-12-19T00:00:00+00:00')",
                (self.group_id,),
            ).lastrowid
            client = _manual_client(SETTINGS)
            merger = Merger(conn, client, SETTINGS)
            report = FetchReport()
            stored = _store_mentions(
                conn,
                merger,
                post_id,
                group_row,
                self.group_id,
                [
                    {
                        "question": "考点A",
                        "raw_question": raw_q,
                        "context": None,
                        "module": "Backend/Java",
                        "unit_no": 0,
                    },
                    {
                        "question": "考点A？",  # 与上一条命中同一张卡 → 应自然去重
                        "raw_question": raw_q,
                        "context": None,
                        "module": "Backend/Java",
                        "unit_no": 0,
                    },
                    {
                        "question": "考点B",
                        "raw_question": raw_q,
                        "context": None,
                        "module": "Backend/Java",
                        "unit_no": 0,
                    },
                ],
                report,
            )
            self.assertEqual(len(stored), 2)
            self.assertEqual(report.mentions, 2)
            rows = conn.execute(
                "SELECT seq, raw_text, kp_id FROM mention WHERE post_id = ? ORDER BY id",
                (post_id,),
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual({r["seq"] for r in rows}, {1})
            self.assertEqual({r["raw_text"] for r in rows}, {raw_q})
            self.assertEqual(rows[0]["kp_id"], existing_kp)

        # 面经列表的 mentions 按 (unit_no, raw_text) 计为 1 题
        posts_resp = list_posts()
        self.assertEqual(posts_resp["items"][0]["mentions"], 1)


if __name__ == "__main__":
    unittest.main()
