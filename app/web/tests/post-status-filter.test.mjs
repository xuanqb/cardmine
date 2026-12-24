import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const postSource = readFileSync(new URL("../post.js", import.meta.url), "utf8");
const markdownSource = readFileSync(
  new URL("../vendor/markdown-it.min.js", import.meta.url),
  "utf8",
);

const STATUS_META = {
  draft: { label: "草稿", className: "draft" },
  ready: { label: "已整理", className: "ready" },
  archived: { label: "已归档", className: "archived" },
};

function buildPost(mentions) {
  return {
    id: 1,
    title: "测试面经",
    author: "匿名",
    feed_name: "测试来源",
    fetched_at: "2026-12-16T12:00:00+00:00",
    ai_status: "done",
    clean_md: mentions.map((mention) => `- ${mention.raw_text}`).join("\n"),
    mentions: mentions.map((mention) => ({
      kp_id: null,
      kp_front: null,
      kp_status: null,
      mention_count: null,
      context_md: "",
      ...mention,
    })),
  };
}

async function mount(post, query = "") {
  const dom = new JSDOM(
    `<!doctype html><html><body>
      <div id="toast" hidden></div>
      <h2 id="post-title"></h2>
      <p id="post-meta"></p>
      <div id="mention-status-filter" hidden></div>
      <div id="mention-list"></div>
      <article id="clean-body"></article>
    </body></html>`,
    {
      url: `http://127.0.0.1:8080/posts/1${query}`,
      runScripts: "outside-only",
      pretendToBeVisual: true,
    },
  );
  const { window } = dom;
  window.Element.prototype.scrollIntoView = () => {};
  window.matchMedia = () => ({ matches: true });
  window.cm = {
    fetchJSON: async () => post,
    formatTime: () => "刚刚",
    statusMeta: (status) =>
      STATUS_META[status] || { label: status, className: "" },
  };
  window.eval(markdownSource);
  window.eval(postSource);
  await new Promise((resolve) => setTimeout(resolve, 60));
  return window;
}

function chips(window) {
  return Array.from(
    window.document.querySelectorAll("#mention-status-filter .chip"),
  );
}

function chip(window, label) {
  return chips(window).find((item) => item.textContent.startsWith(label));
}

function visibleIds(window) {
  return Array.from(window.document.querySelectorAll(".mention-card"))
    .filter((card) => !card.hidden)
    .map((card) => card.dataset.mentionId);
}

function samplePost() {
  return buildPost([
    {
      id: 1,
      seq: 1,
      raw_text: "问题一",
      kp_id: 101,
      kp_front: "草稿卡",
      kp_status: "draft",
      mention_count: 2,
    },
    {
      id: 2,
      seq: 2,
      raw_text: "问题二",
      kp_id: 102,
      kp_front: "已整理卡",
      kp_status: "ready",
      mention_count: 1,
    },
    {
      id: 3,
      seq: 3,
      raw_text: "问题三",
      kp_id: 103,
      kp_front: "已归档卡",
      kp_status: "archived",
      mention_count: 3,
    },
    {
      id: 4,
      seq: 4,
      raw_text: "未成卡的问题",
    },
  ]);
}

test("提及卡片按卡片状态显示徽章且未成卡不显示", async () => {
  const window = await mount(samplePost());

  const draftCard = window.document.querySelector(
    '.mention-card[data-mention-id="1"]',
  );
  const statusBadge = draftCard.querySelector(".mention-status");
  assert.ok(statusBadge);
  assert.equal(statusBadge.textContent, "草稿");
  assert.ok(statusBadge.classList.contains("draft"));
  const badgeTexts = Array.from(
    draftCard.querySelectorAll(".mention-badges > *"),
  ).map((node) => node.textContent);
  assert.deepEqual(badgeTexts.slice(0, 2), ["草稿", "出现 2 次"]);

  const readyCard = window.document.querySelector(
    '.mention-card[data-mention-id="2"]',
  );
  assert.equal(
    readyCard.querySelector(".mention-status").textContent,
    "已整理",
  );

  const archivedCard = window.document.querySelector(
    '.mention-card[data-mention-id="3"]',
  );
  assert.equal(
    archivedCard.querySelector(".mention-status").textContent,
    "已归档",
  );

  const unlinkedCard = window.document.querySelector(
    '.mention-card[data-mention-id="4"]',
  );
  assert.equal(unlinkedCard.querySelector(".mention-status"), null);
  assert.equal(unlinkedCard.dataset.cardStatus, "unlinked");
});

test("筛选条按提及条目计数并只保留选中状态的提及", async () => {
  const window = await mount(samplePost());
  const bar = window.document.getElementById("mention-status-filter");
  assert.equal(bar.hidden, false);
  assert.deepEqual(
    chips(window).map((item) => item.textContent),
    ["全部 4", "草稿 1", "已整理 1", "已归档 1", "不可复用 0"],
  );
  assert.ok(chip(window, "全部").classList.contains("active"));
  assert.equal(chip(window, "全部").getAttribute("aria-pressed"), "true");

  chip(window, "草稿").click();
  assert.deepEqual(visibleIds(window), ["1"]);
  assert.ok(chip(window, "草稿").classList.contains("active"));
  assert.equal(chip(window, "全部").getAttribute("aria-pressed"), "false");

  chip(window, "已归档").click();
  assert.deepEqual(visibleIds(window), ["3"]);

  chip(window, "全部").click();
  assert.deepEqual(visibleIds(window), ["1", "2", "3", "4"]);
});

