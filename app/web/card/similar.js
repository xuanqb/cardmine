import { createSimilarDetailController } from "./similar-merge.js";
import { cardId } from "./state.js";

const countEl = document.getElementById("similar-count");
const openBtn = document.getElementById("similar-open");
const noticeEl = document.getElementById("similar-notice");
const noticeTextEl = document.getElementById("similar-notice-text");
const modalEl = document.getElementById("similar-modal");
const modalSubEl = document.getElementById("similar-modal-subtitle");
const modalNoticeEl = document.getElementById("similar-modal-notice");
const modalNoticeTextEl = document.getElementById("similar-modal-notice-text");
const refreshBtn = document.getElementById("similar-refresh");
const closeBtn = document.getElementById("similar-close");
const listEl = document.getElementById("similar-list");
const detailEl = document.getElementById("similar-detail");

const SVG_NS = "http://www.w3.org/2000/svg";

let loaded = false;
let loading = false;
let lastItems = [];
let lastIndex = null;
let lastMissingFront = false;
let lastThreshold = 0.65;
let lastError = "";
let selectedId = null;
let detailCtrl = null;

function createSvgIcon(paths, size = 12) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("width", String(size));
  svg.setAttribute("height", String(size));
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  for (const d of paths) {
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", d);
    svg.append(path);
  }
  return svg;
}

function formatPercent(value) {
  return `${(Number(value || 0) * 100).toFixed(0)}%`;
}

export function isSimilarModalOpen() {
  return Boolean(modalEl && !modalEl.hidden);
}

function setNotice(targetEl, textEl, index, missingFront) {
  if (!targetEl || !textEl) return;
  const stale = Number(index?.stale_cards || 0);
  if (missingFront) {
    textEl.textContent = "暂无正面向量";
    targetEl.hidden = false;
    return;
  }
  if (stale > 0) {
    textEl.textContent = `${stale} 张背面索引待更新`;
    targetEl.hidden = false;
    return;
  }
  targetEl.hidden = true;
}

function updateSummary() {
  if (countEl) {
    countEl.textContent = String(lastItems.length);
    countEl.hidden = !loaded || lastMissingFront || lastItems.length === 0;
  }
  setNotice(noticeEl, noticeTextEl, lastIndex, lastMissingFront);
  setNotice(modalNoticeEl, modalNoticeTextEl, lastIndex, lastMissingFront);
  if (modalSubEl) {
    const thresholdText = `阈值 ≥ ${formatPercent(lastThreshold)}`;
    if (loading && !loaded) {
      modalSubEl.textContent = "正在检索同组相似卡…";
    } else if (lastMissingFront) {
      modalSubEl.textContent = "当前卡片暂无正面向量，补齐后可检索";
    } else if (lastError) {
      modalSubEl.textContent = "检索失败，可点击右侧刷新重试";
    } else {
      modalSubEl.textContent = `同组未归档 · ${thresholdText} · 共 ${lastItems.length} 张`;
    }
  }
}

function renderLoadingList() {
  if (!listEl) return;
  listEl.replaceChildren();
  for (let i = 0; i < 3; i += 1) {
    const li = document.createElement("li");
    li.className = "similar-skeleton";
    li.setAttribute("aria-hidden", "true");
    const line1 = document.createElement("div");
    line1.className = "similar-skeleton-line is-title";
    const line2 = document.createElement("div");
    line2.className = "similar-skeleton-line is-meta";
    li.append(line1, line2);
    listEl.append(li);
  }
}

function renderListError(message) {
  if (!listEl) return;
  listEl.replaceChildren();
  const li = document.createElement("li");
  li.className = "similar-error";
  const msg = document.createElement("p");
  msg.className = "similar-error-msg";
  msg.textContent = message || "查找相似卡失败";
  const retryBtn = document.createElement("button");
  retryBtn.type = "button";
  retryBtn.className = "similar-link-btn";
  retryBtn.textContent = "重试";
  retryBtn.addEventListener("click", () => loadSimilar(true));
  li.append(msg, retryBtn);
  listEl.append(li);
  if (detailCtrl) {
    detailCtrl.renderPlaceholder("查找相似卡失败", message || "请稍后重试");
  }
}

