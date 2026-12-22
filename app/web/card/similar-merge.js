import { renderMarkdown } from "./markdown.js";
import { cardId, showToast, state } from "./state.js";

const SVG_NS = "http://www.w3.org/2000/svg";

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

function cardNoteLinks(card) {
  return ((card && card.anki_links) || []).filter((link) => link.anki_note_id);
}

function formatCardMetaLine(card) {
  const status = window.cm.statusMeta(card.status);
  const notes = cardNoteLinks(card).map(
    (link) =>
      `${link.target_name || `目标 ${link.target_id}`} note ${link.anki_note_id}`,
  );
  const parts = [
    card.module_path ? card.module_path.replaceAll("/", " / ") : "未分类",
    status.label,
  ];
  if (card.mention_count > 0) parts.push(`${card.mention_count} 次出现`);
  parts.push(notes.length ? notes.join(" · ") : "无 Anki note");
  return parts.join(" · ");
}

function hasAnyNotes(currentCard, peerCard) {
  return (
    cardNoteLinks(currentCard).length > 0 || cardNoteLinks(peerCard).length > 0
  );
}

function computeBackMode(survivorIsCurrent, backChoice) {
  if (backChoice === "merge") return "merge";
  if (backChoice === "current") {
    return survivorIsCurrent ? "survivor" : "source";
  }
  return survivorIsCurrent ? "source" : "survivor";
}

function buildScorePills(item) {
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
  return pills;
}

