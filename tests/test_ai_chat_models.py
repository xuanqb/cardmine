import io
import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine import config, db  # noqa: E402
from cardmine.ai import AIClient, AIError, chat  # noqa: E402
from cardmine.ai import models as ai_models  # noqa: E402
from cardmine.api import ai_chat  # noqa: E402
from cardmine.main import app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, body: dict):
        self._raw = json.dumps(body).encode("utf-8")

    def read(self):
        return self._raw

    def __enter__(self):
        return io.BytesIO(self._raw)

    def __exit__(self, *_args):
        return False


class _RecordingStreamClient:
    def __init__(self, model: str, reasoning_effort: str):
        self.configured = True
        self.chat_model = model
        self.reasoning_effort = reasoning_effort

    async def chat_text_stream(self, _messages):
        yield f"reply from {self.chat_model}" + (
            f" ({self.reasoning_effort})" if self.reasoning_effort else ""
        )


def _parse_sse(raw: str) -> tuple[str, dict]:
    event = "message"
    data_lines: list[str] = []
    for line in raw.strip().splitlines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
    return event, json.loads("\n".join(data_lines))


class AIModelsUnitTest(unittest.TestCase):
    def test_client_list_models_deduplicates_and_sorts(self):
        client = AIClient("https://api.example.com/v1", "sk-test", "")
        payload = {
            "data": [
                {"id": "gpt-4o", "owned_by": "openai"},
                {"id": "claude-3-7", "owned_by": "anthropic"},
                {"id": "gpt-4o", "owned_by": "dup"},
                {"id": "   "},
            ]
        }
        with mock.patch("urllib.request.urlopen", return_value=_FakeHTTPResponse(payload)) as mocked:
            items = client.list_models()
        req = mocked.call_args[0][0]
        self.assertEqual(req.full_url, "https://api.example.com/v1/models")
        self.assertEqual(req.get_method(), "GET")
        self.assertEqual(req.get_header("Authorization"), "Bearer sk-test")
        self.assertEqual(
            items,
            [
                {"id": "claude-3-7", "owned_by": "anthropic"},
                {"id": "gpt-4o", "owned_by": "openai"},
            ],
        )

    def test_normalize_presets_and_deduplicate_against_default(self):
        with self.assertRaises(ValueError):
            ai_models.normalize_presets([{"model": ""}], strict=True)
        with self.assertRaises(ValueError):
            ai_models.normalize_presets(
                [{"model": "m1", "reasoning_effort": "turbo"}], strict=True
            )

        normalized = ai_models.normalize_presets(
            [
                {"id": "default", "model": "m1", "enabled": True},
                {"id": "default", "model": "m1", "reasoning_effort": "high", "enabled": True},
            ],
            strict=True,
        )
        self.assertEqual(len({item["id"] for item in normalized}), 2)
        self.assertNotIn("default", {item["id"] for item in normalized})

        settings = {
            "ai_answer_model": "deepseek-chat",
            "ai_answer_reasoning_effort": "",
            "ai_answer_models": [
                {"id": "ds-dup", "model": "deepseek-chat", "label": "", "reasoning_effort": "", "enabled": True},
                {"id": "ds-high", "model": "deepseek-chat", "label": "", "reasoning_effort": "high", "enabled": True},
                {"id": "ds-off", "model": "deepseek-reasoner", "label": "R1", "reasoning_effort": "", "enabled": False},
                {"id": "ds-custom", "model": "deepseek-chat", "label": "别名", "reasoning_effort": "", "enabled": True},
            ],
        }
        catalog = ai_models.list_chat_models(settings)
        self.assertEqual(
            [item["id"] for item in catalog["models"]],
            ["default", "ds-high", "ds-custom"],
        )
        self.assertEqual(catalog["models"][1]["display_label"], "deepseek-chat (high)")
        self.assertEqual(catalog["models"][2]["display_label"], "别名")
        # 停用项自动回退默认
        self.assertEqual(ai_models.resolve_chat_model(settings, "ds-off")["id"], "default")


