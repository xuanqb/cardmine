import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const html = readFileSync(new URL("../review.html", import.meta.url), "utf8");
const relationsSource = readFileSync(
  new URL("../review_relations.js", import.meta.url),
  "utf8",
);
const source = readFileSync(new URL("../review.js", import.meta.url), "utf8");

async function flush() {
  await new Promise((resolve) => setTimeout(resolve, 0));
  await new Promise((resolve) => setTimeout(resolve, 0));
}

function setup(items) {
  const dom = new JSDOM(html, {
    url: "http://localhost/review",
    runScripts: "outside-only",
  });
  const posts = [];
  dom.window.cm = {
    fetchJSON: async (reqUrl, options) => {
      if (reqUrl === "/api/modules") return [];
      if (reqUrl.startsWith("/api/review/actions")) {
        return { total: 0, items: [] };
      }
      if (reqUrl.startsWith("/api/dup-candidates?")) {
        return { total: items.length, items };
      }
      if (reqUrl === "/api/dup-candidates/batch") {
        posts.push(JSON.parse(options.body));
        return {
          resolved: JSON.parse(options.body).ids,
          errors: [],
          deleted_notes: [],
          note_delete_errors: [],
        };
      }
      throw new Error(`unexpected fetch: ${reqUrl}`);
    },
    debounce: (fn) => fn,
    formatTime: (v) => v,
    statusMeta: (s) => ({ label: s, className: s }),
  };
  dom.window.eval(relationsSource);
  dom.window.eval(source);
  return { dom, posts };
}

test("按状态自动默认保留侧，并支持手动覆盖与批量按条提交 keep_sides", async () => {
  const items = [
    {
      id: 1,
      status: "pending",
      left_kp_id: 11,
      right_kp_id: 12,
      left_status: "draft",
      right_status: "ready",
      left_front: "L1",
      right_front: "R1",
      score: 0.9,
    },
    {
      id: 2,
      status: "pending",
      left_kp_id: 21,
      right_kp_id: 22,
      left_status: "ready",
      right_status: "draft",
      left_front: "L2",
      right_front: "R2",
      score: 0.9,
    },
    {
      id: 3,
      status: "pending",
      left_kp_id: 31,
      right_kp_id: 32,
      left_status: "ready",
      right_status: "ready",
      left_front: "L3",
      right_front: "R3",
      score: 0.9,
    },
  ];
  const { dom, posts } = setup(items);
  await flush();

  const cards = [...dom.window.document.querySelectorAll(".candidate")];
  assert.equal(cards.length, 3);

  const activeText = (card) => {
    const row = [...card.querySelectorAll(".keep-side")].find(
      (r) => r.querySelector("span")?.textContent === "合并后保留",
    );
    return row?.querySelector("button.active")?.textContent;
  };
  const compareLabels = (card) =>
    [...card.querySelectorAll(".compare-label")].map((el) => el.textContent);

  assert.equal(activeText(cards[0]), "右侧");
  assert.deepEqual(compareLabels(cards[0]), [
    "左侧 · 合并后删除",
    "右侧 · 保留",
  ]);
  assert.equal(activeText(cards[1]), "左侧");
  assert.equal(activeText(cards[2]), "左侧");

  // 手动将第 3 条改为右侧
  cards[2].querySelector('.keep-side button[data-side="right"]').click();
  assert.equal(activeText(cards[2]), "右侧");

  // 勾选全部并批量合并，验证按条提交 keep_sides
  dom.window.document.getElementById("select-all").click();
  dom.window.document.getElementById("batch-merge").click();
  await flush();

  assert.equal(posts.length, 1);
  assert.deepEqual(posts[0], {
    ids: [1, 2, 3],
    action: "merge",
    keep_sides: { 1: "right", 2: "left", 3: "right" },
  });
});
