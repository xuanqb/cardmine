import { cardId, showToast, state } from "./state.js";

const splitOpen = document.getElementById("split-open");
const splitModal = document.getElementById("split-modal");
const splitRows = document.getElementById("split-rows");
const splitAiNote = document.getElementById("split-ai-note");
const splitError = document.getElementById("split-error");
const splitAdd = document.getElementById("split-add");
const splitAi = document.getElementById("split-ai");
const splitCancel = document.getElementById("split-cancel");
const splitConfirm = document.getElementById("split-confirm");
const frontInput = document.getElementById("front-input");

const RELATION_LABELS = {
  EQUIVALENT: "等价",
  EXISTING_CONTAINS_NEW: "已有卡包含新题",
  NEW_CONTAINS_EXISTING: "新题包含已有卡",
};

let aiLoading = false;
let requestToken = 0;
let baselineSnapshot = "";

function splitRowCount() {
  return splitRows.querySelectorAll(".split-row").length;
}

function serializeRows() {
  return JSON.stringify(
    [...splitRows.querySelectorAll(".split-row")].map((row) => ({
      front_md: row.querySelector(".split-front").value,
      back_md: row.querySelector(".split-back").value,
      target: row.querySelector(".split-target-select")?.value || "",
    })),
  );
}

function showSplitError(message) {
  splitError.textContent = message;
  splitError.hidden = false;
}

function showAiNote(message, isWarn = false) {
  splitAiNote.textContent = message;
  splitAiNote.classList.toggle("warn", isWarn);
  splitAiNote.hidden = !message;
}

function syncAiButton() {
  const configured = state.card?.ai_configured !== false;
  splitAi.disabled = aiLoading || !configured;
  splitAi.textContent = aiLoading ? "AI 拆卡中…" : "AI 拆卡";
  splitAi.title = configured
    ? "调用 AI 按考点边界给出拆分建议，并匹配同组已有卡"
    : "请先在设置页配置 AI 模型";
}

function syncBindTargets() {
  const rows = [...splitRows.querySelectorAll(".split-row")];
  rows.forEach((row) => {
    const isBound = Boolean(row.querySelector('input[type="radio"]')?.checked);
    const select = row.querySelector(".split-target-select");
    const reason = row.querySelector(".split-match-reason");
    if (select) {
      select.disabled = isBound;
    }
    if (reason) {
      const base = reason.dataset.baseReason || "";
      reason.textContent = isBound ? "保留原卡时不并入其他卡" : base;
      reason.hidden = !reason.textContent;
    }
  });
}

function renumberSplitRows() {
  const rows = [...splitRows.querySelectorAll(".split-row")];
  rows.forEach((row, idx) => {
    row.querySelector(".split-row-index").textContent = `第 ${idx + 1} 张`;
    const radio = row.querySelector('input[type="radio"]');
    radio.value = String(idx);
  });
  syncBindTargets();
}

function formatCandidateLabel(cand) {
  const tags = [];
  if (cand.source === "exact") tags.push("精确匹配");
  else if (cand.source === "alias_exact") tags.push("别名精确");
  else tags.push(`${Math.round((cand.score || 0) * 100)}%`);
  if (cand.relation && RELATION_LABELS[cand.relation]) {
    tags.push(RELATION_LABELS[cand.relation]);
  }
  if (cand.has_anki_note) tags.push("已推 Anki");
  if (cand.archived) tags.push("已归档");
  return `并入 #${cand.kp_id}：${cand.front_md}（${tags.join(" · ")}）`;
}

