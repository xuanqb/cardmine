import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const html = readFileSync(new URL("../card.html", import.meta.url), "utf8");

function makeSearchItems(count, startId = 200) {
  return Array.from({ length: count }, (_, idx) => ({
    id: startId + idx,
    front_md: `搜索命中 ${idx + 1}`,
    status: "ready",
    module_path: "后端",
    has_back: true,
    mention_count: 2,
    updated_at: "2026-12-23T00:00:00",
  }));
}

async function flush(ms = 0) {
  await Promise.resolve();
  await new Promise((resolve) => setTimeout(resolve, ms));
}

async function setup(fetchImpl) {
  const dom = new JSDOM(html, {
    url: "http://127.0.0.1:8080/cards/10",
    runScripts: "outside-only",
  });
  const { window } = dom;
  const requests = [];
  let modalDismissCount = 0;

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
    bindModalDismiss: (backdrop, close) => {
      window.document.addEventListener("keydown", (event) => {
        if (event.key !== "Escape" || event.isComposing) return;
        if (backdrop.hidden) return;
        modalDismissCount += 1;
        close();
      });
    },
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
    back_md: "当前答案",
    similar_default_status: "ready",
  };

  const { initSimilarPanel } = await import(
    "../card/similar.js?search=" + Math.random()
  );
  initSimilarPanel({
    getBack: () => "当前答案",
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

  return {
    window,
    document: window.document,
    requests,
    getModalDismissCount: () => modalDismissCount,
    cleanup,
  };
}

test("关键词搜索切换到目标卡视图，清空后切回缓存的相似卡并重绘标签", async () => {
  const { window, document, requests, cleanup } = await setup(async (url) => {
    if (url.startsWith("/api/cards/10/similar")) {
      return {
        items: [
          {
            id: 200,
            front_md: "重叠问题",
            status: "ready",
            module_path: "后端",
            has_back: true,
            mention_count: 1,
            score: 0.88,
            front_score: 0.88,
            back_score: null,
          },
        ],
        threshold: 0.65,
        index: { stale_cards: 0 },
        missing_front_vector: false,
        has_more: false,
        max_limit: 200,
      };
    }
    if (url.startsWith("/api/cards/10/search")) {
      return {
        items: makeSearchItems(1, 200),
        total: 1,
        limit: 20,
        has_more: false,
        max_limit: 200,
      };
    }
    return {
      id: 200,
      front_md: "重叠问题",
      back_md: "详情答案",
      status: "ready",
    };
  });

  try {
    document.getElementById("similar-open").click();
    await flush();

    // 相似态显示相似度分数与「相似卡」
    assert.equal(document.getElementById("similar-count").textContent, "1");
    assert.ok(document.querySelector("#similar-detail .candidate-score"));
    assert.ok(
      [...document.querySelectorAll("#similar-detail .compare-label")].some(
        (el) => el.textContent.startsWith("相似卡"),
      ),
    );

    const input = document.getElementById("similar-search-input");
    input.value = "Redis";
    input.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Enter" }));
    await flush();

    assert.ok(
      requests.includes("/api/cards/10/search?q=Redis&status=ready"),
      `unexpected requests: ${requests.join(", ")}`,
    );
    // 左栏角标保持相似卡数量
    assert.equal(document.getElementById("similar-count").textContent, "1");
    assert.match(
      document.getElementById("similar-modal-subtitle").textContent,
      /卡片搜索 · 同组已整理 · 共 1 张/,
    );
    assert.equal(document.querySelector("#similar-list .similar-bar"), null);
    assert.equal(
      document.querySelector("#similar-detail .candidate-score"),
      null,
    );
    assert.ok(
      [...document.querySelectorAll("#similar-detail .compare-label")].some(
        (el) => el.textContent.startsWith("目标卡"),
      ),
    );

    // 关闭再打开保留搜索态
    document.getElementById("similar-close").click();
    document.getElementById("similar-open").click();
    await flush();
    assert.equal(input.value, "Redis");
    assert.match(
      document.getElementById("similar-modal-subtitle").textContent,
      /卡片搜索/,
    );

    // 清空后回到相似卡列表并恢复「相似卡」标签和分数
    document.getElementById("similar-search-clear").click();
    await flush();
    assert.match(
      document.getElementById("similar-modal-subtitle").textContent,
      /相似卡/,
    );
    assert.ok(document.querySelector("#similar-detail .candidate-score"));
    assert.ok(
      [...document.querySelectorAll("#similar-detail .compare-label")].some(
        (el) => el.textContent.startsWith("相似卡"),
      ),
    );
  } finally {
    cleanup();
  }
});

test("缺失正面向量时关键词搜索仍正常返回，空结果提供查看全部按钮", async () => {
  const { window, document, requests, cleanup } = await setup(async (url) => {
    if (url.startsWith("/api/cards/10/similar")) {
      return {
        items: [],
        threshold: 0.65,
        index: { stale_cards: 0 },
        missing_front_vector: true,
        has_more: false,
        max_limit: 200,
      };
    }
    if (url.startsWith("/api/cards/10/search")) {
      if (url.includes("status=ready")) {
        return {
          items: [],
          total: 0,
          limit: 20,
          has_more: false,
          max_limit: 200,
        };
      }
      return {
        items: makeSearchItems(2, 300),
        total: 2,
        limit: 20,
        has_more: false,
        max_limit: 200,
      };
    }
    return { id: 300, front_md: "草稿命中", back_md: "答案", status: "draft" };
  });

  try {
    document.getElementById("similar-open").click();
    await flush();

    const input = document.getElementById("similar-search-input");
    input.value = "AOF";
    input.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Enter" }));
    await flush();

    const showAllBtn = document.querySelector("#similar-list .similar-link-btn");
    assert.ok(showAllBtn);
    assert.equal(showAllBtn.textContent, "查看全部");

    showAllBtn.click();
    await flush();

    assert.ok(requests.includes("/api/cards/10/search?q=AOF"));
    assert.equal(
      document.querySelectorAll("#similar-list .similar-list-item").length,
      2,
    );
    assert.match(
      document.getElementById("similar-modal-subtitle").textContent,
      /卡片搜索 · 同组未归档 · 共 2 张/,
    );
  } finally {
    cleanup();
  }
});

test("输入法合成期间不发请求，Esc 在有词时先清空不关弹窗", async () => {
  const { window, document, requests, getModalDismissCount, cleanup } =
    await setup(async (url) => {
      if (url.startsWith("/api/cards/10/similar")) {
        return {
          items: [],
          threshold: 0.65,
          index: { stale_cards: 0 },
          missing_front_vector: false,
          has_more: false,
          max_limit: 200,
        };
      }
      return {
        items: makeSearchItems(1),
        total: 1,
        limit: 20,
        has_more: false,
        max_limit: 200,
      };
    });

  try {
    document.getElementById("similar-open").click();
    await flush();

    const input = document.getElementById("similar-search-input");
    input.dispatchEvent(new window.Event("compositionstart"));
    input.value = "suo";
    input.dispatchEvent(new window.Event("input"));
    await flush(300);
    assert.equal(
      requests.filter((u) => u.includes("/search")).length,
      0,
      "compositionstart 期间不应发起搜索",
    );

    input.value = "索引";
    input.dispatchEvent(new window.Event("compositionend"));
    await flush(300);
    assert.equal(requests.filter((u) => u.includes("/search")).length, 1);

    // 有文字时 Esc 清空搜索但不关弹窗
    input.dispatchEvent(
      new window.KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
    );
    await flush();
    assert.equal(input.value, "");
    assert.equal(getModalDismissCount(), 0);
    assert.equal(document.getElementById("similar-modal").hidden, false);

    // 为空时 Esc 交给弹窗关闭
    input.dispatchEvent(
      new window.KeyboardEvent("keydown", { key: "Escape", bubbles: true }),
    );
    assert.equal(getModalDismissCount(), 1);
    assert.equal(document.getElementById("similar-modal").hidden, true);
  } finally {
    cleanup();
  }
});

test("搜索态支持显示更多（+20）与刷新重跑当前搜索", async () => {
  const { window, document, requests, cleanup } = await setup(async (url) => {
    if (url.startsWith("/api/cards/10/similar")) {
      return {
        items: [],
        threshold: 0.65,
        index: { stale_cards: 0 },
        missing_front_vector: false,
        has_more: false,
        max_limit: 200,
      };
    }
    if (url.startsWith("/api/cards/10/search")) {
      if (url.includes("limit=40")) {
        return {
          items: makeSearchItems(25),
          total: 25,
          limit: 40,
          has_more: false,
          max_limit: 200,
        };
      }
      return {
        items: makeSearchItems(20),
        total: 25,
        limit: 20,
        has_more: true,
        max_limit: 200,
      };
    }
    return { id: 200, front_md: "搜索命中 1", back_md: "详情", status: "ready" };
  });

  try {
    document.getElementById("similar-open").click();
    await flush();
    const input = document.getElementById("similar-search-input");
    input.value = "索引";
    input.dispatchEvent(new window.KeyboardEvent("keydown", { key: "Enter" }));
    await flush();

    assert.match(
      document.getElementById("similar-modal-subtitle").textContent,
      /已显示 20 \/ 共 25 张/,
    );
    document.querySelector(".similar-load-more-btn").click();
    await flush();

    assert.ok(
      requests.includes(
        "/api/cards/10/search?q=%E7%B4%A2%E5%BC%95&status=ready&limit=40",
      ),
    );
    assert.equal(
      document.querySelectorAll("#similar-list .similar-list-item").length,
      25,
    );

    const similarCallsBefore = requests.filter((u) =>
      u.includes("/similar"),
    ).length;
    document.getElementById("similar-refresh").click();
    await flush();
    assert.equal(
      requests.filter((u) => u.includes("/similar")).length,
      similarCallsBefore,
      "搜索态刷新不应重拉相似卡",
    );
    assert.equal(requests.filter((u) => u.includes("/search")).length, 3);
  } finally {
    cleanup();
  }
});
