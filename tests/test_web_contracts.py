import re
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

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

    def test_modals_follow_accessible_contract_and_card_editor_structure(self):
        modal_re = re.compile(
            r'<div[^>]*class="[^"]*\bmodal-backdrop\b[^"]*"[^>]*>'
            r'\s*<div[^>]*class="[^"]*\bmodal\b[^"]*"[^>]*>',
            re.DOTALL,
        )
        for html_path in sorted(WEB_DIR.glob("*.html")):
            html_text = html_path.read_text(encoding="utf-8")
            html_ids = set(_HTML_ID_RE.findall(html_text))
            for match in modal_re.finditer(html_text):
                block = match.group(0)
                self.assertIn("hidden", block, f"{html_path.name} modal-backdrop 缺少初始 hidden")
                self.assertIn('role="dialog"', block, f"{html_path.name} modal 缺少 role=dialog")
                self.assertIn('aria-modal="true"', block, f"{html_path.name} modal 缺少 aria-modal=true")
                labelledby = re.search(r'aria-labelledby="([^"]+)"', block)
                self.assertIsNotNone(labelledby, f"{html_path.name} modal 缺少 aria-labelledby")
                self.assertIn(
                    labelledby.group(1),
                    html_ids,
                    f"{html_path.name} modal aria-labelledby 引用了不存在的 ID",
                )

        card_html = (WEB_DIR / "card.html").read_text(encoding="utf-8")
        self.assertRegex(
            card_html,
            r'class="editor-pane"[\s\S]*class="pane-title"[\s\S]*class="editor-surface"[\s\S]*id="back-input"',
        )
        self.assertRegex(
            card_html,
            r'class="preview-pane"[\s\S]*class="pane-title"',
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

    def test_card_has_back_filter_ignores_blank_backs(self):
        ts = "2026-12-23T00:00:00+00:00"
        rows = [
            ("草稿有背面", "正文内容", "draft"),
            ("草稿空白背面", "  \n\t\r\n  ", "draft"),
            ("草稿空字符串", "", "draft"),
            ("已整理有背面", "已整理正文", "ready"),
        ]
        ids: dict[str, int] = {}
        with closing(db.connect()) as conn, conn:
            gid = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, '背面组', '背面组')"
            ).lastrowid
            for front, back, status in rows:
                ids[front] = conn.execute(
                    "INSERT INTO knowledge_point(front_md, front_norm, back_md, status, "
                    "module_id, group_id, created_at, updated_at) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                    (front, front, back, status, gid, gid, ts, ts),
                ).lastrowid

        resp = self.client.get("/api/cards", params={"status": "draft", "has_back": "1"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["total"], 1)
        self.assertEqual(
            [item["front_md"] for item in resp.json()["items"]], ["草稿有背面"]
        )

        ids_resp = self.client.get(
            "/api/cards/ids", params={"status": "draft", "has_back": "1"}
        )
        self.assertEqual(ids_resp.status_code, 200)
        self.assertEqual(ids_resp.json()["ids"], [ids["草稿有背面"]])

        all_has_back = self.client.get("/api/cards", params={"has_back": "1"})
        self.assertEqual(all_has_back.status_code, 200)
        self.assertEqual(
            sorted(item["front_md"] for item in all_has_back.json()["items"]),
            ["已整理有背面", "草稿有背面"],
        )

    def test_media_fetch_url_downloads_into_local_media(self):
        from cardmine.api import media as api_media

        png = b"\x89PNG\r\n\x1a\n" + b"0" * 64

        async def fake_fetch(url):
            return "image/png", png

        url = "https://img.example.com/blog/2020/a/b.png"
        with mock.patch.object(api_media, "_fetch_bytes", fake_fetch):
            resp = self.client.post("/api/media/fetch-url", json={"url": url})
        self.assertEqual(resp.status_code, 200)
        name = resp.json()["filename"]
        self.assertEqual(name, "b.png")
        self.assertEqual((config.MEDIA_DIR / name).read_bytes(), png)
        with closing(db.connect()) as conn:
            row = conn.execute(
                "SELECT size, mime FROM media WHERE filename = ?", (name,)
            ).fetchone()
        self.assertEqual((row["size"], row["mime"]), (len(png), "image/png"))

        # 同一链接重复导入复用同名文件，不报错
        with mock.patch.object(api_media, "_fetch_bytes", fake_fetch):
            again = self.client.post("/api/media/fetch-url", json={"url": url})
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["filename"], name)

    def test_media_fetch_url_rejects_unsupported_input(self):
        from cardmine.api import media as api_media

        local = self.client.post(
            "/api/media/fetch-url", json={"url": "file:///etc/passwd"}
        )
        self.assertEqual(local.status_code, 400)
        self.assertIn("http", local.json()["detail"])

        async def fake_html(url):
            return "text/html", b"<html></html>"

        with mock.patch.object(api_media, "_fetch_bytes", fake_html):
            page = self.client.post(
                "/api/media/fetch-url", json={"url": "https://example.com/page"}
            )
        self.assertEqual(page.status_code, 400)
        self.assertIn("图片", page.json()["detail"])

    def test_media_upload_is_idempotent_for_same_content(self):
        png = b"\x89PNG\r\n\x1a\n" + b"1" * 32
        first = self.client.post(
            "/api/media/upload?filename=dup.png",
            files={"file": ("dup.png", png, "image/png")},
        )
        self.assertEqual(first.status_code, 200)
        again = self.client.post(
            "/api/media/upload?filename=dup.png",
            files={"file": ("dup.png", png, "image/png")},
        )
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["filename"], "dup.png")

        changed = self.client.post(
            "/api/media/upload?filename=dup.png",
            files={"file": ("dup.png", b"\x89PNG\r\n\x1a\n" + b"2" * 32, "image/png")},
        )
        self.assertEqual(changed.status_code, 409)
        self.assertIn("内容不同", changed.json()["detail"])

    def test_media_fetch_url_sanitizes_names(self):
        from cardmine.api import media as api_media

        png = b"\x89PNG\r\n\x1a\n" + b"3" * 32

        async def fake_fetch(url):
            return "image/png", png

        long_url = f"https://example.com/{'a' * 300}.png"
        names = {}
        with mock.patch.object(api_media, "_fetch_bytes", fake_fetch):
            for url in (long_url, "https://example.com/.png", "https://example.com/"):
                resp = self.client.post("/api/media/fetch-url", json={"url": url})
                self.assertEqual(resp.status_code, 200, url)
                names[url] = resp.json()["filename"]
                self.assertFalse(names[url].startswith("."), url)

        self.assertEqual(names[long_url], f"{'a' * 60}.png")
        self.assertRegex(names["https://example.com/.png"], r"^[0-9a-f]{8}\.png$")
        self.assertEqual(
            names["https://example.com/"], names["https://example.com/.png"]
        )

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
