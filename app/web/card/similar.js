import { createSimilarDetailController } from "./similar-merge.js";
import { createSimilarSearchController } from "./similar-search.js";
import { cardId, state } from "./state.js";

const countEl = document.getElementById("similar-count");
const openBtn = document.getElementById("similar-open");
const noticeEl = document.getElementById("similar-notice");
const noticeTextEl = document.getElementById("similar-notice-text");
const modalEl = document.getElementById("similar-modal");
const modalTitleEl = document.getElementById("similar-modal-title");
const modalSubEl = document.getElementById("similar-modal-subtitle");
const modalNoticeEl = document.getElementById("similar-modal-notice");
const modalNoticeTextEl = document.getElementById("similar-modal-notice-text");
const filterBarEl = document.getElementById("similar-status-filter");
const searchInputEl = document.getElementById("similar-search-input");
const searchClearEl = document.getElementById("similar-search-clear");
const refreshBtn = document.getElementById("similar-refresh");
const closeBtn = document.getElementById("similar-close");
const listEl = document.getElementById("similar-list");
const footerEl = document.getElementById("similar-list-footer");
const detailEl = document.getElementById("similar-detail");
const frontInputEl = document.getElementById("front-input");

const SVG_NS = "http://www.w3.org/2000/svg";
const DEFAULT_LIMIT = 10;
const LOAD_MORE_STEP = 20;
const DEFAULT_MAX_LIMIT = 200;
const STATUS_LABELS = {
  "": "未归档",
  ready: "已整理",
  draft: "草稿",
};

const cache = new Map();
let defaultStatus = "ready";
let activeStatus = defaultStatus;
let defaultCount = 0;
let defaultHasMore = false;
let defaultLoaded = false;
let loadingStatus = null;
let loadingMoreStatus = null;
let loadMoreError = "";
let lastIndex = null;
let lastMissingFront = false;
let lastThreshold = 0.65;
let lastError = "";
let selectedId = null;
let renderedDetailId = null;
let renderedMode = null;
let requestToken = 0;
let detailCtrl = null;
let searchCtrl = null;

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

function getCurrentFront() {
  const live = (frontInputEl?.value || "").trim();
  if (live) return live;
  return (state.card?.front_md || "").trim();
}

function isFrontDirty() {
  if (!frontInputEl || !state.card) return false;
  return frontInputEl.value.trim() !== (state.card.front_md || "").trim();
}

function isSearchMode() {
  return Boolean(searchCtrl && searchCtrl.isActive());
}

function getActiveEntry() {
  if (isSearchMode()) return searchCtrl.getSnapshot().entry;
  return cache.get(activeStatus) || null;
}

function getActiveItems() {
  const entry = getActiveEntry();
  return entry ? entry.items : [];
}

function isInteractionLocked() {
  return Boolean(
    detailCtrl && (detailCtrl.isBusy() || detailCtrl.hasRedirectPending()),
  );
}

export function isSimilarModalOpen() {
  return Boolean(modalEl && !modalEl.hidden);
}

