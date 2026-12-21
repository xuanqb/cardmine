import { cardId, showToast } from "./state.js";

const detailsEl = document.getElementById("similar-details");
const countEl = document.getElementById("similar-count");
const statusDotEl = document.getElementById("similar-status-dot");
const statusEl = document.getElementById("similar-status");
const refreshBtn = document.getElementById("similar-refresh");
const refreshLabelEl = document.getElementById("similar-refresh-label");
const listEl = document.getElementById("similar-list");

const SVG_NS = "http://www.w3.org/2000/svg";

let loaded = false;
let loading = false;
let refreshing = false;
let lastIndex = null;
let lastThreshold = 0.65;
let editorHandlers = null;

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

function formatSnippetPreview(text) {
  return String(text || "")
    .replace(/\r\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .replace(/^#{1,6}\s+/gm, "")
    .trim();
}

function setStatusState(state, text, staleCount = 0) {
  if (statusDotEl) {
    statusDotEl.className = `similar-status-dot is-${state}`;
  }
  if (!statusEl) return;
  statusEl.replaceChildren();
  statusEl.append(text);
  if (staleCount > 0) {
    const pill = document.createElement("span");
    pill.className = "similar-stale-pill";
    pill.textContent = `${staleCount} 待更新`;
    statusEl.append(" ", pill);
  }
}

function renderStatus(index) {
  if (!index) return;
  lastIndex = index;
  const answered = Number(index.answered_cards || 0);
  const indexed = Number(index.indexed_cards || 0);
  const stale = Number(index.stale_cards || 0);
  setStatusState(
    stale > 0 ? "stale" : "ready",
    `索引 ${indexed}/${answered}`,
    stale,
  );
}

function hasBackContent() {
  return Boolean(editorHandlers && editorHandlers.getBack().trim());
}

function syncApplyButtonLabels() {
  if (!listEl) return;
  const label = hasBackContent() ? "追加到背面" : "填入背面";
  for (const btn of listEl.querySelectorAll(".similar-apply-label")) {
    btn.textContent = label;
  }
}

function applySnippet(text) {
  if (!editorHandlers || !text) return;
  const current = editorHandlers.getBack().trim();
  const next = current ? `${current}\n\n---\n\n${text}` : text;
  editorHandlers.setBack(next);
  if (editorHandlers.updateDirty) editorHandlers.updateDirty();
  syncApplyButtonLabels();
  showToast(current ? "已追加到背面，记得保存" : "已填入背面，记得保存");
}

function renderLoading() {
  if (!listEl) return;
  listEl.replaceChildren();
  for (let i = 0; i < 2; i += 1) {
    const li = document.createElement("li");
    li.className = "similar-skeleton";
    li.setAttribute("aria-hidden", "true");
    const line1 = document.createElement("div");
    line1.className = "similar-skeleton-line is-title";
    const line2 = document.createElement("div");
    line2.className = "similar-skeleton-line is-meta";
    const line3 = document.createElement("div");
    line3.className = "similar-skeleton-line is-body";
    li.append(line1, line2, line3);
    listEl.append(li);
  }
}

function renderEmpty() {
  const li = document.createElement("li");
  li.className = "similar-empty";
  const icon = createSvgIcon(
    ["M21 21l-4.35-4.35", "M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16z"],
    16,
  );
  const title = document.createElement("p");
  title.className = "similar-empty-title";
  title.textContent = `未找到相似度 ≥ ${formatPercent(lastThreshold)} 的同组卡片`;
  li.append(icon, title);

  const stale = Number(lastIndex?.stale_cards || 0);
  const indexed = Number(lastIndex?.indexed_cards || 0);
  const answered = Number(lastIndex?.answered_cards || 0);
  if (stale > 0 || (answered > 0 && indexed === 0)) {
    const hint = document.createElement("p");
    hint.className = "similar-empty-hint";
    hint.textContent =
      stale > 0
        ? `当前有 ${stale} 张背面待更新，点上方「刷新」可扩大命中范围`
        : "尚未建立背面索引，点上方「刷新」即可开始检索背面覆盖";
    li.append(hint);
  }
  listEl.append(li);
}

function renderError(message) {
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

function buildSnippetBlock(item) {
  const wrap = document.createElement("div");
  wrap.className = "similar-snippet-box";

  if (item.matched_heading) {
    const heading = document.createElement("div");
    heading.className = "similar-heading";
    heading.title = item.matched_heading;
    const hash = document.createElement("span");
    hash.className = "similar-heading-mark";
    hash.textContent = "#";
    const text = document.createElement("span");
    text.className = "similar-heading-text";
    text.textContent = item.matched_heading;
    heading.append(hash, text);
    wrap.append(heading);
  }

  const previewText = formatSnippetPreview(item.matched_text);
  const snippet = document.createElement("p");
  snippet.className = "similar-snippet";
  snippet.textContent = previewText;
  wrap.append(snippet);

  const actions = document.createElement("div");
  actions.className = "similar-card-actions";

  const isLong = previewText.length > 90 || previewText.split("\n").length > 4;
  if (isLong) {
    const toggleBtn = document.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.className = "similar-link-btn";
    toggleBtn.setAttribute("aria-expanded", "false");
    toggleBtn.textContent = "展开";
    toggleBtn.addEventListener("click", () => {
      const expanded = snippet.classList.toggle("is-expanded");
      toggleBtn.setAttribute("aria-expanded", String(expanded));
      toggleBtn.textContent = expanded ? "收起" : "展开";
    });
    actions.append(toggleBtn);
  }

  const copyBtn = document.createElement("button");
  copyBtn.type = "button";
  copyBtn.className = "similar-apply-btn";
  copyBtn.append(createSvgIcon(["M12 5v14", "M5 12h14"], 11));
  const copyLabel = document.createElement("span");
  copyLabel.className = "similar-apply-label";
  copyLabel.textContent = hasBackContent() ? "追加到背面" : "填入背面";
  copyBtn.append(copyLabel);
  copyBtn.addEventListener("click", () => applySnippet(item.matched_text));
  actions.append(copyBtn);

  wrap.append(actions);
  return wrap;
}

function renderItems(items) {
  if (!listEl) return;
  listEl.replaceChildren();
  if (countEl) {
    countEl.textContent = String(items.length);
    countEl.hidden = items.length === 0;
  }
  if (!items.length) {
    renderEmpty();
    return;
  }

  for (const item of items) {
    const hasFront =
      item.front_score !== null && item.front_score !== undefined;
    const hasBack = item.back_score !== null && item.back_score !== undefined;
    const li = document.createElement("li");
    li.className = `similar-card ${hasBack && hasFront ? "is-both" : hasBack ? "is-back" : "is-front"}`;

    const link = document.createElement("a");
    link.className = "similar-front";
    link.href = `/cards/${item.id}`;
    link.target = "_blank";
    link.rel = "noopener";
    if (item.module_path) link.title = item.module_path;
    const titleSpan = document.createElement("span");
    titleSpan.className = "similar-front-text";
    titleSpan.textContent = item.front_md;
    const extIcon = createSvgIcon(["M7 17L17 7", "M9 7h8v8"], 11);
    extIcon.classList.add("similar-ext-icon");
    link.append(titleSpan, extIcon);
    li.append(link);

    li.append(buildScoreRow(item));

    const scoreRatio = Math.max(0, Math.min(1, Number(item.score || 0)));
    const bar = document.createElement("div");
    bar.className = "similar-bar";
    bar.setAttribute("aria-hidden", "true");
    const fill = document.createElement("div");
    fill.className = `similar-bar-fill ${hasBack ? "is-back" : "is-front"}`;
    fill.style.width = `${Math.round(scoreRatio * 100)}%`;
    bar.append(fill);
    li.append(bar);

    if (item.matched_text) {
      li.append(buildSnippetBlock(item));
    }

    listEl.append(li);
  }
}

function renderMissingVector() {
  if (!listEl) return;
  listEl.replaceChildren();
  if (countEl) {
    countEl.textContent = "0";
    countEl.hidden = true;
  }
  const li = document.createElement("li");
  li.className = "similar-empty";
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
  hint.textContent = "不自动补算向量；生成向量后可检索同组相似卡";
  li.append(icon, title, hint);
  listEl.append(li);
}

async function loadSimilar(force = false) {
  if (loading || (loaded && !force)) return;
  loading = true;
  setStatusState("loading", "查找中…");
  renderLoading();
  try {
    const data = await window.cm.fetchJSON(`/api/cards/${cardId}/similar`);
    loaded = true;
    if (typeof data.threshold === "number") lastThreshold = data.threshold;
    if (data.missing_front_vector) {
      renderStatus(data.index);
      renderMissingVector();
      return;
    }
    renderStatus(data.index);
    renderItems(data.items || []);
  } catch (error) {
    setStatusState("error", "加载失败");
    renderError(error.message);
  } finally {
    loading = false;
  }
}

async function refreshIndex() {
  if (refreshing) return;
  refreshing = true;
  if (refreshBtn) {
    refreshBtn.disabled = true;
    refreshBtn.setAttribute("aria-busy", "true");
    refreshBtn.classList.add("is-loading");
  }
  if (refreshLabelEl) refreshLabelEl.textContent = "刷新中";
  try {
    const res = await window.cm.fetchJSON("/api/similar/index-refresh", {
      method: "POST",
    });
    renderStatus(res);
    showToast(
      `索引已更新（处理 ${res.chunked_cards || 0} 张，新增 ${res.embedded_chunks || 0} 块）`,
    );
    await loadSimilar(true);
  } catch (error) {
    showToast(error.message || "刷新背面索引失败", true);
  } finally {
    refreshing = false;
    if (refreshBtn) {
      refreshBtn.disabled = false;
      refreshBtn.removeAttribute("aria-busy");
      refreshBtn.classList.remove("is-loading");
    }
    if (refreshLabelEl) refreshLabelEl.textContent = "刷新";
  }
}

export function initSimilarPanel(handlers) {
  editorHandlers = handlers;
  if (!detailsEl) return;
  detailsEl.addEventListener("toggle", () => {
    if (detailsEl.open) loadSimilar(false);
  });
  if (refreshBtn) {
    refreshBtn.addEventListener("click", (event) => {
      event.preventDefault();
      refreshIndex();
    });
  }
  if (detailsEl.open) loadSimilar(false);
}
