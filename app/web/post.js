const { fetchJSON, formatTime } = window.cm;

const postId = Number(window.location.pathname.split("/").pop());
const toast = document.getElementById("toast");
const mentionList = document.getElementById("mention-list");
const cleanBody = document.getElementById("clean-body");
const filterBar = document.getElementById("mention-status-filter");

const STATUS_VALUES = new Set(["draft", "ready", "archived"]);
const FILTER_OPTIONS = [
  { key: "all", label: "全部" },
  { key: "draft", label: "草稿" },
  { key: "ready", label: "已整理" },
  { key: "archived", label: "已归档" },
  { key: "skipped", label: "不可复用" },
];
const FILTER_KEYS = new Set(FILTER_OPTIONS.map((option) => option.key));

const SKIP_REASON_LABELS = {
  personal: "个人经历",
  project: "项目追问",
  scenario: "强场景追问",
  other: "其他",
};

const AI_NOTICE = {
  failed: "切题失败，仍在自动重试",
  abandoned: "已放弃自动切题",
  ignored: "已忽略，不参与自动切题和告警",
};

let toastTimer = null;
let markdown = null;
const mentionMap = new Map();
let activeMentionId = null;
let filterEmpty = null;

function readStatusFilter() {
  const value = new URLSearchParams(window.location.search).get("status");
  return FILTER_KEYS.has(value) ? value : "all";
}

let statusFilter = readStatusFilter();

function persistStatusFilter() {
  const params = new URLSearchParams(window.location.search);
  if (statusFilter === "all") {
    params.delete("status");
  } else {
    params.set("status", statusFilter);
  }
  const query = params.toString();
  window.history.replaceState(
    null,
    "",
    `${window.location.pathname}${query ? `?${query}` : ""}`,
  );
}

function showToast(message, isError = false) {
  toast.textContent = message;
  toast.classList.toggle("error", isError);
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toast.hidden = true;
  }, 2600);
}

function normText(text) {
  return (text || "").toLowerCase().replace(/[^a-z0-9\u4e00-\u9fff]+/g, "");
}

function bigrams(str) {
  if (!str) return new Set();
  if (str.length < 2) return new Set([str]);
  const out = new Set();
  for (let i = 0; i < str.length - 1; i += 1) {
    out.add(str.slice(i, i + 2));
  }
  return out;
}

function matchScore(needle, hay) {
  if (!needle || !hay) return 0;
  if (hay.includes(needle)) return 1;
  if (needle.length >= 14 && hay.includes(needle.slice(0, 14))) return 0.92;
  const nb = bigrams(needle);
  const hb = bigrams(hay);
  if (!nb.size || !hb.size) return 0;
  let hits = 0;
  for (const bg of nb) {
    if (hb.has(bg)) hits += 1;
  }
  const forward = hits / nb.size;
  if (hb.size < 2) return forward;
  let overlap = hits / Math.min(nb.size, hb.size);
  if (hay.length < needle.length) {
    // 原文常是短语，问法是扩写句；按原文长度相对问法做衰减，避免标题抢绑
    overlap *= 0.6 + (0.4 * hay.length) / needle.length;
  }
  return Math.max(forward, overlap);
}

const MATCH_THRESHOLD = 0.42;

