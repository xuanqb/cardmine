import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const postSource = readFileSync(new URL("../post.js", import.meta.url), "utf8");
const markdownSource = readFileSync(
  new URL("../vendor/markdown-it.min.js", import.meta.url),
  "utf8",
);

function buildPost(cleanMd, mentions) {
  return {
    id: 1,
    title: "测试面经",
    author: "匿名",
    feed_name: "测试来源",
    fetched_at: "2026-12-16T12:00:00+00:00",
    ai_status: "done",
    clean_md: cleanMd,
    mentions: mentions.map((mention) => ({
      kp_id: null,
      kp_front: null,
      context_md: "",
      ...mention,
    })),
  };
}

async function mount(post, query = "", options = {}) {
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
  const scrolled = [];
  const calls = [];
  window.Element.prototype.scrollIntoView = function scrollIntoView(opts) {
    scrolled.push({ element: this, options: opts });
  };
  window.matchMedia = () => ({ matches: true });
  window.confirm = options.confirm || (() => false);
  window.cm = {
    fetchJSON: async (url, init) => {
      calls.push({ url, method: init?.method || "GET" });
      if (options.fetchJSON) return options.fetchJSON(url, init);
      return post;
    },
    formatTime: () => "刚刚",
    statusMeta: (status) =>
      ({
        draft: { label: "草稿", className: "draft" },
        ready: { label: "已整理", className: "ready" },
        archived: { label: "已归档", className: "archived" },
      })[status] || { label: status, className: "" },
  };
  window.eval(markdownSource);
  window.eval(postSource);
  await new Promise((resolve) => setTimeout(resolve, 60));
  return { window, scrolled, calls };
}

function segmentByText(window, text) {
  return Array.from(window.document.querySelectorAll(".clean-segment")).find(
    (el) => el.textContent.includes(text),
  );
}

test("原文短语扩写问法时能定位到对应原文段落", async () => {
  const post = buildPost("- 测试和调试\n- 跨域请求问题\n", [
    {
      id: 4229,
      seq: 120,
      raw_text: "请介绍你在项目测试和调试方面的难点与亮点。",
    },
    {
      id: 4230,
      seq: 121,
      raw_text: "前端开发中如何解决跨域请求问题？常见的跨域解决方案有哪些？",
    },
  ]);
  const { window, scrolled } = await mount(post, "?mention=4229");

  const card = window.document.querySelector(
    '.mention-card[data-mention-id="4229"]',
  );
  const segment = segmentByText(window, "测试和调试");
  assert.ok(card.classList.contains("is-active"));
  assert.ok(segment.classList.contains("clean-linked"));
  assert.ok(segment.classList.contains("is-active"));
  assert.equal(segment.dataset.mentionId, "4229");
  assert.ok(
    scrolled.some(
      (item) => item.element === segment && item.options.behavior === "auto",
    ),
  );
  assert.equal(segmentByText(window, "跨域请求问题").dataset.mentionId, "4230");
});

test("顺序对齐避免通用句式把提及错绑到相邻问题", async () => {
  const post = buildPost(
    "- 大文件上传了解多少\n- 站点一键换肤的实现方式有哪些?\n",
    [
      { id: 1, seq: 1, raw_text: "大文件上传的实现方式有哪些？" },
      { id: 2, seq: 2, raw_text: "站点一键换肤的实现方式有哪些？" },
    ],
  );
  const { window } = await mount(post);

  assert.equal(
    segmentByText(window, "大文件上传了解多少").dataset.mentionId,
    "1",
  );
  assert.equal(
    segmentByText(window, "站点一键换肤的实现方式有哪些?").dataset.mentionId,
    "2",
  );
});

test("同一句话拆出的多张卡共用原文段落且都能定位原文", async () => {
  const post = buildPost("- 自我介绍\n- 项目亮点\n", [
    {
      id: 11,
      seq: 1,
      raw_text: "请做一下自我介绍。",
      kp_id: 101,
      kp_front: "自我介绍",
    },
    {
      id: 12,
      seq: 1,
      raw_text: "请做一下自我介绍。",
      kp_id: 102,
      kp_front: "自我介绍（拆卡）",
    },
  ]);
  const { window, scrolled } = await mount(post, "?mention=12");

  const segment = segmentByText(window, "自我介绍");
  const linked = window.document.querySelectorAll(".clean-linked");
  assert.equal(linked.length, 1);
  assert.ok(segment.classList.contains("is-active"));
  for (const id of [11, 12]) {
    const card = window.document.querySelector(
      `.mention-card[data-mention-id="${id}"]`,
    );
    assert.ok(card);
    assert.equal(
      card.querySelector(".mention-locate").hidden,
      false,
      "定位原文按钮应显示",
    );
  }
  assert.ok(scrolled.some((item) => item.element === segment));
});

test("abandoned RSS 面经提供忽略按钮且不显示删除按钮", async () => {
  const post = {
    ...buildPost("原文内容", []),
    ai_status: "abandoned",
    ai_attempts: 1,
    ai_error: "切分块数超过 50 块上限（当前 66 块）",
    is_manual: false,
  };
  const { window, calls } = await mount(post, "", {
    fetchJSON: async (url) => {
      if (url.endsWith("/ignore")) return { post_id: 1, ai_status: "ignored" };
      if (url.endsWith("/unignore")) {
        return { post_id: 1, ai_status: "abandoned" };
      }
      return post;
    },
  });

  assert.ok(window.document.getElementById("ai-retry"));
  assert.ok(window.document.getElementById("ai-ignore"));
  assert.equal(window.document.getElementById("ai-delete"), null);
  assert.match(
    window.document.querySelector(".ai-notice-title").textContent,
    /已失败 1 次/,
  );

  window.document.getElementById("ai-ignore").click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  assert.ok(
    calls.some((c) => c.url === "/api/posts/1/ignore" && c.method === "POST"),
  );
  assert.ok(
    window.document.getElementById("ai-notice").classList.contains("ignored"),
  );
  assert.match(
    window.document.querySelector(".ai-notice-title").textContent,
    /曾失败 1 次/,
  );
  assert.ok(window.document.getElementById("ai-unignore"));

  window.document.getElementById("ai-unignore").click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  assert.ok(
    calls.some((c) => c.url === "/api/posts/1/unignore" && c.method === "POST"),
  );
  assert.ok(
    !window.document.getElementById("ai-notice").classList.contains("ignored"),
  );
});

test("手动导入面经显示删除按钮且取消确认不发请求", async () => {
  const post = {
    ...buildPost("原文内容", []),
    ai_status: "abandoned",
    ai_attempts: 1,
    ai_error: "失败原因",
    is_manual: true,
  };
  const { window, calls } = await mount(post, "", {
    confirm: () => false,
  });

  const delBtn = window.document.getElementById("ai-delete");
  assert.ok(delBtn);
  delBtn.click();
  await new Promise((resolve) => setTimeout(resolve, 30));
  assert.equal(calls.filter((c) => c.method === "DELETE").length, 0);
});
