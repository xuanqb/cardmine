import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from cardmine.ai.client import AIClient, AIError  # noqa: E402


def chat_response(content: str) -> dict:
    return {"choices": [{"message": {"content": content}}], "usage": {}}


class ChatJsonTest(unittest.TestCase):
    def setUp(self):
        self.client = AIClient("http://ai.local/v1", "key", "model")
        patcher = mock.patch("cardmine.ai.client.time.sleep")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_sends_json_object_response_format(self):
        seen = {}

        def fake_post(path, payload, **kwargs):
            seen.update(payload)
            return chat_response('{"mentions": []}')

        with mock.patch.object(self.client, "_post", side_effect=fake_post):
            result = self.client.chat_json("system", "user")

        self.assertEqual(result, {"mentions": []})
        self.assertEqual(seen["response_format"], {"type": "json_object"})
        self.assertEqual(seen["temperature"], 0.1)

    def test_falls_back_when_provider_rejects_json_mode(self):
        payloads = []

        def fake_post(path, payload, **kwargs):
            payloads.append(dict(payload))
            if len(payloads) == 1:
                raise AIError(
                    'AI 服务返回 HTTP 400: {"error":"response_format is not supported"}'
                )
            return chat_response('{"ok": true}')

        with mock.patch.object(self.client, "_post", side_effect=fake_post):
            result = self.client.chat_json("system", "user")

        self.assertEqual(result, {"ok": True})
        self.assertIn("response_format", payloads[0])
        self.assertNotIn("response_format", payloads[1])
        self.assertEqual(self.client.json_level, 0)

        # 降级是一次性的：同一客户端后续调用不再带 response_format
        with mock.patch.object(
            self.client, "_post", side_effect=fake_post
        ) as redo:
            self.client.chat_json("system", "user")
        self.assertNotIn("response_format", redo.call_args[0][1])

    def test_empty_content_falls_back_to_no_json_mode(self):
        payloads = []

        def fake_post(path, payload, **kwargs):
            payloads.append(dict(payload))
            if len(payloads) == 1:
                return {
                    "choices": [
                        {
                            "message": {"role": "assistant", "content": ""},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {},
                }
            return chat_response('{"ok": true}')

        with mock.patch.object(self.client, "_post", side_effect=fake_post):
            result = self.client.chat_json("system", "user")

        self.assertEqual(result, {"ok": True})
        self.assertIn("response_format", payloads[0])
        self.assertNotIn("response_format", payloads[1])
        self.assertEqual(self.client.json_level, 0)

    def test_empty_content_without_json_mode_reports_reason(self):
        def fake_post(path, payload, **kwargs):
            return {
                "choices": [
                    {
                        "message": {"role": "assistant", "content": ""},
                        "finish_reason": "length",
                    }
                ],
                "usage": {},
            }

        self.client.json_level = 0
        with mock.patch.object(self.client, "_post", side_effect=fake_post):
            with self.assertRaises(AIError) as ctx:
                self.client.chat_json("system", "user", retries=2)
        self.assertIn("模型返回空内容", str(ctx.exception))
        self.assertIn("length", str(ctx.exception))

    def test_disable_thinking_sends_chat_template_kwargs(self):
        client = AIClient(
            "http://ai.local/v1", "key", "model", disable_thinking=True
        )
        seen = {}

        def fake_post(path, payload, **kwargs):
            seen.update(payload)
            return chat_response('{"ok": true}')

        with mock.patch.object(client, "_post", side_effect=fake_post):
            client.chat_json("system", "user")

        self.assertEqual(
            seen["chat_template_kwargs"], {"enable_thinking": False}
        )

    def test_drops_thinking_field_when_provider_rejects_it(self):
        client = AIClient(
            "http://ai.local/v1", "key", "model", disable_thinking=True
        )
        payloads = []

        def fake_post(path, payload, **kwargs):
            payloads.append(dict(payload))
            if len(payloads) == 1:
                raise AIError(
                    'AI 服务返回 HTTP 400: {"error":"unknown field chat_template_kwargs"}'
                )
            return chat_response('{"ok": true}')

        with mock.patch.object(client, "_post", side_effect=fake_post):
            result = client.chat_json("system", "user")

        self.assertEqual(result, {"ok": True})
        self.assertIn("chat_template_kwargs", payloads[0])
        self.assertNotIn("chat_template_kwargs", payloads[1])
        self.assertFalse(client.thinking_supported)

    def test_other_400_still_retries_with_json_mode(self):
        calls = []

        def fake_post(path, payload, **kwargs):
            calls.append(dict(payload))
            raise AIError("AI 服务返回 HTTP 400: context length exceeded")

        with mock.patch.object(self.client, "_post", side_effect=fake_post):
            with self.assertRaises(AIError):
                self.client.chat_json("system", "user", retries=2)

        self.assertEqual(len(calls), 2)
        self.assertTrue(all("response_format" in item for item in calls))


if __name__ == "__main__":
    unittest.main()
