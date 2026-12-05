const { fetchJSON, formatTime } = window.cm;

const postId = Number(window.location.pathname.split("/").pop());
const toast = document.getElementById("toast");
const mentionList = document.getElementById("mention-list");
const cleanBody = document.getElementById("clean-body");

const TOPIC_LABELS = {
  tech: "技术",
  algo: "算法",
  nontech: "非技术",
};

const AI_NOTICE = {
  failed: "切题失败，仍在自动重试",
  abandoned: "已放弃自动切题",
};

let toastTimer = null;
let markdown = null;
const mentionMap = new Map();
let activeMentionId = null;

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

function containmentScore(needle, hay) {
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
  return hits / nb.size;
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

function activateMention(id, target) {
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
      entry.card.scrollIntoView({ behavior: "smooth", block: "center" });
      if (entry.seg) {
        entry.seg.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    } else {
      (entry.seg || entry.card).scrollIntoView({
        behavior: "smooth",
        block: "center",
      });
    }
  } else if (target === "right" && entry.seg) {
    entry.seg.scrollIntoView({ behavior: "smooth", block: "center" });
  } else if (target === "left") {
    entry.card.scrollIntoView({ behavior: "smooth", block: "center" });
  }
}

function linkMentions(mentions, segments) {
  const used = new Set();
  const boundByText = new Map();
  let cursor = 0;

  mentions.forEach((mention, idx) => {
    const entry = mentionMap.get(String(mention.id));
    if (!entry || entry.seg) return;

    const rawNorm = normText(mention.raw_text);
    const bound = boundByText.get(rawNorm);
    if (bound) {
      entry.seg = bound;
      return;
    }
    const ctxNorm = normText(mention.context_md);
    const ctxHead = ctxNorm.slice(0, 48);

    let bestIdx = -1;
    let bestScore = 0;

    for (let i = 0; i < segments.length; i += 1) {
      if (used.has(i)) continue;
      const segNorm = segments[i].norm;
      const rawScore = containmentScore(rawNorm, segNorm);
      const ctxScore = ctxHead ? containmentScore(ctxHead, segNorm) * 0.94 : 0;
      const reverseCtx =
        ctxNorm && segNorm.length >= 10 && ctxNorm.includes(segNorm) ? 0.82 : 0;
      let score = Math.max(rawScore, ctxScore, reverseCtx);
      if (score >= 0.42 && i >= cursor) score += 0.03;
      if (score > bestScore) {
        bestScore = score;
        bestIdx = i;
      }
    }

    if (bestIdx === -1 || bestScore < 0.42) return;
    used.add(bestIdx);
    cursor = bestIdx;

    const segEl = segments[bestIdx].el;
    const seq = mention.seq || idx + 1;
    segEl.classList.add("clean-linked");
    segEl.dataset.mentionId = String(mention.id);

    const anchor = document.createElement("button");
    anchor.type = "button";
    anchor.className = "clean-seq";
    anchor.textContent = `#${seq}`;
    anchor.title = `定位到左侧第 ${seq} 题`;
    segEl.prepend(anchor);

    segEl.addEventListener("mouseenter", () => setHoverMention(mention.id, true));
    segEl.addEventListener("mouseleave", () => setHoverMention(mention.id, false));
    segEl.addEventListener("click", (event) => {
      if (event.target.closest("a")) return;
      activateMention(mention.id, "left");
    });

    entry.seg = segEl;
    boundByText.set(rawNorm, segEl);
    if (entry.locateBtn) entry.locateBtn.hidden = false;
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
            return `<pre class="hljs"><code>${window.hljs.highlight(code, {
              language: lang,
              ignoreIllegals: true,
            }).value}</code></pre>`;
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
  const questionCount = new Set(
    (post.mentions || []).map((item) => normText(item.raw_text) || item.raw_text),
  ).size;
  const mentionTotal = (post.mentions || []).length;
  const meta = [
    post.feed_name,
    post.author || "匿名",
    formatTime(post.fetched_at),
    mentionTotal > questionCount
      ? `${questionCount} 个问题 · ${mentionTotal} 条提及`
      : `${questionCount} 个问题`,
  ];
  document.getElementById("post-meta").textContent = meta.join(" · ");
}

function topicLabel(mention) {
  if (mention.topic === "nontech") {
    return mention.subtype === "personal" ? "个人题" : "模板题";
  }
  return TOPIC_LABELS[mention.topic] || mention.topic;
}

function renderMentions(mentions) {
  mentionMap.clear();
  mentionList.replaceChildren();
  if (!mentions.length) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent = "这篇面经还没有抽取到问题。";
    mentionList.append(empty);
    return;
  }

  mentions.forEach((mention, idx) => {
    const seq = mention.seq || idx + 1;
    const card = document.createElement("article");
    card.className = "mention-card";
    card.dataset.mentionId = String(mention.id);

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
    const topic = document.createElement("span");
    topic.className = `badge topic-${mention.topic}`;
    topic.textContent = topicLabel(mention);
    badges.append(topic);
    if (mention.section) {
      const section = document.createElement("span");
      section.className = "badge";
      section.textContent = mention.section;
      badges.append(section);
    }
    if (mention.status === "pending") {
      const pending = document.createElement("span");
      pending.className = "badge draft";
      pending.textContent = "待确认";
      badges.append(pending);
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

    if (
      mention.kp_id &&
      normText(mention.kp_front) !== normText(mention.raw_text)
    ) {
      const rawLine = document.createElement("p");
      rawLine.className = "mention-raw";
      rawLine.textContent = `面经原文：${mention.raw_text}`;
      card.append(rawLine);
    }

    card.addEventListener("mouseenter", () => setHoverMention(mention.id, true));
    card.addEventListener("mouseleave", () => setHoverMention(mention.id, false));
    card.addEventListener("click", (event) => {
      if (event.target.closest("a, button")) return;
      activateMention(mention.id, "right");
    });

    mentionMap.set(String(mention.id), { card, seg: null, locateBtn });
    mentionList.append(card);
  });
}

function locateFromQuery(mentions) {
  const params = new URLSearchParams(window.location.search);
  const mentionId = params.get("mention");
  if (mentionId && mentionMap.has(mentionId)) {
    requestAnimationFrame(() => activateMention(mentionId, "both"));
    return;
  }
  const kpId = params.get("kp");
  if (kpId) {
    const matched = mentions.find((item) => String(item.kp_id) === kpId);
    if (matched) {
      requestAnimationFrame(() => activateMention(matched.id, "both"));
    }
  }
}

function renderAiNotice(post) {
  const old = document.getElementById("ai-notice");
  if (old) old.remove();
  const label = AI_NOTICE[post.ai_status];
  if (!label) return;
  const box = document.createElement("div");
  box.id = "ai-notice";
  box.className = "ai-notice";
  const title = document.createElement("p");
  title.className = "ai-notice-title";
  title.textContent = [
    label,
    post.ai_attempts ? `已失败 ${post.ai_attempts} 次` : "",
  ]
    .filter(Boolean)
    .join(" · ");
  const detail = document.createElement("p");
  detail.className = "ai-notice-detail";
  detail.textContent = post.ai_error || "暂无错误信息";
  const button = document.createElement("button");
  button.type = "button";
  button.id = "ai-retry";
  button.textContent = "重新切题";
  button.addEventListener("click", retryExtract);
  box.append(title, detail, button);
  document.getElementById("post-meta").after(box);
}

async function retryExtract() {
  const button = document.getElementById("ai-retry");
  if (!button) return;
  button.disabled = true;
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
    button.disabled = false;
    button.textContent = "重新切题";
  }
}

async function init() {
  try {
    const post = await fetchJSON(`/api/posts/${postId}`);
    renderMeta(post);
    renderAiNotice(post);
    renderMentions(post.mentions);
    const segments = renderMarkdown(post.clean_md);
    linkMentions(post.mentions || [], segments);
    locateFromQuery(post.mentions || []);
  } catch (error) {
    showToast(error.message || "面经加载失败", true);
  }
}

init();
