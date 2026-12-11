import { renderMarkdown } from "./markdown.js";
import { cardId, showToast, state } from "./state.js";

const statusSelect = document.getElementById("status-select");
const moduleSelect = document.getElementById("module-select");
const frontInput = document.getElementById("front-input");
const backTextarea = document.getElementById("back-input");
const preview = document.getElementById("preview");
const saveButton = document.getElementById("save-button");
const saveReadyButton = document.getElementById("save-ready-button");
const dirtyIndicator = document.getElementById("dirty-indicator");
const editorSplit = document.querySelector(".editor-split");

let editor = null;
let suppressPreviewUntil = 0;
let suppressEditorUntil = 0;
let cleanSnapshot = null;
let baseTitle = "";

const schedulePreview = window.cm.debounce(renderPreview, 180);

export function getBack() {
  return editor ? editor.getValue() : backTextarea.value;
}

export function renderPreview() {
  renderMarkdown(getBack(), preview);
}

export function setBack(value) {
  if (editor) {
    editor.setValue(value);
  } else {
    backTextarea.value = value;
  }
  renderPreview();
}

function isSideBySide() {
  if (!editorSplit) return false;
  const columns = getComputedStyle(editorSplit).gridTemplateColumns || "";
  return columns.trim().split(/\s+/).filter(Boolean).length > 1;
}

function previewAnchors() {
  return preview.querySelectorAll("[data-source-line]");
}

function scrollPreviewToElement(element, keepIfVisible) {
  const box = preview.getBoundingClientRect();
  const rect = element.getBoundingClientRect();
  const visible = rect.bottom > box.top + 2 && rect.top < box.bottom - 2;
  if (keepIfVisible && visible) return;
  const top = preview.scrollTop + rect.top - box.top;
  if (Math.abs(top - preview.scrollTop) < 2) return;
  suppressPreviewUntil = performance.now() + 120;
  preview.scrollTop = top;
}

function syncPreviewToLine(line, keepIfVisible) {
  const anchors = previewAnchors();
  let target = anchors[0] || null;
  for (const element of anchors) {
    const value = Number(element.getAttribute("data-source-line"));
    if (!Number.isFinite(value)) continue;
    if (value > line) break;
    target = element;
  }
  if (target) scrollPreviewToElement(target, keepIfVisible);
}

function syncEditorToPreview() {
  if (!editor) return;
  const boxTop = preview.getBoundingClientRect().top;
  let target = null;
  for (const element of previewAnchors()) {
    if (element.getBoundingClientRect().bottom > boxTop + 2) {
      target = element;
      break;
    }
  }
  if (!target) return;
  const line = Number(target.getAttribute("data-source-line"));
  if (!Number.isFinite(line)) return;
  suppressEditorUntil = performance.now() + 120;
  editor.scrollTo(null, editor.heightAtLine(line, "local"));
}

function bindScrollSync() {
  if (!editor) return;
  editor.on("scroll", () => {
    if (!isSideBySide() || performance.now() < suppressEditorUntil) return;
    const top = editor.getScrollInfo().top;
    syncPreviewToLine(editor.lineAtHeight(top, "local"), false);
  });
  editor.on("cursorActivity", () => {
    if (!isSideBySide() || performance.now() < suppressEditorUntil) return;
    syncPreviewToLine(editor.getCursor().line, true);
  });
  preview.addEventListener("scroll", () => {
    if (!isSideBySide() || performance.now() < suppressPreviewUntil) return;
    syncEditorToPreview();
  });
}

function currentSnapshot() {
  return JSON.stringify([
    frontInput.value,
    getBack(),
    statusSelect.value,
    moduleSelect.value,
  ]);
}

export function isDirty() {
  return cleanSnapshot !== null && currentSnapshot() !== cleanSnapshot;
}

export function updateDirty() {
  const dirty = isDirty();
  if (dirtyIndicator) dirtyIndicator.hidden = !dirty;
  if (baseTitle) {
    document.title = dirty ? `* ${baseTitle}` : baseTitle;
  }
}

export function setBaseTitle(front) {
  baseTitle = `cardmine · ${(front || "").slice(0, 20)}`;
  document.title = baseTitle;
}

export function markClean() {
  cleanSnapshot = currentSnapshot();
  updateDirty();
}

export function canSave() {
  return !saveButton.disabled;
}

export async function save(statusOverride, onSaved) {
  const nextStatus = statusOverride || statusSelect.value;
  if (nextStatus === "ready" && !getBack().trim()) {
    showToast("背面为空，先补充内容再整理", true);
    return;
  }
  saveButton.disabled = true;
  saveReadyButton.disabled = true;
  const payload = {
    front_md: frontInput.value,
    back_md: getBack(),
    status: nextStatus,
  };
  if (moduleSelect.value) payload.module_id = Number(moduleSelect.value);

  try {
    const updated = await window.cm.fetchJSON(`/api/cards/${cardId}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    state.card = updated;
    if (onSaved) onSaved(updated);
    if (updated.module_id) moduleSelect.value = String(updated.module_id);
    setBaseTitle(updated.front_md);
    markClean();
    showToast("已保存" + (nextStatus === "ready" ? "并整理" : ""));
  } catch (error) {
    showToast(error.message || "保存失败", true);
  } finally {
    saveButton.disabled = false;
    saveReadyButton.disabled = false;
  }
}

export function initEditor({ onSaved }) {
  const card = state.card;
  frontInput.value = card.front_md;
  setBaseTitle(card.front_md);

  if (window.CodeMirror) {
    editor = window.CodeMirror.fromTextArea(backTextarea, {
      mode: "markdown",
      lineWrapping: true,
      lineNumbers: true,
      indentUnit: 2,
      extraKeys: { Enter: "newlineAndIndentContinueMarkdownList" },
    });
    editor.setValue(card.back_md);
    editor.on("change", () => {
      schedulePreview();
      updateDirty();
    });
    bindScrollSync();
  } else {
    backTextarea.value = card.back_md;
    backTextarea.addEventListener("input", () => {
      schedulePreview();
      updateDirty();
    });
  }

  saveButton.addEventListener("click", () => save(undefined, onSaved));
  saveReadyButton.addEventListener("click", () => save("ready", onSaved));
  statusSelect.addEventListener("change", updateDirty);
  moduleSelect.addEventListener("change", updateDirty);
  frontInput.addEventListener("input", () => {
    document.getElementById("front-view").textContent = frontInput.value;
    updateDirty();
  });
  window.addEventListener("beforeunload", (event) => {
    if (!isDirty()) return;
    event.preventDefault();
    event.returnValue = "";
  });
}