function alignMentions(mentions, segments) {
  const unique = [];
  const seen = new Set();
  for (const mention of mentions) {
    const key = normText(mention.raw_text);
    if (!key || seen.has(key)) continue;
    seen.add(key);
    const ctxNorm = normText(mention.context_md);
    unique.push({ key, ctxNorm, ctxHead: ctxNorm.slice(0, 48) });
  }
  const rows = unique.length;
  const cols = segments.length;
  if (!rows || !cols) return new Map();

  const weights = unique.map((item) =>
    segments.map((segment) => {
      const raw = matchScore(item.key, segment.norm);
      const ctx = item.ctxHead
        ? matchScore(item.ctxHead, segment.norm) * 0.94
        : 0;
      const reverse =
        item.ctxNorm &&
        segment.norm.length >= 10 &&
        item.ctxNorm.includes(segment.norm)
          ? 0.82
          : 0;
      return Math.max(raw, ctx, reverse);
    }),
  );

  // 提及与原文段落都按出现顺序单调对齐，全局择优避免错绑后挤掉正确段落
  const dp = Array.from({ length: rows + 1 }, () => new Float64Array(cols + 1));
  const take = Array.from({ length: rows + 1 }, () => new Uint8Array(cols + 1));
  for (let i = 1; i <= rows; i += 1) {
    for (let j = 1; j <= cols; j += 1) {
      let best = dp[i - 1][j];
      let choice = 1;
      if (dp[i][j - 1] > best) {
        best = dp[i][j - 1];
        choice = 2;
      }
      const score = weights[i - 1][j - 1];
      if (score >= MATCH_THRESHOLD) {
        const weighted = dp[i - 1][j - 1] + score * score;
        if (weighted > best) {
          best = weighted;
          choice = 3;
        }
      }
      dp[i][j] = best;
      take[i][j] = choice;
    }
  }

  const matches = new Map();
  let i = rows;
  let j = cols;
  while (i > 0 && j > 0) {
    const choice = take[i][j];
    if (choice === 3) {
      matches.set(unique[i - 1].key, j - 1);
      i -= 1;
      j -= 1;
    } else if (choice === 2) {
      j -= 1;
    } else {
      i -= 1;
    }
  }
  return matches;
}

function segmentCleanBody(root) {
  const blocks = Array.from(
    root.querySelectorAll("p, h1, h2, h3, h4, h5, h6, blockquote, li"),
  ).filter(
    (el) => !el.querySelector("p, h1, h2, h3, h4, h5, h6, blockquote, li, pre"),
  );

  const segments = [];
  for (const block of blocks) {
    if (block.querySelector("br")) {
      const nodes = Array.from(block.childNodes);
      const rebuilt = document.createDocumentFragment();
      let bucket = [];
      const flush = () => {
        if (!bucket.length) return;
        const text = bucket.map((n) => n.textContent || "").join("");
        if (normText(text)) {
          const span = document.createElement("span");
          span.className = "clean-segment";
          for (const node of bucket) span.append(node);
          rebuilt.append(span);
          segments.push({ el: span, norm: normText(text) });
        } else {
          for (const node of bucket) rebuilt.append(node);
        }
        bucket = [];
      };
      for (const node of nodes) {
        if (node.nodeName === "BR") {
          flush();
          rebuilt.append(node);
        } else {
          bucket.push(node);
        }
      }
      flush();
      block.replaceChildren(rebuilt);
    } else {
      const norm = normText(block.textContent);
      if (norm) {
        block.classList.add("clean-segment");
        segments.push({ el: block, norm });
      }
    }
  }
  return segments;
}

function setHoverMention(id, on) {
  const entry = mentionMap.get(String(id));
  if (!entry) return;
  entry.card.classList.toggle("is-hover", on);
  if (entry.seg) entry.seg.classList.toggle("is-hover", on);
}

function activateMention(id, target, behavior = "smooth") {
  const key = String(id);
  if (activeMentionId && activeMentionId !== key) {
    const prev = mentionMap.get(activeMentionId);
    if (prev) {
      prev.card.classList.remove("is-active");
      if (prev.seg) prev.seg.classList.remove("is-active");
    }
  }
  activeMentionId = key;
  const entry = mentionMap.get(key);
  if (!entry) return;
  entry.card.classList.add("is-active");
  if (entry.seg) entry.seg.classList.add("is-active");

  if (target === "both") {
    const twoCol = window.matchMedia("(min-width: 1021px)").matches;
    if (twoCol) {
      entry.card.scrollIntoView({ behavior, block: "center" });
      if (entry.seg) {
        entry.seg.scrollIntoView({ behavior, block: "center" });
      }
    } else {
      (entry.seg || entry.card).scrollIntoView({
        behavior,
        block: "center",
      });
    }
  } else if (target === "right" && entry.seg) {
    entry.seg.scrollIntoView({ behavior, block: "center" });
  } else if (target === "left") {
    entry.card.scrollIntoView({ behavior, block: "center" });
  }
}