function syncFilterButtons() {
  if (!filterBarEl) return;
  for (const btn of filterBarEl.querySelectorAll(".similar-filter-btn")) {
    const active = (btn.dataset.status || "") === activeStatus;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-pressed", String(active));
  }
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
    countEl.textContent = defaultHasMore
      ? `${defaultCount}+`
      : String(defaultCount);
    countEl.hidden = !defaultLoaded || lastMissingFront || defaultCount === 0;
  }
  setNotice(noticeEl, noticeTextEl, lastIndex, lastMissingFront);
  setNotice(modalNoticeEl, modalNoticeTextEl, lastIndex, lastMissingFront);
  if (modalTitleEl) {
    const front = getCurrentFront();
    modalTitleEl.textContent = front || "相似卡";
    if (front) {
      modalTitleEl.title = front;
    } else {
      modalTitleEl.removeAttribute("title");
    }
  }
  if (modalSubEl) {
    const scopeText = `同组${STATUS_LABELS[activeStatus] || "未归档"}`;
    const parts = [];
    if (isSearchMode()) {
      const snap = searchCtrl.getSnapshot();
      parts.push("卡片搜索");
      if (snap.isLoading) {
        parts.push(`正在搜索${scopeText}卡片…`);
      } else if (snap.error) {
        parts.push("搜索失败，可点击右侧刷新重试");
      } else if (snap.entry?.hasMore) {
        const suffix =
          snap.entry.limit >= snap.entry.maxLimit ? "（已达上限）" : "";
        parts.push(
          scopeText,
          `已显示 ${snap.entry.items.length} / 共 ${snap.entry.total} 张${suffix}`,
        );
      } else if (snap.entry) {
        parts.push(scopeText, `共 ${snap.entry.total} 张`);
      }
    } else {
      const entry = getActiveEntry();
      const isLoadingActive = loadingStatus === activeStatus && !entry;
      const thresholdText = `阈值 ≥ ${formatPercent(lastThreshold)}`;
      parts.push("相似卡");
      if (isLoadingActive) {
        parts.push(`正在检索${scopeText}卡片…`);
      } else if (lastMissingFront) {
        parts.push("当前卡片暂无正面向量，补齐后可检索");
      } else if (lastError) {
        parts.push("检索失败，可点击右侧刷新重试");
      } else if (entry?.hasMore) {
        const itemCount = getActiveItems().length;
        parts.push(
          scopeText,
          thresholdText,
          entry.limit >= entry.maxLimit
            ? `已显示 ${itemCount} 张（已达上限）`
            : `已显示 ${itemCount} 张（还有更多）`,
        );
      } else {
        parts.push(
          scopeText,
          thresholdText,
          `共 ${getActiveItems().length} 张`,
        );
      }
      if (isFrontDirty()) {
        parts.push("正面有未保存修改，仍按已保存版本检索");
      }
    }
    modalSubEl.textContent = parts.join(" · ");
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
  const inSearch = isSearchMode();
  listEl.replaceChildren();
  const li = document.createElement("li");
  li.className = "similar-error";
  const msg = document.createElement("p");
  msg.className = "similar-error-msg";
  msg.textContent = message || (inSearch ? "搜索卡片失败" : "查找相似卡失败");
  const retryBtn = document.createElement("button");
  retryBtn.type = "button";
  retryBtn.className = "similar-link-btn";
  retryBtn.textContent = "重试";
  retryBtn.addEventListener("click", () =>
    inSearch ? searchCtrl.retry() : loadSimilar(activeStatus, true),
  );
  li.append(msg, retryBtn);
  listEl.append(li);
  renderedDetailId = null;
  renderedMode = null;
  if (detailCtrl) {
    detailCtrl.renderPlaceholder(
      inSearch ? "搜索卡片失败" : "查找相似卡失败",
      message || "请稍后重试",
    );
  }
}

