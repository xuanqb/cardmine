import { bindStatusChange, getSelectedStatus } from "./info.js";
import {
  importMediaUrl,
  mediaMarkdown,
  renderMarkdown,
  uploadMediaFile,
} from "./markdown.js";
import { cardId, showToast, state } from "./state.js";

const moduleSelect = document.getElementById("module-select");
const frontInput = document.getElementById("front-input");
const backTextarea = document.getElementById("back-input");
const preview = document.getElementById("preview");
const saveButton = document.getElementById("save-button");
const saveReadyButton = document.getElementById("save-ready-button");
const dirtyIndicator = document.getElementById("dirty-indicator");
const editorSplit = document.querySelector(".editor-split");
const editorSurface = document.getElementById("editor-surface");
const mediaInsertButton = document.getElementById("media-insert-button");
const mediaModal = document.getElementById("media-modal");
const mediaModalDialog = mediaModal
  ? mediaModal.querySelector(".media-modal")
  : null;
const mediaDropZone = document.getElementById("media-drop-zone");
const mediaFileInput = document.getElementById("media-file-input");
const mediaDropLabel = document.getElementById("media-drop-label");
const mediaUrlForm = document.getElementById("media-url-form");
const mediaUrlInput = document.getElementById("media-url-input");
const mediaModalError = document.getElementById("media-modal-error");
const mediaModalCancel = document.getElementById("media-modal-cancel");
const mediaModalConfirm = document.getElementById("media-modal-confirm");

let editor = null;
let suppressPreviewUntil = 0;
let suppressEditorUntil = 0;
let cleanSnapshot = null;
let baseTitle = "";
let mediaModalBusy = false;

const DEFAULT_DROP_LABEL = "按 ⌘+V 粘贴截图，或点击 / 拖入本地文件";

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

const MEDIA_EXTENSION_RE = /\.(png|jpe?g|gif|webp|mp3|wav|ogg|m4a)$/i;

function isMediaFile(file) {
  if (!file) return false;
  if (/^(image|audio)\//.test(file.type)) return true;
  return MEDIA_EXTENSION_RE.test(file.name || "");
}

function clipboardMediaFiles(clipboard) {
  if (!clipboard) return [];
  const files = [...(clipboard.files || [])].filter(isMediaFile);
  if (files.length) return files;
  const fromItems = [];
  for (const item of clipboard.items || []) {
    if (item.kind !== "file") continue;
    const file = item.getAsFile();
    if (isMediaFile(file)) fromItems.push(file);
  }
  return fromItems;
}

function extractMediaUrl(raw) {
  const trimmed = (raw || "").trim();
  if (!trimmed) return "";
  const mdMatch = trimmed.match(
    /^!?\[[^\]]*\]\(\s*<?([^\s)>]+)>?(?:\s+["'][^"']*["'])?\s*\)$/,
  );
  if (mdMatch) return mdMatch[1];
  const htmlMatch = trimmed.match(
    /<(?:img|audio|source)\b[^>]*\bsrc=["']([^"']+)["']/i,
  );
  if (htmlMatch) return htmlMatch[1].trim();
  return trimmed;
}

function isValidHttpUrl(value) {
  try {
    const parsed = new URL(value);
    return parsed.protocol === "http:" || parsed.protocol === "https:";
  } catch {
    return false;
  }
}