class AIChatModelsApiTest(unittest.IsolatedAsyncioTestCase):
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
        db.init_db()
        ts = "2026-12-26T00:00:00+00:00"
        with closing(db.connect()) as conn, conn:
            gid = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, '后端', '后端')"
            ).lastrowid
            self.card_id = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                "VALUES('什么是事务隔离级别', '什么是事务隔离级别', ?, ?, ?, ?)",
                (gid, gid, ts, ts),
            ).lastrowid
        self.client = TestClient(app)

    async def asyncTearDown(self):
        await ai_chat.stop_all_runs()
        with ai_chat._runs_lock:
            ai_chat._runs_by_card.clear()
            ai_chat._runs_by_thread.clear()
            ai_chat._pending_cards.clear()
        (
            config.DATA_DIR,
            config.DB_PATH,
            config.MEDIA_DIR,
            config.BACKUP_DIR,
        ) = self._saved

    def test_settings_and_fetch_models_endpoints(self):
        resp = self.client.put(
            "/api/settings",
            json={
                "ai_base_url": "https://chat.example.com/v1",
                "ai_api_key": "sk-chat",
                "ai_chat_model": "base-model",
                "ai_answer_models": [
                    {
                        "id": "r1",
                        "model": "deepseek-reasoner",
                        "label": "R1 推理",
                        "reasoning_effort": "high",
                        "enabled": True,
                    },
                    {
                        "id": "disabled",
                        "model": "old-model",
                        "label": "旧模型",
                        "reasoning_effort": "",
                        "enabled": False,
                    },
                ],
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.json()["ai_answer_models"]), 2)

        bad = self.client.put(
            "/api/settings",
            json={"ai_answer_models": [{"model": "x", "reasoning_effort": "bogus"}]},
        )
        self.assertEqual(bad.status_code, 400)

        chat_models = self.client.get("/api/ai/chat-models")
        self.assertEqual(chat_models.status_code, 200)
        data = chat_models.json()
        self.assertEqual([item["id"] for item in data["models"]], ["default", "r1"])
        for item in data["models"]:
            self.assertNotIn("api_key", item)
            self.assertNotIn("base_url", item)

        # POST /api/ai/models 优先使用请求表单覆盖，留空回退已保存配置
        with mock.patch.object(
            AIClient,
            "list_models",
            return_value=[{"id": "model-a", "owned_by": "test"}],
        ):
            ok = self.client.post("/api/ai/models", json={"base_url": "", "api_key": ""})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["base_url"], "https://chat.example.com/v1")
        self.assertEqual(ok.json()["models"][0]["id"], "model-a")

        with mock.patch.object(AIClient, "list_models", side_effect=AIError("网关超时")):
            failed = self.client.post("/api/ai/models", json={"base_url": "https://other.example/v1"})
        self.assertEqual(failed.status_code, 502)
        self.assertIn("网关超时", failed.json()["detail"])

    async def test_mid_thread_model_switch_records_snapshots_and_fallback(self):
        self.client.put(
            "/api/settings",
            json={
                "ai_base_url": "https://api.example.com/v1",
                "ai_api_key": "sk-secret",
                "ai_chat_model": "base-model",
                "ai_answer_models": [
                    {
                        "id": "r1",
                        "model": "deepseek-reasoner",
                        "label": "R1 推理",
                        "reasoning_effort": "high",
                        "enabled": True,
                    }
                ],
            },
        )
        created_clients: list[tuple[str, str]] = []

        def fake_client_for(_settings, preset=None):
            m = preset["model"] if preset else "base-model"
            e = preset["reasoning_effort"] if preset else ""
            created_clients.append((m, e))
            return _RecordingStreamClient(m, e)

        with mock.patch.object(chat, "client_for", side_effect=fake_client_for):
            first = await ai_chat.create_thread_and_send(
                self.card_id,
                ai_chat.NewThreadMessageIn(content="第一问", model_preset_id="default"),
            )
            events1 = [_parse_sse(item) async for item in first.body_iterator]
            thread_id = events1[0][1]["thread_id"]
            self.assertEqual(events1[0][1]["model_label"], "base-model")

            # 中途切换为 R1 推理
            second = await ai_chat.send_message(
                thread_id,
                ai_chat.MessageIn(content="第二问", model_preset_id="r1"),
            )
            events2 = [_parse_sse(item) async for item in second.body_iterator]
            self.assertEqual(events2[0][1]["model_label"], "R1 推理")

        # 线程记住了 r1
        self.assertEqual(chat.get_thread(thread_id)["model_preset_id"], "r1")
        self.assertEqual(
            created_clients,
            [("base-model", ""), ("deepseek-reasoner", "high")],
        )

        # 停用 r1 后再次发送应静默回退默认，但历史消息快照保持不变
        self.client.put(
            "/api/settings",
            json={
                "ai_answer_models": [
                    {
                        "id": "r1",
                        "model": "deepseek-reasoner",
                        "label": "R1 推理",
                        "reasoning_effort": "high",
                        "enabled": False,
                    }
                ]
            },
        )
        with mock.patch.object(chat, "client_for", side_effect=fake_client_for):
            third = await ai_chat.send_message(
                thread_id,
                ai_chat.MessageIn(content="第三问"),
            )
            events3 = [_parse_sse(item) async for item in third.body_iterator]
            self.assertEqual(events3[0][1]["model_label"], "base-model")

        messages = [
            (m["role"], m["model_label"])
            for m in ai_chat.list_messages(thread_id)["messages"]
        ]
        self.assertEqual(
            messages,
            [
                ("user", None),
                ("assistant", "base-model"),
                ("user", None),
                ("assistant", "R1 推理"),
                ("user", None),
                ("assistant", "base-model"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