function addSplitRow(front = "", back = "", options = {}) {
  const row = document.createElement("div");
  row.className = "split-row";

  const head = document.createElement("div");
  head.className = "split-row-head";

  const index = document.createElement("span");
  index.className = "split-row-index";

  const keep = document.createElement("label");
  keep.className = "split-keep";
  const radio = document.createElement("input");
  radio.type = "radio";
  radio.name = "split-bind";
  radio.value = String(splitRowCount());
  radio.addEventListener("change", syncBindTargets);
  keep.append(radio, document.createTextNode("保留原卡"));

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "ghost split-row-remove";
  remove.textContent = "删除";
  remove.addEventListener("click", () => {
    if (splitRowCount() <= 2) {
      showSplitError("至少要保留两张子卡");
      return;
    }
    const wasChecked = radio.checked;
    row.remove();
    if (wasChecked) {
      const firstRadio = splitRows.querySelector('input[type="radio"]');
      if (firstRadio) firstRadio.checked = true;
    }
    renumberSplitRows();
  });

  head.append(index, keep, remove);

  const frontEl = document.createElement("input");
  frontEl.type = "text";
  frontEl.className = "split-front";
  frontEl.placeholder = "子考点正面，例如：线程池的工作流程是什么？";
  frontEl.value = front;

  const backEl = document.createElement("textarea");
  backEl.className = "split-back";
  backEl.rows = 2;
  backEl.placeholder = "背面（可留空，拆完是草稿）";
  backEl.value = back;

  row.append(head, frontEl, backEl);

  const candidates = Array.isArray(options.candidates)
    ? options.candidates
    : [];
  if (candidates.length > 0) {
    const matchBox = document.createElement("div");
    matchBox.className = "split-match";

    const matchLabel = document.createElement("span");
    matchLabel.className = "split-match-label";
    matchLabel.textContent = "已有卡";

    const select = document.createElement("select");
    select.className = "split-target-select";
    select.append(new Option("新建草稿卡", ""));
    for (const cand of candidates) {
      select.append(new Option(formatCandidateLabel(cand), String(cand.kp_id)));
    }
    if (options.recommended_target_id) {
      select.value = String(options.recommended_target_id);
    }

    matchBox.append(matchLabel, select);
    row.append(matchBox);

    const reasonText = (options.match_reason || "").trim();
    const reasonEl = document.createElement("p");
    reasonEl.className = "split-match-reason";
    reasonEl.dataset.baseReason = reasonText;
    reasonEl.textContent = reasonText;
    reasonEl.hidden = !reasonText;
    row.append(reasonEl);
  }

  splitRows.append(row);
  renumberSplitRows();
  return row;
}

export function closeSplit() {
  requestToken += 1;
  aiLoading = false;
  syncAiButton();
  splitModal.hidden = true;
}