test("筛选结果为空时显示空态并可查看全部重置", async () => {
  const post = buildPost([
    {
      id: 1,
      seq: 1,
      raw_text: "问题一",
      kp_id: 101,
      kp_front: "草稿卡",
      kp_status: "draft",
    },
    {
      id: 2,
      seq: 2,
      raw_text: "未成卡的问题",
    },
  ]);
  const window = await mount(post);
  assert.deepEqual(
    chips(window).map((item) => item.textContent),
    ["全部 2", "草稿 1", "已整理 0", "已归档 0", "不可复用 0"],
  );

  chip(window, "已整理").click();
  assert.deepEqual(visibleIds(window), []);
  const empty = window.document.querySelector(".mention-filter-empty");
  assert.ok(empty);
  assert.equal(empty.hidden, false);

  empty.querySelector("button").click();
  assert.deepEqual(visibleIds(window), ["1", "2"]);
  assert.equal(empty.hidden, true);
  assert.ok(chip(window, "全部").classList.contains("active"));
});

test("切换筛选隐藏当前高亮提及时清除其高亮", async () => {
  const window = await mount(samplePost(), "?mention=1");
  const active = window.document.querySelector(
    '.mention-card[data-mention-id="1"]',
  );
  assert.ok(active.classList.contains("is-active"));

  chip(window, "已整理").click();
  assert.equal(active.classList.contains("is-active"), false);
  assert.equal(active.hidden, true);
  const segment = window.document.querySelector(
    '.clean-segment[data-mention-id="1"]',
  );
  assert.equal(segment.classList.contains("is-active"), false);
});

test("没有提及时不显示筛选条", async () => {
  const window = await mount(buildPost([]));
  assert.equal(
    window.document.getElementById("mention-status-filter").hidden,
    true,
  );
});

test("不可复用提及显示徽章与原因并计入不可复用筛选", async () => {
  const post = buildPost([
    {
      id: 1,
      seq: 1,
      raw_text: "什么是 AQS？",
      kp_id: 101,
      kp_front: "AQS 是什么",
      kp_status: "draft",
      mention_count: 1,
    },
    {
      id: 2,
      seq: 2,
      raw_text: "请介绍你的实习经历。",
      status: "skipped",
      skip_reason: "personal",
      skip_detail: "候选人个人经历",
    },
  ]);
  const window = await mount(post);
  assert.deepEqual(
    chips(window).map((item) => item.textContent),
    ["全部 2", "草稿 1", "已整理 0", "已归档 0", "不可复用 1"],
  );
  const skippedCard = window.document.querySelector(
    '.mention-card[data-mention-id="2"]',
  );
  assert.equal(skippedCard.dataset.cardStatus, "skipped");
  const badge = skippedCard.querySelector(".mention-status");
  assert.ok(badge);
  assert.equal(badge.textContent, "不可复用");
  assert.ok(badge.classList.contains("skipped"));
  assert.equal(
    skippedCard.querySelector(".mention-skip-reason").textContent,
    "不可复用原因：个人经历 · 候选人个人经历",
  );
  const meta = window.document.getElementById("post-meta").textContent;
  assert.ok(meta.includes("1 个问题"));
  assert.ok(meta.includes("1 条不可复用"));

  chip(window, "不可复用").click();
  assert.deepEqual(visibleIds(window), ["2"]);
  chip(window, "草稿").click();
  assert.deepEqual(visibleIds(window), ["1"]);
});

test("从地址栏恢复筛选状态并保留定位参数", async () => {
  const window = await mount(samplePost(), "?status=archived&mention=1&kp=101");
  assert.deepEqual(visibleIds(window), ["3"]);
  assert.ok(chip(window, "已归档").classList.contains("active"));
  const params = new URLSearchParams(window.location.search);
  assert.equal(params.get("status"), "archived");
  assert.equal(params.get("mention"), "1");
  assert.equal(params.get("kp"), "101");
});

test("切换筛选时同步地址栏，回到全部时移除 status", async () => {
  const window = await mount(samplePost(), "?mention=1");
  chip(window, "草稿").click();
  let params = new URLSearchParams(window.location.search);
  assert.equal(params.get("status"), "draft");
  assert.equal(params.get("mention"), "1");

  chip(window, "全部").click();
  params = new URLSearchParams(window.location.search);
  assert.equal(params.get("status"), null);
  assert.equal(params.get("mention"), "1");
  assert.deepEqual(visibleIds(window), ["1", "2", "3", "4"]);
});

test("空态查看全部会清除地址栏筛选状态", async () => {
  const window = await mount(samplePost(), "?status=skipped");
  assert.deepEqual(visibleIds(window), []);
  const empty = window.document.querySelector(".mention-filter-empty");
  assert.equal(empty.hidden, false);

  empty.querySelector("button").click();
  assert.deepEqual(visibleIds(window), ["1", "2", "3", "4"]);
  assert.equal(new URLSearchParams(window.location.search).get("status"), null);
});

test("地址栏中的失效筛选值回退到全部", async () => {
  const window = await mount(samplePost(), "?status=bogus");
  assert.deepEqual(visibleIds(window), ["1", "2", "3", "4"]);
  assert.ok(chip(window, "全部").classList.contains("active"));
});

test("定位目标被筛选隐藏时不激活隐藏提及", async () => {
  const window = await mount(samplePost(), "?status=archived&mention=1");
  const hiddenCard = window.document.querySelector(
    '.mention-card[data-mention-id="1"]',
  );
  assert.equal(hiddenCard.hidden, true);
  assert.equal(hiddenCard.classList.contains("is-active"), false);
  const segment = window.document.querySelector(
    '.clean-segment[data-mention-id="1"]',
  );
  assert.equal(segment.classList.contains("is-active"), false);
});