function linkMentions(mentions, segments) {
  const matches = alignMentions(mentions, segments);
  const bound = new Set();

  mentions.forEach((mention, idx) => {
    const entry = mentionMap.get(String(mention.id));
    if (!entry) return;
    const segIdx = matches.get(normText(mention.raw_text));
    if (segIdx === undefined) return;

    const segEl = segments[segIdx].el;
    entry.seg = segEl;
    if (entry.locateBtn) entry.locateBtn.hidden = false;
    if (bound.has(segIdx)) return;
    bound.add(segIdx);

    const seq = mention.seq || idx + 1;
    segEl.classList.add("clean-linked");
    segEl.dataset.mentionId = String(mention.id);

    const anchor = document.createElement("button");
    anchor.type = "button";
    anchor.className = "clean-seq";
    anchor.textContent = `#${seq}`;
    anchor.title = `定位到左侧第 ${seq} 题`;
    segEl.prepend(anchor);

    segEl.addEventListener("mouseenter", () =>
      setHoverMention(mention.id, true),
    );
    segEl.addEventListener("mouseleave", () =>
      setHoverMention(mention.id, false),
    );
    segEl.addEventListener("click", (event) => {
      if (event.target.closest("a")) return;
      activateMention(mention.id, "left");
    });
  });
}

function renderMarkdown(source) {
  if (!window.markdownit) {
    cleanBody.textContent = source;
    return [];
  }
  if (!markdown) {
    markdown = window.markdownit({
      html: false,
      linkify: true,
      breaks: true,
      highlight(code, lang) {
        const escaped = markdown.utils.escapeHtml(code);
        if (lang && window.hljs && window.hljs.getLanguage(lang)) {
          try {
            return `<pre class="hljs"><code>${
              window.hljs.highlight(code, {
                language: lang,
                ignoreIllegals: true,
              }).value
            }</code></pre>`;
          } catch (error) {
            return `<pre class="hljs"><code>${escaped}</code></pre>`;
          }
        }
        return `<pre class="hljs"><code>${escaped}</code></pre>`;
      },
    });
  }
  cleanBody.innerHTML = markdown.render(source || "");
  cleanBody.querySelectorAll("img").forEach((image) => {
    const src = image.getAttribute("src") || "";
    if (src && !/^(?:[a-z]+:|\/|#)/i.test(src)) {
      image.src = `/media/${encodeURIComponent(src)}`;
    }
  });
  return segmentCleanBody(cleanBody);
}

function renderMeta(post) {
  document.title = `cardmine · ${post.title.slice(0, 20)}`;
  document.getElementById("post-title").textContent = post.title;
  const allMentions = post.mentions || [];
  const activeMentions = allMentions.filter(
    (item) => item.status !== "skipped",
  );
  const skippedCount = allMentions.length - activeMentions.length;
  const questionCount = new Set(
    activeMentions.map((item) => normText(item.raw_text) || item.raw_text),
  ).size;
  const mentionTotal = activeMentions.length;
  const meta = [
    post.feed_name,
    post.author || "匿名",
    formatTime(post.fetched_at),
    mentionTotal > questionCount
      ? `${questionCount} 个问题 · ${mentionTotal} 条提及`
      : `${questionCount} 个问题`,
  ];
  if (skippedCount > 0) meta.push(`${skippedCount} 条不可复用`);
  document.getElementById("post-meta").textContent = meta.join(" · ");
}

function mentionStatusKey(mention) {
  if (mention.status === "skipped") return "skipped";
  return mention.kp_id && STATUS_VALUES.has(mention.kp_status)
    ? mention.kp_status
    : "unlinked";
}

function renderStatusFilter(mentions) {
  if (!filterBar) return;
  filterBar.replaceChildren();
  if (!mentions.length) {
    filterBar.hidden = true;
    return;
  }
  filterBar.hidden = false;
  const counts = {
    all: mentions.length,
    draft: 0,
    ready: 0,
    archived: 0,
    skipped: 0,
  };
  for (const mention of mentions) {
    const key = mentionStatusKey(mention);
    if (key !== "unlinked") counts[key] += 1;
  }
  for (const option of FILTER_OPTIONS) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip";
    chip.dataset.status = option.key === "all" ? "" : option.key;
    chip.textContent = `${option.label} ${counts[option.key]}`;
    chip.addEventListener("click", () => {
      if (statusFilter === option.key) return;
      statusFilter = option.key;
      persistStatusFilter();
      applyStatusFilter();
    });
    filterBar.append(chip);
  }
}

