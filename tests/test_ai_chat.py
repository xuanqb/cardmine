import asyncio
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
from cardmine.ai import AIError, chat  # noqa: E402
from cardmine.api import ai_chat  # noqa: E402
from fastapi import HTTPException  # noqa: E402


def _parse_sse(raw: str) -> tuple[str, dict]:
    event = "message"
    data_lines: list[str] = []
    for line in raw.strip().splitlines():
        if line.startswith("event:"):
            event = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
    return event, json.loads("\n".join(data_lines))


class _FakeStreamClient:
    def __init__(self, chunks, *, fail_with: Exception | None = None, gates=None):
        self.configured = True
        self._chunks = list(chunks)
        self._fail_with = fail_with
        self._gates = gates or {}

    async def chat_text_stream(self, _messages):
        for index, chunk in enumerate(self._chunks):
            gate = self._gates.get(index)
            if gate is not None:
                await gate.wait()
            yield chunk
        if self._fail_with is not None:
            raise self._fail_with


class _UnconfiguredClient:
    configured = False


class AIChatPersistenceTest(unittest.IsolatedAsyncioTestCase):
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
        ts = "2026-12-23T00:00:00+00:00"
        with closing(db.connect()) as conn, conn:
            gid = conn.execute(
                "INSERT INTO module(parent_id, name, path) VALUES(NULL, '后端', '后端')"
            ).lastrowid
            self.card_id = conn.execute(
                "INSERT INTO knowledge_point(front_md, front_norm, module_id, group_id, created_at, updated_at) "
                "VALUES('什么是 GIL', '什么是 gil', ?, ?, ?, ?)",
                (gid, gid, ts, ts),
            ).lastrowid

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

    async def test_disconnect_keeps_background_generation_and_stream_resumes(self):
        gate = asyncio.Event()
        fake = _FakeStreamClient(["第一段 ", "第二段"], gates={1: gate})
        thread = chat.create_thread(self.card_id)

        with (
            mock.patch.object(ai_chat, "load_settings", return_value={}),
            mock.patch.object(chat, "client_for", return_value=fake),
        ):
            response = await ai_chat.send_message(
                thread["id"], ai_chat.MessageIn(content="解释一下")
            )
            gen = response.body_iterator
            first_event = _parse_sse(await anext(gen))
            second_event = _parse_sse(await anext(gen))
            self.assertEqual(first_event[0], "started")
            self.assertEqual(second_event, ("delta", {"text": "第一段 ", "message_id": first_event[1]["message_id"]}))

            # 模拟页面刷新：关闭第一个 SSE 订阅者，后台任务不能被取消
            await gen.aclose()
            self.assertIsNotNone(ai_chat._get_run_by_thread(thread["id"]))
            listed = ai_chat.list_threads(self.card_id)
            self.assertEqual(listed["active_thread_id"], thread["id"])
            self.assertTrue(listed["threads"][0]["generating"])
            msg_state = ai_chat.list_messages(thread["id"])
            self.assertTrue(msg_state["generating"])
            self.assertEqual(msg_state["streaming_message_id"], first_event[1]["message_id"])

            # 删除正在生成的线程应返回 409 并说明原因
            with self.assertRaises(HTTPException) as del_ctx:
                ai_chat.delete_thread(thread["id"])
            self.assertEqual(del_ctx.exception.status_code, 409)
            self.assertIn("停止", del_ctx.exception.detail)

            # 新订阅者接续，先收到快照再放行剩余增量
            resumed_resp = await ai_chat.stream_thread(thread["id"])
            resumed_gen = resumed_resp.body_iterator
            snapshot_event = _parse_sse(await anext(resumed_gen))
            self.assertEqual(snapshot_event[0], "snapshot")
            self.assertEqual(snapshot_event[1]["text"], "第一段 ")

            gate.set()
            remaining = [_parse_sse(item) async for item in resumed_gen]
            self.assertEqual(remaining[0][0], "delta")
            self.assertEqual(remaining[0][1]["text"], "第二段")
            self.assertEqual(remaining[1][0], "done")
            self.assertEqual(remaining[1][1]["message"]["content"], "第一段 第二段")
            self.assertEqual(remaining[1][1]["message"]["status"], "done")

        self.assertIsNone(ai_chat._get_run_by_thread(thread["id"]))
        messages = ai_chat.list_messages(thread["id"])["messages"]
        self.assertEqual([m["role"] for m in messages], ["user", "assistant"])
        self.assertEqual(messages[1]["status"], "done")
        self.assertEqual(messages[1]["content"], "第一段 第二段")

    async def test_stop_saves_partial_and_retry_replaces_interrupted_in_place(self):
        gate = asyncio.Event()
        fake = _FakeStreamClient(["已输出部分", "不会到达"], gates={1: gate})
        thread = chat.create_thread(self.card_id)

        with (
            mock.patch.object(ai_chat, "load_settings", return_value={}),
            mock.patch.object(chat, "client_for", return_value=fake),
        ):
            response = await ai_chat.send_message(
                thread["id"], ai_chat.MessageIn(content="开始回答")
            )
            gen = response.body_iterator
            started = _parse_sse(await anext(gen))
            delta = _parse_sse(await anext(gen))
            self.assertEqual(started[0], "started")
            self.assertEqual(delta[1]["text"], "已输出部分")

            stopped = await ai_chat.stop_thread(thread["id"])
            self.assertTrue(stopped["stopped"])
            self.assertFalse(stopped["generating"])
            self.assertEqual(stopped["message"]["status"], "interrupted")
            self.assertEqual(stopped["message"]["content"], "已输出部分")
            await gen.aclose()

            # 重试应删除末尾 interrupted 占位并原位重新生成，不重复插入用户消息
            fake_retry = _FakeStreamClient(["完整答案"])
            with mock.patch.object(chat, "client_for", return_value=fake_retry):
                retry_resp = await ai_chat.retry_thread(thread["id"])
                events = [_parse_sse(item) async for item in retry_resp.body_iterator]
            self.assertEqual(events[0][0], "started")
            self.assertEqual(events[-1][0], "done")
            self.assertEqual(events[-1][1]["message"]["content"], "完整答案")

        messages = ai_chat.list_messages(thread["id"])["messages"]
        self.assertEqual([(m["role"], m["status"], m["content"]) for m in messages], [
            ("user", "done", "开始回答"),
            ("assistant", "done", "完整答案"),
        ])

    async def test_early_error_deletes_empty_placeholder_and_allows_retry(self):
        thread = chat.create_thread(self.card_id)
        failing = _FakeStreamClient([], fail_with=AIError("上游超时"))

        with (
            mock.patch.object(ai_chat, "load_settings", return_value={}),
            mock.patch.object(chat, "client_for", return_value=failing),
        ):
            response = await ai_chat.send_message(
                thread["id"], ai_chat.MessageIn(content="再问一次")
            )
            events = [_parse_sse(item) async for item in response.body_iterator]
        self.assertEqual(events[-1][0], "error")
        self.assertEqual(events[-1][1]["message"], "上游超时")

        messages = ai_chat.list_messages(thread["id"])["messages"]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["role"], "user")

    async def test_create_thread_and_send_leaves_no_orphan_thread_on_failure(self):
        with (
            mock.patch.object(ai_chat, "load_settings", return_value={}),
            mock.patch.object(chat, "client_for", return_value=_UnconfiguredClient()),
        ):
            with self.assertRaises(HTTPException) as unconf_ctx:
                await ai_chat.create_thread_and_send(
                    self.card_id,
                    ai_chat.NewThreadMessageIn(title="生成答案", content="请生成"),
                )
            self.assertEqual(unconf_ctx.exception.status_code, 400)
            self.assertIn("未配置", unconf_ctx.exception.detail)
        self.assertEqual(chat.list_threads(self.card_id), [])

        gate = asyncio.Event()
        fake = _FakeStreamClient(["进行中"], gates={0: gate})
        with (
            mock.patch.object(ai_chat, "load_settings", return_value={}),
            mock.patch.object(chat, "client_for", return_value=fake),
        ):
            first_resp = await ai_chat.create_thread_and_send(
                self.card_id,
                ai_chat.NewThreadMessageIn(title="第一个", content="问题一"),
            )
            first_gen = first_resp.body_iterator
            started = _parse_sse(await anext(first_gen))
            self.assertEqual(started[0], "started")

            with self.assertRaises(HTTPException) as conflict_ctx:
                await ai_chat.create_thread_and_send(
                    self.card_id,
                    ai_chat.NewThreadMessageIn(title="第二个", content="问题二"),
                )
            self.assertEqual(conflict_ctx.exception.status_code, 409)
            self.assertIn("正在生成", conflict_ctx.exception.detail)
            self.assertEqual(len(chat.list_threads(self.card_id)), 1)

            gate.set()
            _ = [_parse_sse(item) async for item in first_gen]

    async def test_sweep_streaming_messages_and_idle_stream_event(self):
        thread = chat.create_thread(self.card_id)
        chat.append_message(thread["id"], "user", "你好")
        empty_id = chat.append_message(thread["id"], "assistant", "", "streaming")["id"]
        partial_id = chat.append_message(thread["id"], "assistant", "半截内容", "streaming")["id"]

        affected = chat.sweep_streaming_messages()
        self.assertEqual(affected, 2)
        messages = chat.list_messages(thread["id"])
        ids = {m["id"]: m for m in messages}
        self.assertNotIn(empty_id, ids)
        self.assertEqual(ids[partial_id]["status"], "interrupted")
        self.assertEqual(ids[partial_id]["content"], "半截内容")

        idle_resp = await ai_chat.stream_thread(thread["id"])
        events = [_parse_sse(item) async for item in idle_resp.body_iterator]
        self.assertEqual(events, [("ended", {"thread_id": thread["id"]})])

        with self.assertRaises(HTTPException) as missing_ctx:
            await ai_chat.stream_thread(999999)
        self.assertEqual(missing_ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
