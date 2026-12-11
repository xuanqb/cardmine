import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "app" / "web"
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db, review  # noqa: E402
from cardmine.main import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

TS = "2026-12-11T00:00:00+00:00"


class ModuleTreeApiTest(unittest.TestCase):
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

    def _group(self, name: str) -> dict:
        response = self.client.post("/api/modules", json={"name": name})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _submodule(self, name: str, parent_id: int) -> dict:
        response = self.client.post(
            "/api/modules", json={"name": name, "parent_id": parent_id}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _card(self, group_id: int, module_id: int, front: str) -> int:
        with closing(db.connect()) as conn, conn:
            return conn.execute(
                "INSERT INTO knowledge_point"
                "(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?)",
                (front, front, module_id, group_id, TS, TS),
            ).lastrowid

    def _feed(self, group_id: int, url: str, with_post: bool = False) -> int:
        with closing(db.connect()) as conn, conn:
            feed_id = conn.execute(
                "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
                "VALUES(?, '测试来源', 0, 60, ?)",
                (url, group_id),
            ).lastrowid
            if with_post:
                conn.execute(
                    "INSERT INTO post(guid, feed_id, title, fetched_at) "
                    "VALUES(?, ?, '帖子', ?)",
                    (f"post-{feed_id}", feed_id, TS),
                )
            return int(feed_id)

    def _paths(self) -> dict[int, str]:
        with closing(db.connect()) as conn:
            return {
                row["id"]: row["path"]
                for row in conn.execute("SELECT id, path FROM module")
            }

    def test_name_validation_rules(self):
        for name in ("", "   "):
            response = self.client.post("/api/modules", json={"name": name})
            self.assertEqual(response.status_code, 400, name)
        for name in ("a/b", "a::b", "x" * 41):
            response = self.client.post("/api/modules", json={"name": name})
            self.assertEqual(response.status_code, 400, name)

        group = self._group("Backend")
        duplicate = self.client.post("/api/modules", json={"name": "Backend"})
        self.assertEqual(duplicate.status_code, 409)

        submodule = self._submodule("Java", group["id"])
        duplicate_sub = self.client.post(
            "/api/modules", json={"name": "Java", "parent_id": group["id"]}
        )
        self.assertEqual(duplicate_sub.status_code, 409)

        other_group = self._group("Frontend")
        same_name_other_parent = self.client.post(
            "/api/modules", json={"name": "Java", "parent_id": other_group["id"]}
        )
        self.assertEqual(same_name_other_parent.status_code, 200)

        rename_ok = self.client.patch(
            f"/api/modules/{submodule['id']}", json={"name": "Java 基础"}
        )
        self.assertEqual(rename_ok.status_code, 200)
        child = self._submodule("JVM", submodule["id"])
        sibling = self._submodule("GC", submodule["id"])
        rename_collision = self.client.patch(
            f"/api/modules/{sibling['id']}", json={"name": "JVM"}
        )
        self.assertEqual(rename_collision.status_code, 409)
        self.assertIn(child["path"], self._paths().values())

    def test_rename_cascades_paths_and_reports_impact(self):
        group = self._group("Backend")
        java = self._submodule("Java", group["id"])
        concurrency = self._submodule("Concurrency", java["id"])
        card_one = self._card(group["id"], concurrency["id"], "什么是线程池")
        self._card(group["id"], concurrency["id"], "什么是协程")
        with closing(db.connect()) as conn, conn:
            target_id = conn.execute(
                "SELECT id FROM anki_target LIMIT 1"
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO anki_sync(kp_id, target_id, anki_note_id) "
                "VALUES(?, ?, ?)",
                (card_one, target_id, 3001),
            )

        impact = self.client.get(f"/api/modules/{java['id']}/impact").json()
        self.assertEqual(impact["cards"], 2)
        self.assertEqual(impact["submodules"], 1)
        self.assertEqual(impact["synced_cards"], 1)

        response = self.client.patch(
            f"/api/modules/{java['id']}", json={"name": "Java 基础"}
        )
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["path"], "Backend/Java 基础")
        self.assertEqual(body["previous_path"], "Backend/Java")
        self.assertEqual(body["cards"], 2)
        self.assertEqual(body["synced_cards"], 1)

        paths = self._paths()
        self.assertEqual(paths[java["id"]], "Backend/Java 基础")
        self.assertEqual(paths[concurrency["id"]], "Backend/Java 基础/Concurrency")

        tree = self.client.get("/api/modules").json()
        self.assertEqual(tree[0]["name"], "Backend")
        self.assertEqual(tree[0]["children"][0]["name"], "Java 基础")

    def test_move_within_group_and_group_boundaries(self):
        group = self._group("Backend")
        parent = self._submodule("Parent", group["id"])
        source = self._submodule("Topic", parent["id"])
        child = self._submodule("Deep", source["id"])
        self._card(group["id"], source["id"], "问题一")

        preview = self.client.post(
            f"/api/modules/{source['id']}/move",
            json={"target_parent_id": group["id"], "dry_run": True},
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["merge"], False)
        self.assertEqual(self._paths()[source["id"]], "Backend/Parent/Topic")

        moved = self.client.post(
            f"/api/modules/{source['id']}/move",
            json={"target_parent_id": group["id"]},
        )
        self.assertEqual(moved.status_code, 200, moved.text)
        paths = self._paths()
        self.assertEqual(paths[source["id"]], "Backend/Topic")
        self.assertEqual(paths[child["id"]], "Backend/Topic/Deep")

        cycle = self.client.post(
            f"/api/modules/{source['id']}/move",
            json={"target_parent_id": child["id"]},
        )
        self.assertEqual(cycle.status_code, 400)

        other_group = self._group("Frontend")
        foreign = self._submodule("React", other_group["id"])
        cross = self.client.post(
            f"/api/modules/{foreign['id']}/move",
            json={"target_parent_id": group["id"]},
        )
        self.assertEqual(cross.status_code, 400)
        self.assertIn("同一组", cross.json()["detail"])

        group_move = self.client.post(
            f"/api/modules/{group['id']}/move",
            json={"target_parent_id": other_group["id"]},
        )
        self.assertEqual(group_move.status_code, 400)

        group_merge = self.client.post(
            f"/api/modules/{group['id']}/merge",
            json={"target_id": other_group["id"]},
        )
        self.assertEqual(group_merge.status_code, 400)

    def test_collision_move_merges_recursively(self):
        group = self._group("Backend")
        parent = self._submodule("Parent", group["id"])
        source = self._submodule("Topic", group["id"])
        target = self._submodule("Topic", parent["id"])
        nested = self._submodule("Deep", source["id"])
        source_card = self._card(group["id"], source["id"], "来源卡")
        nested_card = self._card(group["id"], nested["id"], "嵌套卡")
        target_card = self._card(group["id"], target["id"], "目标卡")
        with closing(db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO kp_alias"
                "(owner_kp_id, front_md, front_norm, module_id, group_id, created_at) "
                "VALUES(?, '旧问法', '旧问法', ?, ?, ?)",
                (target_card, source["id"], group["id"], TS),
            )

        preview = self.client.post(
            f"/api/modules/{source['id']}/move",
            json={"target_parent_id": parent["id"], "dry_run": True},
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["merge"], True)
        self.assertEqual(preview.json()["cards"], 3)
        self.assertEqual(preview.json()["submodules"], 1)
        self.assertIn(source["id"], self._paths())

        merged = self.client.post(
            f"/api/modules/{source['id']}/move",
            json={"target_parent_id": parent["id"]},
        )
        self.assertEqual(merged.status_code, 200, merged.text)
        self.assertEqual(merged.json()["merged_into"], target["id"])

        paths = self._paths()
        self.assertNotIn(source["id"], paths)
        self.assertEqual(paths[nested["id"]], "Backend/Parent/Topic/Deep")

        with closing(db.connect()) as conn:
            module_of = {
                row["id"]: row["module_id"]
                for row in conn.execute(
                    "SELECT id, module_id FROM knowledge_point"
                )
            }
            alias = conn.execute("SELECT module_id, group_id FROM kp_alias").fetchone()
        self.assertEqual(module_of[source_card], target["id"])
        self.assertEqual(module_of[nested_card], nested["id"])
        self.assertEqual(alias["module_id"], target["id"])
        self.assertEqual(alias["group_id"], group["id"])

    def test_explicit_merge_endpoint(self):
        group = self._group("Backend")
        survivor = self._submodule("Survivor", group["id"])
        redundant = self._submodule("Redundant", group["id"])
        card = self._card(group["id"], redundant["id"], "待并入卡")

        preview = self.client.post(
            f"/api/modules/{redundant['id']}/merge",
            json={"target_id": survivor["id"], "dry_run": True},
        )
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertTrue(preview.json()["merge"])
        self.assertIn(redundant["id"], self._paths())

        cross = self.client.post(
            f"/api/modules/{redundant['id']}/merge",
            json={"target_id": redundant["id"]},
        )
        self.assertEqual(cross.status_code, 400)

        done = self.client.post(
            f"/api/modules/{redundant['id']}/merge",
            json={"target_id": survivor["id"]},
        )
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(done.json()["merged_into"], survivor["id"])
        self.assertNotIn(redundant["id"], self._paths())
        with closing(db.connect()) as conn:
            module_id = conn.execute(
                "SELECT module_id FROM knowledge_point WHERE id = ?", (card,)
            ).fetchone()["module_id"]
        self.assertEqual(module_id, survivor["id"])

    def test_delete_only_empty_nodes(self):
        group = self._group("Backend")
        empty = self._submodule("Empty", group["id"])
        with closing(db.connect()) as conn, conn:
            conn.execute(
                "INSERT INTO kp_alias"
                "(owner_kp_id, front_md, front_norm, module_id, group_id, created_at) "
                "VALUES(999, '历史问法', '历史问法', ?, ?, ?)",
                (empty["id"], group["id"], TS),
            )

        deleted = self.client.delete(f"/api/modules/{empty['id']}")
        self.assertEqual(deleted.status_code, 200, deleted.text)
        with closing(db.connect()) as conn:
            alias = conn.execute(
                "SELECT module_id, group_id FROM kp_alias WHERE front_norm = '历史问法'"
            ).fetchone()
        self.assertIsNone(alias["module_id"])
        self.assertEqual(alias["group_id"], group["id"])

        busy = self._submodule("Busy", group["id"])
        self._card(group["id"], busy["id"], "占位卡")
        blocked = self.client.delete(f"/api/modules/{busy['id']}")
        self.assertEqual(blocked.status_code, 409)
        self.assertIn("卡片", blocked.json()["detail"])

        parent = self._submodule("Parent", group["id"])
        self._submodule("Child", parent["id"])
        blocked_children = self.client.delete(f"/api/modules/{parent['id']}")
        self.assertEqual(blocked_children.status_code, 409)
        self.assertIn("子模块", blocked_children.json()["detail"])

        fed = self._group("Fed")
        feed_id = self._feed(fed["id"], f"manual://group/{fed['id']}")
        impact = self.client.get(f"/api/modules/{fed['id']}/impact").json()
        self.assertEqual(impact["feeds"], 1)
        self.assertEqual(impact["blocking_feeds"], 0)
        removed_feed = self.client.delete(f"/api/modules/{fed['id']}")
        self.assertEqual(removed_feed.status_code, 200, removed_feed.text)
        self.assertEqual(removed_feed.json()["removed_manual_feeds"], 1)
        with closing(db.connect()) as conn:
            self.assertIsNone(
                conn.execute("SELECT 1 FROM feed WHERE id = ?", (feed_id,)).fetchone()
            )

        fed_posts = self._group("FedPosts")
        self._feed(
            fed_posts["id"],
            f"manual://group/{fed_posts['id']}",
            with_post=True,
        )
        impact = self.client.get(f"/api/modules/{fed_posts['id']}/impact").json()
        self.assertEqual(impact["feeds"], 1)
        self.assertEqual(impact["blocking_feeds"], 1)
        blocked_feed = self.client.delete(f"/api/modules/{fed_posts['id']}")
        self.assertEqual(blocked_feed.status_code, 409)
        self.assertIn("来源", blocked_feed.json()["detail"])

        rss = self._group("Rss")
        self._feed(rss["id"], "https://example.com/feed.xml")
        impact = self.client.get(f"/api/modules/{rss['id']}/impact").json()
        self.assertEqual(impact["blocking_feeds"], 1)
        blocked_rss = self.client.delete(f"/api/modules/{rss['id']}")
        self.assertEqual(blocked_rss.status_code, 409)
        self.assertIn("来源", blocked_rss.json()["detail"])

        mapped = self._group("Mapped")
        with closing(db.connect()) as conn, conn:
            target_id = conn.execute(
                "SELECT id FROM anki_target LIMIT 1"
            ).fetchone()["id"]
            conn.execute(
                "INSERT INTO group_target(group_id, target_id) VALUES(?, ?)",
                (mapped["id"], target_id),
            )
        blocked_target = self.client.delete(f"/api/modules/{mapped['id']}")
        self.assertEqual(blocked_target.status_code, 409)
        self.assertIn("同步目标", blocked_target.json()["detail"])

        spare = self._group("Spare")
        removed = self.client.delete(f"/api/modules/{spare['id']}")
        self.assertEqual(removed.status_code, 200, removed.text)

    def test_batch_card_move_within_group(self):
        group = self._group("Backend")
        source = self._submodule("Source", group["id"])
        target = self._submodule("Target", group["id"])
        card_a = self._card(group["id"], source["id"], "批量一")
        card_b = self._card(group["id"], source["id"], "批量二")
        card_c = self._card(group["id"], target["id"], "已在目标")

        moved = self.client.post(
            "/api/cards/move",
            json={"ids": [card_a, card_b, card_c], "module_id": target["id"]},
        )
        self.assertEqual(moved.status_code, 200, moved.text)
        body = moved.json()
        self.assertEqual(sorted(body["updated_ids"]), sorted([card_a, card_b]))
        self.assertEqual(body["skipped_ids"], [card_c])
        self.assertEqual(body["failed"], [])

        with closing(db.connect()) as conn:
            module_ids = {
                row["id"]: row["module_id"]
                for row in conn.execute(
                    "SELECT id, module_id FROM knowledge_point"
                )
            }
        self.assertEqual(module_ids[card_a], target["id"])
        self.assertEqual(module_ids[card_b], target["id"])

        again = self.client.post(
            "/api/cards/move",
            json={"ids": [card_a], "module_id": target["id"]},
        )
        self.assertEqual(again.json()["updated_ids"], [])
        self.assertEqual(again.json()["skipped_ids"], [card_a])

        missing = self.client.post(
            "/api/cards/move",
            json={"ids": [card_a, 999999], "module_id": target["id"]},
        )
        self.assertEqual(missing.status_code, 200)
        self.assertEqual(missing.json()["failed"][0]["id"], 999999)

        other_group = self._group("Frontend")
        foreign = self._submodule("React", other_group["id"])
        foreign_card = self._card(other_group["id"], foreign["id"], "外组卡")

        mixed = self.client.post(
            "/api/cards/move",
            json={"ids": [card_a, foreign_card], "module_id": target["id"]},
        )
        self.assertEqual(mixed.status_code, 400)
        self.assertIn("多个组", mixed.json()["detail"])

        cross = self.client.post(
            "/api/cards/move",
            json={"ids": [foreign_card], "module_id": target["id"]},
        )
        self.assertEqual(cross.status_code, 400)
        self.assertIn("同一组", cross.json()["detail"])

        no_module = self.client.post(
            "/api/cards/move", json={"ids": [card_a], "module_id": 999999}
        )
        self.assertEqual(no_module.status_code, 400)

    def test_undo_restore_tolerates_deleted_module(self):
        group = self._group("Backend")
        module = self._submodule("Topic", group["id"])
        survivor = self._card(group["id"], module["id"], "保留卡")
        discarded = self._card(group["id"], module["id"], "被合并卡")

        merged = review.merge_cards(survivor, [discarded])
        action_id = merged["action_id"]

        spare = self._submodule("Spare", group["id"])
        moved = self.client.post(
            "/api/cards/move",
            json={"ids": [survivor], "module_id": spare["id"]},
        )
        self.assertEqual(moved.status_code, 200, moved.text)
        removed = self.client.delete(f"/api/modules/{module['id']}")
        self.assertEqual(removed.status_code, 200, removed.text)

        undone = review.undo_action(action_id)
        self.assertTrue(undone["undone"])

        with closing(db.connect()) as conn:
            rows = {
                row["id"]: row["module_id"]
                for row in conn.execute(
                    "SELECT id, module_id FROM knowledge_point WHERE id IN (?, ?)",
                    (survivor, discarded),
                )
            }
        self.assertEqual(set(rows), {survivor, discarded})
        self.assertIsNone(rows[discarded])
        self.assertIsNone(rows[survivor])


class ModuleTreeStaticCopyTest(unittest.TestCase):
    def test_cards_page_uses_group_and_module_terms(self):
        html = (WEB_DIR / "cards.html").read_text(encoding="utf-8")
        script = (WEB_DIR / "cards.js").read_text(encoding="utf-8")

        self.assertIn("组与模块", html)
        self.assertNotIn("模块目录", html)
        self.assertIn("模块加载失败", script)
        self.assertNotIn("目录加载失败", script)

        for element_id in (
            "new-group-button",
            "move-module-button",
            "module-modal",
            "module-modal-title",
            "module-modal-hint",
            "module-modal-body",
            "module-modal-cancel",
            "module-modal-confirm",
            "card-module-modal",
            "card-module-select",
            "card-module-cancel",
            "card-module-confirm",
        ):
            self.assertIn(f'id="{element_id}"', html)


if __name__ == "__main__":
    unittest.main()
