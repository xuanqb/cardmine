import { cardId, showToast, state } from "./state.js";

const originBadge = document.getElementById("origin-badge");
const ankiLinksField = document.getElementById("anki-links-field");
const ankiLinkList = document.getElementById("anki-link-list");
const statusSegmented = document.getElementById("status-segmented");
const moduleSelect = document.getElementById("module-select");
const aliasSection = document.getElementById("alias-section");
const aliasList = document.getElementById("alias-list");
const splitOpen = document.getElementById("split-open");

const INFO_FOLD_KEY = "cardmine.card.info_fold.v1";

const CONFLICT_KIND_LABELS = {
  edit: "双方修改",
  duplicate: "正面重复",
  delete_edit: "编辑对删除",
  media: "媒体冲突",
};

function readInfoFoldState() {
  try {
    const raw = localStorage.getItem(INFO_FOLD_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? parsed : {};
  } catch {
    return {};
  }
}

export function initInfoFoldState() {
  const detailsList = Array.from(
    document.querySelectorAll(".info-details[data-fold-key]"),
  );
  if (!detailsList.length) return;
  const saved = readInfoFoldState();
  for (const details of detailsList) {
    const key = details.dataset.foldKey;
    if (key && typeof saved[key] === "boolean") {
      details.open = saved[key];
    }
  }
  let ready = false;
  window.setTimeout(() => {
    ready = true;
  }, 0);
  for (const details of detailsList) {
    details.addEventListener("toggle", () => {
      if (!ready) return;
      const key = details.dataset.foldKey;
      if (!key) return;
      const next = readInfoFoldState();
      next[key] = details.open;
      try {
        localStorage.setItem(INFO_FOLD_KEY, JSON.stringify(next));
      } catch {
        // Ignore storage quota or private-mode errors.
      }
    });
  }
}

export function renderAnkiLinks() {
  const card = state.card;
  const links = card.anki_links || [];
  ankiLinksField.hidden = links.length === 0;
  ankiLinkList.replaceChildren();
  for (const link of links) {
    const label = link.target_name || `目标 ${link.target_id}`;
    const item = document.createElement("li");

    const head = document.createElement("p");
    head.className = "variant-text";
    head.textContent = `${label} · ${link.anki_note_id ? `note ${link.anki_note_id}` : "未关联"}`;
    item.append(head);

    const badges = document.createElement("div");
    badges.className = "flag-actions";
    if (link.detached) {
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = "已移出组";
      badges.append(badge);
    }
    if (link.flag_clear_pending) {
      const badge = document.createElement("span");
      badge.className = "badge flag-pending";
      badge.textContent = "待清除同步";
      badges.append(badge);
    } else if (Number(link.anki_flag) > 0) {
      const flag = window.cm.flagMeta(link.anki_flag);
      const badge = document.createElement("span");
      badge.className = `badge ${flag.className}`;
      badge.textContent = flag.label;
      badges.append(badge);
    }
    if (Number(link.anki_flag) > 0 && !link.flag_clear_pending) {
      const clear = document.createElement("button");
      clear.type = "button";
      clear.className = "ghost alias-remove";
      clear.textContent = "清除旗帜";
      clear.addEventListener("click", async () => {
        clear.disabled = true;
        try {
          state.card = await window.cm.fetchJSON(
            `/api/cards/${card.id}/flag/clear?target_id=${link.target_id}`,
            { method: "POST" },
          );
          renderAnkiLinks();
          showToast("已登记清除，下次推送同步到 Anki");
        } catch (error) {
          clear.disabled = false;
          showToast(error.message || "登记失败", true);
        }
      });
      badges.append(clear);
    }
    item.append(badges);

    if (link.last_error) {
      const error = document.createElement("p");
      error.className = "variant-meta";
      error.textContent = link.last_error;
      item.append(error);
    }
    ankiLinkList.append(item);
  }
}

export function getSelectedStatus() {
  const active = statusSegmented.querySelector("button.active");
  return active ? active.dataset.status : state.card?.status || "draft";
}

export function setSelectedStatus(status) {
  for (const btn of statusSegmented.querySelectorAll("button[data-status]")) {
    const active = btn.dataset.status === status;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-pressed", String(active));
  }
}

export function bindStatusChange(onChange) {
  statusSegmented.addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-status]");
    if (!btn || btn.classList.contains("active")) return;
    setSelectedStatus(btn.dataset.status);
    if (onChange) onChange();
  });
}

