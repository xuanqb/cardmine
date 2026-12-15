import re
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "app" / "web"
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db  # noqa: E402
from cardmine.main import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

_SCRIPT_SRC_RE = re.compile(r'<script[^>]+src="([^"]+)"')
_LINK_HREF_RE = re.compile(r'<link[^>]+href="([^"]+)"')
_HTML_ID_RE = re.compile(r'\bid="([^"]+)"')
_GET_BY_ID_RE = re.compile(r'document\.getElementById\(\s*["\']([^"\']+)["\']\s*\)')
_ASSIGN_ID_RE = re.compile(
    r'\.id\s*=\s*["\']([^"\']+)["\']|setAttribute\(\s*["\']id["\']\s*,\s*["\']([^"\']+)["\']\s*\)'
)
_ES_IMPORT_RE = re.compile(
    r'(?:import|export)\s+(?:[\s\S]*?\s+from\s+)?["\'](\.[^"\']+)["\']'
)


def _collect_js_tree(entry: Path) -> list[Path]:
    visited: list[Path] = []
    seen: set[Path] = set()
    stack = [entry]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        visited.append(current)
        if not current.exists():
            continue
        text = current.read_text(encoding="utf-8")
        for rel in _ES_IMPORT_RE.findall(text):
            target = (current.parent / rel).resolve()
            stack.append(target)
    return visited


class WebStaticContractTest(unittest.TestCase):
    def test_html_static_assets_and_dom_ids_match_js(self):
        html_files = sorted(WEB_DIR.glob("*.html"))
        self.assertGreater(len(html_files), 0)

        for html_path in html_files:
            html_text = html_path.read_text(encoding="utf-8")
            html_ids = set(_HTML_ID_RE.findall(html_text))

            for raw_url in _SCRIPT_SRC_RE.findall(html_text) + _LINK_HREF_RE.findall(html_text):
                if raw_url.startswith("/static/"):
                    target = WEB_DIR / raw_url.removeprefix("/static/")
                    self.assertTrue(
                        target.exists(),
                        f"{html_path.name} 引用了不存在的静态资源: {raw_url}",
                    )

            for src in _SCRIPT_SRC_RE.findall(html_text):
                if not src.startswith("/static/") or src.startswith("/static/vendor/"):
                    continue
                entry_js = (WEB_DIR / src.removeprefix("/static/")).resolve()
                for js_path in _collect_js_tree(entry_js):
                    self.assertTrue(
                        js_path.exists(),
                        f"{html_path.name} 引用的模块不存在: {js_path}",
                    )
                    js_text = js_path.read_text(encoding="utf-8")
                    dynamic_ids = {
                        first or second
                        for first, second in _ASSIGN_ID_RE.findall(js_text)
                    }
                    called_ids = set(_GET_BY_ID_RE.findall(js_text))
                    missing = sorted(called_ids - html_ids - dynamic_ids)
                    self.assertEqual(
                        missing,
                        [],
                        f"{js_path.name} 引用了 {html_path.name} 中不存在的 DOM ID: {missing}",
                    )