function applyStatusFilter() {
  for (const chip of filterBar ? filterBar.querySelectorAll(".chip") : []) {
    const key = chip.dataset.status || "all";
    const active = key === statusFilter;
    chip.classList.toggle("active", active);
    chip.setAttribute("aria-pressed", String(active));
  }
  let visible = 0;
  for (const [id, entry] of mentionMap.entries()) {
    const show = statusFilter === "all" || entry.status === statusFilter;
    entry.card.hidden = !show;
    if (show) visible += 1;
    if (!show && activeMentionId === id) {
      entry.card.classList.remove("is-active");
      if (entry.seg) entry.seg.classList.remove("is-active");
      activeMentionId = null;
    }
  }
  if (filterEmpty) filterEmpty.hidden = visible > 0;
}

function resetStatusFilter() {
  statusFilter = "all";
  persistStatusFilter();
  applyStatusFilter();
}

function renderMentions(mentions) {
  mentionMap.clear();
  mentionList.replaceChildren();
  filterEmpty = null;
  if (!mentions.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "这篇面经还没有抽取到问题。";
    mentionList.append(empty);
    return;
  }

  mentions.forEach((mention, idx) => {
    const seq = mention.seq || idx + 1;
    const statusKey = mentionStatusKey(mention);
    const card = document.createElement("article");
    card.className = "mention-card";
    card.dataset.mentionId = String(mention.id);
    card.dataset.cardStatus = statusKey;

    const head = document.createElement("div");
    head.className = "mention-head";

    const titleWrap = document.createElement("div");
    titleWrap.className = "mention-title-wrap";

    const seqBadge = document.createElement("span");
    seqBadge.className = "mention-seq";
    seqBadge.textContent = `#${seq}`;

    const title = document.createElement(mention.kp_id ? "a" : "span");
    title.className = "mention-title";
    title.textContent =
      mention.kp_id && mention.kp_front ? mention.kp_front : mention.raw_text;
    if (mention.kp_id) {
      title.href = `/cards/${mention.kp_id}`;
    }
    titleWrap.append(seqBadge, title);

    const badges = document.createElement("div");
    badges.className = "mention-badges";
    if (statusKey === "skipped") {
      const skipBadge = document.createElement("span");
      skipBadge.className = "badge mention-status skipped";
      skipBadge.textContent = "不可复用";
      badges.append(skipBadge);
    } else if (statusKey !== "unlinked") {
      const status = window.cm.statusMeta(mention.kp_status);
      const statusBadge = document.createElement("span");
      statusBadge.className = `badge mention-status ${status.className}`;
      statusBadge.textContent = status.label;
      badges.append(statusBadge);
    }
    const count = Number(mention.mention_count);
    if (mention.kp_id && Number.isFinite(count) && count > 0) {
      const countBadge = document.createElement("span");
      countBadge.className =
        count >= 2 ? "badge mention-count is-hot" : "badge mention-count";
      countBadge.textContent = `出现 ${count} 次`;
      badges.append(countBadge);
    }
    const locateBtn = document.createElement("button");
    locateBtn.type = "button";
    locateBtn.className = "ghost mention-locate";
    locateBtn.textContent = "定位原文";
    locateBtn.hidden = true;
    locateBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      activateMention(mention.id, "right");
    });
    badges.append(locateBtn);

    head.append(titleWrap, badges);
    card.append(head);

    if (mention.context_md) {
      const context = document.createElement("p");
      context.className = "mention-context";
      context.textContent = mention.context_md;
      card.append(context);
    }

    if (statusKey === "skipped") {
      const reasonLabel =
        SKIP_REASON_LABELS[mention.skip_reason] || SKIP_REASON_LABELS.other;
      const reasonLine = document.createElement("p");
      reasonLine.className = "mention-skip-reason";
      reasonLine.textContent = mention.skip_detail
        ? `不可复用原因：${reasonLabel} · ${mention.skip_detail}`
        : `不可复用原因：${reasonLabel}`;
      card.append(reasonLine);
    }

    if (
      mention.kp_id &&
      normText(mention.kp_front) !== normText(mention.raw_text)
    ) {
      const rawLine = document.createElement("p");
      rawLine.className = "mention-raw";
      rawLine.textContent = `面经原文：${mention.raw_text}`;
      card.append(rawLine);
    }

    card.addEventListener("mouseenter", () =>
      setHoverMention(mention.id, true),
    );
    card.addEventListener("mouseleave", () =>
      setHoverMention(mention.id, false),
    );
    card.addEventListener("click", (event) => {
      if (event.target.closest("a, button")) return;
      activateMention(mention.id, "right");
    });

    mentionMap.set(String(mention.id), {
      card,
      seg: null,
      locateBtn,
      status: statusKey,
    });
    mentionList.append(card);
  });

  filterEmpty = document.createElement("div");
  filterEmpty.className = "mention-filter-empty";
  filterEmpty.hidden = true;
  const emptyText = document.createElement("p");
  emptyText.textContent = "没有该状态的提及。";
  const resetBtn = document.createElement("button");
  resetBtn.type = "button";
  resetBtn.className = "ghost";
  resetBtn.textContent = "查看全部";
  resetBtn.addEventListener("click", resetStatusFilter);
  filterEmpty.append(emptyText, resetBtn);
  mentionList.append(filterEmpty);
}

