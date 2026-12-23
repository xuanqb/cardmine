import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const cardHtml = readFileSync(new URL("../card.html", import.meta.url), "utf8");
const commonJs = readFileSync(new URL("../common.js", import.meta.url), "utf8");

let caseSeq = 0;

function createFakeBroadcastBus() {
  const channels = new Map();

  class FakeBroadcastChannel {
    constructor(name) {
      this.name = name;
      this.listeners = new Set();
      if (!channels.has(name)) channels.set(name, new Set());
      channels.get(name).add(this);
    }

    addEventListener(type, fn) {
      if (type === "message") this.listeners.add(fn);
    }

    postMessage(data) {
      const peers = channels.get(this.name) || new Set();
      for (const peer of peers) {
        if (peer === this) continue;
        for (const fn of peer.listeners) {
          fn({ data });
        }
      }
    }

    close() {
      channels.get(this.name)?.delete(this);
    }
  }

  return FakeBroadcastChannel;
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

async function flush(times = 5) {
  for (let i = 0; i < times; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

function loadCommon(window) {
  window.eval(commonJs);
  if (window.document.readyState === "loading") {
    window.document.dispatchEvent(new window.Event("DOMContentLoaded"));
  }
}

function installVisibilityControls(window, { hidden = false, focused = true }) {
  let isHidden = hidden;
  let isFocused = focused;
  Object.defineProperty(window.document, "hidden", {
    configurable: true,
    get: () => isHidden,
  });
  window.document.hasFocus = () => isFocused;
  return {
    setHidden(value) {
      isHidden = value;
      window.document.dispatchEvent(new window.Event("visibilitychange"));
    },
    setFocused(value) {
      isFocused = value;
      if (value) window.dispatchEvent(new window.Event("focus"));
    },
  };
}

async function mountCardPage({
  url = "https://cardmine.local/cards/42",
  isSecureContext = true,
  permission = "granted",
  hidden = false,
  focused = true,
  BroadcastChannelImpl = createFakeBroadcastBus(),
  fetchJSON,
  fetchImpl,
}) {
  caseSeq += 1;
  const dom = new JSDOM(cardHtml, { url, runScripts: "outside-only" });
  const { window } = dom;
  window.matchMedia = () => ({ matches: false });
  window.confirm = () => true;
  Object.defineProperty(window, "isSecureContext", {
    configurable: true,
    value: isSecureContext,
  });
  window.BroadcastChannel = BroadcastChannelImpl;

  const vis = installVisibilityControls(window, { hidden, focused });

  const sentNotifications = [];
  let permissionRequests = 0;
  let currentPermission = permission;

  class FakeNotification {
    static get permission() {
      return currentPermission;
    }

    static requestPermission() {
      permissionRequests += 1;
      currentPermission = "granted";
      return Promise.resolve("granted");
    }

    constructor(title, options = {}) {
      this.title = title;
      this.options = options;
      this.closed = false;
      this.listeners = new Map();
      sentNotifications.push(this);
    }

    addEventListener(type, fn) {
      if (!this.listeners.has(type)) this.listeners.set(type, []);
      this.listeners.get(type).push(fn);
    }

    click() {
      for (const fn of this.listeners.get("click") || []) fn();
    }

    close() {
      this.closed = true;
      for (const fn of this.listeners.get("close") || []) fn();
    }
  }

  let focusCalls = 0;
  window.focus = () => {
    focusCalls += 1;
  };
  window.Notification = FakeNotification;

  loadCommon(window);
  window.cm.fetchJSON = fetchJSON;
  window.cm.formatTime = (v) => v || "";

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
    Notification: globalThis.Notification,
    BroadcastChannel: globalThis.BroadcastChannel,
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
  globalThis.Notification = FakeNotification;
  globalThis.BroadcastChannel = BroadcastChannelImpl;

  const mod = await import(`../card/chat.js?notifyCase=${caseSeq}`);
  const stateMod = await import("../card/state.js");
  stateMod.state.card = {
    id: 42,
    front_md: "什么是 GIL 锁",
    back_md: "",
    ai_back_md: "",
    ai_answer_message_id: null,
  };
  window.cm.setDocumentTitle("cardmine · 什么是 GIL 锁");
  mod.initAIChat({ getBack: () => "", setBack: () => {} });

  const restore = () => {
    for (const [key, value] of Object.entries(savedGlobals)) {
      if (value === undefined) delete globalThis[key];
      else globalThis[key] = value;
    }
  };
  return {
    window,
    mod,
    vis,
    sentNotifications,
    getPermissionRequests: () => permissionRequests,
    getFocusCalls: () => focusCalls,
    restore,
  };
}

test("标题前缀与未保存 * 共存且清除时不丢 *", () => {
  const dom = new JSDOM(cardHtml, {
    url: "https://cardmine.local/cards/42",
    runScripts: "outside-only",
  });
  const { window } = dom;
  loadCommon(window);

  window.cm.setDocumentTitle("cardmine · 测试卡");
  assert.equal(window.document.title, "cardmine · 测试卡");

  window.cm.setTitlePrefix("[完成]", "tag-1");
  assert.equal(window.document.title, "[完成] cardmine · 测试卡");

  window.cm.setDocumentTitle("* cardmine · 测试卡");
  assert.equal(window.document.title, "[完成] * cardmine · 测试卡");

  window.cm.clearTitlePrefix("tag-other");
  assert.equal(window.document.title, "[完成] * cardmine · 测试卡");

  window.cm.clearTitlePrefix("tag-1");
  assert.equal(window.document.title, "* cardmine · 测试卡");
});

test("后台生成完成时：设置标题前缀、发原生通知、广播给另一前台标签 B 显示 toast", async () => {
  const bus = createFakeBroadcastBus();
  const stream = controlledSseResponse();
  let running = true;

  // 模拟标签 B（另一张卡，前台可见）
  const domB = new JSDOM(cardHtml, {
    url: "http://192.168.1.10:8080/cards/99",
    runScripts: "outside-only",
  });
  domB.window.BroadcastChannel = bus;
  installVisibilityControls(domB.window, { hidden: false, focused: true });
  loadCommon(domB.window);

  // 标签 A：局域网 HTTP，切到后台，验证 BroadcastChannel 仍能通知标签 B 且不报 Notification 错误
  const tabA = await mountCardPage({
    url: "http://192.168.1.10:8080/cards/42",
    isSecureContext: false,
    hidden: true,
    focused: false,
    BroadcastChannelImpl: bus,
    fetchJSON: async (url) => {
      if (url === "/api/cards/42") {
        return {
          id: 42,
          front_md: "什么是 GIL 锁",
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
              title: "线程2",
              message_count: 2,
              stale: false,
              generating: running,
            },
          ],
        };
      }
      if (url === "/api/ai-threads/2/messages") {
        return {
          generating: running,
          streaming_message_id: running ? 20 : null,
          messages: [
            { id: 19, role: "user", content: "解释", status: "done" },
            {
              id: 20,
              role: "assistant",
              content: "完成",
              status: running ? "streaming" : "done",
            },
          ],
        };
      }
      throw new Error(`unexpected fetchJSON: ${url}`);
    },
    fetchImpl: async (url) => {
      if (url === "/api/ai-threads/2/stream") return stream.response;
      throw new Error(`unexpected fetch: ${url}`);
    },
  });

  try {
    const loadPromise = tabA.mod.loadThreads();
    await flush();

    running = false;
    stream.push("done", {
      message: { id: 20, role: "assistant", content: "完成", status: "done" },
    });
    stream.close();
    await loadPromise;
    await flush();

    assert.equal(tabA.window.document.title, "[完成] cardmine · 什么是 GIL 锁");
    assert.equal(tabA.sentNotifications.length, 0);

    const toastB = domB.window.document.getElementById("toast");
    assert.equal(toastB.hidden, false);
    assert.match(toastB.textContent, /AI 回复已生成.*GIL/);
  } finally {
    tabA.restore();
  }
});

test("前台抽屉展开看同一对话时静默；切到另一对话后后台完成会 toast 并解锁按钮", async () => {
  const stream = controlledSseResponse();
  let running = true;
  const tab = await mountCardPage({
    hidden: false,
    focused: true,
    fetchJSON: async (url) => {
      if (url === "/api/cards/42") {
        return {
          id: 42,
          front_md: "什么是 GIL 锁",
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
              content: "答案",
              status: running ? "streaming" : "done",
            },
          ],
        };
      }
      if (url === "/api/ai-threads/1/messages") {
        return {
          generating: false,
          streaming_message_id: null,
          messages: [{ id: 11, role: "user", content: "旧", status: "done" }],
        };
      }
      throw new Error(`unexpected fetchJSON: ${url}`);
    },
    fetchImpl: async (url) => {
      if (url === "/api/ai-threads/2/stream") return stream.response;
      throw new Error(`unexpected fetch: ${url}`);
    },
  });

  try {
    tab.mod.openAIDrawer();
    const loadPromise = tab.mod.loadThreads();
    await flush();

    // 切到历史线程 1，后台 SSE 不断开
    const select = tab.window.document.getElementById("ai-thread-select");
    select.value = "1";
    select.dispatchEvent(new tab.window.Event("change"));
    await flush();
    assert.equal(tab.window.document.getElementById("ai-send").disabled, true);

    running = false;
    stream.push("done", {
      message: { id: 20, role: "assistant", content: "答案", status: "done" },
    });
    stream.close();
    await loadPromise;
    await flush();

    assert.equal(tab.window.document.getElementById("ai-send").disabled, false);
    assert.equal(tab.window.document.title, "[完成] cardmine · 什么是 GIL 锁");
    const toast = tab.window.document.getElementById("toast");
    assert.equal(toast.hidden, false);
    assert.match(toast.textContent, /另一对话的 AI 回复已生成/);
    assert.equal(tab.sentNotifications.length, 0);

    // 切回线程 2 后自动清除标题前缀
    select.value = "2";
    select.dispatchEvent(new tab.window.Event("change"));
    await flush();
    assert.equal(tab.window.document.title, "cardmine · 什么是 GIL 锁");
  } finally {
    tab.restore();
  }
});

