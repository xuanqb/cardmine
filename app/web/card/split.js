import { cardId, showToast, state } from "./state.js";

const splitOpen = document.getElementById("split-open");
const splitModal = document.getElementById("split-modal");
const splitRows = document.getElementById("split-rows");
const splitError = document.getElementById("split-error");
const splitAdd = document.getElementById("split-add");
const splitCancel = document.getElementById("split-cancel");
const splitConfirm = document.getElementById("split-confirm");

function splitRowCount() {
  return splitRows.querySelectorAll(".split-row").length;
}

function renumberSplitRows() {
  const rows = [...splitRows.querySelectorAll(".split-row")];
  rows.forEach((row, idx) => {
    row.querySelector(".split-row-index").textContent = `第 ${idx + 1} 张`;
    const radio = row.querySelector('input[type="radio"]');
    radio.value = String(idx);
  });
}

function showSplitError(message) {
  splitError.textContent = message;
  splitError.hidden = false;
}

function addSplitRow(front = "", back = "") {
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
    row.remove();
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
  splitRows.append(row);
  renumberSplitRows();
  return row;
}

export function isSplitOpen() {
  return !splitModal.hidden;
}

export function closeSplit() {
  splitModal.hidden = true;
}

export function initSplitModal({ getBack, markClean }) {
  function openSplit() {
    splitError.hidden = true;
    splitRows.replaceChildren();
    addSplitRow(state.card.front_md, getBack());
    addSplitRow("", "");
    const firstRadio = splitRows.querySelector('input[type="radio"]');
    if (firstRadio) firstRadio.checked = true;
    splitModal.hidden = false;
    const firstFront = splitRows.querySelector(".split-front");
    if (firstFront) firstFront.focus();
  }

  async function submitSplit() {
    const rows = [...splitRows.querySelectorAll(".split-row")];
    const items = rows.map((row) => ({
      front_md: row.querySelector(".split-front").value.trim(),
      back_md: row.querySelector(".split-back").value,
    }));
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
    const bindIndex = rows.findIndex(
      (row) => row.querySelector('input[type="radio"]').checked,
    );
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
  splitCancel.addEventListener("click", closeSplit);
  splitConfirm.addEventListener("click", submitSplit);
  splitModal.addEventListener("click", (event) => {
    if (event.target === splitModal) closeSplit();
  });
}