function locateFromQuery(mentions) {
  const params = new URLSearchParams(window.location.search);
  const mentionId = params.get("mention");
  const mentionEntry = mentionMap.get(mentionId);
  if (mentionEntry && !mentionEntry.card.hidden) {
    requestAnimationFrame(() => activateMention(mentionId, "both", "auto"));
    return;
  }
  const kpId = params.get("kp");
  if (kpId) {
    const matched = mentions.find((item) => String(item.kp_id) === kpId);
    const matchedEntry = matched && mentionMap.get(String(matched.id));
    if (matchedEntry && !matchedEntry.card.hidden) {
      requestAnimationFrame(() => activateMention(matched.id, "both", "auto"));
    }
  }
}

function renderAiNotice(post) {
  const old = document.getElementById("ai-notice");
  if (old) old.remove();
  const label = AI_NOTICE[post.ai_status];
  if (!label) return;
  const isIgnored = post.ai_status === "ignored";
  const box = document.createElement("div");
  box.id = "ai-notice";
  box.className = isIgnored ? "ai-notice ignored" : "ai-notice";
  const title = document.createElement("p");
  title.className = "ai-notice-title";
  const attemptLabel = post.ai_attempts
    ? `${isIgnored ? "曾失败" : "已失败"} ${post.ai_attempts} 次`
    : "";
  title.textContent = [label, attemptLabel].filter(Boolean).join(" · ");
  const detail = document.createElement("p");
  detail.className = "ai-notice-detail";
  detail.textContent = post.ai_error || "暂无错误信息";

  const actions = document.createElement("div");
  actions.className = "ai-notice-actions";

  const retryButton = document.createElement("button");
  retryButton.type = "button";
  retryButton.id = "ai-retry";
  retryButton.textContent = "重新切题";
  retryButton.addEventListener("click", retryExtract);
  actions.append(retryButton);

  if (isIgnored) {
    const unignoreButton = document.createElement("button");
    unignoreButton.type = "button";
    unignoreButton.id = "ai-unignore";
    unignoreButton.className = "ghost";
    unignoreButton.textContent = "取消忽略";
    unignoreButton.addEventListener("click", () => toggleIgnore(post, false));
    actions.append(unignoreButton);
  } else {
    const ignoreButton = document.createElement("button");
    ignoreButton.type = "button";
    ignoreButton.id = "ai-ignore";
    ignoreButton.className = "ghost";
    ignoreButton.textContent = "忽略";
    ignoreButton.addEventListener("click", () => toggleIgnore(post, true));
    actions.append(ignoreButton);
  }

  if (post.is_manual) {
    const deleteButton = document.createElement("button");
    deleteButton.type = "button";
    deleteButton.id = "ai-delete";
    deleteButton.className = "ghost danger";
    deleteButton.textContent = "删除";
    deleteButton.addEventListener("click", deleteManualPost);
    actions.append(deleteButton);
  }

  box.append(title, detail, actions);
  document.getElementById("post-meta").after(box);
}