test("前台正在看生成中线程且抽屉展开时不弹通知；失败后台弹原生通知并支持点击打开", async () => {
  const streamQuiet = controlledSseResponse();
  let runningQuiet = true;
  const quietTab = await mountCardPage({
    hidden: false,
    focused: true,
    fetchJSON: async (url) => {
      if (url === "/api/cards/42") {
        return {
          id: 42,
          front_md: "什么是 GIL 锁",
          back_md: "",
          ai_back_md: "",
          ai_answer_message_id: null,
        };
      }
      if (url === "/api/cards/42/ai-threads") {
        return {
          active_thread_id: runningQuiet ? 2 : null,
          threads: [
            {
              id: 2,
              title: "生成中",
              message_count: 2,
              stale: false,
              generating: runningQuiet,
            },
          ],
        };
      }
      if (url === "/api/ai-threads/2/messages") {
        return {
          generating: runningQuiet,
          streaming_message_id: runningQuiet ? 20 : null,
          messages: [{ id: 20, role: "assistant", content: "ok", status: "done" }],
        };
      }
      throw new Error(`unexpected fetchJSON: ${url}`);
    },
    fetchImpl: async (url) => {
      if (url === "/api/ai-threads/2/stream") return streamQuiet.response;
      throw new Error(`unexpected fetch: ${url}`);
    },
  });

  try {
    quietTab.mod.openAIDrawer();
    const p = quietTab.mod.loadThreads();
    await flush();
    runningQuiet = false;
    streamQuiet.push("done", {
      message: { id: 20, role: "assistant", content: "ok", status: "done" },
    });
    streamQuiet.close();
    await p;
    await flush();

    assert.equal(quietTab.window.document.title, "cardmine · 什么是 GIL 锁");
    assert.equal(quietTab.window.document.getElementById("toast").hidden, true);
    assert.equal(quietTab.sentNotifications.length, 0);
  } finally {
    quietTab.restore();
  }

  // 安全上下文 + 后台失焦 + error 终态
  const streamErr = controlledSseResponse();
  let runningErr = true;
  const errTab = await mountCardPage({
    url: "https://cardmine.local/cards/42",
    isSecureContext: true,
    permission: "granted",
    hidden: true,
    focused: false,
    fetchJSON: async (url) => {
      if (url === "/api/cards/42") {
        return {
          id: 42,
          front_md: "什么是 GIL 锁",
          back_md: "",
          ai_back_md: "",
          ai_answer_message_id: null,
        };
      }
      if (url === "/api/cards/42/ai-threads") {
        return {
          active_thread_id: runningErr ? 2 : null,
          threads: [
            {
              id: 2,
              title: "生成中",
              message_count: 1,
              stale: false,
              generating: runningErr,
            },
          ],
        };
      }
      if (url === "/api/ai-threads/2/messages") {
        return {
          generating: runningErr,
          streaming_message_id: runningErr ? 20 : null,
          messages: [{ id: 19, role: "user", content: "问", status: "done" }],
        };
      }
      throw new Error(`unexpected fetchJSON: ${url}`);
    },
    fetchImpl: async (url) => {
      if (url === "/api/ai-threads/2/stream") return streamErr.response;
      throw new Error(`unexpected fetch: ${url}`);
    },
  });

  try {
    const p = errTab.mod.loadThreads();
    await flush();
    runningErr = false;
    streamErr.push("error", { message: "上游超时" });
    streamErr.close();
    await p;
    await flush();

    assert.equal(errTab.window.document.title, "[失败] cardmine · 什么是 GIL 锁");
    assert.equal(errTab.sentNotifications.length, 1);
    assert.equal(errTab.sentNotifications[0].title, "AI 生成失败");
    assert.equal(errTab.sentNotifications[0].options.body, "上游超时");

    errTab.sentNotifications[0].click();
    await flush();
    assert.equal(errTab.getFocusCalls(), 1);
    assert.equal(errTab.mod.isAIDrawerOpen(), true);
    assert.equal(errTab.sentNotifications[0].closed, true);
    assert.equal(errTab.window.document.title, "cardmine · 什么是 GIL 锁");
  } finally {
    errTab.restore();
  }
});