export function initSplitModal({ getBack, markClean }) {
  function openSplit() {
    requestToken += 1;
    aiLoading = false;
    splitError.hidden = true;
    showAiNote("");
    splitRows.replaceChildren();
    const currentFront =
      (frontInput?.value || "").trim() || state.card.front_md;
    addSplitRow(currentFront, getBack());
    addSplitRow("", "");
    const firstRadio = splitRows.querySelector('input[type="radio"]');
    if (firstRadio) firstRadio.checked = true;
    syncBindTargets();
    baselineSnapshot = serializeRows();
    syncAiButton();
    splitModal.hidden = false;
    const firstFront = splitRows.querySelector(".split-front");
    if (firstFront) firstFront.focus();
  }

  async function runAiSplit() {
    if (aiLoading || state.card?.ai_configured === false) return;
    if (serializeRows() !== baselineSnapshot) {
      const ok = window.confirm("AI 拆卡会覆盖当前行内容，确定继续？");
      if (!ok) return;
    }

    const token = ++requestToken;
    aiLoading = true;
    splitError.hidden = true;
    showAiNote("正在调用 AI 分析考点并匹配同组已有卡…");
    splitConfirm.disabled = true;
    syncAiButton();

    try {
      const currentFront =
        (frontInput?.value || "").trim() || state.card.front_md;
      const result = await window.cm.fetchJSON(
        `/api/cards/${cardId}/split/suggest`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ front_md: currentFront, back_md: getBack() }),
        },
      );
      if (token !== requestToken) return;

      const suggested = Array.isArray(result.items) ? result.items : [];
      if (!result.needs_split || suggested.length < 2) {
        const msg = result.reason
          ? `AI 认为这张卡已是单一考点，无需拆分：${result.reason}`
          : "AI 认为这张卡已是单一考点，无需拆分。";
        showAiNote(msg, true);
        return;
      }

      splitRows.replaceChildren();
      for (const item of suggested) {
        addSplitRow(item.front_md || "", item.back_md || "", {
          candidates: item.candidates || [],
          recommended_target_id: item.recommended_target_id || null,
          match_relation: item.match_relation || null,
          match_reason: item.match_reason || "",
        });
      }

      const radios = [...splitRows.querySelectorAll('input[type="radio"]')];
      const defaultBind = Math.max(
        0,
        suggested.findIndex((item) => !item.recommended_target_id),
      );
      if (radios[defaultBind]) radios[defaultBind].checked = true;
      syncBindTargets();
      baselineSnapshot = serializeRows();

      const parts = [
        result.reason
          ? `AI 建议：${result.reason}`
          : `已生成 ${suggested.length} 条建议`,
      ];
      if (result.vector_error) {
        parts.push(
          `（向量召回不可用，已仅做精确匹配：${result.vector_error}）`,
        );
      }
      showAiNote(parts.join(" "), Boolean(result.vector_error));
    } catch (error) {
      if (token !== requestToken) return;
      showAiNote("");
      showSplitError(error.message || "AI 拆卡失败");
    } finally {
      if (token === requestToken) {
        aiLoading = false;
        splitConfirm.disabled = false;
        syncAiButton();
      }
    }
  }

  async function submitSplit() {
    const rows = [...splitRows.querySelectorAll(".split-row")];
    const bindIndex = rows.findIndex(
      (row) => row.querySelector('input[type="radio"]').checked,
    );
    const items = rows.map((row, idx) => {
      const entry = {
        front_md: row.querySelector(".split-front").value.trim(),
        back_md: row.querySelector(".split-back").value,
      };
      const select = row.querySelector(".split-target-select");
      if (idx !== bindIndex && select && select.value) {
        entry.target_kp_id = Number(select.value);
      }
      return entry;
    });
    if (items.length < 2) {
      showSplitError("至少拆成两张卡");
      return;
    }
    if (items.some((item) => !item.front_md)) {
      showSplitError("每张子卡都要填写正面");
      return;
    }
    const norms = items.map((item) =>
      item.front_md.replace(/\s+/g, "").toLowerCase(),
    );
    if (new Set(norms).size !== norms.length) {
      showSplitError("子卡正面不能重复");
      return;
    }
    if (bindIndex < 0) {
      showSplitError("请选择保留原卡的那一行");
      return;
    }

    splitError.hidden = true;
    splitConfirm.disabled = true;
    try {
      const result = await window.cm.fetchJSON(`/api/cards/${cardId}/split`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ items, bind_index: bindIndex }),
      });
      closeSplit();
      const parts = [`已拆成 ${items.length} 张`];
      if ((result.created_ids || []).length) {
        parts.push(`新建 ${result.created_ids.length} 张草稿`);
      }
      if ((result.merged_into || []).length) {
        parts.push(`并入 ${result.merged_into.length} 张已有卡`);
      }
      showToast(parts.join("，"));
      markClean();
      window.setTimeout(() => window.location.reload(), 600);
    } catch (error) {
      showSplitError(error.message || "拆卡失败");
    } finally {
      splitConfirm.disabled = false;
    }
  }

  splitOpen.addEventListener("click", openSplit);
  splitAdd.addEventListener("click", () => {
    if (splitRowCount() >= 10) {
      showSplitError("最多拆成 10 张");
      return;
    }
    const row = addSplitRow("", "");
    row.querySelector(".split-front").focus();
  });
  splitAi.addEventListener("click", runAiSplit);
  splitCancel.addEventListener("click", closeSplit);
  splitConfirm.addEventListener("click", submitSplit);
  window.cm.bindModalDismiss(splitModal, closeSplit);
}