function renderEmptyList() {
  if (!listEl) return;
  listEl.replaceChildren();
  const li = document.createElement("li");
  li.className = "similar-empty";
  if (isSearchMode()) {
    const { query } = searchCtrl.getSnapshot();
    const icon = createSvgIcon(
      ["M21 21l-4.35-4.35", "M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16z"],
      16,
    );
    const title = document.createElement("p");
    title.className = "similar-empty-title";
    title.textContent = activeStatus
      ? `未找到包含「${query}」的${STATUS_LABELS[activeStatus]}同组卡片`
      : `未找到包含「${query}」的同组卡片`;
    li.append(icon, title);
    if (activeStatus) {
      const showAllBtn = document.createElement("button");
      showAllBtn.type = "button";
      showAllBtn.className = "similar-link-btn";
      showAllBtn.textContent = "查看全部";
      showAllBtn.addEventListener("click", () => switchFilter(""));
      li.append(showAllBtn);
    }
    listEl.append(li);
    renderedDetailId = null;
    renderedMode = null;
    if (detailCtrl) {
      detailCtrl.renderPlaceholder(
        "未找到匹配卡片",
        activeStatus
          ? `当前${STATUS_LABELS[activeStatus]}同组卡片中未命中「${query}」，可切换「全部」或调整关键词。`
          : `同组未归档卡片中未命中「${query}」，可尝试减少或调整关键词。`,
      );
    }
    return;
  }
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
    renderedDetailId = null;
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
  if (activeStatus) {
    title.textContent = `未找到相似度 ≥ ${formatPercent(lastThreshold)} 的${STATUS_LABELS[activeStatus]}同组卡片`;
  } else {
    title.textContent = `未找到相似度 ≥ ${formatPercent(lastThreshold)} 的同组卡片`;
  }
  li.append(icon, title);

  if (activeStatus) {
    const showAllBtn = document.createElement("button");
    showAllBtn.type = "button";
    showAllBtn.className = "similar-link-btn";
    showAllBtn.textContent = "查看全部";
    showAllBtn.addEventListener("click", () => switchFilter(""));
    li.append(showAllBtn);
  } else {
    const indexed = Number(lastIndex?.indexed_cards || 0);
    const answered = Number(lastIndex?.answered_cards || 0);
    if (answered > 0 && indexed === 0) {
      const hint = document.createElement("p");
      hint.className = "similar-empty-hint";
      hint.textContent = "尚未建立背面索引，可前往维护页刷新";
      li.append(hint);
    }
  }
  listEl.append(li);
  renderedDetailId = null;
  renderedMode = null;
  if (detailCtrl) {
    detailCtrl.renderPlaceholder(
      "暂无相似卡",
      activeStatus
        ? `当前没有${STATUS_LABELS[activeStatus]}同组卡片达到 ${formatPercent(lastThreshold)} 相似度阈值。`
        : `当前没有同组卡片达到 ${formatPercent(lastThreshold)} 相似度阈值。`,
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
  const statusTag = document.createElement("span");
  const statusMeta = window.cm.statusMeta(item.status);
  statusTag.className = `similar-tag is-${item.status === "ready" ? "ready" : "draft"}`;
  statusTag.textContent = statusMeta.label;
  pills.append(statusTag);
  if (!item.has_back) {
    const emptyTag = document.createElement("span");
    emptyTag.className = "similar-tag is-empty";
    emptyTag.textContent = "无背面";
    pills.append(emptyTag);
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

function renderFooter() {
  if (!footerEl) return;
  const inSearch = isSearchMode();
  const snap = inSearch ? searchCtrl.getSnapshot() : null;
  const entry = inSearch ? snap.entry : cache.get(activeStatus) || null;
  const isBusyLoading = inSearch
    ? snap.isLoading
    : loadingStatus === activeStatus && !entry;
  const activeError = inSearch ? snap.error : lastError;
  if (
    !entry ||
    isBusyLoading ||
    activeError ||
    (!inSearch && lastMissingFront) ||
    !entry.items.length ||
    !entry.hasMore
  ) {
    footerEl.replaceChildren();
    footerEl.hidden = true;
    return;
  }
  footerEl.replaceChildren();
  if (entry.limit >= entry.maxLimit) {
    const hint = document.createElement("p");
    hint.className = "similar-list-footer-hint";
    hint.textContent = `已达单次展示上限 ${entry.maxLimit} 张`;
    footerEl.append(hint);
    footerEl.hidden = false;
    return;
  }
  const moreError = inSearch ? snap.loadMoreError : loadMoreError;
  if (moreError) {
    const err = document.createElement("p");
    err.className = "similar-list-footer-error";
    err.textContent = moreError;
    footerEl.append(err);
  }
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "ghost similar-load-more-btn";
  const isBusy = inSearch
    ? snap.isLoadingMore
    : loadingMoreStatus === activeStatus;
  btn.disabled = isBusy;
  btn.textContent = isBusy ? "加载中…" : moreError ? "重试加载" : "显示更多";
  btn.addEventListener("click", handleLoadMore);
  footerEl.append(btn);
  footerEl.hidden = false;
}

function renderList() {
  if (!listEl) return;
  const inSearch = isSearchMode();
  const snap = inSearch ? searchCtrl.getSnapshot() : null;
  const entry = inSearch ? snap.entry : cache.get(activeStatus) || null;
  const isLoading = inSearch
    ? snap.isLoading
    : loadingStatus === activeStatus && !entry;
  if (isLoading) {
    renderLoadingList();
    renderFooter();
    return;
  }
  const activeError = inSearch ? snap.error : lastError;
  if (activeError) {
    renderListError(activeError);
    renderFooter();
    return;
  }
  const items = entry ? entry.items : [];
  if ((!inSearch && lastMissingFront) || !items.length) {
    renderEmptyList();
    renderFooter();
    return;
  }

  listEl.replaceChildren();
  for (const item of items) {
    const hasFront =
      !inSearch && item.front_score !== null && item.front_score !== undefined;
    const hasBack =
      !inSearch && item.back_score !== null && item.back_score !== undefined;
    const li = document.createElement("li");
    li.className = inSearch
      ? "similar-list-item is-search"
      : `similar-list-item ${hasBack && hasFront ? "is-both" : hasBack ? "is-back" : "is-front"}`;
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

    if (!inSearch) {
      const scoreRatio = Math.max(0, Math.min(1, Number(item.score || 0)));
      const bar = document.createElement("div");
      bar.className = "similar-bar";
      bar.setAttribute("aria-hidden", "true");
      const fill = document.createElement("div");
      fill.className = `similar-bar-fill ${hasBack ? "is-back" : "is-front"}`;
      fill.style.width = `${Math.round(scoreRatio * 100)}%`;
      bar.append(fill);
      btn.append(bar);
    }

    btn.addEventListener("click", () => {
      if (isInteractionLocked()) return;
      selectedId = item.id;
      renderedDetailId = item.id;
      renderedMode = inSearch ? "search" : "similar";
      syncActiveClass();
      if (detailCtrl) {
        detailCtrl.selectItem(inSearch ? { ...item, source: "search" } : item);
      }
    });
    li.append(btn);
    listEl.append(li);
  }
  renderFooter();
}

function applySelectionAndRender(items) {
  const mode = isSearchMode() ? "search" : "similar";
  const keep = items.find((item) => item.id === selectedId) || null;
  const next = keep || items[0] || null;
  selectedId = next ? next.id : null;
  renderList();
  if (!next || !detailCtrl) return;
  if (renderedDetailId !== next.id || renderedMode !== mode) {
    renderedDetailId = next.id;
    renderedMode = mode;
    detailCtrl.selectItem(
      mode === "search" ? { ...next, source: "search" } : next,
    );
  }
}

async function fetchStatus(
  status,
  { force = false, updateUI = false, limit = DEFAULT_LIMIT } = {},
) {
  if (!force && cache.has(status)) return cache.get(status);
  const params = new URLSearchParams();
  if (status) params.set("status", status);
  if (limit !== DEFAULT_LIMIT) params.set("limit", String(limit));
  const query = params.toString() ? `?${params.toString()}` : "";
  const data = await window.cm.fetchJSON(
    `/api/cards/${cardId}/similar${query}`,
  );
  const missingFront = Boolean(data.missing_front_vector);
  const maxLimit =
    typeof data.max_limit === "number" ? data.max_limit : DEFAULT_MAX_LIMIT;
  const entry = {
    items: missingFront ? [] : data.items || [],
    threshold: typeof data.threshold === "number" ? data.threshold : 0.65,
    index: data.index || null,
    missingFront,
    limit,
    hasMore: Boolean(data.has_more),
    maxLimit,
  };
  cache.set(status, entry);
  if (status === defaultStatus) {
    defaultLoaded = true;
    defaultCount = entry.items.length;
    defaultHasMore = entry.hasMore;
  }
  if (updateUI) {
    lastThreshold = entry.threshold;
    lastIndex = entry.index;
    lastMissingFront = entry.missingFront;
  }
  return entry;
}

async function handleLoadMore() {
  if (isInteractionLocked()) return;
  if (isSearchMode()) {
    await searchCtrl.loadMore();
    return;
  }
  const status = activeStatus;
  const entry = cache.get(status);
  if (
    !entry ||
    !entry.hasMore ||
    entry.limit >= entry.maxLimit ||
    loadingStatus === status ||
    loadingMoreStatus === status
  ) {
    return;
  }
  const nextLimit = Math.min(entry.maxLimit, entry.limit + LOAD_MORE_STEP);
  const token = ++requestToken;
  loadingMoreStatus = status;
  loadMoreError = "";
  renderFooter();
  try {
    await fetchStatus(status, {
      force: true,
      limit: nextLimit,
      updateUI: status === activeStatus,
    });
    if (token !== requestToken) return;
    if (isSimilarModalOpen() && !isSearchMode() && status === activeStatus) {
      renderList();
    }
  } catch (error) {
    if (token !== requestToken) return;
    loadMoreError = error.message || "加载更多失败";
    if (isSimilarModalOpen() && !isSearchMode() && status === activeStatus) {
      renderFooter();
    }
  } finally {
    if (token === requestToken) {
      loadingMoreStatus = null;
      if (isSimilarModalOpen() && !isSearchMode() && status === activeStatus) {
        renderFooter();
      }
      updateSummary();
    }
  }
}

async function loadSimilar(status = activeStatus, force = false) {
  if (!force && cache.has(status)) {
    const cached = cache.get(status);
    lastError = "";
    lastThreshold = cached.threshold;
    lastIndex = cached.index;
    lastMissingFront = cached.missingFront;
    if (isSimilarModalOpen() && !isSearchMode()) {
      applySelectionAndRender(cached.items);
    }
    updateSummary();
    return;
  }

  const token = ++requestToken;
  loadingStatus = status;
  loadingMoreStatus = null;
  loadMoreError = "";
  lastError = "";
  if (refreshBtn) refreshBtn.disabled = true;
  updateSummary();
  if (isSimilarModalOpen() && !isSearchMode() && status === activeStatus) {
    renderLoadingList();
  }
  try {
    const entry = await fetchStatus(status, {
      force,
      updateUI: status === activeStatus,
    });
    if (token !== requestToken) return;
    if (isSimilarModalOpen() && !isSearchMode() && status === activeStatus) {
      applySelectionAndRender(entry.items);
    }
  } catch (error) {
    if (token !== requestToken) return;
    lastError = error.message || "查找相似卡失败";
    if (isSimilarModalOpen() && !isSearchMode() && status === activeStatus) {
      renderList();
    }
  } finally {
    if (token === requestToken) {
      loadingStatus = null;
      if (refreshBtn) refreshBtn.disabled = false;
      updateSummary();
    }
  }
}

function switchFilter(nextStatus) {
  if (isInteractionLocked()) return;
  if (nextStatus === activeStatus) return;
  activeStatus = nextStatus;
  syncFilterButtons();
  if (searchCtrl && searchCtrl.switchStatus()) return;
  loadingMoreStatus = null;
  loadMoreError = "";
  lastError = "";
  loadSimilar(activeStatus, false);
}

function handleRefresh() {
  if (isInteractionLocked()) return;
  if (searchCtrl && searchCtrl.refresh()) return;
  cache.clear();
  loadingMoreStatus = null;
  loadMoreError = "";
  if (activeStatus !== defaultStatus) {
    defaultLoaded = false;
    defaultHasMore = false;
    fetchStatus(defaultStatus, { force: true, updateUI: false })
      .then(() => updateSummary())
      .catch(() => {});
  }
  loadSimilar(activeStatus, true);
}

function openModal() {
  if (!modalEl) return;
  modalEl.hidden = false;
  document.body.classList.add("modal-open");
  syncFilterButtons();
  updateSummary();
  if (searchCtrl && searchCtrl.open()) return;
  const entry = getActiveEntry();
  if (!entry) {
    loadSimilar(activeStatus, false);
    return;
  }
  lastThreshold = entry.threshold;
  lastIndex = entry.index;
  lastMissingFront = entry.missingFront;
  applySelectionAndRender(entry.items);
  updateSummary();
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
  detailCtrl = createSimilarDetailController(detailEl, {
    ...handlers,
    onBusyChange: () => searchCtrl && searchCtrl.syncControls(),
  });
  searchCtrl = createSimilarSearchController({
    inputEl: searchInputEl,
    clearEl: searchClearEl,
    getActiveStatus: () => activeStatus,
    isLocked: isInteractionLocked,
    isModalOpen: isSimilarModalOpen,
    loadMoreStep: LOAD_MORE_STEP,
    onStateChange: (shouldRenderList = false) => {
      if (refreshBtn) {
        refreshBtn.disabled = isSearchMode()
          ? searchCtrl.getSnapshot().busy
          : loadingStatus !== null;
      }
      if (shouldRenderList && isSimilarModalOpen()) renderList();
      else if (isSimilarModalOpen()) renderFooter();
      updateSummary();
    },
    onResults: (items) => {
      if (isSimilarModalOpen()) applySelectionAndRender(items);
    },
    onModeExit: () => {
      if (refreshBtn) refreshBtn.disabled = loadingStatus !== null;
      loadSimilar(activeStatus, false);
    },
  });
  searchCtrl.bind();
  if (openBtn) openBtn.addEventListener("click", openModal);
  if (closeBtn) closeBtn.addEventListener("click", closeModal);
  if (refreshBtn) refreshBtn.addEventListener("click", handleRefresh);
  if (filterBarEl) {
    for (const btn of filterBarEl.querySelectorAll(".similar-filter-btn")) {
      btn.addEventListener("click", () =>
        switchFilter(btn.dataset.status || ""),
      );
    }
  }
  window.cm.bindModalDismiss(modalEl, closeModal);
  const rawDefault = state.card?.similar_default_status;
  defaultStatus =
    rawDefault === "" || rawDefault === "ready" || rawDefault === "draft"
      ? rawDefault
      : "ready";
  activeStatus = defaultStatus;
  syncFilterButtons();
  // 进页面静默只读预加载默认状态，让左栏入口角标与打开弹窗首屏一致。
  loadSimilar(defaultStatus, false);
}
