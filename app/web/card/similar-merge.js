import { renderMarkdown } from "./markdown.js";
import { cardId, showToast, state } from "./state.js";

function formatPercent(value) {
  return `${(Number(value || 0) * 100).toFixed(1)}%`;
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

function makeBadge(label, className) {
  const el = document.createElement("span");
  el.className = className ? `badge ${className}` : "badge";
  el.textContent = label;
  return el;
}

function sideLabel(isCurrent, survivorIsCurrent) {
  if (isCurrent === survivorIsCurrent) {
    return isCurrent ? "当前卡 · 保留" : "相似卡 · 保留";
  }
  return isCurrent ? "当前卡 · 合并后删除" : "相似卡 · 合并后删除";
}

function formatModuleAndNotes(card) {
  const notes = cardNoteLinks(card).map(
    (link) =>
      `${link.target_name || `目标 ${link.target_id}`} note ${link.anki_note_id}`,
  );
  const parts = [
    card.module_path ? card.module_path.replaceAll("/", " / ") : "未分类",
  ];
  if (card.mention_count > 0) parts.push(`${card.mention_count} 次`);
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

function buildComparePane(card, isCurrent, survivorIsCurrent, backOverride) {
  const pane = document.createElement("div");
  pane.className = "compare-pane";

  const head = document.createElement("div");
  head.className = "compare-head";
  const label = document.createElement("span");
  label.className = "compare-label";
  label.textContent = sideLabel(isCurrent, survivorIsCurrent);
  const meta = window.cm.statusMeta(card.status);
  head.append(label, makeBadge(meta.label, meta.className));

  const info = document.createElement("p");
  info.className = "compare-module";
  info.textContent = formatModuleAndNotes(card);

  const front = document.createElement("a");
  front.className = "compare-front";
  front.href = `/cards/${card.id}`;
  front.target = "_blank";
  front.rel = "noopener";
  front.textContent = card.front_md || "";

  const backText = (
    backOverride !== undefined ? backOverride : card.back_md || ""
  ).trim();
  let backEl;
  if (backText) {
    backEl = document.createElement("div");
    backEl.className = "compare-back similar-compare-back markdown-body";
    renderMarkdown(backText, backEl);
  } else {
    backEl = document.createElement("p");
    backEl.className = "compare-back";
    backEl.textContent = "（背面为空）";
  }

  pane.append(head, info, front, backEl);
  return pane;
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

  let applyBtnEl = null;
  let dirtyBoxEl = null;
  let backModeRowEl = null;
  let confirmBtnEl = null;
  let currentPaneEl = null;
  let peerPaneEl = null;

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

  function bothBacksNonEmpty() {
    const peerBack = (peerDetail && peerDetail.back_md) || "";
    return hasBackContent() && Boolean(peerBack.trim());
  }

  function syncDynamicState() {
    if (applyBtnEl) {
      applyBtnEl.textContent = hasBackContent() ? "追加到背面" : "填入背面";
    }
    if (backModeRowEl) {
      const showBackMode = bothBacksNonEmpty();
      backModeRowEl.hidden = !showBackMode;
      if (!showBackMode) backChoice = "merge";
    }
    if (currentPaneEl) {
      const lbl = currentPaneEl.querySelector(".compare-label");
      if (lbl) lbl.textContent = sideLabel(true, survivorIsCurrent);
    }
    if (peerPaneEl) {
      const lbl = peerPaneEl.querySelector(".compare-label");
      if (lbl) lbl.textContent = sideLabel(false, survivorIsCurrent);
    }
    const dirty = isEditorDirty();
    if (dirtyBoxEl) {
      dirtyBoxEl.hidden = !dirty || Boolean(doneRedirectUrl);
    }
    if (confirmBtnEl && !mergeBusy && !doneRedirectUrl) {
      confirmBtnEl.textContent = dirty ? "先保存并合并" : "确认合并";
      confirmBtnEl.disabled = !peerDetail || peerLoading;
    }
  }

  function applySnippet(text) {
    if (!handlers || !text) return;
    const current = handlers.getBack().trim();
    const next = current ? `${current}\n\n---\n\n${text}` : text;
    handlers.setBack(next);
    if (handlers.updateDirty) handlers.updateDirty();
    render();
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

  function buildHead(item) {
    const head = document.createElement("div");
    head.className = "candidate-head";

    const idSpan = document.createElement("span");
    idSpan.className = "similar-head-id";
    idSpan.textContent = `#${item.id}`;
    head.append(idSpan);

    const score = document.createElement("span");
    score.className = "candidate-score";
    score.textContent = `相似度 ${formatPercent(item.score)}`;
    head.append(score);

    if (item.front_score !== null && item.front_score !== undefined) {
      const tag = document.createElement("span");
      tag.className = "candidate-tag";
      tag.textContent = `正面 ${formatPercent(item.front_score)}`;
      head.append(tag);
    }
    if (item.back_score !== null && item.back_score !== undefined) {
      const tag = document.createElement("span");
      tag.className = "candidate-tag ai";
      tag.textContent = `背面 ${formatPercent(item.back_score)}`;
      head.append(tag);
    }
    if (item.status === "draft") {
      const draft = document.createElement("span");
      draft.className = "candidate-tag";
      draft.textContent = "草稿";
      head.append(draft);
    }
    return head;
  }

  function buildSnippetCallout(item) {
    const box = document.createElement("div");
    box.className = "candidate-reason similar-snippet-callout";

    const top = document.createElement("div");
    top.className = "similar-snippet-head";
    const label = document.createElement("span");
    label.className = "similar-snippet-label";
    label.textContent = item.matched_heading
      ? `命中背面片段 · # ${item.matched_heading}`
      : "命中背面片段";

    applyBtnEl = document.createElement("button");
    applyBtnEl.type = "button";
    applyBtnEl.className = "ghost similar-apply-btn";
    applyBtnEl.textContent = hasBackContent() ? "追加到背面" : "填入背面";
    applyBtnEl.addEventListener("click", () => applySnippet(item.matched_text));
    top.append(label, applyBtnEl);

    const body = document.createElement("p");
    body.className = "similar-snippet-body";
    body.textContent = formatSnippetPreview(item.matched_text);

    box.append(top, body);
    return box;
  }

  function buildSegmentedRow(labelText, options, selectedValue, onPick) {
    const row = document.createElement("div");
    row.className = "keep-side";

    const label = document.createElement("span");
    label.textContent = labelText;

    const group = document.createElement("div");
    group.className = "segmented";
    const buttons = [];

    for (const opt of options) {
      const button = document.createElement("button");
      button.type = "button";
      button.textContent = opt.label;
      if (opt.title) button.title = opt.title;
      button.classList.toggle("active", opt.value === selectedValue);
      button.addEventListener("click", () => {
        for (const b of buttons) b.classList.toggle("active", b === button);
        onPick(opt.value);
      });
      buttons.push(button);
      group.append(button);
    }

    row.append(label, group);
    return row;
  }

  function buildMergeWarnings(currentCard, otherCard) {
    const warnings = [];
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
    if (!warnings.length) return null;
    const wrap = document.createElement("div");
    wrap.className = "merge-warnings";
    for (const text of warnings) {
      const p = document.createElement("p");
      p.textContent = text;
      wrap.append(p);
    }
    return wrap;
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
      const backMode = bothBacksNonEmpty()
        ? computeBackMode(survivorIsCurrent, backChoice)
        : "merge";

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
      syncDynamicState();
    }
  }

  function render() {
    applyBtnEl = null;
    dirtyBoxEl = null;
    backModeRowEl = null;
    confirmBtnEl = null;
    currentPaneEl = null;
    peerPaneEl = null;

    if (!activeItem) {
      renderPlaceholder(
        "选择左侧相似卡查看详情",
        "可摘录命中片段，或直接与当前卡片对比合并",
      );
      return;
    }

    containerEl.replaceChildren();
    const article = document.createElement("article");
    article.className = "candidate similar-candidate";

    article.append(buildHead(activeItem));

    if (activeItem.matched_text) {
      article.append(buildSnippetCallout(activeItem));
    }

    if (peerLoading) {
      const p = document.createElement("p");
      p.className = "similar-detail-muted";
      p.textContent = "正在加载卡片内容…";
      article.append(p);
    } else if (peerError) {
      const err = document.createElement("p");
      err.className = "similar-merge-error";
      err.textContent = peerError;
      article.append(err);
    } else if (peerDetail && state.card) {
      const currentCard = state.card;
      const grid = document.createElement("div");
      grid.className = "compare-grid";
      const currentBack = handlers ? handlers.getBack() : currentCard.back_md;
      currentPaneEl = buildComparePane(
        currentCard,
        true,
        survivorIsCurrent,
        currentBack,
      );
      peerPaneEl = buildComparePane(peerDetail, false, survivorIsCurrent);
      grid.append(currentPaneEl, peerPaneEl);
      article.append(grid);

      article.append(
        buildSegmentedRow(
          "合并后保留",
          [
            { value: "current", label: "当前卡" },
            { value: "similar", label: "相似卡" },
          ],
          survivorIsCurrent ? "current" : "similar",
          (val) => {
            survivorIsCurrent = val === "current";
            syncDynamicState();
          },
        ),
      );

      backModeRowEl = buildSegmentedRow(
        "合并后背面",
        [
          {
            value: "merge",
            label: "拼接两份",
            title: "保留卡在前，用分隔线拼接两张卡的背面",
          },
          {
            value: "current",
            label: "只留当前卡",
            title: "仅保留当前卡片的背面",
          },
          {
            value: "similar",
            label: "只留相似卡",
            title: "仅保留相似卡片的背面",
          },
        ],
        backChoice,
        (val) => {
          backChoice = val;
        },
      );
      article.append(backModeRowEl);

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
        article.append(opt);
      }

      const warningsEl = buildMergeWarnings(currentCard, peerDetail);
      if (warningsEl) article.append(warningsEl);

      dirtyBoxEl = document.createElement("p");
      dirtyBoxEl.className = "similar-dirty-warning";
      dirtyBoxEl.textContent =
        "当前卡片有未保存修改；合并时将先保存当前卡片再执行合并。";
      article.append(dirtyBoxEl);

      if (mergeError) {
        const err = document.createElement("p");
        err.className = "similar-merge-error";
        err.textContent = mergeError;
        article.append(err);
      }

      const actions = document.createElement("div");
      actions.className = "candidate-actions";
      confirmBtnEl = document.createElement("button");
      confirmBtnEl.type = "button";
      if (doneRedirectUrl) {
        confirmBtnEl.textContent = "查看合并后的卡片";
        confirmBtnEl.addEventListener("click", () => consumeRedirect());
      } else {
        confirmBtnEl.addEventListener("click", () =>
          executeMerge(currentCard, peerDetail),
        );
      }
      actions.append(confirmBtnEl);

      const hint = document.createElement("span");
      hint.className = "similar-action-hint";
      hint.textContent = "保留卡保持原有状态 · 可撤销";
      actions.append(hint);
      article.append(actions);

      syncDynamicState();
    }

    containerEl.append(article);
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
