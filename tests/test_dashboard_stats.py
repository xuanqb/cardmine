import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db  # noqa: E402
from cardmine.anki import targets  # noqa: E402
from cardmine.anki.client import AnkiError  # noqa: E402
from cardmine.api import anki as anki_api  # noqa: E402
from cardmine.api import cards as cards_api  # noqa: E402
from cardmine.api import stats  # noqa: E402
from cardmine.importer.textfmt import normalize_front  # noqa: E402


class DashboardStatsTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        root = Path(self.tmpdir.name)
        self._saved = (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        )
        config.DATA_DIR = root
        config.DB_PATH = root / "test.db"
        config.MEDIA_DIR = root / "media"
        config.BACKUP_DIR = root / "backups"
        self.addCleanup(self._restore_config)
        self.addCleanup(self.tmpdir.cleanup)

        db.init_db()
        with closing(db.connect()) as conn, conn:
            cursor = conn.execute(
                "INSERT INTO module(parent_id, name, path, sort, created_by) "
                "VALUES(NULL, 'Backend', 'Backend', 0, 'manual')"
            )
            self.group_id = cursor.lastrowid
            conn.execute(
                "INSERT INTO group_target(group_id, target_id) VALUES(?, 1)",
                (self.group_id,),
            )

    def _restore_config(self):
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        ) = self._saved

    def _add_card(self, front, back, status="ready"):
        with closing(db.connect()) as conn, conn:
            cursor = conn.execute(
                """
                INSERT INTO knowledge_point
                  (front_md, back_md, front_norm, module_id, group_id, status,
                   origin, created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, 'crawl', '2026-01-01T00:00:00+00:00',
                       '2026-01-01T00:00:00+00:00')
                """,
                (
                    front,
                    back,
                    normalize_front(front),
                    self.group_id,
                    self.group_id,
                    status,
                ),
            )
            return cursor.lastrowid

    def test_dashboard_does_not_probe_anki_and_caches_media_scan(self):
        self._add_card("问题1", "回答 ![图](missing.png)")

        with mock.patch.object(
            stats, "AnkiClient", side_effect=AssertionError("dashboard 不应连接 Anki")
        ):
            first = stats.dashboard()
            self.assertNotIn("anki", first)
            self.assertEqual(first["cards"]["ready"], 1)
            self.assertEqual(first["cards"]["pending_push"], 1)
            self.assertEqual(first["media"]["missing_count"], 1)

            with mock.patch.object(
                stats,
                "local_media_refs",
                side_effect=AssertionError("命中缓存后不应重复扫正则"),
            ):
                second = stats.dashboard()
                self.assertEqual(second["media"]["missing_count"], 1)

        (config.MEDIA_DIR / "missing.png").write_bytes(b"png")
        third = stats.dashboard()
        self.assertEqual(third["media"]["missing_count"], 0)

    def test_sync_brief_skips_anki_and_media_scan(self):
        self._add_card("问题1", "回答 ![图](missing.png)")
        with mock.patch.object(
            stats, "AnkiClient", side_effect=AssertionError("不应连接 Anki")
        ), mock.patch.object(
            stats, "_media_status", side_effect=AssertionError("不应扫描媒体")
        ):
            brief = stats.sync_brief()
        self.assertEqual(brief["cards"]["pending_push"], 1)
        self.assertEqual(brief["sync"]["failed"], 0)

    def test_dashboard_alerts_include_action_links(self):
        empty = stats.dashboard()
        self.assertTrue(any(a.get("href") == "/import" for a in empty["alerts"]))

        kp1 = self._add_card("问题A", "回答A")
        kp2 = self._add_card("问题B", "回答B")
        with closing(db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, score, status, created_at) "
                "VALUES(?, ?, 0.9, 'pending', '2026-01-01T00:00:00+00:00')",
                (kp1, kp2),
            )
            conn.execute(
                "INSERT INTO sync_conflict(kp_id, target_id, kind, system_front, system_back, status, created_at) "
                "VALUES(?, 1, 'edit', '问题A', '回答A', 'pending', '2026-01-01T00:00:00+00:00')",
                (kp1,),
            )
        data = stats.dashboard()
        hrefs = {a.get("href") for a in data["alerts"]}
        self.assertIn("/review", hrefs)
        self.assertIn("/settings#conflicts", hrefs)

    def test_anki_probe_three_states(self):
        with closing(db.connect()) as conn, conn:
            targets.update_target(conn, 1, enabled=0)
        unconf = stats.anki_probe()
        self.assertEqual(unconf["state"], "unconfigured")
        self.assertFalse(unconf["connected"])

        with closing(db.connect()) as conn, conn:
            targets.update_target(conn, 1, name="主账号", base_url="http://t1", enabled=1)
            targets.create_target(conn, "副账号", "http://t2", enabled=1)

        class FakePingClient:
            def __init__(self, url, conflict_guard=True):
                self.url = url

            def ping(self, timeout=1.5):
                if self.url == "http://t1":
                    return 6
                raise AnkiError("连接超时")

        with mock.patch.object(stats, "AnkiClient", FakePingClient):
            partial = stats.anki_probe()
        self.assertEqual(partial["state"], "partial")
        self.assertFalse(partial["connected"])
        self.assertEqual(partial["connected_count"], 1)
        self.assertEqual(partial["total"], 2)
        self.assertIn("副账号", partial["error"])

        class AllOkClient:
            def __init__(self, url, conflict_guard=True):
                self.url = url

            def ping(self, timeout=1.5):
                return 6

        with mock.patch.object(stats, "AnkiClient", AllOkClient):
            ok = stats.anki_probe()
        self.assertEqual(ok["state"], "connected")
        self.assertTrue(ok["connected"])
        self.assertEqual(ok["connected_count"], 2)
        self.assertIsNone(ok["error"])

        class AllFailClient:
            def __init__(self, url, conflict_guard=True):
                self.url = url

            def ping(self, timeout=1.5):
                raise AnkiError("拒绝连接")

        with mock.patch.object(stats, "AnkiClient", AllFailClient):
            down = stats.anki_probe()
        self.assertEqual(down["state"], "disconnected")
        self.assertFalse(down["connected"])
        self.assertEqual(down["connected_count"], 0)

    def test_anki_status_probe_modes(self):
        calls = []

        class SpyClient:
            def __init__(self, url, conflict_guard=True):
                pass

            def ping(self, timeout=1.5):
                calls.append(("ping", timeout))
                return 6

            def validate(self, model_name="Basic", timeout=60):
                calls.append(("validate", model_name, timeout))
                return {"version": 6, "model": model_name, "fields": ["Front", "Back"]}

        with mock.patch.object(anki_api, "AnkiClient", SpyClient):
            none_res = anki_api.get_status(probe="none")
            self.assertFalse(none_res["connected"])
            self.assertEqual(calls, [])

            light_res = anki_api.get_status(probe="light")
            self.assertTrue(light_res["connected"])
            self.assertIsNone(light_res["fields"])
            self.assertEqual(calls, [("ping", 1.5)])

            full_res = anki_api.get_status(probe="full")
            self.assertTrue(full_res["connected"])
            self.assertEqual(full_res["fields"], ["Front", "Back"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[1][0], "validate")

    def test_list_card_ids_matches_paginated_cards_order(self):
        id1 = self._add_card("问题1", "回答1", status="draft")
        id2 = self._add_card("问题2", "回答2", status="draft")
        id3 = self._add_card("问题3", "回答3", status="ready")
        id4 = self._add_card("问题4", "回答4", status="draft")

        page1 = cards_api.list_cards(
            status=["draft"], sort="updated_desc", page=1, page_size=2
        )
        page2 = cards_api.list_cards(
            status=["draft"], sort="updated_desc", page=2, page_size=2
        )
        expected = [item["id"] for item in page1["items"] + page2["items"]]
        self.assertEqual(expected, [id4, id2, id1])
        self.assertNotIn(id3, expected)

        all_ids = cards_api.list_card_ids(status=["draft"], sort="updated_desc")["ids"]
        self.assertEqual(all_ids, expected)