function renderEmptyList() {
  if (!listEl) return;
  listEl.replaceChildren();
  const li = document.createElement("li");
  li.className = "similar-empty";
  if (lastMissingFront) {
    const icon = createSvgIcon(
      [
        "M12 9v4",
        "M12 17h.01",
        "M10.29 3.86 1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0Z",
      ],
      16,
    );
    const title = document.createElement("p");
    title.className = "similar-empty-title";
    title.textContent = "当前卡片暂无正面向量";
    const hint = document.createElement("p");
    hint.className = "similar-empty-hint";
    hint.textContent = "保存正面或前往维护页补齐后可检索";
    li.append(icon, title, hint);
    listEl.append(li);
    if (detailCtrl) {
      detailCtrl.renderPlaceholder(
        "暂无正面向量",
        "不自动补算向量；保存正面或前往系统设置 → 维护页补齐后可检索。",
      );
    }
    return;
  }

  const icon = createSvgIcon(
    ["M21 21l-4.35-4.35", "M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16z"],
    16,
  );
  const title = document.createElement("p");
  title.className = "similar-empty-title";
  title.textContent = `未找到相似度 ≥ ${formatPercent(lastThreshold)} 的同组卡片`;
  li.append(icon, title);

  const indexed = Number(lastIndex?.indexed_cards || 0);
  const answered = Number(lastIndex?.answered_cards || 0);
  if (answered > 0 && indexed === 0) {
    const hint = document.createElement("p");
    hint.className = "similar-empty-hint";
    hint.textContent = "尚未建立背面索引，可前往维护页刷新";
    li.append(hint);
  }
  listEl.append(li);
  if (detailCtrl) {
    detailCtrl.renderPlaceholder(
      "暂无相似卡",
      `当前没有同组卡片达到 ${formatPercent(lastThreshold)} 相似度阈值。`,
    );
  }
}

function syncActiveClass() {
  if (!listEl) return;
  for (const li of listEl.querySelectorAll(".similar-list-item")) {
    const active = Number(li.dataset.cardId) === selectedId;
    li.classList.toggle("is-active", active);
    const btn = li.querySelector("button");
    if (btn) btn.setAttribute("aria-pressed", String(active));
  }
}

function buildScoreRow(item) {
  const meta = document.createElement("div");
  meta.className = "similar-scores";
  const pills = document.createElement("div");
  pills.className = "similar-score-pills";
  if (item.front_score !== null && item.front_score !== undefined) {
    const tag = document.createElement("span");
    tag.className = "similar-score is-front";
    tag.textContent = `正面 ${formatPercent(item.front_score)}`;
    pills.append(tag);
  }
  if (item.back_score !== null && item.back_score !== undefined) {
    const tag = document.createElement("span");
    tag.className = "similar-score is-back";
    tag.textContent = `背面 ${formatPercent(item.back_score)}`;
    pills.append(tag);
  }
  if (item.status === "draft") {
    const draft = document.createElement("span");
    draft.className = "similar-tag";
    draft.textContent = "草稿";
    pills.append(draft);
  }
  meta.append(pills);
  if (item.mention_count > 0) {
    const mc = document.createElement("span");
    mc.className = "similar-mentions";
    mc.textContent = `${item.mention_count} 次`;
    meta.append(mc);
  }
  return meta;
}

