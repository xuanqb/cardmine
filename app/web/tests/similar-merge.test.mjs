import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const html = readFileSync(new URL("../card.html", import.meta.url), "utf8");

async function setup(currentCard, peerCard) {
  const dom = new JSDOM(html, {
    url: "http://127.0.0.1:8080/cards/10",
    runScripts: "outside-only",
  });
  const { window } = dom;
  window.cm = {
    fetchJSON: async (url) => {
      assert.equal(url, `/api/cards/${peerCard.id}`);
      return peerCard;
    },
    statusMeta: (status) => {
      const map = {
        draft: { label: "草稿", className: "draft" },
        ready: { label: "已整理", className: "ready" },
        archived: { label: "已归档", className: "archived" },
      };
      return map[status] || { label: status, className: "" };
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
  const { createSimilarDetailController } =
    await import("../card/similar-merge.js");
  state.card = currentCard;

  const container = window.document.getElementById("similar-detail");
  const controller = createSimilarDetailController(container, {
    getBack: () => currentCard.back_md || "",
    isDirty: () => false,
  });

  await controller.selectItem({ id: peerCard.id, score: 0.9 });

  const keepRow = [...container.querySelectorAll(".keep-side")].find(
    (row) => row.querySelector("span")?.textContent === "合并后保留",
  );
  const activeButton = keepRow?.querySelector("button.active");
  const labels = [...container.querySelectorAll(".compare-label")].map(
    (el) => el.textContent,
  );

  const cleanup = () => {
    globalThis.window = savedGlobals.window;
    globalThis.document = savedGlobals.document;
    globalThis.markdownit = savedGlobals.markdownit;
    globalThis.DOMPurify = savedGlobals.DOMPurify;
    dom.window.close();
  };

  return { activeLabel: activeButton?.textContent, labels, cleanup };
}

test("草稿卡对比已整理相似卡时默认保留相似卡", async () => {
  const { activeLabel, labels, cleanup } = await setup(
    { id: 10, status: "draft", front_md: "当前", back_md: "" },
    { id: 20, status: "ready", front_md: "相似", back_md: "完整答案" },
  );
  try {
    assert.equal(activeLabel, "相似卡");
    assert.deepEqual(labels, ["当前卡 · 合并后删除", "相似卡 · 保留"]);
  } finally {
    cleanup();
  }
});

test("已整理卡对比草稿相似卡或双方同状态时默认保留当前卡", async () => {
  for (const [currentStatus, peerStatus] of [
    ["ready", "draft"],
    ["ready", "ready"],
    ["draft", "draft"],
  ]) {
    const { activeLabel, labels, cleanup } = await setup(
      { id: 10, status: currentStatus, front_md: "当前", back_md: "答案" },
      { id: 20, status: peerStatus, front_md: "相似", back_md: "答案" },
    );
    try {
      assert.equal(activeLabel, "当前卡", `${currentStatus} vs ${peerStatus}`);
      assert.deepEqual(labels, ["当前卡 · 保留", "相似卡 · 合并后删除"]);
    } finally {
      cleanup();
    }
  }
});
