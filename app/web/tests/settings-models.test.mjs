import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { JSDOM } from "jsdom";

const html = readFileSync(new URL("../index.html", import.meta.url), "utf8");
const scriptCode = readFileSync(
  new URL("../settings_models.js", import.meta.url),
  "utf8",
);

async function flush(times = 6) {
  for (let i = 0; i < times; i += 1) {
    await new Promise((resolve) => setTimeout(resolve, 0));
  }
}

async function mount({ initialSettings, fetchModelsResult, onSave, cache } = {}) {
  const dom = new JSDOM(html, {
    url: "http://127.0.0.1:8080/settings",
    runScripts: "dangerously",
  });
  const { window } = dom;
  const form = window.document.getElementById("settings-form");
  form.elements.namedItem("ai_base_url").value =
    initialSettings?.ai_base_url || "https://api.example.com/v1";
  form.elements.namedItem("ai_answer_base_url").value =
    initialSettings?.ai_answer_base_url || "";
  form.elements.namedItem("ai_answer_model").value =
    initialSettings?.ai_answer_model || "gpt-4o";
  form.elements.namedItem("ai_answer_reasoning_effort").value =
    initialSettings?.ai_answer_reasoning_effort || "";

  if (cache) {
    for (const [key, value] of Object.entries(cache)) {
      window.sessionStorage.setItem(key, JSON.stringify(value));
    }
  }

  const savedPayloads = [];
  const toasts = [];
  window.showToast = (text, isError) => toasts.push({ text, isError: Boolean(isError) });
  window.cm = {
    bindModalDismiss(backdrop, close) {
      window.document.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !backdrop.hidden) close();
      });
    },
    async fetchJSON(url, options = {}) {
      if (url === "/api/settings" && (!options.method || options.method === "GET")) {
        return initialSettings || { ai_answer_models: [] };
      }
      if (url === "/api/settings" && options.method === "PUT") {
        const body = JSON.parse(options.body);
        savedPayloads.push(body);
        onSave?.(body);
        return { ai_answer_models: body.ai_answer_models };
      }
      if (url === "/api/ai/models" && options.method === "POST") {
        return fetchModelsResult;
      }
      throw new Error(`unexpected fetchJSON: ${url}`);
    },
  };

  window.eval(scriptCode);
  await flush();
  return { window, form, savedPayloads, toasts };
}

test("modal edits draft copy, cancel discards, apply marks dirty, and save clears dirty", async () => {
  const { window, form, savedPayloads } = await mount({
    initialSettings: {
      ai_base_url: "https://api.example.com/v1",
      ai_answer_model: "gpt-4o",
      ai_answer_models: [
        {
          id: "r1",
          model: "deepseek-reasoner",
          label: "R1 推理",
          reasoning_effort: "high",
          enabled: true,
        },
        {
          id: "plain",
          model: "claude-3-7",
          label: "",
          reasoning_effort: "",
          enabled: true,
        },
      ],
    },
    cache: {
      "cardmine.aiModelsCache.https://api.example.com/v1": {
        models: [
          { id: "deepseek-reasoner", owned_by: "deepseek" },
          { id: "claude-3-7", owned_by: "anthropic" },
          { id: "o3-mini", owned_by: "openai" },
        ],
        fetchedAt: "2026-12-26T13:00:00.000Z",
      },
    },
  });

  const doc = window.document;
  const dirtyBadge = doc.getElementById("ai-models-dirty");
  const modal = doc.getElementById("ai-models-modal");
  assert.equal(dirtyBadge.hidden, true);
  assert.equal(modal.hidden, true);

  // 打开弹窗加载缓存，取消不污染草稿
  doc.getElementById("ai-models-manage").click();
  assert.equal(modal.hidden, false);
  const checkboxes = [...doc.querySelectorAll(".ai-model-candidate input[type='checkbox']")];
  assert.equal(checkboxes.length, 3);
  checkboxes[2].checked = true;
  checkboxes[2].dispatchEvent(new window.Event("change"));
  doc.getElementById("ai-models-modal-cancel").click();
  assert.equal(modal.hidden, true);
  assert.equal(dirtyBadge.hidden, true);
  assert.equal(doc.querySelectorAll(".ai-model-row").length, 2);

  // 重新打开：取消勾选有自定义字段的项应置为停用；取消勾选无自定义字段的项应移除
  doc.getElementById("ai-models-manage").click();
  const cbs2 = [...doc.querySelectorAll(".ai-model-candidate input[type='checkbox']")];
  cbs2[0].checked = false;
  cbs2[0].dispatchEvent(new window.Event("change"));
  cbs2[1].checked = false;
  cbs2[1].dispatchEvent(new window.Event("change"));
  cbs2[2].checked = true;
  cbs2[2].dispatchEvent(new window.Event("change"));
  doc.getElementById("ai-models-modal-apply").click();

  assert.equal(dirtyBadge.hidden, false);
  const rows = [...doc.querySelectorAll(".ai-model-row")];
  assert.equal(rows.length, 2);
  assert.equal(rows[0].querySelector(".ai-model-id").textContent, "deepseek-reasoner");
  assert.equal(rows[0].classList.contains("is-disabled"), true);
  assert.equal(rows[1].querySelector(".ai-model-id").textContent, "o3-mini");

  // 提交表单保存并清除未保存徽章
  form.dispatchEvent(new window.Event("submit", { cancelable: true }));
  await flush();
  assert.equal(savedPayloads.length, 1);
  assert.equal(savedPayloads[0].ai_answer_models[0].enabled, false);
  assert.equal(savedPayloads[0].ai_answer_models[1].model, "o3-mini");
  assert.equal(dirtyBadge.hidden, true);
});

test("preset row supports set default, reorder, and duplicate", async () => {
  const { window, form } = await mount({
    initialSettings: {
      ai_base_url: "https://api.example.com/v1",
      ai_answer_model: "gpt-4o",
      ai_answer_models: [
        { id: "m1", model: "model-a", label: "", reasoning_effort: "", enabled: true },
        { id: "m2", model: "model-b", label: "B", reasoning_effort: "high", enabled: true },
      ],
    },
  });

  const doc = window.document;
  // 下移第一项
  doc.querySelector('[aria-label="下移 model-a"]').click();
  let ids = [...doc.querySelectorAll(".ai-model-id")].map((el) => el.textContent);
  assert.deepEqual(ids, ["model-b", "model-a"]);

  // 复制第一项
  doc.querySelector('[aria-label="复制 model-b 以配置另一档思考强度"]').click();
  ids = [...doc.querySelectorAll(".ai-model-id")].map((el) => el.textContent);
  assert.deepEqual(ids, ["model-b", "model-b", "model-a"]);

  // 把 model-b 设为默认并同步回填表单字段
  doc.querySelector('[aria-label="把 model-b 设为默认答案模型"]').click();
  assert.equal(form.elements.namedItem("ai_answer_model").value, "model-b");
  assert.equal(form.elements.namedItem("ai_answer_reasoning_effort").value, "high");
  assert.equal(doc.getElementById("ai-models-dirty").hidden, false);
  assert.ok(doc.querySelector(".ai-model-badge.default"));
});
