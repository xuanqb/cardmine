const { fetchJSON, debounce, formatTime, statusMeta } = window.cm;
const relUI = window.cmReviewRelations;

const listEl = document.getElementById("candidate-list");
const toast = document.getElementById("toast");
const scanButton = document.getElementById("scan-run");
const scanFastButton = document.getElementById("scan-fast");
const scanProgress = document.getElementById("scan-progress");
const scanSummary = document.getElementById("scan-summary");
const actionList = document.getElementById("action-list");
const actionPrev = document.getElementById("action-prev");
const actionNext = document.getElementById("action-next");
const actionPageInfo = document.getElementById("action-page-info");
const batchButtons = {
  merge: document.getElementById("batch-merge"),
  keep: document.getElementById("batch-keep"),
  ignore: document.getElementById("batch-ignore"),
};

const groupFilter = document.getElementById("group-filter");
const state = {
  page: 1,
  pageSize: 10,
  total: 0,
  q: "",
  status: "pending",
  groupId: null,
};
const actionState = { page: 1, pageSize: 10, total: 0 };
const selected = new Set();
const backMode = new Map();
const ACTION_LABEL = {
  merge: "合并",
  merge_cards: "合并多卡",
  keep: "保持独立",
  ignore: "忽略",
  split_cards: "拆卡",
  ...relUI.ACTION_LABELS,
};

let toastTimer = null;
let busy = false;
let scanning = false;

function showToast(message, isError = false) {
  toast.textContent = message;
  toast.classList.toggle("error", isError);
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toast.hidden = true;
  }, 3000);
}

const { excerpt, badge, parseCandidateReason, getKeepSide } = relUI;

function getBackMode(id) {
  return backMode.get(id) || "merge";
}

function sideLabel(item, side, chosen) {
  if (side === chosen) return side === "left" ? "左侧 · 保留" : "右侧 · 保留";
  if (side === "left") return "左侧 · 合并后删除";
  return item.mention_id ? "右侧 · 新卡" : "右侧 · 候选卡";
}

function cardPane(item, side, chosen) {
  const isLeft = side === "left";
  const pane = document.createElement("div");
  pane.className = "compare-pane";

  const head = document.createElement("div");
  head.className = "compare-head";
  const label = document.createElement("span");
  label.className = "compare-label";
  label.textContent = sideLabel(item, side, chosen);
  const meta = statusMeta(isLeft ? item.left_status : item.right_status);
  head.append(label, badge(meta.label, meta.className));

  const module = document.createElement("p");
  module.className = "compare-module";
  module.textContent =
    (isLeft ? item.left_module : item.right_module) || "未分类";

  const front = document.createElement("a");
  front.className = "compare-front";
  front.href = `/cards/${isLeft ? item.left_kp_id : item.right_kp_id}`;
  front.textContent = isLeft ? item.left_front : item.right_front;

  const sources = isLeft ? item.left_sources || [] : item.right_sources || [];
  let sourceEl = null;
  if (sources.length) {
    sourceEl = document.createElement("p");
    sourceEl.className = "compare-source";
    sourceEl.append("来自 ");
    const shown = sources.slice(0, 2);
    shown.forEach((src, idx) => {
      if (idx > 0) sourceEl.append("、");
      const link = document.createElement("a");
      link.href = `/posts/${src.post_id}?mention=${src.mention_id}`;
      link.textContent = `《${src.post_title || "面经"}》`;
      link.title = "点击定位到原题和原文";
      sourceEl.append(link);
    });
    if (sources.length > 2) {
      sourceEl.append(` 等 ${sources.length} 篇`);
    }
  }

  const back = document.createElement("p");
  back.className = "compare-back";
  back.textContent = excerpt(isLeft ? item.left_back : item.right_back);

  pane.append(head, module, front, back);
  if (sourceEl) pane.append(sourceEl);
  return pane;
}

