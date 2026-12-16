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

async function mount(post, query = "") {
  const dom = new JSDOM(
    `<!doctype html><html><body>
      <div id="toast" hidden></div>
      <h2 id="post-title"></h2>
      <p id="post-meta"></p>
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
  window.Element.prototype.scrollIntoView = function scrollIntoView(options) {
    scrolled.push({ element: this, options });
  };
  window.matchMedia = () => ({ matches: true });
  window.cm = {
    fetchJSON: async () => post,
    formatTime: () => "刚刚",
  };
  window.eval(markdownSource);
  window.eval(postSource);
  await new Promise((resolve) => setTimeout(resolve, 60));
  return { window, scrolled };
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