export function renderInfo() {
  const card = state.card;
  setSelectedStatus(card.status);
  splitOpen.hidden =
    card.status === "archived" ||
    (card.anki_links || []).some((link) => link.anki_note_id);

  const origin = window.cm.originMeta(card.origin);
  originBadge.className = `badge ${origin.className}`;
  originBadge.textContent = origin.label;

  document.getElementById("fact-mentions").textContent =
    `${card.mention_count} 次`;
  document.getElementById("fact-last").textContent = window.cm.formatTime(
    card.last_mention_at,
  );
  document.getElementById("fact-created").textContent = window.cm.formatTime(
    card.created_at,
  );
  document.getElementById("fact-updated").textContent = window.cm.formatTime(
    card.updated_at,
  );
  renderAnkiLinks();
  document.getElementById("front-view").textContent = card.front_md;
}

function groupVariants(variants) {
  const groups = [];
  const byText = new Map();
  for (const variant of variants) {
    const raw = (variant.raw_text || "").trim();
    const key = raw.toLowerCase();
    let group = byText.get(key);
    if (!group) {
      group = {
        raw_text: raw || variant.raw_text || "",
        count: 0,
        posts: [],
        postKeys: new Set(),
      };
      byText.set(key, group);
      groups.push(group);
    }
    group.count += 1;
    const postKey = variant.post_id
      ? String(variant.post_id)
      : variant.post_title || "未知来源";
    if (!group.postKeys.has(postKey)) {
      group.postKeys.add(postKey);
      group.posts.push({
        id: variant.post_id,
        title: variant.post_title || "未知来源",
        mentionId: variant.id,
      });
    }
  }
  return groups;
}

export function renderVariants() {
  const card = state.card;
  const section = document.getElementById("variant-section");
  const countEl = document.getElementById("variant-count");
  const list = document.getElementById("variant-list");
  const groups = groupVariants(card.variants || []);
  if (section) section.hidden = groups.length === 0;
  if (countEl) countEl.textContent = String(groups.length);
  list.replaceChildren();
  for (const group of groups) {
    const item = document.createElement("li");
    const head = document.createElement("div");
    head.className = "variant-head";
    const text = document.createElement("p");
    text.className = "variant-text";
    text.textContent = group.raw_text;
    head.append(text);
    if (group.count > 1) {
      const count = document.createElement("span");
      count.className = "variant-count";
      count.textContent = `×${group.count}`;
      head.append(count);
    }

    const meta = document.createElement("p");
    meta.className = "variant-meta";
    const shownPosts = group.posts.slice(0, 2);
    shownPosts.forEach((post, idx) => {
      if (idx > 0) meta.append("、");
      if (post.id) {
        const link = document.createElement("a");
        link.href = `/posts/${post.id}?mention=${post.mentionId}`;
        link.textContent = post.title;
        meta.append(link);
      } else {
        meta.append(post.title);
      }
    });
    if (group.posts.length > 2) {
      meta.append(` 等 ${group.posts.length} 篇`);
    }
    item.append(head, meta);
    list.appendChild(item);
  }
}