function keepSideControl(item, leftPane, rightPane) {
  const row = document.createElement("div");
  row.className = "keep-side";

  const label = document.createElement("span");
  label.textContent = "合并后保留";

  const group = document.createElement("div");
  group.className = "segmented";
  const buttons = [];

  const update = (side) => {
    relUI.setKeepSide(item.id, side);
    for (const button of buttons)
      button.classList.toggle("active", button.dataset.side === side);
    leftPane.querySelector(".compare-label").textContent = sideLabel(
      item,
      "left",
      side,
    );
    rightPane.querySelector(".compare-label").textContent = sideLabel(
      item,
      "right",
      side,
    );
  };

  for (const [value, text] of [
    ["left", "左侧"],
    ["right", "右侧"],
  ]) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.side = value;
    button.textContent = text;
    button.classList.toggle("active", getKeepSide(item.id) === value);
    button.addEventListener("click", () => update(value));
    buttons.push(button);
    group.append(button);
  }

  row.append(label, group);
  return row;
}

function backModeControl(item) {
  const row = document.createElement("div");
  row.className = "keep-side";

  const label = document.createElement("span");
  label.textContent = "合并后背面";

  const group = document.createElement("div");
  group.className = "segmented";
  const buttons = [];

  const update = (mode) => {
    backMode.set(item.id, mode);
    for (const button of buttons) {
      button.classList.toggle("active", button.dataset.mode === mode);
    }
  };

  for (const [value, text, title] of [
    ["merge", "拼接两份", "两张卡的背面用分隔线拼在一起"],
    ["left", "只留左侧", "只保留左侧卡片的背面"],
    ["right", "只留右侧", "只保留右侧卡片的背面"],
  ]) {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.mode = value;
    button.textContent = text;
    button.title = title;
    button.classList.toggle("active", getBackMode(item.id) === value);
    button.addEventListener("click", () => update(value));
    buttons.push(button);
    group.append(button);
  }

  row.append(label, group);
  return row;
}

function renderCandidate(item) {
  const card = document.createElement("article");
  card.className = "candidate";
  card.dataset.id = String(item.id);
  const chosen = getKeepSide(item.id);

  const head = document.createElement("div");
  head.className = "candidate-head";

  const selectLabel = document.createElement("label");
  selectLabel.className = "candidate-select";
  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.checked = selected.has(item.id);
  checkbox.addEventListener("change", () => {
    if (checkbox.checked) selected.add(item.id);
    else selected.delete(item.id);
    updateBatchButtons();
  });
  const idText = document.createElement("span");
  idText.textContent = `#${item.id}`;
  selectLabel.append(checkbox, idText);

  const score = document.createElement("span");
  score.className = "candidate-score";
  score.textContent = `相似度 ${(item.score * 100).toFixed(1)}%`;

  head.append(selectLabel, score);

  const parsedReason = parseCandidateReason(item.reason);

  const aiTag = document.createElement("span");
  if (parsedReason.aiStatus === "done") {
    aiTag.className = "candidate-tag ai";
    aiTag.textContent = "已 AI 复核";
    aiTag.title = "经过 AI 语义复核";
  } else if (parsedReason.aiStatus === "failed") {
    aiTag.className = "candidate-tag warn";
    aiTag.textContent = "AI 复核失败";
    aiTag.title = parsedReason.text || "AI 复核调用失败";
  } else {
    aiTag.className = "candidate-tag";
    aiTag.textContent = "未 AI 复核";
    aiTag.title = "仅按向量相似度匹配，未经 AI 复核";
  }
  head.append(aiTag);
  const relBadge = relUI.renderRelationBadge(item);
  if (relBadge) head.append(relBadge);

  if (item.same_post) {
    const tag = document.createElement("span");
    tag.className = "candidate-tag";
    tag.textContent = "同篇";
    tag.title = "两张卡出现在同一篇面经里";
    head.append(tag);
  }

  if (item.status !== "pending") {
    head.append(
      badge(item.status === "kept" ? "保持独立" : "已忽略", "archived"),
    );
  }

  const compare = document.createElement("div");
  compare.className = "compare-grid";
  const leftPane = cardPane(item, "left", chosen);
  const rightPane = cardPane(item, "right", chosen);
  compare.append(leftPane, rightPane);

  card.append(head, compare);

  if (item.mention_text) {
    const source = document.createElement("p");
    source.className = "candidate-source";
    source.textContent = `「${item.mention_text}」`;
    if (item.post_id) {
      const link = document.createElement("a");
      link.href = item.mention_id
        ? `/posts/${item.post_id}?mention=${item.mention_id}`
        : `/posts/${item.post_id}`;
      link.textContent = `来自《${item.post_title || "面经"}》`;
      source.append(" ", link);
    }
    card.append(source);
  }

  const anchorNote = relUI.renderAnchorNote(item);
  if (parsedReason.text && !anchorNote) {
    const reason = document.createElement("p");
    reason.className = "candidate-reason";
    reason.textContent = parsedReason.text;
    card.append(reason);
  }
  if (anchorNote) card.append(anchorNote);
  if (item.status === "pending") {
    const callbacks = { resolveOne, runAction: runRelationAction };
    const relHint = relUI.renderRelationHint(item);
    if (relHint) card.append(relHint);
    card.append(keepSideControl(item, leftPane, rightPane));
    if ((item.left_back || "").trim() && (item.right_back || "").trim())
      card.append(backModeControl(item));
    const demoteToggle = relUI.renderDemoteCheckbox(item);
    if (demoteToggle) card.append(demoteToggle);
    card.append(relUI.renderDefaultActions(item, callbacks));
  }
  return card;
}

