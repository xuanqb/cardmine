import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const html = readFileSync(new URL("../card.html", import.meta.url), "utf8");
const STORAGE_KEY = "cardmine.card.aiThread.42";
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

function controlledSseResponse() {
  const encoder = new TextEncoder();
  let controllerRef;
  const body = new ReadableStream({
    start(controller) {
      controllerRef = controller;
    },
  });
  return {
    response: new Response(body, {
      status: 200,
      headers: { "Content-Type": "text/event-stream" },
    }),
    push(name, data) {
      controllerRef.enqueue(
        encoder.encode(`event: ${name}\ndata: ${JSON.stringify(data)}\n\n`),
      );
    },
    close() {
      controllerRef.close();
    },
  };
}

async function flush(times = 4) {
  for (let i = 0; i < times; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

async function mount({ rememberedThreadId = null, fetchJSON, fetchImpl }) {
  caseSeq += 1;
  const dom = new JSDOM(html, {
    url: "http://127.0.0.1:8080/cards/42",
    runScripts: "outside-only",
  });
  const { window } = dom;
  if (rememberedThreadId !== null) {
    window.sessionStorage.setItem(STORAGE_KEY, String(rememberedThreadId));
  }
  window.matchMedia = () => ({ matches: false });
  window.confirm = () => true;
  window.cm = {
    fetchJSON,
    formatTime: (v) => v || "",
  };

  const savedGlobals = {
    window: globalThis.window,
    document: globalThis.document,
    sessionStorage: globalThis.sessionStorage,
    Option: globalThis.Option,
    fetch: globalThis.fetch,
    requestAnimationFrame: globalThis.requestAnimationFrame,
    cancelAnimationFrame: globalThis.cancelAnimationFrame,
    markdownit: globalThis.markdownit,
    DOMPurify: globalThis.DOMPurify,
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

  const mod = await import(`../card/chat.js?case=${caseSeq}`);
  const stateMod = await import("../card/state.js");
  stateMod.state.card = {
    id: 42,
    front_md: "什么是 GIL",
    back_md: "",
    ai_back_md: "",
    ai_answer_message_id: null,
  };
  mod.initAIChat({ getBack: () => "", setBack: () => {} });

  const restore = () => {
    for (const [key, value] of Object.entries(savedGlobals)) {
      if (value === undefined) delete globalThis[key];
      else globalThis[key] = value;
    }
  };
  return { dom, window, mod, restore };
}

test("刷新时优先打开正在生成的线程并接续 SSE 快照与增量", async () => {
  const stream = controlledSseResponse();
  let threadsCallCount = 0;
  const fetchCalls = [];
  const { window, mod, restore } = await mount({
    rememberedThreadId: 1,
    fetchJSON: async (url) => {
      if (url === "/api/cards/42") {
        return {
          id: 42,
          front_md: "什么是 GIL",
          back_md: "",
          ai_back_md: "",
          ai_answer_message_id: null,
        };
      }
      if (url === "/api/cards/42/ai-threads") {
        threadsCallCount += 1;
        const stillRunning = threadsCallCount === 1;
        return {
          active_thread_id: stillRunning ? 2 : null,
          threads: [
            {
              id: 1,
              title: "旧线程",
              message_count: 2,
              stale: false,
              generating: false,
            },
            {
              id: 2,
              title: "生成中线程",
              message_count: 2,
              stale: false,
              generating: stillRunning,
            },
          ],
        };
      }
      if (url === "/api/ai-threads/2/messages") {
        const stillRunning = threadsCallCount === 1;
        return {
          generating: stillRunning,
          streaming_message_id: stillRunning ? 20 : null,
          messages: [
            { id: 19, role: "user", content: "解释 GIL", status: "done" },
            {
              id: 20,
              role: "assistant",
              content: stillRunning ? "第一段" : "第一段 第二段",
              status: stillRunning ? "streaming" : "done",
            },
          ],
        };
      }
      throw new Error(`unexpected fetchJSON: ${url}`);
    },
    fetchImpl: async (url) => {
      fetchCalls.push(url);
      if (url === "/api/ai-threads/2/stream") return stream.response;
      throw new Error(`unexpected fetch: ${url}`);
    },
  });

  try {
    const loadPromise = mod.loadThreads();
    await flush();

    assert.equal(window.document.getElementById("ai-thread-select").value, "2");
    assert.equal(
      window.document.getElementById("ai-status").textContent,
      "生成中…",
    );
    assert.equal(window.document.getElementById("ai-stop").hidden, false);
    assert.deepEqual(fetchCalls, ["/api/ai-threads/2/stream"]);

    stream.push("snapshot", { thread_id: 2, message_id: 20, text: "第一段 " });
    stream.push("delta", { message_id: 20, text: "第二段" });
    await flush();
    assert.equal(
      window.document.querySelectorAll("article.ai-message.assistant").length,
      1,
    );
    assert.match(
      window.document.querySelector("article.ai-message.assistant").textContent,
      /第一段 第二段/,
    );

    stream.push("done", {
      message: {
        id: 20,
        role: "assistant",
        content: "第一段 第二段",
        status: "done",
      },
    });
    stream.close();
    await loadPromise;
    await flush();

    assert.equal(window.document.getElementById("ai-stop").hidden, true);
    assert.equal(
      window.document.getElementById("ai-status").textContent,
      "2 条消息",
    );
  } finally {
    restore();
  }
});

test("生成中可切到其他线程只读浏览，停止按钮指向运行中的线程", async () => {
  const stream = controlledSseResponse();
  const stopCalls = [];
  let running = true;
  const { window, mod, restore } = await mount({
    fetchJSON: async (url, options) => {
      if (url === "/api/cards/42") {
        return {
          id: 42,
          front_md: "什么是 GIL",
          back_md: "",
          ai_back_md: "",
          ai_answer_message_id: null,
        };
      }
      if (url === "/api/cards/42/ai-threads") {
        return {
          active_thread_id: running ? 2 : null,
          threads: [
            {
              id: 2,
              title: "生成中",
              message_count: 2,
              stale: false,
              generating: running,
            },
            {
              id: 1,
              title: "历史对话",
              message_count: 1,
              stale: false,
              generating: false,
            },
          ],
        };
      }
      if (url === "/api/ai-threads/2/messages") {
        return {
          generating: running,
          streaming_message_id: running ? 20 : null,
          messages: [
            { id: 19, role: "user", content: "问", status: "done" },
            {
              id: 20,
              role: "assistant",
              content: "半截",
              status: running ? "streaming" : "interrupted",
            },
          ],
        };
      }
      if (url === "/api/ai-threads/1/messages") {
        return {
          generating: false,
          streaming_message_id: null,
          messages: [{ id: 11, role: "user", content: "旧问题", status: "done" }],
        };
      }
      if (url === "/api/ai-threads/2/stop" && options?.method === "POST") {
        stopCalls.push(url);
        running = false;
        stream.push("interrupted", { message: null });
        stream.close();
        return { stopped: true, generating: false, message: null };
      }
      throw new Error(`unexpected fetchJSON: ${url}`);
    },
    fetchImpl: async (url) => {
      if (url === "/api/ai-threads/2/stream") return stream.response;
      throw new Error(`unexpected fetch: ${url}`);
    },
  });

  try {
    const loadPromise = mod.loadThreads();
    await flush();

    const select = window.document.getElementById("ai-thread-select");
    assert.equal(select.disabled, false);
    select.value = "1";
    select.dispatchEvent(new window.Event("change"));
    await flush();

    assert.equal(
      window.document.getElementById("ai-status").textContent,
      "另一对话生成中…",
    );
    assert.equal(window.document.getElementById("ai-send").disabled, true);
    assert.equal(
      window.document.getElementById("ai-thread-delete").disabled,
      false,
    );
    assert.equal(stopCalls.length, 0);

    window.document.getElementById("ai-stop").click();
    await loadPromise;
    await flush(6);
    assert.deepEqual(stopCalls, ["/api/ai-threads/2/stop"]);
  } finally {
    restore();
  }
});

test("生成答案直连 /ai-threads/send，未完成与孤立用户消息提供重试入口", async () => {
  const fetchJSONCalls = [];
  const fetchCalls = [];
  let createdThread = false;
  const { window, mod, restore } = await mount({
    rememberedThreadId: 5,
    fetchJSON: async (url, options) => {
      fetchJSONCalls.push([url, options?.method || "GET"]);
      if (url === "/api/cards/42") {
        return {
          id: 42,
          front_md: "什么是 GIL",
          back_md: "",
          ai_back_md: "",
          ai_answer_message_id: null,
        };
      }
      if (url === "/api/cards/42/ai-threads" && (!options || !options.method)) {
        const threads = [
          {
            id: 6,
            title: "最新",
            message_count: 1,
            stale: false,
            generating: false,
          },
          {
            id: 5,
            title: "上次观看",
            message_count: 2,
            stale: false,
            generating: false,
          },
        ];
        if (createdThread) {
          threads.unshift({
            id: 9,
            title: "什么是 GIL",
            message_count: 2,
            stale: false,
            generating: false,
          });
        }
        return { active_thread_id: null, threads };
      }
      if (url === "/api/ai-threads/5/messages") {
        return {
          generating: false,
          streaming_message_id: null,
          messages: [
            { id: 1, role: "user", content: "问", status: "done" },
            { id: 2, role: "assistant", content: "半截", status: "interrupted" },
          ],
        };
      }
      if (url === "/api/ai-threads/6/messages") {
        return {
          generating: false,
          streaming_message_id: null,
          messages: [{ id: 60, role: "user", content: "孤立提问", status: "done" }],
        };
      }
      if (url === "/api/ai-threads/9/messages") {
        return {
          generating: false,
          streaming_message_id: null,
          messages: [
            {
              id: 9,
              role: "user",
              content: "请为这道题生成一版答案。",
              status: "done",
            },
            { id: 10, role: "assistant", content: "新答案", status: "done" },
          ],
        };
      }
      throw new Error(`unexpected fetchJSON: ${url}`);
    },
    fetchImpl: async (url, options) => {
      fetchCalls.push([url, options?.method]);
      if (url === "/api/ai-threads/5/retry") {
        return sseResponse([
          ["started", { thread_id: 5, message_id: 3 }],
          ["delta", { message_id: 3, text: "重生成的答案" }],
          [
            "done",
            {
              message: {
                id: 3,
                role: "assistant",
                content: "重生成的答案",
                status: "done",
              },
            },
          ],
        ]);
      }
      if (url === "/api/cards/42/ai-threads/send") {
        createdThread = true;
        return sseResponse([
          [
            "started",
            {
              thread_id: 9,
              message_id: 10,
              thread: {
                id: 9,
                title: "什么是 GIL",
                message_count: 1,
                stale: false,
                generating: true,
              },
              user_message: {
                id: 9,
                role: "user",
                content: "请为这道题生成一版答案。",
                status: "done",
              },
            },
          ],
          [
            "done",
            {
              message: {
                id: 10,
                role: "assistant",
                content: "新答案",
                status: "done",
              },
            },
          ],
        ]);
      }
      throw new Error(`unexpected fetch: ${url}`);
    },
  });

  try {
    await mod.loadThreads();
    // 没生成中任务时应恢复 sessionStorage 记住的线程 5
    assert.equal(window.document.getElementById("ai-thread-select").value, "5");
    const retryBtn = [
      ...window.document.querySelectorAll(".ai-message-actions button"),
    ].find((el) => el.textContent === "重试");
    assert.ok(retryBtn);

    retryBtn.click();
    await flush(6);
    assert.equal(fetchCalls[0][0], "/api/ai-threads/5/retry");
    assert.equal(fetchCalls[0][1], "POST");

    // 切到孤立用户消息线程 6，应显示「重新生成」按钮
    const select = window.document.getElementById("ai-thread-select");
    select.value = "6";
    select.dispatchEvent(new window.Event("change"));
    await flush(6);
    const regenBtn = [
      ...window.document.querySelectorAll(".ai-message-actions button"),
    ].find((el) => el.textContent === "重新生成");
    assert.ok(regenBtn);

    window.document.getElementById("ai-generate").click();
    await flush(6);
    assert.equal(
      fetchCalls.some(([url]) => url === "/api/cards/42/ai-threads/send"),
      true,
    );
    assert.equal(
      fetchJSONCalls.some(
        ([url, method]) => url === "/api/cards/42/ai-threads" && method === "POST",
      ),
      false,
    );
  } finally {
    restore();
  }
});
