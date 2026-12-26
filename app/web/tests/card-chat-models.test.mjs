import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const html = readFileSync(new URL("../card.html", import.meta.url), "utf8");
let caseSeq = 0;

function sseResponse(events) {
  const encoder = new TextEncoder();
  const body = new ReadableStream({
    start(controller) {
      for (const [name, data] of events) {
        controller.enqueue(
          encoder.encode(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`),
        );
      }
      controller.close();
    },
  });
  return new Response(body, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

async function flush(times = 6) {
  for (let i = 0; i < times; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

async function mount({ modelsPayload, threadsPayload, messagesByThread, fetchImpl, onPatch }) {
  caseSeq += 1;
  const dom = new JSDOM(html, {
    url: "http://127.0.0.1:8080/cards/42",
    runScripts: "outside-only",
  });
  const { window } = dom;
  window.matchMedia = () => ({ matches: false });
  window.confirm = () => true;
  window.cm = {
    formatTime: (v) => v || "",
    async fetchJSON(url, options = {}) {
      if (url === "/api/ai/chat-models") return modelsPayload;
      if (url === "/api/cards/42/ai-threads" && (!options.method || options.method === "GET")) {
        return threadsPayload;
      }
      if (url.endsWith("/messages")) {
        const tid = Number(url.match(/\/ai-threads\/(\d+)\/messages/)[1]);
        return {
          messages: messagesByThread[tid] || [],
          generating: false,
          streaming_message_id: null,
        };
      }
      if (options.method === "PATCH") {
        onPatch?.(url, JSON.parse(options.body));
        return { thread: {} };
      }
      if (url === "/api/cards/42") {
        return { id: 42, front_md: "问题", ai_back_md: "", ai_answer_message_id: null };
      }
      if (url === "/api/cards/42/ai-threads" && options.method === "POST") {
        const body = JSON.parse(options.body);
        return {
          thread: {
            id: 99,
            kp_id: 42,
            title: body.title || "新对话",
            model_preset_id: body.model_preset_id || "default",
            message_count: 0,
            stale: false,
            generating: false,
          },
        };
      }
      throw new Error(`unexpected fetchJSON: ${url}`);
    },
  };

  globalThis.window = window;
  globalThis.document = window.document;
  globalThis.sessionStorage = window.sessionStorage;
  globalThis.Option = window.Option;
  globalThis.fetch = fetchImpl;
  globalThis.requestAnimationFrame = (cb) => setTimeout(cb, 0);
  globalThis.cancelAnimationFrame = (id) => clearTimeout(id);
  globalThis.markdownit = () => ({
    render: (text) => `<p>${text}</p>`,
    renderer: { rules: {} },
  });
  globalThis.DOMPurify = { sanitize: (value) => value };

  const mod = await import(`../card/chat.js?models=${caseSeq}`);
  const stateMod = await import("../card/state.js");
  stateMod.state.card = {
    id: 42,
    front_md: "问题",
    ai_back_md: "",
    ai_answer_message_id: null,
  };
  return { window, mod };
}

test("hides model select when fewer than 2 models are available", async () => {
  const { window, mod } = await mount({
    modelsPayload: {
      default_id: "default",
      models: [{ id: "default", model: "gpt-4o", display_label: "gpt-4o", is_default: true }],
    },
    threadsPayload: { threads: [], active_thread_id: null },
    messagesByThread: {},
    fetchImpl: async () => {
      throw new Error("no stream expected");
    },
  });
  mod.initAIChat({ getBack: () => "", setBack: () => {} });
  await mod.loadThreads();
  await flush();
  assert.equal(window.document.getElementById("ai-model-select").hidden, true);
});

test("restores thread model, switches via PATCH, passes model on send, and renders message model label", async () => {
  const patches = [];
  const sentBodies = [];
  const { window, mod } = await mount({
    modelsPayload: {
      default_id: "default",
      models: [
        { id: "default", model: "gpt-4o", display_label: "gpt-4o", is_default: true },
        { id: "r1", model: "deepseek-reasoner", display_label: "R1 推理", is_default: false },
      ],
    },
    threadsPayload: {
      threads: [
        { id: 1, title: "对话一", model_preset_id: "r1", message_count: 2, stale: false, generating: false },
        { id: 2, title: "旧模型对话", model_preset_id: "removed", message_count: 1, stale: false, generating: false },
      ],
      active_thread_id: null,
    },
    messagesByThread: {
      1: [
        { id: 10, role: "user", content: "问", status: "done" },
        { id: 11, role: "assistant", content: "答", status: "done", model_label: "R1 推理" },
      ],
      2: [{ id: 20, role: "assistant", content: "旧答", status: "done", model_label: null }],
    },
    onPatch: (url, body) => patches.push({ url, body }),
    fetchImpl: async (url, options) => {
      sentBodies.push({ url, body: JSON.parse(options.body) });
      return sseResponse([
        [
          "started",
          {
            thread_id: 1,
            message_id: 12,
            model_label: "gpt-4o",
            user_message: { id: 13, role: "user", content: "追问", status: "done" },
          },
        ],
        ["delta", { text: "新答", message_id: 12 }],
        [
          "done",
          {
            message: { id: 12, role: "assistant", content: "新答", status: "done", model_label: "gpt-4o" },
          },
        ],
      ]);
    },
  });

  mod.initAIChat({ getBack: () => "", setBack: () => {} });
  await mod.loadThreads();
  await flush();

  const select = window.document.getElementById("ai-model-select");
  assert.equal(select.hidden, false);
  assert.equal(select.value, "r1");
  assert.equal(
    window.document.querySelector(".ai-message-model")?.textContent,
    "· R1 推理",
  );

  // 切到默认模型触发 PATCH，且下次发送携带 model_preset_id
  select.value = "default";
  select.dispatchEvent(new window.Event("change"));
  await flush();
  assert.deepEqual(patches, [{ url: "/api/ai-threads/1", body: { model_preset_id: "default" } }]);

  window.document.getElementById("ai-input").value = "追问";
  window.document.getElementById("ai-composer").dispatchEvent(
    new window.Event("submit", { cancelable: true }),
  );
  await flush();
  assert.equal(sentBodies[0].url, "/api/ai-threads/1/messages");
  assert.equal(sentBodies[0].body.model_preset_id, "default");

  // 打开引用已删除模型的线程应静默回退默认，且旧消息不渲染模型标签
  const threadSelect = window.document.getElementById("ai-thread-select");
  threadSelect.value = "2";
  threadSelect.dispatchEvent(new window.Event("change"));
  await flush();
  assert.equal(select.value, "default");
  assert.equal(window.document.querySelector(".ai-message-model"), null);
});