function renderCandidates(data) {
  state.total = data.total;
  listEl.textContent = "";
  relUI.rememberDefaultSides(data.items);

  if (!data.items.length) {
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent =
      state.status === "pending"
        ? "暂无待确认重复。抓取到相似问法或完成全库扫描后会出现在这里。"
        : "没有符合条件的记录。";
    listEl.append(empty);
  }

  for (const item of data.items) {
    listEl.append(renderCandidate(item));
  }

  document.getElementById("review-count").textContent = `${data.total} 条`;
  const pages = Math.max(1, Math.ceil(state.total / state.pageSize));
  document.getElementById("page-info").textContent =
    `第 ${state.page} / ${pages} 页 · 共 ${state.total} 条`;
  document.getElementById("prev").disabled = state.page <= 1;
  document.getElementById("next").disabled = state.page >= pages;
  updateBatchButtons();
}

function updateBatchButtons() {
  const disabled = busy || selected.size === 0;
  for (const button of Object.values(batchButtons)) {
    button.disabled = disabled;
  }
}

const STATUS_VALUES = new Set(["pending", "kept", "ignored", "all"]);
const FILTER_KEY = "cardmine.review.filters";

function readSavedFilters() {
  try {
    return JSON.parse(localStorage.getItem(FILTER_KEY) || "null");
  } catch {
    return null;
  }
}

// URL 带 query 时以 query 为准；裸链接进来才退回跨标签页记住的上次筛选条件。
function restoreState() {
  const params = new URLSearchParams(window.location.search);
  const saved =
    ([...params.keys()].length
      ? {
          status: params.get("status"),
          q: (params.get("q") || "").trim(),
          groupId: params.has("group_id")
            ? Number(params.get("group_id"))
            : null,
          page: Number(params.get("page") || 1),
        }
      : readSavedFilters()) || {};
  if (STATUS_VALUES.has(saved.status)) state.status = saved.status;
  if (typeof saved.q === "string") state.q = saved.q.trim();
  if (Number.isInteger(saved.groupId) && saved.groupId > 0)
    state.groupId = saved.groupId;
  if (Number.isInteger(saved.page) && saved.page > 1) state.page = saved.page;
  document.getElementById("search").value = state.q;
  document.getElementById("status-filter").value = state.status;
}

function persistState(save = false) {
  const params = new URLSearchParams({ status: state.status });
  if (state.q) params.set("q", state.q);
  if (state.groupId !== null) params.set("group_id", String(state.groupId));
  if (state.page > 1) params.set("page", String(state.page));
  window.history.replaceState(null, "", `/review?${params.toString()}`);
  if (!save) return;
  try {
    const saved = {
      status: state.status,
      q: state.q,
      groupId: state.groupId,
      page: state.page,
    };
    localStorage.setItem(FILTER_KEY, JSON.stringify(saved));
  } catch {
    /* 隐私模式下忽略 */
  }
}