class WebApiContractTest(unittest.TestCase):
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

    def test_post_card_and_review_endpoints_match_frontend_contracts(self):
        ts = "2026-12-11T00:00:00+00:00"
        with closing(db.connect()) as conn, conn:
            gid = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, 'Backend', 'Backend')"
            ).lastrowid
            fid = conn.execute(
                "INSERT INTO feed(url, name, enabled, interval_minutes, group_id) "
                "VALUES('manual://group/1', '手动导入', 0, 60, ?)",
                (gid,),
            ).lastrowid
            p1 = conn.execute(
                "INSERT INTO post(guid, feed_id, title, clean_md, fetched_at, ai_status) "
                "VALUES('p1', ?, '面经一', '正文', ?, 'done')",
                (fid, ts),
            ).lastrowid
            p2 = conn.execute(
                "INSERT INTO post(guid, feed_id, title, clean_md, fetched_at, ai_status) "
                "VALUES('p2', ?, '面经二', '正文', ?, 'done')",
                (fid, ts),
            ).lastrowid
            k1 = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                "VALUES('问题一', '问题一', ?, ?, ?, ?)",
                (gid, gid, ts, ts),
            ).lastrowid
            k2 = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                "VALUES('问题二', '问题二', ?, ?, ?, ?)",
                (gid, gid, ts, ts),
            ).lastrowid
            conn.execute(
                "INSERT INTO mention(post_id, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 1, '问题一', ?, 'attached', ?)",
                (p1, k1, ts),
            )
            conn.execute(
                "INSERT INTO mention(post_id, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 1, '问题一', ?, 'attached', ?)",
                (p2, k1, ts),
            )
            m_cand = conn.execute(
                "INSERT INTO mention(post_id, seq, raw_text, kp_id, status, created_at) "
                "VALUES(?, 2, '未关联原题', NULL, 'pending', ?)",
                (p1, ts),
            ).lastrowid
            conn.execute(
                "INSERT INTO dup_candidate(left_kp_id, right_kp_id, mention_id, score, created_at) "
                "VALUES(?, ?, ?, 0.88, ?)",
                (k1, k2, m_cand, ts),
            )

        post_resp = self.client.get(f"/api/posts/{p1}")
        self.assertEqual(post_resp.status_code, 200)
        mentions = post_resp.json()["mentions"]
        self.assertEqual(len(mentions), 2)
        self.assertEqual(mentions[0]["mention_count"], 2)
        self.assertIsNone(mentions[1]["kp_id"])
        self.assertIsNone(mentions[1]["mention_count"])
        for item in mentions:
            self.assertNotIn("topic", item)
            self.assertNotIn("subtype", item)
            self.assertNotIn("section", item)

        card_resp = self.client.get(f"/api/cards/{k1}")
        self.assertEqual(card_resp.status_code, 200)
        card_data = card_resp.json()
        self.assertEqual(card_data["mention_count"], 2)
        self.assertTrue(len(card_data["variants"]) == 2)
        self.assertNotIn("section", card_data["variants"][0])

        review_resp = self.client.get("/api/dup-candidates?status=pending")
        self.assertEqual(review_resp.status_code, 200)
        cand_items = review_resp.json()["items"]
        self.assertEqual(len(cand_items), 1)
        self.assertNotIn("mention_section", cand_items[0])
        self.assertNotIn("section", cand_items[0]["left_sources"][0])

    def test_card_search_splits_terms_and_requires_all_of_them(self):
        ts = "2026-12-15T00:00:00+00:00"
        rows = [
            ("梯度下降的收敛条件", "学习率足够小"),
            ("梯度爆炸的成因", "初始权重过大"),
            ("编号 1000", "无"),
            ("占比 75%", "无"),
        ]
        with closing(db.connect()) as conn, conn:
            gid = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, '搜索组', '搜索组')"
            ).lastrowid
            for front, back in rows:
                conn.execute(
                    "INSERT INTO knowledge_point(front_md, front_norm, back_md, module_id, "
                    "group_id, created_at, updated_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
                    (front, front, back, gid, gid, ts, ts),
                )

        def search(q: str) -> list[str]:
            resp = self.client.get("/api/cards", params={"q": q})
            self.assertEqual(resp.status_code, 200)
            return sorted(item["front_md"] for item in resp.json()["items"])

        # 跨字段：一个词在正面、另一个词在背面也算命中
        self.assertEqual(search("梯度 学习率"), ["梯度下降的收敛条件"])
        # 全词命中：三个词没有同时出现在同一张卡上
        self.assertEqual(search("梯度 学习率 初始权重"), [])
        # 全角空格与半角空格等价
        self.assertEqual(search("梯度\u3000学习率"), ["梯度下降的收敛条件"])
        # 关键词里的 % 按字面匹配，不是 LIKE 通配符
        self.assertEqual(search("00%"), [])
        # 只有空白的查询等于不带关键词
        self.assertEqual(search("   "), sorted(front for front, _ in rows))

    def test_static_and_html_cache_headers_prevent_stale_assets(self):
        html_resp = self.client.get("/posts/1")
        self.assertEqual(html_resp.status_code, 200)
        self.assertEqual(html_resp.headers.get("cache-control"), "no-cache")

        for path in ("/static/post.js", "/static/card/chat.js"):
            js_resp = self.client.get(path)
            self.assertEqual(js_resp.status_code, 200)
            self.assertEqual(js_resp.headers.get("cache-control"), "no-cache")
            revalidated = self.client.get(
                path, headers={"If-None-Match": js_resp.headers["etag"]}
            )
            self.assertEqual(revalidated.status_code, 304)

        vendor_resp = self.client.get("/static/vendor/markdown-it.min.js")
        self.assertEqual(vendor_resp.status_code, 200)
        self.assertEqual(
            vendor_resp.headers.get("cache-control"), "public, max-age=604800"
        )


if __name__ == "__main__":
    unittest.main()