export function renderSources() {
  const card = state.card;
  const section = document.getElementById("source-section");
  const countEl = document.getElementById("source-count");
  const list = document.getElementById("source-list");
  const sources = card.sources || [];
  if (section) section.hidden = sources.length === 0;
  if (countEl) countEl.textContent = String(sources.length);

  const mentionByPost = new Map();
  for (const variant of card.variants || []) {
    if (variant.post_id && !mentionByPost.has(variant.post_id)) {
      mentionByPost.set(variant.post_id, variant.id);
    }
  }

  list.replaceChildren();
  for (const source of sources) {
    const item = document.createElement("li");
    const link = document.createElement("a");
    if (source.id) {
      const mentionId = mentionByPost.get(source.id);
      link.href = mentionId
        ? `/posts/${source.id}?mention=${mentionId}`
        : `/posts/${source.id}?kp=${cardId}`;
    } else {
      link.href = source.url || "#";
    }
    link.textContent = source.title || source.url || "未命名面经";
    const meta = document.createElement("span");
    meta.className = "variant-meta";
    meta.textContent = ` ${window.cm.formatTime(source.fetched_at)}`;
    item.append(link, meta);
    list.appendChild(item);
  }
}

export function renderAliases() {
  const items = state.card.aliases || [];
  aliasSection.hidden = items.length === 0;
  const countEl = document.getElementById("alias-count");
  if (countEl) countEl.textContent = String(items.length);
  aliasList.replaceChildren();
  for (const alias of items) {
    const item = document.createElement("li");
    const text = document.createElement("p");
    text.className = "variant-text";
    text.textContent = alias.front_md;
    const meta = document.createElement("p");
    meta.className = "variant-meta";
    meta.textContent = [
      alias.module_path || "未分类",
      alias.merge_action_id ? `合并记录 #${alias.merge_action_id}` : "合并来源",
    ].join(" · ");
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "ghost alias-remove";
    remove.textContent = "删除";
    remove.addEventListener("click", async () => {
      const ok = window.confirm(
        `删除这条来源问题？\n\n${alias.front_md}\n\n` +
          "删除后不再用于后续去重，已挂接的卡片不受影响。",
      );
      if (!ok) return;
      try {
        state.card = await window.cm.fetchJSON(
          `/api/cards/${cardId}/aliases/${alias.id}`,
          { method: "DELETE" },
        );
        renderAliases();
        showToast("已删除来源问题");
      } catch (error) {
        showToast(error.message || "删除失败", true);
      }
    });
    item.append(text, meta, remove);
    aliasList.appendChild(item);
  }
}

export function renderConflicts() {
  const items = state.card.conflicts || [];
  const badge = document.getElementById("conflict-badge");
  const section = document.getElementById("conflict-section");
  const list = document.getElementById("conflict-card-list");
  badge.hidden = items.length === 0;
  section.hidden = items.length === 0;
  list.replaceChildren();
  for (const item of items) {
    const entry = document.createElement("li");
    const head = document.createElement("p");
    head.className = "variant-text";
    const kind = CONFLICT_KIND_LABELS[item.kind] || item.kind;
    head.textContent = item.target_name
      ? `${item.target_name} · ${kind}`
      : kind;
    entry.append(head);
    if (item.note) {
      const note = document.createElement("p");
      note.className = "variant-meta";
      note.textContent = item.note;
      entry.append(note);
    }
    const compare = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = "查看两侧内容";
    const body = document.createElement("div");
    body.className = "conflict-compare";
    for (const [title, front, back, deck] of [
      ["系统", item.system_front, item.system_back, item.system_deck],
      ["目标", item.target_front, item.target_back, item.target_deck],
    ]) {
      const block = document.createElement("div");
      const label = document.createElement("span");
      label.className = "conflict-side-label";
      label.textContent = title;
      const pre = document.createElement("pre");
      pre.textContent = [
        `正面：${front || "（空）"}`,
        `背面：${back || "（空）"}`,
        `牌组：${deck || "（空）"}`,
      ].join("\n");
      block.append(label, pre);
      body.append(block);
    }
    compare.append(summary, body);
    entry.append(compare);
    list.appendChild(entry);
  }
}

export function renderModuleOptions(tree) {
  moduleSelect.replaceChildren();
  for (const node of window.cm.flattenModules(tree)) {
    const option = document.createElement("option");
    option.value = String(node.id);
    option.textContent = node.path;
    moduleSelect.appendChild(option);
  }
  if (state.card.module_id) moduleSelect.value = String(state.card.module_id);
}
