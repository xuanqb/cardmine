import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const html = readFileSync(new URL("../card.html", import.meta.url), "utf8");

function makeItems(count) {
  return Array.from({ length: count }, (_, idx) => ({
    id: 100 + idx,
    front_md: `相似问题 ${idx + 1}`,
    status: "ready",
    module_path: "后端",
    has_back: true,
    mention_count: 1,
    score: 0.9 - idx * 0.005,
    front_score: 0.9 - idx * 0.005,
    back_score: null,
  }));
}

async function flush() {
  await Promise.resolve();
  await new Promise((resolve) => setTimeout(resolve, 0));
}

async function setup(fetchImpl) {
  const dom = new JSDOM(html, {
    url: "http://127.0.0.1:8080/cards/10",
    runScripts: "outside-only",
  });
  const { window } = dom;
  const requests = [];
  window.cm = {
    fetchJSON: async (url) => {
      requests.push(url);
      return fetchImpl(url, requests);
    },
    statusMeta: (status) => {
      const map = {
        draft: { label: "草稿", className: "draft" },
        ready: { label: "已整理", className: "ready" },
        archived: { label: "已归档", className: "archived" },
      };
      return map[status] || { label: status, className: "" };
    },
    bindModalDismiss: () => {},
  };

  const savedGlobals = {
    window: globalThis.window,
    document: globalThis.document,
    markdownit: globalThis.markdownit,
    DOMPurify: globalThis.DOMPurify,
  };
  globalThis.window = window;
  globalThis.document = window.document;
  globalThis.markdownit = () => ({
    render: (text) => `<p>${text}</p>`,
    renderer: { rules: {} },
  });
  globalThis.DOMPurify = { sanitize: (markup) => markup };

  const { state } = await import("../card/state.js");
  state.card = {
    id: 10,
    status: "ready",
    front_md: "当前问题",
    back_md: "答案",
    similar_default_status: "ready",
  };

  const { initSimilarPanel } = await import(
    "../card/similar.js?loadmore=" + Math.random()
  );
  initSimilarPanel({
    getBack: () => "答案",
    isDirty: () => false,
  });
  await flush();

  const cleanup = () => {
    globalThis.window = savedGlobals.window;
    globalThis.document = savedGlobals.document;
    globalThis.markdownit = savedGlobals.markdownit;
    globalThis.DOMPurify = savedGlobals.DOMPurify;
    dom.window.close();
  };

  return { document: window.document, requests, cleanup };
}

test("默认首屏显示 10+，点击显示更多后原地展开并更新角标与副标题", async () => {
  let detailCalls = 0;
  const { document, requests, cleanup } = await setup(async (url) => {
    if (url.startsWith("/api/cards/10/similar")) {
      if (url.includes("limit=30")) {
        return {
          items: makeItems(12),
          threshold: 0.65,
          index: { stale_cards: 0 },
          missing_front_vector: false,
          has_more: false,
          max_limit: 200,
        };
      }
      return {
        items: makeItems(10),
        threshold: 0.65,
        index: { stale_cards: 0 },
        missing_front_vector: false,
        has_more: true,
        max_limit: 200,
      };
    }
    detailCalls += 1;
    return {
      id: 100,
      front_md: "相似问题 1",
      back_md: "详情",
      status: "ready",
    };
  });

  try {
    assert.equal(document.getElementById("similar-count").textContent, "10+");
    document.getElementById("similar-open").click();
    await flush();

    assert.equal(
      document.querySelectorAll("#similar-list .similar-list-item").length,
      10,
    );
    assert.match(
      document.getElementById("similar-modal-subtitle").textContent,
      /已显示 10 张（还有更多）/,
    );
    const loadMoreBtn = document.querySelector(".similar-load-more-btn");
    assert.ok(loadMoreBtn);
    assert.equal(loadMoreBtn.textContent, "显示更多");
    assert.equal(detailCalls, 1);

    loadMoreBtn.click();
    await flush();

    assert.ok(requests.includes("/api/cards/10/similar?status=ready&limit=30"));
    assert.equal(
      document.querySelectorAll("#similar-list .similar-list-item").length,
      12,
    );
    assert.equal(document.getElementById("similar-count").textContent, "12");
    assert.match(
      document.getElementById("similar-modal-subtitle").textContent,
      /共 12 张/,
    );
    assert.equal(document.getElementById("similar-list-footer").hidden, true);
    assert.equal(detailCalls, 1, "展开更多不应重复请求右侧详情");
  } finally {
    cleanup();
  }
});

test("显示更多失败时保留已有列表并支持重试", async () => {
  let failOnce = true;
  const { document, cleanup } = await setup(async (url) => {
    if (url.startsWith("/api/cards/10/similar")) {
      if (url.includes("limit=30")) {
        if (failOnce) {
          failOnce = false;
          throw new Error("网络异常");
        }
        return {
          items: makeItems(10),
          threshold: 0.65,
          index: { stale_cards: 0 },
          missing_front_vector: false,
          has_more: true,
          max_limit: 10,
        };
      }
      return {
        items: makeItems(10),
        threshold: 0.65,
        index: { stale_cards: 0 },
        missing_front_vector: false,
        has_more: true,
        max_limit: 200,
      };
    }
    return {
      id: 100,
      front_md: "相似问题 1",
      back_md: "详情",
      status: "ready",
    };
  });

  try {
    document.getElementById("similar-open").click();
    await flush();

    document.querySelector(".similar-load-more-btn").click();
    await flush();

    assert.equal(
      document.querySelectorAll("#similar-list .similar-list-item").length,
      10,
    );
    assert.equal(
      document.querySelector(".similar-list-footer-error").textContent,
      "网络异常",
    );
    assert.equal(
      document.querySelector(".similar-load-more-btn").textContent,
      "重试加载",
    );
  } finally {
    cleanup();
  }
});

test("达到单次上限时隐藏按钮并提示上限", async () => {
  const { document, cleanup } = await setup(async (url) => {
    if (url.startsWith("/api/cards/10/similar")) {
      return {
        items: makeItems(10),
        threshold: 0.65,
        index: { stale_cards: 0 },
        missing_front_vector: false,
        has_more: true,
        max_limit: 10,
      };
    }
    return {
      id: 100,
      front_md: "相似问题 1",
      back_md: "详情",
      status: "ready",
    };
  });

  try {
    document.getElementById("similar-open").click();
    await flush();

    assert.equal(document.querySelector(".similar-load-more-btn"), null);
    assert.equal(
      document.querySelector(".similar-list-footer-hint").textContent,
      "已达单次展示上限 10 张",
    );
    assert.match(
      document.getElementById("similar-modal-subtitle").textContent,
      /已达上限/,
    );
  } finally {
    cleanup();
  }
});