async function loadGroups() {
  try {
    const roots = await fetchJSON("/api/modules");
    for (const group of roots) {
      const option = document.createElement("option");
      option.value = String(group.id);
      option.textContent = group.name;
      groupFilter.append(option);
    }
    if (state.groupId !== null) {
      const exists = [...groupFilter.options].some(
        (opt) => opt.value === String(state.groupId),
      );
      if (exists) groupFilter.value = String(state.groupId);
      else state.groupId = null;
    }
  } catch (error) {
    // 组列表加载失败时保留「全部组」选项
  }
}

async function loadCandidates(retried = false, save = false) {
  persistState(save);
  const params = new URLSearchParams({
    page: state.page,
    page_size: state.pageSize,
    status: state.status,
  });
  if (state.q) params.set("q", state.q);
  if (state.groupId !== null) params.set("group_id", String(state.groupId));
  try {
    const data = await fetchJSON(`/api/dup-candidates?${params.toString()}`);
    // 恢复到上次的页码后，队列可能已被处理变短，空页回退一次第 1 页
    if (!retried && state.page > 1 && !data.items.length) {
      state.page = 1;
      return loadCandidates(true);
    }
    renderCandidates(data);
  } catch (error) {
    showToast(error.message || "读取审核队列失败", true);
  }
}

function clearCandidateState(id) {
  selected.delete(id);
  relUI.clearKeepSide(id);
  backMode.delete(id);
  relUI.clearDemoteAlias(id);
}

async function runRelationAction(candidateId, url, body, okMessage) {
  if (busy) return;
  busy = true;
  updateBatchButtons();
  try {
    await fetchJSON(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    clearCandidateState(candidateId);
    showToast(okMessage);
    actionState.page = 1;
    await Promise.all([loadCandidates(), loadActions()]);
  } catch (error) {
    showToast(error.message || "操作失败", true);
  } finally {
    busy = false;
    updateBatchButtons();
  }
}

async function resolveOne(candidateId, action) {
  if (busy) return;
  busy = true;
  updateBatchButtons();
  try {
    const result = await fetchJSON(
      `/api/dup-candidates/${candidateId}/resolve`,
      {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          action,
          keep_side: getKeepSide(candidateId),
          back_mode: getBackMode(candidateId),
        }),
      },
    );
    clearCandidateState(candidateId);
    const label = ACTION_LABEL[action] || "处理";
    const deletedCount = (result.deleted_notes || []).length;
    const noteErrors = result.note_delete_errors || [];
    if (noteErrors.length) {
      showToast(`已${label}，但 Anki 重复笔记删除失败：${noteErrors[0]}`, true);
    } else if (deletedCount) {
      showToast(`已${label}（已清理 ${deletedCount} 条 Anki 重复笔记）`);
    } else {
      showToast(`已${label}`);
    }
    actionState.page = 1;
    await Promise.all([loadCandidates(), loadActions()]);
  } catch (error) {
    showToast(error.message || "操作失败", true);
  } finally {
    busy = false;
    updateBatchButtons();
  }
}

async function resolveBatch(action) {
  if (busy || !selected.size) return;
  busy = true;
  updateBatchButtons();
  const ids = [...selected];
  try {
    const result = await fetchJSON("/api/dup-candidates/batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(
        action === "merge"
          ? { ids, action, keep_sides: relUI.buildKeepSides(ids) }
          : { ids, action },
      ),
    });
    selected.clear();
    const errors = result.errors || [];
    const deletedCount = (result.deleted_notes || []).length;
    const noteErrors = result.note_delete_errors || [];
    const parts = [`已处理 ${result.resolved.length} 条`];
    if (deletedCount) parts.push(`清理 ${deletedCount} 条 Anki 重复笔记`);
    if (errors.length)
      parts.push(`失败 ${errors.length} 条：${errors[0].error}`);
    if (noteErrors.length) parts.push(`Anki 删除失败：${noteErrors[0]}`);
    showToast(parts.join("，"), errors.length > 0 || noteErrors.length > 0);
    actionState.page = 1;
    await Promise.all([loadCandidates(), loadActions()]);
  } catch (error) {
    showToast(error.message || "批量操作失败", true);
  } finally {
    busy = false;
    updateBatchButtons();
  }
}

