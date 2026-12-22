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
const FILTER_KEY = "cardmine.review.filters";

async function flush() {
  await new Promise((resolve) => setTimeout(resolve, 0));
  await new Promise((resolve) => setTimeout(resolve, 0));
}

function setup({ url, local = null, session = null, responses = {} }) {
  const dom = new JSDOM(html, { url, runScripts: "outside-only" });
  if (local !== null) {
    dom.window.localStorage.setItem(FILTER_KEY, JSON.stringify(local));
  }
  if (session !== null) {
    dom.window.sessionStorage.setItem(FILTER_KEY, JSON.stringify(session));
  }
  const calls = [];
  dom.window.cm = {
    fetchJSON: async (reqUrl) => {
      calls.push(reqUrl);
      if (reqUrl === "/api/modules") {
        return responses.modules || [{ id: 2, name: "后端" }];
      }
      if (reqUrl.startsWith("/api/review/actions")) {
        return { total: 0, items: [] };
      }
      if (reqUrl.startsWith("/api/dup-candidates")) {
        if (typeof responses.candidates === "function") {
          return responses.candidates(reqUrl);
        }
        return {
          total: 25,
          items: [
            { id: 1, status: "ignored", left_front: "L", right_front: "R" },
          ],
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
  return { dom, calls };
}

test("裸链接进入 /review 时从 localStorage 恢复条件，忽略 sessionStorage", async () => {
  const { dom, calls } = setup({
    url: "http://localhost/review",
    local: { status: "all", q: "锁", groupId: 2, page: 3 },
    session: { status: "ignored", q: "旧", groupId: 9, page: 5 },
  });
  await flush();

  const candidateCall = calls.find((u) => u.startsWith("/api/dup-candidates"));
  const params = new URL(candidateCall, "http://localhost").searchParams;
  assert.equal(params.get("status"), "all");
  assert.equal(params.get("q"), "锁");
  assert.equal(params.get("group_id"), "2");
  assert.equal(params.get("page"), "3");
  assert.equal(dom.window.document.getElementById("search").value, "锁");
  assert.equal(
    dom.window.document.getElementById("status-filter").value,
    "all",
  );
  assert.equal(dom.window.document.getElementById("group-filter").value, "2");
});

test("显式带 query 进入时不覆盖 localStorage", async () => {
  const saved = { status: "all", q: "锁", groupId: 2, page: 3 };
  const { dom, calls } = setup({
    url: "http://localhost/review?status=pending",
    local: saved,
  });
  await flush();

  const candidateCall = calls.find((u) => u.startsWith("/api/dup-candidates"));
  const params = new URL(candidateCall, "http://localhost").searchParams;
  assert.equal(params.get("status"), "pending");
  assert.equal(params.get("q"), null);
  assert.equal(params.get("group_id"), null);
  assert.equal(params.get("page"), "1");
  assert.deepEqual(
    JSON.parse(dom.window.localStorage.getItem(FILTER_KEY)),
    saved,
  );
});

test("用户主动改动筛选或翻页时写入 localStorage，仅含四项字段", async () => {
  const { dom } = setup({
    url: "http://localhost/review?status=pending",
    local: { status: "all", q: "旧词", groupId: 2, page: 3 },
  });
  await flush();

  const statusSelect = dom.window.document.getElementById("status-filter");
  statusSelect.value = "ignored";
  statusSelect.dispatchEvent(new dom.window.Event("change"));
  await flush();

  assert.deepEqual(JSON.parse(dom.window.localStorage.getItem(FILTER_KEY)), {
    status: "ignored",
    q: "",
    groupId: null,
    page: 1,
  });

  const search = dom.window.document.getElementById("search");
  search.value = " 事务 ";
  search.dispatchEvent(new dom.window.Event("input"));
  await flush();

  assert.deepEqual(JSON.parse(dom.window.localStorage.getItem(FILTER_KEY)), {
    status: "ignored",
    q: "事务",
    groupId: null,
    page: 1,
  });

  dom.window.document.getElementById("next").click();
  await flush();

  assert.deepEqual(JSON.parse(dom.window.localStorage.getItem(FILTER_KEY)), {
    status: "ignored",
    q: "事务",
    groupId: null,
    page: 2,
  });
});

test("空页自动回退第 1 页时不覆盖 localStorage", async () => {
  const saved = { status: "all", q: "锁", groupId: 2, page: 3 };
  const { dom, calls } = setup({
    url: "http://localhost/review",
    local: saved,
    responses: {
      candidates: (reqUrl) => {
        const page = new URL(reqUrl, "http://localhost").searchParams.get(
          "page",
        );
        return page === "3"
          ? { total: 5, items: [] }
          : {
              total: 5,
              items: [
                { id: 1, status: "all", left_front: "L", right_front: "R" },
              ],
            };
      },
    },
  });
  await flush();

  const candidateCalls = calls.filter((u) =>
    u.startsWith("/api/dup-candidates"),
  );
  assert.equal(candidateCalls.length, 2);
  assert.equal(
    new URL(candidateCalls[1], "http://localhost").searchParams.get("page"),
    "1",
  );
  assert.deepEqual(
    JSON.parse(dom.window.localStorage.getItem(FILTER_KEY)),
    saved,
  );
});