test("首次点击生成答案静默申请一次通知权限，interrupted 不触发通知", async () => {
  const stream = controlledSseResponse();
  let running = true;
  const tab = await mountCardPage({
    permission: "default",
    isSecureContext: true,
    hidden: false,
    focused: true,
    fetchJSON: async (url) => {
      if (url === "/api/cards/42") {
        return {
          id: 42,
          front_md: "什么是 GIL 锁",
          back_md: "",
          ai_back_md: "",
          ai_answer_message_id: null,
        };
      }
      if (url === "/api/cards/42/ai-threads") {
        return {
          active_thread_id: running ? 9 : null,
          threads: [
            {
              id: 9,
              title: "新对话",
              message_count: 1,
              stale: false,
              generating: running,
            },
          ],
        };
      }
      if (url === "/api/ai-threads/9/messages") {
        return {
          generating: running,
          streaming_message_id: running ? 10 : null,
          messages: [{ id: 9, role: "user", content: "生成", status: "done" }],
        };
      }
      throw new Error(`unexpected fetchJSON: ${url}`);
    },
    fetchImpl: async (url) => {
      if (url === "/api/cards/42/ai-threads/send") return stream.response;
      throw new Error(`unexpected fetch: ${url}`);
    },
  });

  try {
    tab.window.document.getElementById("ai-generate").click();
    await flush();
    assert.equal(tab.getPermissionRequests(), 1);

    tab.vis.setHidden(true);
    tab.vis.setFocused(false);
    running = false;
    stream.push("interrupted", { message: null });
    stream.close();
    await flush();

    assert.equal(tab.window.document.title, "cardmine · 什么是 GIL 锁");
    assert.equal(tab.sentNotifications.length, 0);
  } finally {
    tab.restore();
  }
});