function renderList() {
  if (!listEl) return;
  if (loading && !loaded) {
    renderLoadingList();
    return;
  }
  if (lastError) {
    renderListError(lastError);
    return;
  }
  if (lastMissingFront || !lastItems.length) {
    renderEmptyList();
    return;
  }

  listEl.replaceChildren();
  for (const item of lastItems) {
    const hasFront =
      item.front_score !== null && item.front_score !== undefined;
    const hasBack = item.back_score !== null && item.back_score !== undefined;
    const li = document.createElement("li");
    li.className = `similar-list-item ${hasBack && hasFront ? "is-both" : hasBack ? "is-back" : "is-front"}`;
    li.dataset.cardId = String(item.id);
    if (item.id === selectedId) li.classList.add("is-active");

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "similar-list-btn";
    btn.setAttribute("aria-pressed", String(item.id === selectedId));
    if (item.module_path) btn.title = item.module_path;

    const front = document.createElement("div");
    front.className = "similar-front-text";
    front.textContent = item.front_md;
    btn.append(front, buildScoreRow(item));

    const scoreRatio = Math.max(0, Math.min(1, Number(item.score || 0)));
    const bar = document.createElement("div");
    bar.className = "similar-bar";
    bar.setAttribute("aria-hidden", "true");
    const fill = document.createElement("div");
    fill.className = `similar-bar-fill ${hasBack ? "is-back" : "is-front"}`;
    fill.style.width = `${Math.round(scoreRatio * 100)}%`;
    bar.append(fill);
    btn.append(bar);

    btn.addEventListener("click", () => {
      if (
        detailCtrl &&
        (detailCtrl.isBusy() || detailCtrl.hasRedirectPending())
      )
        return;
      selectedId = item.id;
      syncActiveClass();
      if (detailCtrl) detailCtrl.selectItem(item);
    });
    li.append(btn);
    listEl.append(li);
  }
}

async function loadSimilar(force = false) {
  if (loading || (loaded && !force)) return;
  loading = true;
  lastError = "";
  if (refreshBtn) refreshBtn.disabled = true;
  updateSummary();
  if (isSimilarModalOpen()) renderLoadingList();
  try {
    const data = await window.cm.fetchJSON(`/api/cards/${cardId}/similar`);
    loaded = true;
    lastThreshold =
      typeof data.threshold === "number" ? data.threshold : lastThreshold;
    lastIndex = data.index || null;
    lastMissingFront = Boolean(data.missing_front_vector);
    lastItems = lastMissingFront ? [] : data.items || [];
    if (isSimilarModalOpen()) {
      const keep = lastItems.find((item) => item.id === selectedId);
      const next = keep || lastItems[0] || null;
      selectedId = next ? next.id : null;
      renderList();
      if (detailCtrl && next) detailCtrl.selectItem(next);
    }
  } catch (error) {
    lastError = error.message || "查找相似卡失败";
    if (isSimilarModalOpen()) renderList();
  } finally {
    loading = false;
    if (refreshBtn) refreshBtn.disabled = false;
    updateSummary();
  }
}

function openModal() {
  if (!modalEl) return;
  modalEl.hidden = false;
  document.body.classList.add("modal-open");
  updateSummary();
  if (!loaded && !loading) {
    loadSimilar(false);
    return;
  }
  renderList();
  if (!lastError && !lastMissingFront && lastItems.length) {
    const current =
      lastItems.find((item) => item.id === selectedId) || lastItems[0];
    selectedId = current.id;
    syncActiveClass();
    if (detailCtrl) detailCtrl.selectItem(current);
  }
}

function closeModal() {
  if (!modalEl || modalEl.hidden) return;
  if (detailCtrl && detailCtrl.isBusy()) return;
  if (detailCtrl && detailCtrl.consumeRedirect()) return;
  modalEl.hidden = true;
  document.body.classList.remove("modal-open");
}

export function initSimilarPanel(handlers) {
  if (!detailEl || !modalEl) return;
  detailCtrl = createSimilarDetailController(detailEl, handlers);
  if (openBtn) openBtn.addEventListener("click", openModal);
  if (closeBtn) closeBtn.addEventListener("click", closeModal);
  if (refreshBtn) {
    refreshBtn.addEventListener("click", () => {
      if (
        detailCtrl &&
        (detailCtrl.isBusy() || detailCtrl.hasRedirectPending())
      )
        return;
      loadSimilar(true);
    });
  }
  window.cm.bindModalDismiss(modalEl, closeModal);
  // 进页面静默只读预加载，让左栏入口直接显示数量角标与索引提示。
  loadSimilar(false);
}