function renderScanProgress(job) {
  scanProgress.hidden = false;
  document.getElementById("scan-phase").textContent = job.phase || "运行中";
  const total = job.total || 0;
  const done = job.processed || 0;
  document.getElementById("scan-count").textContent = total
    ? `${done} / ${total}`
    : "";
  document.getElementById("scan-fill").style.width = total
    ? `${Math.min(100, Math.round((done / total) * 100))}%`
    : "0%";
}

function renderScanSummary(report) {
  scanSummary.hidden = false;
  const totalCandidates =
    (report.candidates || 0) + (report.alias_candidates || 0);
  const totalAbove =
    (report.above_threshold || 0) + (report.alias_above_threshold || 0);
  const totalReviewed = (report.reviewed || 0) + (report.alias_reviewed || 0);
  const parts =
    report.mode === "vector"
      ? [
          `扫描 ${report.knowledge_points || 0} 张卡`,
          `${totalAbove} 对 ≥ ${(report.threshold || 0).toFixed(2)}`,
          `新增候选 ${totalCandidates} 条`,
        ]
      : [
          `扫描 ${report.knowledge_points || 0} 张卡`,
          `${report.pairs || 0} 对候选`,
          `超阈值 ${totalAbove} 对`,
          `AI 复核 ${totalReviewed} 对`,
          `新增候选 ${totalCandidates} 条`,
        ];
  if (report.truncated) {
    parts.push(`已截断 ${report.truncated} 对`);
  }
  parts.push(`${((report.elapsed_ms || 0) / 1000).toFixed(1)} 秒`);
  scanSummary.textContent = parts.join(" · ");
  if (report.errors && report.errors.length) {
    const detail = document.createElement("span");
    detail.className = "hint-error";
    detail.textContent = `（${report.errors[0]}）`;
    scanSummary.append(detail);
  }
}

function pollScan(jobId) {
  return new Promise((resolve, reject) => {
    const timer = setInterval(async () => {
      try {
        const job = await fetchJSON(`/api/dedupe/jobs/${jobId}`);
        if (job.status === "done") {
          clearInterval(timer);
          resolve(job);
        } else if (job.status === "failed") {
          clearInterval(timer);
          reject(new Error(job.error || "扫描失败"));
        } else {
          renderScanProgress(job);
        }
      } catch (error) {
        clearInterval(timer);
        reject(error);
      }
    }, 1000);
  });
}

async function runScan(mode = "verify") {
  if (scanning) return;
  scanning = true;
  scanButton.disabled = true;
  scanFastButton.disabled = true;
  scanSummary.hidden = true;
  renderScanProgress({ phase: "排队中", processed: 0, total: 0 });

  try {
    const { job_id } = await fetchJSON("/api/dedupe/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode }),
    });
    const job = await pollScan(job_id);
    scanProgress.hidden = true;
    renderScanSummary(job.report || {});
    showToast(mode === "vector" ? "快速扫描完成" : "全库扫描完成");
    state.page = 1;
    await Promise.all([loadCandidates(), loadActions()]);
  } catch (error) {
    scanProgress.hidden = true;
    showToast(error.message || "扫描失败", true);
  } finally {
    scanning = false;
    scanButton.disabled = false;
    scanFastButton.disabled = false;
  }
}

async function undoAction(actionId) {
  try {
    await fetchJSON(`/api/review/actions/${actionId}/undo`, { method: "POST" });
    showToast("已撤销");
    await Promise.all([loadCandidates(), loadActions()]);
  } catch (error) {
    showToast(error.message || "撤销失败", true);
  }
}