export function createSimilarDetailController(containerEl, handlers) {
  let activeItem = null;
  let peerDetail = null;
  let peerLoading = false;
  let peerError = "";
  let requestToken = 0;

  let survivorIsCurrent = true;
  let backChoice = "merge";
  let deleteUnclaimedNotes = false;
  let mergeBusy = false;
  let mergeError = "";
  let doneRedirectUrl = null;

  let applyLabelEl = null;
  let dirtyBoxEl = null;
  let confirmBtnEl = null;
  let cancelBtnEl = null;
  let survivorHintEl = null;

  function isBusy() {
    return mergeBusy;
  }

  function hasRedirectPending() {
    return Boolean(doneRedirectUrl);
  }

  function consumeRedirect() {
    if (!doneRedirectUrl) return false;
    const nextUrl = doneRedirectUrl;
    doneRedirectUrl = null;
    window.location.href = nextUrl;
    return true;
  }

  function hasBackContent() {
    return Boolean(handlers && handlers.getBack().trim());
  }

  function isEditorDirty() {
    return Boolean(handlers && handlers.isDirty && handlers.isDirty());
  }

  function syncDynamicState() {
    if (applyLabelEl) {
      applyLabelEl.textContent = hasBackContent() ? "追加到背面" : "填入背面";
    }
    const dirty = isEditorDirty();
    if (dirtyBoxEl) {
      dirtyBoxEl.hidden = !dirty || Boolean(doneRedirectUrl);
    }
    if (confirmBtnEl && !mergeBusy && !doneRedirectUrl) {
      confirmBtnEl.textContent = dirty ? "先保存并合并" : "确认合并";
      confirmBtnEl.disabled = !peerDetail || peerLoading;
    }
    if (survivorHintEl) {
      survivorHintEl.textContent = survivorIsCurrent
        ? "合并后留在当前卡片（刷新页面），相似卡将被删除并记为别名。"
        : "合并后当前卡片将被删除并记为别名，自动跳转到保留的相似卡。";
    }
  }

  function applySnippet(text) {
    if (!handlers || !text) return;
    const current = handlers.getBack().trim();
    const next = current ? `${current}\n\n---\n\n${text}` : text;
    handlers.setBack(next);
    if (handlers.updateDirty) handlers.updateDirty();
    syncDynamicState();
    showToast(current ? "已追加到背面，记得保存" : "已填入背面，记得保存");
  }

  function renderPlaceholder(title, hint = "") {
    containerEl.replaceChildren();
    const box = document.createElement("div");
    box.className = "similar-detail-empty";
    const t = document.createElement("p");
    t.className = "similar-detail-empty-title";
    t.textContent = title;
    box.append(t);
    if (hint) {
      const h = document.createElement("p");
      h.className = "similar-detail-empty-hint";
      h.textContent = hint;
      box.append(h);
    }
    containerEl.append(box);
  }

  function buildSnippetSection(item) {
    const section = document.createElement("section");
    section.className = "similar-detail-section";

    const head = document.createElement("div");
    head.className = "similar-detail-section-head";
    const title = document.createElement("h4");
    title.textContent = item.matched_heading
      ? `命中片段 · # ${item.matched_heading}`
      : "命中片段";
    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "similar-apply-btn";
    copyBtn.append(createSvgIcon(["M12 5v14", "M5 12h14"], 11));
    applyLabelEl = document.createElement("span");
    applyLabelEl.className = "similar-apply-label";
    applyLabelEl.textContent = hasBackContent() ? "追加到背面" : "填入背面";
    copyBtn.append(applyLabelEl);
    copyBtn.addEventListener("click", () => applySnippet(item.matched_text));
    head.append(title, copyBtn);

    const box = document.createElement("div");
    box.className = "similar-snippet-box";
    const snippet = document.createElement("p");
    snippet.className = "similar-snippet is-expanded";
    snippet.textContent = formatSnippetPreview(item.matched_text);
    box.append(snippet);

    section.append(head, box);
    return section;
  }

  function buildBackPreviewSection() {
    const section = document.createElement("section");
    section.className = "similar-detail-section";
    const head = document.createElement("div");
    head.className = "similar-detail-section-head";
    const title = document.createElement("h4");
    title.textContent = "相似卡完整背面";
    head.append(title);
    section.append(head);

    if (peerLoading) {
      const loading = document.createElement("p");
      loading.className = "similar-detail-muted";
      loading.textContent = "加载完整卡片内容…";
      section.append(loading);
      return section;
    }
    if (peerError) {
      const err = document.createElement("p");
      err.className = "merge-error";
      err.textContent = peerError;
      section.append(err);
      return section;
    }
    if (!peerDetail) return section;

    const backText = (peerDetail.back_md || "").trim();
    if (!backText) {
      const empty = document.createElement("p");
      empty.className = "similar-detail-muted";
      empty.textContent = "（该卡片背面为空）";
      section.append(empty);
      return section;
    }
    const preview = document.createElement("div");
    preview.className = "similar-back-preview markdown-body";
    renderMarkdown(backText, preview);
    section.append(preview);
    return section;
  }

  function buildCompareSummary(currentCard, otherCard) {
    const grid = document.createElement("div");
    grid.className = "similar-compare-grid";

    const entries = [
      { label: "当前卡", card: currentCard },
      { label: "相似卡", card: otherCard },
    ];
    for (const entry of entries) {
      const box = document.createElement("div");
      box.className = "similar-compare-card";
      const tag = document.createElement("span");
      tag.className = "similar-compare-label";
      tag.textContent = entry.label;
      const front = document.createElement("div");
      front.className = "similar-compare-front";
      front.textContent = (entry.card.front_md || "")
        .replace(/\s+/g, " ")
        .slice(0, 120);
      const meta = document.createElement("div");
      meta.className = "similar-compare-meta";
      meta.textContent = formatCardMetaLine(entry.card);
      box.append(tag, front, meta);
      grid.append(box);
    }
    return grid;
  }

  function buildMergeWarnings(currentCard, otherCard) {
    const warnings = ["保留卡保持原有状态。"];
    if ((currentCard.module_path || "") !== (otherCard.module_path || "")) {
      warnings.push("两张卡位于不同模块，合并后保留卡仍留在其原模块。");
    }
    const notesByTarget = new Map();
    for (const card of [currentCard, otherCard]) {
      for (const link of cardNoteLinks(card)) {
        const key = link.target_name || `目标 ${link.target_id}`;
        notesByTarget.set(key, (notesByTarget.get(key) || 0) + 1);
      }
    }
    if (notesByTarget.size > 0) {
      const detail = [...notesByTarget]
        .map(([name, count]) => `${name} ${count} 个`)
        .join("、");
      warnings.push(
        `已关联 Anki note：${detail}。每个目标最多接管 1 个；其余 note 默认不会在 Anki 中自动删除。`,
      );
    }
    const wrap = document.createElement("div");
    wrap.className = "merge-warnings";
    for (const text of warnings) {
      const p = document.createElement("p");
      p.textContent = text;
      wrap.append(p);
    }
    return wrap;
  }

  function buildRadioGroup(name, legendText, options, selectedValue, onPick) {
    const group = document.createElement("fieldset");
    group.className = "similar-radio-group";
    const legend = document.createElement("legend");
    legend.textContent = legendText;
    group.append(legend);

    const row = document.createElement("div");
    row.className = "similar-radio-row";
    for (const opt of options) {
      const label = document.createElement("label");
      label.className = "similar-radio-pill";
      const input = document.createElement("input");
      input.type = "radio";
      input.name = name;
      input.value = opt.value;
      input.checked = opt.value === selectedValue;
      input.addEventListener("change", () => onPick(opt.value));
      const span = document.createElement("span");
      span.textContent = opt.label;
      label.append(input, span);
      row.append(label);
    }
    group.append(row);
    return group;
  }

  async function executeMerge(currentCard, otherCard) {
    if (doneRedirectUrl) {
      consumeRedirect();
      return;
    }
    if (mergeBusy) return;

    if (
      deleteUnclaimedNotes &&
      !window.confirm(
        "将在 Anki 中永久删除未被接管的 note，删除后无法恢复。确认继续合并？",
      )
    ) {
      return;
    }

    mergeBusy = true;
    mergeError = "";
    if (confirmBtnEl) {
      confirmBtnEl.disabled = true;
      confirmBtnEl.textContent = isEditorDirty() ? "保存并合并中…" : "合并中…";
    }
    if (cancelBtnEl) cancelBtnEl.disabled = true;

    try {
      if (isEditorDirty() && handlers && handlers.saveCard) {
        const saved = await handlers.saveCard();
        if (!saved) {
          mergeError = "当前卡片保存失败，已取消合并";
          render();
          return;
        }
      }

      const survivorId = survivorIsCurrent ? cardId : otherCard.id;
      const sourceId = survivorIsCurrent ? otherCard.id : cardId;
      const backMode = computeBackMode(survivorIsCurrent, backChoice);

      const result = await window.cm.fetchJSON("/api/cards/merge", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          survivor_id: survivorId,
          source_ids: [sourceId],
          back_mode: backMode,
          delete_unclaimed_notes: deleteUnclaimedNotes,
        }),
      });

      const nextUrl = `/cards/${result.card.id}`;
      const errors = result.note_delete_errors || [];
      if (errors.length) {
        doneRedirectUrl = nextUrl;
        mergeError = `合并已完成，但以下 Anki note 删除失败，请在 Anki 中手动删除：${errors.join("；")}`;
        render();
        return;
      }

      showToast(
        survivorIsCurrent ? "合并完成，正在刷新当前卡片" : "合并完成，正在跳转",
      );
      window.location.href = nextUrl;
    } catch (error) {
      mergeError = error.message || "合并失败";
      render();
    } finally {
      mergeBusy = false;
      if (confirmBtnEl) confirmBtnEl.disabled = !peerDetail || peerLoading;
      if (cancelBtnEl) cancelBtnEl.disabled = false;
      syncDynamicState();
    }
  }

  function buildMergeSection() {
    const section = document.createElement("section");
    section.className = "similar-detail-section similar-merge-panel";
    const head = document.createElement("div");
    head.className = "similar-detail-section-head";
    const title = document.createElement("h4");
    title.textContent = "与当前卡片合并";
    const hint = document.createElement("span");
    hint.className = "similar-detail-muted";
    hint.textContent = "手动合并，可撤销";
    head.append(title, hint);
    section.append(head);

    if (peerLoading) {
      const p = document.createElement("p");
      p.className = "similar-detail-muted";
      p.textContent = "加载合并信息中…";
      section.append(p);
      return section;
    }
    if (!peerDetail || !state.card) return section;

    const currentCard = state.card;
    section.append(buildCompareSummary(currentCard, peerDetail));

    section.append(
      buildRadioGroup(
        "similar-survivor",
        "保留哪张卡",
        [
          { value: "current", label: "保留当前卡" },
          { value: "similar", label: "保留相似卡" },
        ],
        survivorIsCurrent ? "current" : "similar",
        (val) => {
          survivorIsCurrent = val === "current";
          syncDynamicState();
        },
      ),
    );

    section.append(
      buildRadioGroup(
        "similar-back-mode",
        "背面合并方式",
        [
          { value: "merge", label: "拼接两份（--- 分隔）" },
          { value: "current", label: "仅保留当前卡背面" },
          { value: "similar", label: "仅保留相似卡背面" },
        ],
        backChoice,
        (val) => {
          backChoice = val;
        },
      ),
    );

    survivorHintEl = document.createElement("p");
    survivorHintEl.className = "similar-detail-muted";
    section.append(survivorHintEl);

    if (hasAnyNotes(currentCard, peerDetail)) {
      const opt = document.createElement("label");
      opt.className = "merge-option";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = deleteUnclaimedNotes;
      checkbox.disabled = Boolean(doneRedirectUrl);
      checkbox.addEventListener("change", () => {
        deleteUnclaimedNotes = checkbox.checked;
      });
      const text = document.createElement("span");
      text.textContent = "同时在 Anki 中删除未被接管的 note（不可逆）";
      opt.append(checkbox, text);
      section.append(opt);
    }

    section.append(buildMergeWarnings(currentCard, peerDetail));

    dirtyBoxEl = document.createElement("p");
    dirtyBoxEl.className = "similar-dirty-warning";
    dirtyBoxEl.textContent =
      "当前卡片有未保存修改；为避免丢稿，合并时将先保存当前卡片再执行合并。";
    section.append(dirtyBoxEl);

    if (mergeError) {
      const err = document.createElement("p");
      err.className = "merge-error";
      err.textContent = mergeError;
      section.append(err);
    }

    const actions = document.createElement("div");
    actions.className = "similar-merge-actions";
    if (doneRedirectUrl) {
      const goBtn = document.createElement("button");
      goBtn.type = "button";
      goBtn.textContent = "查看合并后的卡片";
      goBtn.addEventListener("click", () => consumeRedirect());
      actions.append(goBtn);
      confirmBtnEl = goBtn;
      cancelBtnEl = null;
    } else {
      confirmBtnEl = document.createElement("button");
      confirmBtnEl.type = "button";
      confirmBtnEl.addEventListener("click", () =>
        executeMerge(currentCard, peerDetail),
      );
      actions.append(confirmBtnEl);
      cancelBtnEl = null;
    }
    section.append(actions);

    syncDynamicState();
    return section;
  }

  function render() {
    applyLabelEl = null;
    dirtyBoxEl = null;
    confirmBtnEl = null;
    cancelBtnEl = null;
    survivorHintEl = null;

    if (!activeItem) {
      renderPlaceholder(
        "选择左侧相似卡查看详情",
        "可摘录命中片段，或直接与当前卡片合并",
      );
      return;
    }

    containerEl.replaceChildren();

    const header = document.createElement("div");
    header.className = "similar-detail-head";
    const link = document.createElement("a");
    link.className = "similar-detail-title";
    link.href = `/cards/${activeItem.id}`;
    link.target = "_blank";
    link.rel = "noopener";
    const titleSpan = document.createElement("span");
    titleSpan.textContent = activeItem.front_md;
    const extIcon = createSvgIcon(["M7 17L17 7", "M9 7h8v8"], 13);
    extIcon.classList.add("similar-ext-icon");
    link.append(titleSpan, extIcon);

    const meta = document.createElement("div");
    meta.className = "similar-detail-meta";
    meta.append(buildScorePills(activeItem));
    if (activeItem.mention_count > 0) {
      const mc = document.createElement("span");
      mc.className = "similar-mentions";
      mc.textContent = `${activeItem.mention_count} 次出现`;
      meta.append(mc);
    }
    header.append(link, meta);
    containerEl.append(header);

    if (activeItem.matched_text) {
      containerEl.append(buildSnippetSection(activeItem));
    }
    containerEl.append(buildBackPreviewSection());
    containerEl.append(buildMergeSection());
  }

  async function selectItem(item) {
    if (!item) {
      activeItem = null;
      peerDetail = null;
      peerLoading = false;
      peerError = "";
      render();
      return;
    }
    if (mergeBusy || doneRedirectUrl) return;

    activeItem = item;
    peerDetail = null;
    peerError = "";
    peerLoading = true;
    survivorIsCurrent = true;
    backChoice = "merge";
    deleteUnclaimedNotes = false;
    mergeError = "";
    render();

    const token = ++requestToken;
    try {
      const detail = await window.cm.fetchJSON(`/api/cards/${item.id}`);
      if (token !== requestToken) return;
      peerDetail = detail;
    } catch (error) {
      if (token !== requestToken) return;
      peerError = error.message || "加载相似卡详情失败";
    } finally {
      if (token === requestToken) {
        peerLoading = false;
        render();
      }
    }
  }

  function clear() {
    if (doneRedirectUrl) return;
    requestToken += 1;
    activeItem = null;
    peerDetail = null;
    peerLoading = false;
    peerError = "";
    mergeError = "";
    render();
  }

  return {
    selectItem,
    clear,
    syncDynamicState,
    renderPlaceholder,
    isBusy,
    hasRedirectPending,
    consumeRedirect,
  };
}
