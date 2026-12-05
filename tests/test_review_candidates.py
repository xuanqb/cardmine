import struct
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db, review  # noqa: E402
from cardmine.anki.client import AnkiError  # noqa: E402
from cardmine.api import review as api_review  # noqa: E402
from cardmine.importer import markdown as md_importer  # noqa: E402
from cardmine.importer import service as apkg_importer  # noqa: E402
from cardmine.importer.apkg import Note, Package  # noqa: E402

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
                "INSERT INTO kp_embedding_meta(kp_id, front_norm) VALUES(?, ?)",
                (k1, "G1卡A"),
            )
            conn.execute(
                "INSERT INTO kp_embedding(kp_id, dim, vector) VALUES(?, ?, ?)",
                (k2, dim, pack(basis(1, primary=0.96))),
            )
            conn.execute(
                "INSERT INTO kp_embedding_meta(kp_id, front_norm) VALUES(?, ?)",
                (k2, "G1卡B"),
            )
            conn.execute(
                "INSERT INTO kp_embedding(kp_id, dim, vector) VALUES(?, ?, ?)",
                (k3, dim, pack(basis(63))),
            )
            conn.execute(
                "INSERT INTO kp_embedding_meta(kp_id, front_norm) VALUES(?, ?)",
                (k3, "G1卡C"),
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
                conn.execute(
                    "INSERT INTO kp_embedding_meta(kp_id, front_norm) VALUES(?, ?)",
                    (kid, f"G2卡{idx}"),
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

    def test_merge_concatenates_backs_by_default(self):
        cand_id, kps = self._seed_back_pair()
        review.resolve_candidate(cand_id, "merge", keep_side="left")
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT back_md FROM knowledge_point WHERE id = ?", (kps["左卡"],)
            ).fetchone()
        self.assertEqual(row["back_md"], "左侧答案\n\n---\n\n右侧答案")

    def test_merge_keeps_back_of_chosen_side_only(self):
        cand_id, kps = self._seed_back_pair()
        review.resolve_candidate(cand_id, "merge", keep_side="left", back_mode="right")
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT back_md FROM knowledge_point WHERE id = ?", (kps["左卡"],)
            ).fetchone()
            discarded = conn.execute(
                "SELECT 1 FROM knowledge_point WHERE id = ?", (kps["右卡"],)
            ).fetchone()
        self.assertEqual(row["back_md"], "右侧答案")
        self.assertIsNone(discarded)

    def test_merge_deduplicates_sentence_shared_by_both_cards(self):
        cand_id, kps = self._seed_back_pair()
        with closing(db.connect()) as conn, conn:
            original = conn.execute(
                "SELECT post_id, seq, raw_text FROM mention WHERE kp_id = ?",
                (kps["右卡"],),
            ).fetchone()
            conn.execute(
                "INSERT INTO mention(post_id, seq, raw_text, topic, kp_id, status, created_at) "
                "VALUES(?, ?, ?, 'tech', ?, 'attached', ?)",
                (
                    original["post_id"],
                    original["seq"],
                    original["raw_text"],
                    kps["左卡"],
                    TS,
                ),
            )

        review.resolve_candidate(cand_id, "merge", keep_side="left")

        with closing(db.connect()) as conn:
            rows = conn.execute(
                "SELECT kp_id FROM mention WHERE post_id = ? AND raw_text = ?",
                (original["post_id"], original["raw_text"]),
            ).fetchall()
        self.assertEqual([row["kp_id"] for row in rows], [kps["左卡"]])

    def test_merge_cards_deduplicates_sentence_shared_by_sources(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "手工合并", ["存活卡", "来源卡"])
            original = conn.execute(
                "SELECT post_id, seq, raw_text FROM mention WHERE kp_id = ?",
                (kps["来源卡"],),
            ).fetchone()
            conn.execute(
                "INSERT INTO mention(post_id, seq, raw_text, topic, kp_id, status, created_at) "
                "VALUES(?, ?, ?, 'tech', ?, 'attached', ?)",
                (
                    original["post_id"],
                    original["seq"],
                    original["raw_text"],
                    kps["存活卡"],
                    TS,
                ),
            )

        review.merge_cards(kps["存活卡"], [kps["来源卡"]])

        with closing(db.connect()) as conn:
            rows = conn.execute(
                "SELECT kp_id FROM mention WHERE post_id = ? AND raw_text = ?",
                (original["post_id"], original["raw_text"]),
            ).fetchall()
        self.assertEqual([row["kp_id"] for row in rows], [kps["存活卡"]])

    def _seed_back_pair(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "背面取舍", ["左卡", "右卡"])
            for question, back in (("左卡", "左侧答案"), ("右卡", "右侧答案")):
                conn.execute(
                    "UPDATE knowledge_point SET back_md = ? WHERE id = ?",
                    (back, kps[question]),
                )
            cand_id = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.9, ?)",
                (kps["左卡"], kps["右卡"], TS),
            ).lastrowid
        return cand_id, kps

    def test_merge_transfers_unique_target_sync_and_reports_unclaimed_notes(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "同步合并", ["保留卡", "被合并卡"])
            survivor_id = kps["保留卡"]
            discarded_id = kps["被合并卡"]
            target2_id = conn.execute(
                "INSERT INTO anki_target(name, base_url, enabled, sort, created_at) "
                "VALUES('副账号', 'http://anki-2:8765/api', 1, 1, ?)",
                (TS,),
            ).lastrowid
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 101)",
                (survivor_id,),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id, last_error) "
                "VALUES(?, ?, NULL, 'pending')",
                (survivor_id, target2_id),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 201)",
                (discarded_id,),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, ?, 202)",
                (discarded_id, target2_id),
            )
            cand_id = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.95, ?)",
                (survivor_id, discarded_id, TS),
            ).lastrowid

        result = review.resolve_candidate(cand_id, "merge", keep_side="left")
        self.assertEqual(len(result["unclaimed_notes"]), 1)
        self.assertEqual(result["unclaimed_notes"][0]["target_id"], 1)
        self.assertEqual(result["unclaimed_notes"][0]["note_id"], 201)

        with closing(db.connect()) as conn:
            rows = {
                int(r["target_id"]): r["anki_note_id"]
                for r in conn.execute(
                    "SELECT target_id, anki_note_id FROM anki_sync WHERE kp_id = ?",
                    (survivor_id,),
                )
            }
        self.assertEqual(rows, {1: 101, target2_id: 202})

    def test_resolve_api_deletes_unclaimed_notes_and_undo_clears_deleted_note_id(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "API合并", ["存活", "冗余"])
            survivor_id = kps["存活"]
            discarded_id = kps["冗余"]
            target2_id = conn.execute(
                "INSERT INTO anki_target(name, base_url, enabled, sort, created_at) "
                "VALUES('副账号', 'http://anki-2:8765/api', 1, 1, ?)",
                (TS,),
            ).lastrowid
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 301)",
                (survivor_id,),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 401)",
                (discarded_id,),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, ?, 402)",
                (discarded_id, target2_id),
            )
            cand_id = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.96, ?)",
                (survivor_id, discarded_id, TS),
            ).lastrowid

        deleted_calls: list[tuple[str, list[int]]] = []

        class FakeAnkiClient:
            def __init__(self, base_url, **kwargs):
                self.base_url = base_url

            def call(self, action, timeout=60, **params):
                self.action = action
                deleted_calls.append((self.base_url, list(params["notes"])))
                return None

        with mock.patch("cardmine.anki.service.AnkiClient", FakeAnkiClient):
            res = api_review.resolve_candidate(
                cand_id, api_review.ResolveIn(action="merge", keep_side="left")
            )

        self.assertEqual(res["deleted_notes"], [401])
        self.assertEqual(res["note_delete_errors"], [])
        self.assertEqual(len(deleted_calls), 1)
        self.assertEqual(deleted_calls[0][1], [401])

        review.undo_action(res["action_id"])
        with closing(db.connect()) as conn:
            restored_syncs = {
                int(r["target_id"]): dict(r)
                for r in conn.execute(
                    "SELECT target_id, anki_note_id, force_push FROM anki_sync WHERE kp_id = ?",
                    (discarded_id,),
                )
            }
        self.assertIsNone(restored_syncs[1]["anki_note_id"])
        self.assertEqual(restored_syncs[1]["force_push"], 1)
        self.assertEqual(restored_syncs[target2_id]["anki_note_id"], 402)

    def test_resolve_api_survives_anki_delete_failure(self):
        with closing(db.connect()) as conn, conn:
            kps = self._seed(conn, "离线删除", ["主卡", "旧卡"])
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 501)",
                (kps["主卡"],),
            )
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) VALUES(?, 1, 601)",
                (kps["旧卡"],),
            )
            cand_id = conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, created_at) "
                "VALUES(?, ?, 0.96, ?)",
                (kps["主卡"], kps["旧卡"], TS),
            ).lastrowid

        class OfflineAnkiClient:
            def __init__(self, base_url, **kwargs):
                pass

            def call(self, action, timeout=60, **params):
                raise AnkiError("connection refused")

        with mock.patch("cardmine.anki.service.AnkiClient", OfflineAnkiClient):
            res = api_review.resolve_candidate(
                cand_id, api_review.ResolveIn(action="merge", keep_side="left")
            )

        self.assertEqual(res["deleted_notes"], [])
        self.assertEqual(len(res["note_delete_errors"]), 1)
        self.assertIn("601", res["note_delete_errors"][0])

        review.undo_action(res["action_id"])
        with closing(db.connect()) as conn:
            note_id = conn.execute(
                "SELECT anki_note_id FROM anki_sync WHERE kp_id = ? AND target_id = 1",
                (kps["旧卡"],),
            ).fetchone()["anki_note_id"]
        self.assertEqual(note_id, 601)

    def test_apkg_and_markdown_importers_skip_merged_aliases(self):
        with closing(db.connect()) as conn, conn:
            g_id = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, '前端', '前端')"
            ).lastrowid
            owner_id = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                "VALUES('攻击--web前端有哪些常见的攻击方式', '攻击--web前端有哪些常见的攻击方式', ?, ?, ?, ?)",
                (g_id, g_id, TS, TS),
            ).lastrowid
            conn.execute(
                "INSERT INTO kp_alias(owner_kp_id, front_md, front_norm, module_id, group_id, merge_action_id, created_at) "
                "VALUES(?, 'web前端有哪些常见的攻击方式', 'web前端有哪些常见的攻击方式', ?, ?, 1, ?)",
                (owner_id, g_id, g_id, TS),
            )

        class DummyModel:
            def __init__(self):
                self.fields = ["Front", "Back"]
                self.name = "Basic"

        pkg_file = Path(self.tmp.name) / "empty.apkg"
        import zipfile

        with zipfile.ZipFile(pkg_file, "w"):
            pass
        pkg = Package(
            path=pkg_file,
            workdir=Path(self.tmp.name),
            models={1: DummyModel()},
            decks={1: "前端"},
            notes=[
                Note(id=1, model_id=1, deck="前端", fields=["web前端有哪些常见的攻击方式", "ans"]),
            ],
            media={},
        )
        apkg_report = apkg_importer._import_package(pkg, lambda *_: None)
        self.assertEqual(apkg_report.cards_new, 0)
        self.assertEqual(apkg_report.cards_skipped, 1)

        md_bytes = "## 安全\n\n### web前端有哪些常见的攻击方式\n\n答案\n".encode("utf-8")
        md_report = md_importer.run_markdown_import(
            "notes.md", md_bytes, module_path="前端"
        )
        self.assertEqual(md_report.cards_new, 0)
        self.assertEqual(md_report.cards_skipped, 1)


if __name__ == "__main__":
    unittest.main()