function extractClipboardUrl(clipboard) {
  if (!clipboard) return "";
  const rawText = (clipboard.getData("text") || "").trim();
  const fromText = extractMediaUrl(rawText);
  if (isValidHttpUrl(fromText)) return fromText;
  const rawHtml = clipboard.getData("text/html") || "";
  const fromHtml = extractMediaUrl(rawHtml);
  if (isValidHttpUrl(fromHtml)) return fromHtml;
  return fromText || rawText;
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

function setMediaModalBusy(busy, dropText = DEFAULT_DROP_LABEL) {
  mediaModalBusy = busy;
  if (mediaFileInput) mediaFileInput.disabled = busy;
  if (mediaDropZone) mediaDropZone.classList.toggle("is-busy", busy);
  if (mediaDropLabel)
    mediaDropLabel.textContent = busy ? dropText : DEFAULT_DROP_LABEL;
  if (mediaUrlInput) mediaUrlInput.disabled = busy;
  if (mediaModalCancel) mediaModalCancel.disabled = busy;
  if (mediaModalConfirm) {
    mediaModalConfirm.disabled = busy;
    mediaModalConfirm.textContent = busy ? "处理中…" : "解析并插入";
  }
}

async function insertMediaFiles(files, { rethrow = false } = {}) {
  const media = files.filter(isMediaFile);
  if (!media.length) return [];
  return withButtonBusy(mediaInsertButton, "上传中…", async () => {
    const inserted = [];
    for (const file of media) {
      try {
        const name = await uploadMediaFile(file);
        insertMarkdown(mediaMarkdown(name));
        inserted.push(name);
        showToast(`已插入 ${name}`);
      } catch (error) {
        if (rethrow) throw error;
        showToast(error.message || "上传失败", true);
      }
    }
    return inserted;
  });
}

async function insertMediaUrl(url, { rethrow = false } = {}) {
  return withButtonBusy(mediaInsertButton, "下载中…", async () => {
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

export function isMediaModalOpen() {
  return Boolean(mediaModal && !mediaModal.hidden);
}

export function closeMediaModal() {
  if (!mediaModal || mediaModalBusy) return;
  mediaModal.hidden = true;
  if (mediaModalError) mediaModalError.hidden = true;
  if (mediaFileInput) mediaFileInput.value = "";
  if (mediaDropZone) mediaDropZone.classList.remove("drag-over");
}

function showMediaModalError(message) {
  if (!mediaModalError) return;
  mediaModalError.textContent = message;
  mediaModalError.hidden = false;
}

function openMediaModal() {
  if (!mediaModal) return;
  if (mediaModalError) mediaModalError.hidden = true;
  if (mediaUrlInput) mediaUrlInput.value = "";
  if (mediaFileInput) mediaFileInput.value = "";
  setMediaModalBusy(false);
  mediaModal.hidden = false;
  if (mediaModalDialog) {
    mediaModalDialog.focus();
  } else {
    mediaModal.focus();
  }
}

async function handleModalFiles(rawFiles) {
  if (mediaModalBusy) return;
  const media = [...rawFiles].filter(isMediaFile);
  if (!media.length) {
    showMediaModalError(
      "未识别到图片或音频文件（支持 png/jpg/gif/webp/mp3/wav/ogg/m4a）",
    );
    return;
  }
  if (mediaModalError) mediaModalError.hidden = true;
  setMediaModalBusy(true, "正在上传并插入…");
  try {
    await insertMediaFiles(media, { rethrow: true });
    setMediaModalBusy(false);
    closeMediaModal();
  } catch (error) {
    setMediaModalBusy(false);
    showMediaModalError(error.message || "上传失败");
  } finally {
    if (mediaFileInput) mediaFileInput.value = "";
  }
}

function bindMediaModal() {
  if (!mediaModal || !mediaUrlForm || !mediaUrlInput) return;
  if (mediaModalCancel) {
    mediaModalCancel.addEventListener("click", closeMediaModal);
  }
  window.cm.bindModalDismiss(mediaModal, closeMediaModal);

  if (mediaFileInput) {
    mediaFileInput.addEventListener("change", () => {
      if (mediaFileInput.files?.length) {
        handleModalFiles(mediaFileInput.files);
      }
    });
  }

  if (mediaDropZone) {
    let modalDragDepth = 0;
    mediaDropZone.addEventListener("dragenter", (event) => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      event.preventDefault();
      modalDragDepth += 1;
      mediaDropZone.classList.add("drag-over");
    });
    mediaDropZone.addEventListener("dragover", (event) => {
      if (!event.dataTransfer?.types.includes("Files")) return;
      event.preventDefault();
      mediaDropZone.classList.add("drag-over");
    });
    mediaDropZone.addEventListener("dragleave", () => {
      modalDragDepth = Math.max(0, modalDragDepth - 1);
      if (modalDragDepth === 0) mediaDropZone.classList.remove("drag-over");
    });
    mediaDropZone.addEventListener("drop", (event) => {
      modalDragDepth = 0;
      mediaDropZone.classList.remove("drag-over");
      const files = [...(event.dataTransfer?.files || [])];
      if (!files.length) return;
      event.preventDefault();
      handleModalFiles(files);
    });
  }

  mediaModal.addEventListener("dragover", (event) => {
    if (event.dataTransfer?.types.includes("Files")) event.preventDefault();
  });
  mediaModal.addEventListener("drop", (event) => {
    if (mediaDropZone?.contains(event.target)) return;
    if (event.dataTransfer?.files?.length) event.preventDefault();
  });

  document.addEventListener(
    "paste",
    (event) => {
      if (!isMediaModalOpen()) return;
      if (mediaModalBusy) {
        event.preventDefault();
        event.stopPropagation();
        return;
      }
      const files = clipboardMediaFiles(event.clipboardData);
      if (files.length) {
        event.preventDefault();
        event.stopPropagation();
        handleModalFiles(files);
        return;
      }
      if (event.target === mediaUrlInput) return;
      const text = extractClipboardUrl(event.clipboardData);
      if (text) {
        event.preventDefault();
        event.stopPropagation();
        mediaUrlInput.value = text;
        mediaUrlInput.focus();
      }
    },
    true,
  );

  mediaUrlForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (mediaModalBusy) return;
    const url = extractMediaUrl(mediaUrlInput.value);
    if (!isValidHttpUrl(url)) {
      showMediaModalError(
        "请输入有效的 http/https 媒体链接，或粘贴 ![...](https://...)",
      );
      mediaUrlInput.focus();
      return;
    }
    mediaUrlInput.value = url;
    if (mediaModalError) mediaModalError.hidden = true;
    setMediaModalBusy(true, "正在解析链接…");
    try {
      await insertMediaUrl(url, { rethrow: true });
      setMediaModalBusy(false);
      closeMediaModal();
    } catch (error) {
      setMediaModalBusy(false);
      showMediaModalError(error.message || "下载失败");
      mediaUrlInput.focus();
    }
  });
}

function bindMediaInput() {
  if (mediaInsertButton) {
    mediaInsertButton.addEventListener("click", openMediaModal);
  }
  bindMediaModal();

  const surface =
    editorSurface || (editor ? editor.getWrapperElement() : backTextarea);
  const inputTarget = editor ? editor.getWrapperElement() : backTextarea;
  let dragDepth = 0;

  const setDragOver = (active) => {
    if (editorSurface) editorSurface.classList.toggle("is-drag-over", active);
  };

  inputTarget.addEventListener("paste", (event) => {
    const files = clipboardMediaFiles(event.clipboardData);
    if (files.length) {
      event.preventDefault();
      insertMediaFiles(files);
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
    getSelectedStatus(),
    moduleSelect.value,
  ]);
}

export function isDirty() {
  return cleanSnapshot !== null && currentSnapshot() !== cleanSnapshot;
}

function writeDocumentTitle(title) {
  if (typeof window.cm?.setDocumentTitle === "function") {
    window.cm.setDocumentTitle(title);
  } else {
    document.title = title;
  }
}

export function updateDirty() {
  const dirty = isDirty();
  if (dirtyIndicator) dirtyIndicator.hidden = !dirty;
  if (baseTitle) {
    writeDocumentTitle(dirty ? `* ${baseTitle}` : baseTitle);
  }
}

export function setBaseTitle(front) {
  baseTitle = `cardmine · ${(front || "").slice(0, 20)}`;
  writeDocumentTitle(baseTitle);
}

export function markClean() {
  cleanSnapshot = currentSnapshot();
  updateDirty();
}

export function canSave() {
  return !saveButton.disabled;
}

export async function save(statusOverride, onSaved) {
  const nextStatus = statusOverride || getSelectedStatus();
  if (nextStatus === "ready" && !getBack().trim()) {
    showToast("背面为空，先补充内容再整理", true);
    return false;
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
    return true;
  } catch (error) {
    showToast(error.message || "保存失败", true);
    return false;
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
  bindStatusChange(updateDirty);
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
