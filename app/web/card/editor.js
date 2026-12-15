import {
  importMediaUrl,
  mediaMarkdown,
  renderMarkdown,
  uploadMediaFile,
} from "./markdown.js";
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
const editorSurface = document.getElementById("editor-surface");
const mediaUploadButton = document.getElementById("media-upload-button");
const mediaUrlButton = document.getElementById("media-url-button");
const mediaUrlModal = document.getElementById("media-url-modal");
const mediaUrlForm = document.getElementById("media-url-form");
const mediaUrlInput = document.getElementById("media-url-input");
const mediaUrlError = document.getElementById("media-url-error");
const mediaUrlCancel = document.getElementById("media-url-cancel");
const mediaUrlConfirm = document.getElementById("media-url-confirm");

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

function insertMarkdown(text) {
  if (editor) {
    editor.replaceSelection(text);
    editor.focus();
  } else {
    const value = backTextarea.value;
    const start = backTextarea.selectionStart ?? value.length;
    const end = backTextarea.selectionEnd ?? start;
    backTextarea.value = value.slice(0, start) + text + value.slice(end);
    backTextarea.selectionStart = start + text.length;
    backTextarea.selectionEnd = start + text.length;
    backTextarea.focus();
  }
  schedulePreview();
  updateDirty();
}

function isMediaFile(file) {
  return /^(image|audio)\//.test(file.type);
}

async function withButtonBusy(button, busyText, task) {
  if (!button) return task();
  const label = button.querySelector(".pane-tool-label") || button;
  const original = label.textContent;
  button.disabled = true;
  button.setAttribute("aria-busy", "true");
  label.textContent = busyText;
  try {
    return await task();
  } finally {
    label.textContent = original;
    button.removeAttribute("aria-busy");
    button.disabled = false;
  }
}

async function insertMediaFiles(files) {
  const media = files.filter(isMediaFile);
  if (!media.length) return;
  await withButtonBusy(mediaUploadButton, "上传中…", async () => {
    for (const file of media) {
      try {
        const name = await uploadMediaFile(file);
        insertMarkdown(mediaMarkdown(name));
        showToast(`已插入 ${name}`);
      } catch (error) {
        showToast(error.message || "上传失败", true);
      }
    }
  });
}

async function insertMediaUrl(url, { rethrow = false } = {}) {
  return withButtonBusy(mediaUrlButton, "下载中…", async () => {
    try {
      const name = await importMediaUrl(url);
      insertMarkdown(mediaMarkdown(name));
      showToast(`已下载并插入 ${name}`);
      return name;
    } catch (error) {
      if (rethrow) throw error;
      showToast(error.message || "下载失败", true);
      return null;
    }
  });
}

export function isMediaUrlOpen() {
  return Boolean(mediaUrlModal && !mediaUrlModal.hidden);
}

export function closeMediaUrlModal() {
  if (!mediaUrlModal || mediaUrlConfirm?.disabled) return;
  mediaUrlModal.hidden = true;
  if (mediaUrlError) mediaUrlError.hidden = true;
}

function showMediaUrlError(message) {
  if (!mediaUrlError) return;
  mediaUrlError.textContent = message;
  mediaUrlError.hidden = false;
}

function openMediaUrlModal() {
  if (!mediaUrlModal) return;
  if (mediaUrlError) mediaUrlError.hidden = true;
  if (mediaUrlInput) mediaUrlInput.value = "";
  mediaUrlModal.hidden = false;
  if (mediaUrlInput) mediaUrlInput.focus();
}

function bindMediaUrlModal() {
  if (!mediaUrlModal || !mediaUrlForm || !mediaUrlInput) return;
  if (mediaUrlCancel) {
    mediaUrlCancel.addEventListener("click", closeMediaUrlModal);
  }
  mediaUrlModal.addEventListener("click", (event) => {
    if (event.target === mediaUrlModal && !mediaUrlConfirm?.disabled) {
      closeMediaUrlModal();
    }
  });
  mediaUrlForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const url = mediaUrlInput.value.trim();
    if (!/^https?:\/\/\S+$/i.test(url)) {
      showMediaUrlError("请输入有效的 http/https 图片链接");
      mediaUrlInput.focus();
      return;
    }
    if (mediaUrlError) mediaUrlError.hidden = true;
    const originalConfirm = mediaUrlConfirm ? mediaUrlConfirm.textContent : "";
    if (mediaUrlConfirm) {
      mediaUrlConfirm.disabled = true;
      mediaUrlConfirm.textContent = "下载中…";
    }
    if (mediaUrlCancel) mediaUrlCancel.disabled = true;
    try {
      await insertMediaUrl(url, { rethrow: true });
      closeMediaUrlModal();
    } catch (error) {
      showMediaUrlError(error.message || "下载失败");
      mediaUrlInput.focus();
    } finally {
      if (mediaUrlConfirm) {
        mediaUrlConfirm.disabled = false;
        mediaUrlConfirm.textContent = originalConfirm;
      }
      if (mediaUrlCancel) mediaUrlCancel.disabled = false;
    }
  });
}

function bindMediaInput() {
  if (mediaUploadButton) {
    mediaUploadButton.addEventListener("click", () => {
      const input = document.createElement("input");
      input.type = "file";
      input.accept = "image/*,audio/*";
      input.multiple = true;
      input.addEventListener("change", () => {
        insertMediaFiles([...(input.files || [])]);
      });
      input.click();
    });
  }
  if (mediaUrlButton) {
    mediaUrlButton.addEventListener("click", openMediaUrlModal);
  }
  bindMediaUrlModal();

  const surface =
    editorSurface || (editor ? editor.getWrapperElement() : backTextarea);
  const inputTarget = editor ? editor.getWrapperElement() : backTextarea;
  let dragDepth = 0;

  const setDragOver = (active) => {
    if (editorSurface) editorSurface.classList.toggle("is-drag-over", active);
  };

  inputTarget.addEventListener("paste", (event) => {
    const clipboard = event.clipboardData;
    const files = [...((clipboard && clipboard.files) || [])];
    if (files.some(isMediaFile)) {
      event.preventDefault();
      insertMediaFiles(files);
      return;
    }
    const text = ((clipboard && clipboard.getData("text")) || "").trim();
    if (/^https?:\/\/\S+$/i.test(text)) {
      event.preventDefault();
      insertMediaUrl(text);
    }
  });

  surface.addEventListener("dragenter", (event) => {
    if (!event.dataTransfer || !event.dataTransfer.types.includes("Files"))
      return;
    event.preventDefault();
    dragDepth += 1;
    setDragOver(true);
  });
  surface.addEventListener("dragover", (event) => {
    if (event.dataTransfer && event.dataTransfer.types.includes("Files")) {
      event.preventDefault();
      setDragOver(true);
    }
  });
  surface.addEventListener("dragleave", () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) setDragOver(false);
  });
  surface.addEventListener("drop", (event) => {
    dragDepth = 0;
    setDragOver(false);
    const files = [...((event.dataTransfer && event.dataTransfer.files) || [])];
    if (!files.some(isMediaFile)) return;
    event.preventDefault();
    insertMediaFiles(files);
  });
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
  bindMediaInput();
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