function setAiNoticeBusy(disabled) {
  const box = document.getElementById("ai-notice");
  if (!box) return;
  for (const btn of box.querySelectorAll("button")) {
    btn.disabled = disabled;
  }
}

async function toggleIgnore(post, ignore) {
  setAiNoticeBusy(true);
  try {
    const action = ignore ? "ignore" : "unignore";
    const result = await fetchJSON(`/api/posts/${postId}/${action}`, {
      method: "POST",
    });
    showToast(ignore ? "已忽略该面经" : "已取消忽略，恢复为已放弃状态");
    renderAiNotice({ ...post, ai_status: result.ai_status });
  } catch (error) {
    showToast(error.message || (ignore ? "忽略失败" : "取消忽略失败"), true);
    setAiNoticeBusy(false);
  }
}

async function deleteManualPost() {
  if (
    !window.confirm(
      "删除这篇手动导入的面经？其独占的未作答草稿卡片也会一并删除。",
    )
  ) {
    return;
  }
  setAiNoticeBusy(true);
  try {
    const result = await fetchJSON(`/api/imports/posts/${postId}`, {
      method: "DELETE",
    });
    showToast(
      result.removed_cards
        ? `已删除面经及 ${result.removed_cards} 张独占草稿卡`
        : "已删除面经",
    );
    window.location.href = "/posts";
  } catch (error) {
    showToast(error.message || "删除失败", true);
    setAiNoticeBusy(false);
  }
}

async function retryExtract() {
  const button = document.getElementById("ai-retry");
  if (!button) return;
  setAiNoticeBusy(true);
  button.textContent = "切题中…";
  try {
    const result = await fetchJSON(`/api/posts/${postId}/retry-extract`, {
      method: "POST",
    });
    showToast(
      result.mentions
        ? `重新切题完成，抽取 ${result.mentions} 个问题`
        : "重新切题完成，仍没有抽取到问题",
      !result.mentions,
    );
    window.location.reload();
  } catch (error) {
    showToast(error.message || "重新切题失败", true);
    setAiNoticeBusy(false);
    button.textContent = "重新切题";
  }
}

async function init() {
  try {
    const post = await fetchJSON(`/api/posts/${postId}`);
    renderMeta(post);
    renderAiNotice(post);
    renderMentions(post.mentions);
    renderStatusFilter(post.mentions || []);
    applyStatusFilter();
    const segments = renderMarkdown(post.clean_md);
    linkMentions(post.mentions || [], segments);
    locateFromQuery(post.mentions || []);
  } catch (error) {
    showToast(error.message || "面经加载失败", true);
  }
}

init();