function renderActions(items) {
  actionList.textContent = "";
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "empty-state";
    empty.textContent = "还没有审核操作。";
    actionList.append(empty);
    return;
  }

  for (const item of items) {
    const li = document.createElement("li");
    li.className = "action-item";

    const main = document.createElement("div");
    main.className = "action-main";

    const title = document.createElement("p");
    title.className = "action-title";
    title.textContent = `${ACTION_LABEL[item.action] || item.action}：${
      item.left_front || "—"
    }`;

    const meta = document.createElement("p");
    meta.className = "action-meta";
    const parts = [];
    if (item.right_front) parts.push(`另一张：${item.right_front}`);
    if (item.mention_text) parts.push(`问法：${item.mention_text}`);
    parts.push(formatTime(item.created_at));
    meta.textContent = parts.join(" · ");

    main.append(title, meta);
    li.append(main);

    if (item.undone_at) {
      li.append(badge("已撤销", "archived"));
    } else {
      const undo = document.createElement("button");
      undo.type = "button";
      undo.className = "ghost";
      undo.textContent = "撤销";
      undo.addEventListener("click", () => undoAction(item.id));
      li.append(undo);
    }

    actionList.append(li);
  }
}

function renderActionPager() {
  const pages = Math.max(
    1,
    Math.ceil(actionState.total / actionState.pageSize),
  );
  actionPageInfo.textContent = `第 ${actionState.page} / ${pages} 页 · 共 ${actionState.total} 条`;
  actionPrev.disabled = actionState.page <= 1;
  actionNext.disabled = actionState.page >= pages;
}

async function loadActions() {
  try {
    const params = new URLSearchParams({
      page: actionState.page,
      page_size: actionState.pageSize,
    });
    const data = await fetchJSON(`/api/review/actions?${params.toString()}`);
    actionState.total = data.total || 0;
    renderActions(data.items || []);
    renderActionPager();
  } catch (error) {
    // 操作记录加载失败不影响主流程
  }
}

document.getElementById("search").addEventListener(
  "input",
  debounce((event) => {
    state.q = event.target.value.trim();
    state.page = 1;
    selected.clear();
    loadCandidates(false, true);
  }, 300),
);

groupFilter.addEventListener("change", (event) => {
  state.groupId = event.target.value ? Number(event.target.value) : null;
  state.page = 1;
  selected.clear();
  loadCandidates(false, true);
});

document.getElementById("status-filter").addEventListener("change", (event) => {
  state.status = event.target.value;
  state.page = 1;
  selected.clear();
  loadCandidates(false, true);
});

document.getElementById("select-all").addEventListener("click", () => {
  const boxes = listEl.querySelectorAll(".candidate-select input");
  const shouldSelect = boxes.length > 0 && selected.size < boxes.length;
  selected.clear();
  boxes.forEach((box) => {
    box.checked = shouldSelect;
    if (shouldSelect) {
      const id = Number(box.closest(".candidate").dataset.id);
      if (id) selected.add(id);
    }
  });
  updateBatchButtons();
});

for (const [action, button] of Object.entries(batchButtons)) {
  button.addEventListener("click", () => resolveBatch(action));
}

document.getElementById("prev").addEventListener("click", () => {
  if (state.page > 1) {
    state.page -= 1;
    loadCandidates(false, true);
  }
});
document.getElementById("next").addEventListener("click", () => {
  if (state.page * state.pageSize < state.total) {
    state.page += 1;
    loadCandidates(false, true);
  }
});

actionPrev.addEventListener("click", () => {
  if (actionState.page > 1) {
    actionState.page -= 1;
    loadActions();
  }
});
actionNext.addEventListener("click", () => {
  if (actionState.page * actionState.pageSize < actionState.total) {
    actionState.page += 1;
    loadActions();
  }
});

scanButton.addEventListener("click", () => runScan("verify"));
scanFastButton.addEventListener("click", () => runScan("vector"));

restoreState();
loadGroups().then(() => loadCandidates());
loadActions();
