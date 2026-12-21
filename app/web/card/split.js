import { cardId, showToast, state } from "./state.js";

const splitOpen = document.getElementById("split-open");
const splitModal = document.getElementById("split-modal");
const splitRows = document.getElementById("split-rows");
const splitAiNote = document.getElementById("split-ai-note");
const splitSummary = document.getElementById("split-summary");
const splitRefineBox = document.getElementById("split-refine-box");
const splitChatLog = document.getElementById("split-chat-log");
const splitRefineInput = document.getElementById("split-refine-input");
const splitRefineSend = document.getElementById("split-refine-send");
const splitError = document.getElementById("split-error");
const splitAdd = document.getElementById("split-add");
const splitAi = document.getElementById("split-ai");
const splitRematch = document.getElementById("split-rematch");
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
let splitHistory = [];

function splitRowCount() {
  return splitRows.querySelectorAll(".split-row").length;
}

function readRowItems() {
  return [...splitRows.querySelectorAll(".split-row")].map((row) => ({
    front_md: row.querySelector(".split-front").value,
    back_md: row.querySelector(".split-back").value,
    target: row.querySelector(".split-target-select")?.value || "",
  }));
}

function serializeRows() {
  return JSON.stringify(readRowItems());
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

function renderChatLog() {
  splitChatLog.replaceChildren();
  splitChatLog.hidden = splitHistory.length === 0;
  for (const entry of splitHistory) {
    const li = document.createElement("li");
    li.className = `split-chat-item ${entry.role}`;
    const role = document.createElement("span");
    role.className = "split-chat-role";
    role.textContent = entry.role === "user" ? "你" : "AI";
    const text = document.createElement("span");
    text.textContent = entry.content;
    li.append(role, text);
    splitChatLog.append(li);
  }
  splitChatLog.scrollTop = splitChatLog.scrollHeight;
}

function syncAiControls() {
  const configured = state.card?.ai_configured !== false;
  splitAi.disabled = aiLoading || !configured;
  splitAi.textContent = aiLoading ? "处理中…" : "AI 拆卡";
  splitAi.title = configured
    ? "调用 AI 按考点边界给出拆分建议，并匹配同组已有卡"
    : "请先在设置页配置 AI 模型";
  splitRefineBox.hidden = !configured;
  splitRefineInput.disabled = aiLoading || !configured;
  splitRefineSend.disabled = aiLoading || !configured;
  splitRematch.disabled = aiLoading || splitRowCount() === 0;
  splitConfirm.disabled = aiLoading;
}

function syncBindTargets() {
  const rows = [...splitRows.querySelectorAll(".split-row")];
  let boundIndex = -1;
  let mergeCount = 0;
  let createCount = 0;

  rows.forEach((row, idx) => {
    const isBound = Boolean(row.querySelector('input[type="radio"]')?.checked);
    const select = row.querySelector(".split-target-select");
    const reason = row.querySelector(".split-match-reason");
    const statePill = row.querySelector(".split-state-pill");
    const exactId = row.dataset.exactKpId;
    const isConflict = isBound && Boolean(exactId);
    const selectedTarget = !isBound && select ? select.value : "";

    row.classList.toggle("is-bound", isBound && !isConflict);
    row.classList.toggle("is-merge", Boolean(selectedTarget));
    row.classList.toggle("is-conflict", isConflict);

    if (isBound) {
      boundIndex = idx;
    } else if (selectedTarget) {
      mergeCount += 1;
    } else {
      createCount += 1;
    }

    if (select) {
      select.disabled = isBound;
    }
    if (statePill) {
      if (isConflict) {
        statePill.textContent = `与 #${exactId} 重复`;
      } else if (isBound) {
        statePill.textContent = "沿用原卡";
      } else if (selectedTarget) {
        statePill.textContent = `并入 #${selectedTarget}`;
      } else {
        statePill.textContent = "新建草稿";
      }
    }
    if (reason) {
      const base = reason.dataset.baseReason || "";
      if (isConflict) {
        reason.textContent = `这一行与已有卡 #${exactId} 问法重复，提交时会自动改选其他行或提示更换`;
      } else {
        reason.textContent = isBound ? "" : base;
      }
      reason.hidden = !reason.textContent;
    }
  });

  if (splitSummary) {
    const parts = [`共 ${rows.length} 张`];
    if (boundIndex >= 0) parts.push(`保留 #${boundIndex + 1}`);
    if (createCount > 0) parts.push(`新建 ${createCount}`);
    if (mergeCount > 0) parts.push(`并入 ${mergeCount}`);
    splitSummary.textContent = parts.join(" · ");
  }
}

function renumberSplitRows() {
  const rows = [...splitRows.querySelectorAll(".split-row")];
  rows.forEach((row, idx) => {
    row.querySelector(".split-row-index").textContent = `#${idx + 1}`;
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

function renderRowMatch(row, options = {}) {
  row.querySelector(".split-match-area")?.remove();
  delete row.dataset.exactKpId;
  delete row.dataset.recommendedTargetId;

  const candidates = Array.isArray(options.candidates)
    ? options.candidates
    : [];
  const exactCand = candidates.find((cand) => cand.source === "exact");
  if (exactCand) row.dataset.exactKpId = String(exactCand.kp_id);
  if (options.recommended_target_id) {
    row.dataset.recommendedTargetId = String(options.recommended_target_id);
  }
  if (candidates.length === 0) return;

  const matchArea = document.createElement("div");
  matchArea.className = "split-match-area";

  const matchBox = document.createElement("div");
  matchBox.className = "split-match";

  const matchLabel = document.createElement("span");
  matchLabel.className = "split-match-label";
  matchLabel.textContent = "命中已有卡";

  const select = document.createElement("select");
  select.className = "split-target-select";
  select.append(new Option("新建草稿卡", ""));
  for (const cand of candidates) {
    select.append(new Option(formatCandidateLabel(cand), String(cand.kp_id)));
  }
  const preferred = options.selected_target_id || options.recommended_target_id;
  if (
    preferred &&
    candidates.some((cand) => String(cand.kp_id) === String(preferred))
  ) {
    select.value = String(preferred);
  }
  select.addEventListener("change", syncBindTargets);

  matchBox.append(matchLabel, select);
  matchArea.append(matchBox);

  const reasonText = (options.match_reason || "").trim();
  const reasonEl = document.createElement("p");
  reasonEl.className = "split-match-reason";
  reasonEl.dataset.baseReason = reasonText;
  reasonEl.textContent = reasonText;
  reasonEl.hidden = !reasonText;
  matchArea.append(reasonEl);

  row.append(matchArea);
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

  const statePill = document.createElement("span");
  statePill.className = "split-state-pill";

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

  head.append(index, keep, statePill, remove);

  const frontEl = document.createElement("input");
  frontEl.type = "text";
  frontEl.className = "split-front";
  frontEl.placeholder = "子考点正面，例如：线程池的工作流程是什么？";
  frontEl.value = front;
  frontEl.addEventListener("input", () => {
    delete row.dataset.exactKpId;
    delete row.dataset.recommendedTargetId;
  });

  const backEl = document.createElement("textarea");
  backEl.className = "split-back";
  backEl.rows = 2;
  backEl.placeholder = "背面（可留空，拆完是草稿）";
  backEl.value = back;

  row.append(head, frontEl, backEl);
  renderRowMatch(row, options);

  splitRows.append(row);
  renumberSplitRows();
  return row;
}

function applySuggestedRows(suggested) {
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
}

export function closeSplit() {
  requestToken += 1;
  aiLoading = false;
  splitHistory = [];
  renderChatLog();
  syncAiControls();
  splitModal.hidden = true;
}

export function initSplitModal({ getBack, markClean }) {
  function openSplit() {
    requestToken += 1;
    aiLoading = false;
    splitHistory = [];
    renderChatLog();
    splitRefineInput.value = "";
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
    syncAiControls();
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
    syncAiControls();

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

      applySuggestedRows(suggested);
      splitHistory = [
        {
          role: "assistant",
          content: result.reason || `已拆为 ${suggested.length} 条`,
        },
      ];
      renderChatLog();

      if (result.vector_error) {
        showAiNote(
          `向量召回不可用，已仅做精确匹配：${result.vector_error}`,
          true,
        );
      } else {
        showAiNote("");
      }
      splitRefineInput.focus();
    } catch (error) {
      if (token !== requestToken) return;
      showAiNote("");
      showSplitError(error.message || "AI 拆卡失败");
    } finally {
      if (token === requestToken) {
        aiLoading = false;
        syncAiControls();
      }
    }
  }

  async function runRefine() {
    if (aiLoading || state.card?.ai_configured === false) return;
    const instruction = splitRefineInput.value.trim();
    if (!instruction) {
      splitRefineInput.focus();
      return;
    }

    const token = ++requestToken;
    const currentItems = readRowItems().map((item) => ({
      front_md: item.front_md.trim(),
      back_md: item.back_md,
    }));
    aiLoading = true;
    splitError.hidden = true;
    showAiNote("正在按你的指令调整拆法并重匹配已有卡…");
    syncAiControls();

    try {
      const currentFront =
        (frontInput?.value || "").trim() || state.card.front_md;
      const result = await window.cm.fetchJSON(
        `/api/cards/${cardId}/split/refine`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            front_md: currentFront,
            back_md: getBack(),
            items: currentItems,
            history: splitHistory,
            instruction,
          }),
        },
      );
      if (token !== requestToken) return;

      const updated = Array.isArray(result.items) ? result.items : [];
      if (updated.length > 0) {
        applySuggestedRows(updated);
      }
      splitHistory.push(
        { role: "user", content: instruction },
        {
          role: "assistant",
          content: result.reason || `已更新为 ${updated.length} 条`,
        },
      );
      renderChatLog();
      splitRefineInput.value = "";

      if (updated.length < 2) {
        const msg = result.reason
          ? `当前只剩 1 条，无法直接拆卡（至少需要 2 张）：${result.reason}`
          : "当前只剩 1 条，无法直接拆卡（至少需要 2 张）。";
        showAiNote(msg, true);
      } else if (result.vector_error) {
        showAiNote(
          `向量召回不可用，已仅做精确匹配：${result.vector_error}`,
          true,
        );
      } else {
        showAiNote("");
      }
      splitRefineInput.focus();
    } catch (error) {
      if (token !== requestToken) return;
      showAiNote("");
      showSplitError(error.message || "AI 调整失败");
    } finally {
      if (token === requestToken) {
        aiLoading = false;
        syncAiControls();
      }
    }
  }

  async function runRematch() {
    if (aiLoading) return;
    const rows = [...splitRows.querySelectorAll(".split-row")];
    if (rows.length === 0) return;

    const currentItems = readRowItems();
    if (currentItems.every((item) => !item.front_md.trim())) {
      showSplitError("请先填写至少一条子卡正面再匹配");
      return;
    }

    const token = ++requestToken;
    aiLoading = true;
    splitError.hidden = true;
    showAiNote("正在按当前正面重新匹配同组已有卡…");
    syncAiControls();

    try {
      const result = await window.cm.fetchJSON(
        `/api/cards/${cardId}/split/match`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            items: currentItems.map((item) => ({
              front_md: item.front_md.trim(),
              back_md: item.back_md,
            })),
          }),
        },
      );
      if (token !== requestToken) return;

      const matched = Array.isArray(result.items) ? result.items : [];
      rows.forEach((row, idx) => {
        const item = matched[idx];
        if (!item) return;
        renderRowMatch(row, {
          candidates: item.candidates || [],
          recommended_target_id: item.recommended_target_id || null,
          selected_target_id: currentItems[idx].target || null,
          match_reason: item.match_reason || "",
        });
      });

      let switchedNote = "";
      const currentBind = rows.findIndex((row) =>
        Boolean(row.querySelector('input[type="radio"]')?.checked),
      );
      if (
        currentBind >= 0 &&
        (rows[currentBind].dataset.exactKpId ||
          rows[currentBind].dataset.recommendedTargetId)
      ) {
        const freeIdx = rows.findIndex(
          (row, idx) =>
            idx !== currentBind &&
            !row.dataset.exactKpId &&
            !row.dataset.recommendedTargetId &&
            !(row.querySelector(".split-target-select")?.value || ""),
        );
        if (freeIdx >= 0) {
          const nextRadio = rows[freeIdx].querySelector('input[type="radio"]');
          if (nextRadio) nextRadio.checked = true;
          switchedNote = `；已自动将「保留原卡」切到第 ${freeIdx + 1} 张`;
        }
      }
      syncBindTargets();

      const hitCount = matched.filter(
        (item) => (item.candidates || []).length > 0,
      ).length;
      const msg = result.vector_error
        ? `重匹配完成（${hitCount} 行有候选${switchedNote}；向量召回不可用：${result.vector_error}）`
        : `重匹配完成，${hitCount} 行找到已有卡候选${switchedNote}`;
      showAiNote(msg, Boolean(result.vector_error));
    } catch (error) {
      if (token !== requestToken) return;
      showAiNote("");
      showSplitError(error.message || "重匹配失败");
    } finally {
      if (token === requestToken) {
        aiLoading = false;
        syncAiControls();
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

    const buildPayload = (activeBind) => ({
      bind_index: activeBind,
      items: rows.map((row, idx) => {
        const entry = {
          front_md: row.querySelector(".split-front").value.trim(),
          back_md: row.querySelector(".split-back").value,
        };
        const select = row.querySelector(".split-target-select");
        if (idx !== activeBind && select && select.value) {
          entry.target_kp_id = Number(select.value);
        }
        return entry;
      }),
    });

    splitError.hidden = true;
    splitConfirm.disabled = true;
    try {
      const tried = new Set([bindIndex]);
      let activeBind = bindIndex;
      let autoSwitched = false;
      let result = null;

      while (true) {
        try {
          result = await window.cm.fetchJSON(`/api/cards/${cardId}/split`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(buildPayload(activeBind)),
          });
          break;
        } catch (error) {
          const msg = error.message || "";
          const match = msg.match(/保留原卡的问法已经有卡片\s*(\d+)/);
          if (!match) throw error;

          const nextBind = rows.findIndex(
            (row, idx) =>
              !tried.has(idx) &&
              !row.dataset.exactKpId &&
              !(row.querySelector(".split-target-select")?.value || ""),
          );
          if (nextBind < 0) {
            if (tried.size > 1) {
              throw new Error("拆出的问法在库中都已存在，无法保留原卡");
            }
            throw error;
          }

          if (!autoSwitched) {
            const collidedBack = rows[activeBind]
              .querySelector(".split-back")
              .value.trim();
            if (collidedBack) {
              const ok = window.confirm(
                `第 ${activeBind + 1} 张与已有卡 #${match[1]} 问法重复，将仅并入提及（不会覆盖该卡背面）。\n改用第 ${nextBind + 1} 张保留原卡并继续拆卡吗？`,
              );
              if (!ok) {
                throw error;
              }
            }
          }

          tried.add(nextBind);
          activeBind = nextBind;
          autoSwitched = true;
          const nextRadio = rows[activeBind].querySelector(
            'input[type="radio"]',
          );
          if (nextRadio) nextRadio.checked = true;
          syncBindTargets();
        }
      }

      closeSplit();
      const parts = [];
      if (autoSwitched) {
        parts.push(`已自动改用第 ${activeBind + 1} 张保留原卡`);
      }
      parts.push(`已拆成 ${items.length} 张`);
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
    syncAiControls();
    row.querySelector(".split-front").focus();
  });
  splitAi.addEventListener("click", runAiSplit);
  splitRematch.addEventListener("click", runRematch);
  splitRefineSend.addEventListener("click", runRefine);
  splitRefineInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing) {
      event.preventDefault();
      runRefine();
    }
  });
  splitCancel.addEventListener("click", closeSplit);
  splitConfirm.addEventListener("click", submitSplit);
  window.cm.bindModalDismiss(splitModal, closeSplit);
}
