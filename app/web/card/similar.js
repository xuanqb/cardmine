import { cardId, showToast } from "./state.js";

const detailsEl = document.getElementById("similar-details");
const countEl = document.getElementById("similar-count");
const statusEl = document.getElementById("similar-status");
const refreshBtn = document.getElementById("similar-refresh");
const listEl = document.getElementById("similar-list");

let loaded = false;
let loading = false;
let refreshing = false;
let editorHandlers = null;

function formatPercent(value) {
  return `${(Number(value || 0) * 100).toFixed(0)}%`;
}

function renderStatus(index) {
  if (!statusEl || !index) return;
  const answered = Number(index.answered_cards || 0);
  const indexed = Number(index.indexed_cards || 0);
  const stale = Number(index.stale_cards || 0);
  const text =
    stale > 0
      ? `背面索引 ${indexed}/${answered}（${stale} 待更新）`
      : `背面索引 ${indexed}/${answered}`;
  statusEl.textContent = text;
}

function applySnippet(text) {
  if (!editorHandlers || !text) return;
  const current = editorHandlers.getBack().trim();
  const next = current ? `${current}\n\n---\n\n${text}` : text;
  editorHandlers.setBack(next);
  if (editorHandlers.updateDirty) editorHandlers.updateDirty();
  showToast(current ? "已追加到背面，记得保存" : "已填入背面，记得保存");
}

function renderItems(items) {
  if (!listEl) return;
  listEl.replaceChildren();
  if (countEl) {
    countEl.textContent = String(items.length);
    countEl.hidden = items.length === 0;
  }
  if (!items.length) {
    const empty = document.createElement("p");
    empty.className = "muted alias-hint";
    empty.textContent = "同组未找到相似度 ≥ 65% 的卡片。";
    listEl.append(empty);
    return;
  }

  for (const item of items) {
    const li = document.createElement("li");
    li.className = "similar-item";

    const link = document.createElement("a");
    link.className = "similar-front";
    link.href = `/cards/${item.id}`;
    link.target = "_blank";
    link.rel = "noopener";
    link.textContent = item.front_md;
    li.append(link);

    const meta = document.createElement("div");
    meta.className = "similar-meta";
    if (item.front_score !== null && item.front_score !== undefined) {
      const tag = document.createElement("span");
      tag.className = "badge";
      tag.textContent = `正面 ${formatPercent(item.front_score)}`;
      meta.append(tag);
    }
    if (item.back_score !== null && item.back_score !== undefined) {
      const tag = document.createElement("span");
      tag.className = "badge ready";
      tag.textContent = `背面 ${formatPercent(item.back_score)}`;
      meta.append(tag);
    }
    if (item.mention_count > 0) {
      const mc = document.createElement("span");
      mc.className = "variant-meta";
      mc.textContent = `${item.mention_count} 次`;
      meta.append(mc);
    }
    li.append(meta);

    if (item.matched_text) {
      if (item.matched_heading) {
        const heading = document.createElement("p");
        heading.className = "variant-meta similar-heading";
        heading.textContent = `小节：${item.matched_heading}`;
        li.append(heading);
      }
      const snippet = document.createElement("p");
      snippet.className = "similar-snippet";
      snippet.textContent = item.matched_text;
      li.append(snippet);

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "ghost alias-remove";
      copyBtn.textContent =
        editorHandlers && editorHandlers.getBack().trim()
          ? "追加到背面"
          : "填入背面";
      copyBtn.addEventListener("click", () => applySnippet(item.matched_text));
      li.append(copyBtn);
    }

    listEl.append(li);
  }
}

async function loadSimilar(force = false) {
  if (loading || (loaded && !force)) return;
  loading = true;
  if (statusEl) statusEl.textContent = "查找中…";
  try {
    const data = await window.cm.fetchJSON(`/api/cards/${cardId}/similar`);
    loaded = true;
    renderStatus(data.index);
    renderItems(data.items || []);
  } catch (error) {
    if (statusEl) statusEl.textContent = "加载失败";
    if (listEl) {
      listEl.replaceChildren();
      const msg = document.createElement("p");
      msg.className = "muted alias-hint";
      msg.textContent = error.message || "查找相似卡失败";
      listEl.append(msg);
    }
  } finally {
    loading = false;
  }
}

async function refreshIndex() {
  if (refreshing) return;
  refreshing = true;
  if (refreshBtn) {
    refreshBtn.disabled = true;
    refreshBtn.textContent = "刷新中…";
  }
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
      refreshBtn.textContent = "刷新索引";
    }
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
}
