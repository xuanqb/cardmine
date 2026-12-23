import {
  readRememberedThreadId as readStoredThreadId,
  readSSE,
  saveRememberedThreadId as writeStoredThreadId,
} from "./chat-sse.js";
import { renderMarkdown } from "./markdown.js";
import { cardId, showToast, state } from "./state.js";

const aiMeta = document.getElementById("ai-meta");
const aiStatus = document.getElementById("ai-status");
const aiDrawer = document.getElementById("ai-drawer");
const aiDrawerBackdrop = document.getElementById("ai-drawer-backdrop");
const aiDrawerClose = document.getElementById("ai-drawer-close");
const aiOpen = document.getElementById("ai-open");
const aiError = document.getElementById("ai-error");
const aiGenerate = document.getElementById("ai-generate");
const aiThreadSelect = document.getElementById("ai-thread-select");
const aiThreadNew = document.getElementById("ai-thread-new");
const aiThreadDelete = document.getElementById("ai-thread-delete");
const aiThreadStale = document.getElementById("ai-thread-stale");
const aiMessages = document.getElementById("ai-messages");
const aiComposer = document.getElementById("ai-composer");
const aiInput = document.getElementById("ai-input");
const aiSend = document.getElementById("ai-send");
const aiStop = document.getElementById("ai-stop");

const THREAD_STORAGE_KEY = `cardmine.card.aiThread.${cardId}`;

let aiThreads = [];
let activeThreadId = null;
let generatingThreadId = null;
let aiRequestPending = false;
let aiStopping = false;
let aiStreamController = null;
let aiStreamSeq = 0;
let aiMessagesPinned = true;
let editorHandlers = {
  getBack: () => "",
  setBack: () => {},
};

function readRememberedThreadId() {
  return readStoredThreadId(THREAD_STORAGE_KEY);
}

function saveRememberedThreadId(threadId) {
  writeStoredThreadId(THREAD_STORAGE_KEY, threadId);
}

function activeThread() {
  return aiThreads.find((thread) => thread.id === activeThreadId) || null;
}

function isBusy() {
  return generatingThreadId !== null || aiRequestPending;
}

function isViewingGeneratingThread() {
  return (
    activeThreadId !== null &&
    generatingThreadId !== null &&
    activeThreadId === generatingThreadId
  );
}

function scrollChat(force) {
  if (force || aiMessagesPinned) {
    aiMessages.scrollTop = aiMessages.scrollHeight;
  }
}

function syncDrawerToViewport() {
  if (aiDrawer.hidden) return;
  const vv = window.visualViewport;
  if (!vv || !window.matchMedia("(max-width: 900px)").matches) {
    aiDrawer.style.top = "";
    aiDrawer.style.height = "";
    return;
  }
  aiDrawer.style.top = `${vv.offsetTop}px`;
  aiDrawer.style.height = `${vv.height}px`;
  scrollChat(true);
}

export function isAIDrawerOpen() {
  return !aiDrawer.hidden;
}

export function openAIDrawer() {
  aiDrawer.hidden = false;
  aiDrawerBackdrop.hidden = false;
  document.body.classList.add("drawer-open");
  syncDrawerToViewport();
  scrollChat(true);
  aiInput.focus();
}

export function closeAIDrawer() {
  aiDrawer.hidden = true;
  aiDrawerBackdrop.hidden = true;
  aiDrawer.style.top = "";
  aiDrawer.style.height = "";
  document.body.classList.remove("drawer-open", "drawer-instant");
}

function disconnectStream() {
  aiStreamSeq += 1;
  if (aiStreamController) {
    aiStreamController.abort();
    aiStreamController = null;
  }
}

export function renderAI() {
  const card = state.card;
  const hasAnswer = Boolean((card.ai_back_md || "").trim());
  const busy = isBusy();
  const viewingRunning = isViewingGeneratingThread();

  const stale = hasAnswer && Boolean(card.ai_stale);
  aiMeta.classList.toggle("stale", stale);
  aiMeta.textContent = hasAnswer
    ? `当前答案生成于 ${window.cm.formatTime(card.ai_generated_at)}` +
      (stale ? " · 正面已修改，答案可能已过时" : "")
    : "未生成当前答案";

  const thread = activeThread();
  aiThreadStale.hidden = !(thread && thread.stale);
  aiThreadDelete.hidden = !thread;
  aiGenerate.disabled = busy;
  aiThreadNew.disabled = busy;
  aiThreadDelete.disabled = viewingRunning || aiRequestPending;
  aiThreadSelect.disabled = !aiThreads.length;
  aiInput.disabled = busy;
  aiSend.disabled = busy;
  aiStop.hidden = generatingThreadId === null;
  aiStop.disabled = aiStopping;
  if (viewingRunning || aiRequestPending) {
    aiStatus.textContent = "生成中…";
  } else if (generatingThreadId !== null) {
    aiStatus.textContent = "另一对话生成中…";
  } else if (thread) {
    aiStatus.textContent = `${thread.message_count} 条消息`;
  } else {
    aiStatus.textContent = "选择或新建一个对话";
  }
}

function renderThreadOptions() {
  aiThreadSelect.replaceChildren();
  if (!aiThreads.length) {
    aiThreadSelect.append(new Option("暂无对话", ""));
    aiThreadSelect.disabled = true;
    return;
  }
  for (const thread of aiThreads) {
    const tags = [];
    if (thread.id === generatingThreadId || thread.generating) {
      tags.push("生成中");
    }
    if (thread.stale) {
      tags.push("旧题面");
    }
    const label = tags.length
      ? `${thread.title} · ${tags.join(" · ")}`
      : thread.title;
    aiThreadSelect.append(new Option(label, String(thread.id)));
  }
  aiThreadSelect.value = activeThreadId ? String(activeThreadId) : "";
  aiThreadSelect.disabled = false;
}

function adoptAI() {
  if (!(state.card.ai_back_md || "").trim()) return;
  editorHandlers.setBack(state.card.ai_back_md);
  showToast("已填入编辑器，记得保存");
}

function appendAI() {
  const answer = (state.card.ai_back_md || "").trim();
  if (!answer) return;
  const current = editorHandlers.getBack().trim();
  editorHandlers.setBack(current ? `${current}\n\n${answer}` : answer);
  showToast("已追加到末尾，记得保存");
}

async function clearAI(button) {
  if (button) button.disabled = true;
  try {
    state.card = await window.cm.fetchJSON(`/api/cards/${cardId}/ai-answer`, {
      method: "DELETE",
    });
    renderAI();
    if (activeThreadId) await openThread(activeThreadId);
    showToast("已清空 AI 答案");
  } catch (error) {
    showToast(error.message || "清空失败", true);
    if (button) button.disabled = false;
  }
}

async function setCurrentAnswer(messageId, button) {
  button.disabled = true;
  try {
    state.card = await window.cm.fetchJSON(
      `/api/ai-threads/${activeThreadId}/messages/${messageId}/answer`,
      { method: "POST" },
    );
    if ((state.card.ai_back_md || "").trim()) {
      editorHandlers.setBack(state.card.ai_back_md);
    }
    await openThread(activeThreadId);
    showToast("已设为当前答案并填入背面，记得保存");
  } catch (error) {
    button.disabled = false;
    showToast(error.message || "设置失败", true);
  }
}

function appendRetryButton(container, label) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "ghost link-button";
  button.textContent = label;
  button.addEventListener("click", () => retryThread());
  container.append(button);
}

function messageElement(message, { allowRetry = false } = {}) {
  const article = document.createElement("article");
  article.className = `ai-message ${message.role}`;
  if (message.id) {
    article.dataset.messageId = String(message.id);
  }

  const head = document.createElement("div");
  head.className = "ai-message-head";
  const role = document.createElement("span");
  role.textContent = message.role === "user" ? "我" : "AI";
  head.append(role);
  if (message.status === "streaming") {
    const badge = document.createElement("span");
    badge.className = "ai-message-badge";
    badge.textContent = "生成中";
    head.append(badge);
  } else if (message.status === "interrupted") {
    const badge = document.createElement("span");
    badge.className = "ai-message-badge";
    badge.textContent = "未完成";
    head.append(badge);
  }
  const isCurrent =
    message.role === "assistant" &&
    state.card.ai_answer_message_id === message.id;
  if (isCurrent) {
    const badge = document.createElement("span");
    badge.className = "ai-message-badge current";
    badge.textContent = "当前答案";
    head.append(badge);
  }
  article.append(head);

  const body = document.createElement("div");
  body.className = "markdown-body ai-message-body";
  if (message.role === "assistant") {
    if (message.status === "streaming" && !(message.content || "").trim()) {
      body.textContent = "…";
    } else {
      renderMarkdown(message.content || "", body);
    }
  } else {
    body.textContent = message.content || "";
  }
  article.append(body);

  if (message.role === "assistant" && message.status === "done") {
    const actions = document.createElement("div");
    actions.className = "ai-message-actions";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "ghost link-button";
    button.textContent = isCurrent ? "已是当前答案" : "设为当前答案";
    button.disabled = isCurrent;
    button.addEventListener("click", () =>
      setCurrentAnswer(message.id, button),
    );
    actions.append(button);
    if (isCurrent) {
      const adopt = document.createElement("button");
      adopt.type = "button";
      adopt.className = "ghost link-button";
      adopt.textContent = "覆盖背面";
      adopt.addEventListener("click", adoptAI);

      const append = document.createElement("button");
      append.type = "button";
      append.className = "ghost link-button";
      append.textContent = "追加到背面";
      append.addEventListener("click", appendAI);

      const clear = document.createElement("button");
      clear.type = "button";
      clear.className = "ghost link-button";
      clear.textContent = "清空答案";
      clear.addEventListener("click", () => clearAI(clear));

      actions.append(adopt, append, clear);
    }
    article.append(actions);
  } else if (
    allowRetry &&
    message.role === "assistant" &&
    message.status === "interrupted"
  ) {
    const actions = document.createElement("div");
    actions.className = "ai-message-actions";
    appendRetryButton(actions, "重试");
    article.append(actions);
  } else if (allowRetry && message.role === "user") {
    const actions = document.createElement("div");
    actions.className = "ai-message-actions";
    appendRetryButton(actions, "重新生成");
    article.append(actions);
  }
  return article;
}

function renderChat(messages) {
  aiMessages.replaceChildren();
  aiMessagesPinned = true;
  if (!messages.length) {
    const empty = document.createElement("p");
    empty.className = "ai-empty";
    empty.textContent = "还没有消息。直接输入问题，或点「生成答案」。";
    aiMessages.append(empty);
    return;
  }
  const canRetry = !isBusy();
  messages.forEach((message, index) => {
    const isLast = index === messages.length - 1;
    aiMessages.append(
      messageElement(message, { allowRetry: canRetry && isLast }),
    );
  });
  scrollChat(true);
}

function removeEmptyHint() {
  const empty = aiMessages.querySelector(".ai-empty");
  if (empty) empty.remove();
}

function ensureStreamingBubble(messageId) {
  if (messageId) {
    const existing = aiMessages.querySelector(
      `article.ai-message.assistant[data-message-id="${messageId}"] .ai-message-body`,
    );
    if (existing) return existing;
  }
  removeEmptyHint();
  const article = messageElement({
    id: messageId || 0,
    role: "assistant",
    content: "",
    status: "streaming",
  });
  aiMessages.append(article);
  scrollChat(true);
  return article.querySelector(".ai-message-body");
}

async function refreshCardQuietly() {
  try {
    state.card = await window.cm.fetchJSON(`/api/cards/${cardId}`);
  } catch (error) {
    /* 保留当前卡片状态 */
  }
}

async function consumeRunStream(url, options, hooks = {}) {
  disconnectStream();
  const seq = aiStreamSeq;
  const controller = new AbortController();
  aiStreamController = controller;

  let frame = 0;
  let accumulated = hooks.initialText || "";
  let bubble = hooks.bubble || null;
  let terminal = false;
  let streamError = "";
  let targetThreadId = hooks.threadId || activeThreadId;

  const paint = () => {
    frame = 0;
    if (!bubble || seq !== aiStreamSeq) return;
    if (accumulated) {
      renderMarkdown(accumulated, bubble);
    } else {
      bubble.textContent = "…";
    }
    scrollChat(false);
  };

  try {
    const response = await fetch(url, {
      ...options,
      signal: controller.signal,
    });
    if (!response.ok) {
      let message = `HTTP ${response.status}`;
      try {
        const data = await response.json();
        if (data.detail) message = data.detail;
      } catch (error) {
        /* 保留状态码提示 */
      }
      const err = new Error(message);
      err.status = response.status;
      throw err;
    }

    aiRequestPending = false;
    await readSSE(response, (event) => {
      if (seq !== aiStreamSeq) return;
      if (event.name === "started") {
        targetThreadId = event.data.thread_id || targetThreadId;
        generatingThreadId = targetThreadId;
        if (event.data.thread) {
          const exists = aiThreads.some(
            (thread) => thread.id === event.data.thread.id,
          );
          if (!exists) aiThreads.unshift(event.data.thread);
          activeThreadId = event.data.thread.id;
          saveRememberedThreadId(activeThreadId);
        }
        renderThreadOptions();
        if (hooks.onStarted) hooks.onStarted(event.data);
        bubble = ensureStreamingBubble(event.data.message_id);
        renderAI();
      } else if (event.name === "snapshot") {
        targetThreadId = event.data.thread_id || targetThreadId;
        generatingThreadId = targetThreadId;
        accumulated = event.data.text || "";
        bubble = ensureStreamingBubble(event.data.message_id);
        paint();
        renderThreadOptions();
        renderAI();
      } else if (event.name === "delta") {
        accumulated += event.data.text || "";
        if (!bubble) bubble = ensureStreamingBubble(event.data.message_id);
        if (!frame) frame = requestAnimationFrame(paint);
      } else if (event.name === "done") {
        terminal = true;
      } else if (event.name === "interrupted") {
        terminal = true;
      } else if (event.name === "ended") {
        terminal = true;
      } else if (event.name === "error") {
        terminal = true;
        streamError = event.data.message || "生成失败";
      }
    });

    if (frame) {
      cancelAnimationFrame(frame);
      frame = 0;
    }
    paint();
    if (seq !== aiStreamSeq) return;
    if (streamError) {
      aiError.hidden = false;
      aiError.textContent = streamError;
    }
    if (terminal || generatingThreadId === targetThreadId) {
      generatingThreadId = null;
      await refreshCardQuietly();
      await loadThreads(activeThreadId, {
        preserveError: Boolean(streamError),
      });
    }
  } catch (error) {
    if (frame) {
      cancelAnimationFrame(frame);
      frame = 0;
    }
    if (error.name === "AbortError" || seq !== aiStreamSeq) return;
    aiError.hidden = false;
    aiError.textContent = error.message || "生成失败";
    if (error.status === 409) {
      await loadThreads(undefined, { preserveError: true });
    }
  } finally {
    if (frame) cancelAnimationFrame(frame);
    if (seq === aiStreamSeq) {
      aiStreamController = null;
      aiRequestPending = false;
      renderAI();
    }
  }
}

async function openThread(threadId, { preserveError = false } = {}) {
  disconnectStream();
  activeThreadId = Number(threadId);
  saveRememberedThreadId(activeThreadId);
  if (!preserveError) {
    aiError.hidden = true;
    aiError.textContent = "";
  }
  renderThreadOptions();
  try {
    const data = await window.cm.fetchJSON(
      `/api/ai-threads/${activeThreadId}/messages`,
    );
    if (data.generating) {
      generatingThreadId = activeThreadId;
    } else if (generatingThreadId === activeThreadId) {
      generatingThreadId = null;
    }
    renderThreadOptions();
    renderChat(data.messages || []);
    renderAI();
    if (data.generating) {
      const bubble = ensureStreamingBubble(data.streaming_message_id);
      await consumeRunStream(
        `/api/ai-threads/${activeThreadId}/stream`,
        { method: "GET" },
        { threadId: activeThreadId, bubble },
      );
    }
  } catch (error) {
    showToast(error.message || "对话加载失败", true);
    renderChat([]);
    renderAI();
  }
}

export async function loadThreads(preferredId, options = {}) {
  try {
    const data = await window.cm.fetchJSON(`/api/cards/${cardId}/ai-threads`);
    aiThreads = data.threads || [];
    generatingThreadId = data.active_thread_id || null;
  } catch (error) {
    showToast(error.message || "对话列表加载失败", true);
    return;
  }
  if (!aiThreads.length) {
    disconnectStream();
    activeThreadId = null;
    saveRememberedThreadId(null);
    renderThreadOptions();
    renderChat([]);
    renderAI();
    return;
  }
  const rememberedId = readRememberedThreadId();
  const next =
    aiThreads.find((thread) => thread.id === preferredId) ||
    aiThreads.find((thread) => thread.id === generatingThreadId) ||
    aiThreads.find((thread) => thread.id === rememberedId) ||
    aiThreads[0];
  await openThread(next.id, options);
}

async function createThread(title) {
  const data = await window.cm.fetchJSON(`/api/cards/${cardId}/ai-threads`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ title: title || "" }),
  });
  aiThreads.unshift(data.thread);
  activeThreadId = data.thread.id;
  saveRememberedThreadId(activeThreadId);
  renderThreadOptions();
  renderChat([]);
  renderAI();
  return data.thread;
}

async function sendToNewThread(title, content) {
  if (isBusy()) return;
  aiRequestPending = true;
  aiError.hidden = true;
  aiError.textContent = "";
  renderAI();

  await consumeRunStream(
    `/api/cards/${cardId}/ai-threads/send`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: title || "", content }),
    },
    {
      onStarted: (data) => {
        aiMessages.replaceChildren();
        aiMessagesPinned = true;
        if (data.user_message) {
          aiMessages.append(messageElement(data.user_message));
        }
        scrollChat(true);
      },
    },
  );
}

async function sendMessageText(text) {
  const content = (text || "").trim();
  if (isBusy() || !content) return;

  aiInput.value = "";
  if (!activeThreadId) {
    await sendToNewThread("", content);
    return;
  }

  aiRequestPending = true;
  aiError.hidden = true;
  aiError.textContent = "";
  renderAI();

  const targetThreadId = activeThreadId;
  await consumeRunStream(
    `/api/ai-threads/${targetThreadId}/messages`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ content }),
    },
    {
      threadId: targetThreadId,
      onStarted: (data) => {
        removeEmptyHint();
        for (const oldBtn of aiMessages.querySelectorAll(
          ".ai-message-actions",
        )) {
          const onlyRetry = [...oldBtn.querySelectorAll("button")].every(
            (btn) =>
              btn.textContent === "重试" || btn.textContent === "重新生成",
          );
          if (onlyRetry) oldBtn.remove();
        }
        if (data.user_message) {
          aiMessages.append(messageElement(data.user_message));
        }
        scrollChat(true);
      },
    },
  );
}

async function retryThread() {
  if (isBusy() || !activeThreadId) return;
  aiRequestPending = true;
  aiError.hidden = true;
  aiError.textContent = "";
  renderAI();

  const targetThreadId = activeThreadId;
  await consumeRunStream(
    `/api/ai-threads/${targetThreadId}/retry`,
    { method: "POST" },
    {
      threadId: targetThreadId,
      onStarted: () => {
        const last = aiMessages.lastElementChild;
        if (
          last &&
          last.classList.contains("ai-message") &&
          last.classList.contains("assistant")
        ) {
          last.remove();
        } else if (last) {
          const actions = last.querySelector(".ai-message-actions");
          if (actions) actions.remove();
        }
      },
    },
  );
}

async function generateAnswer() {
  if (isBusy()) return;
  const title = ((state.card.front_md || "").trim().split("\n")[0] || "").slice(
    0,
    40,
  );
  await sendToNewThread(title || "生成答案", "请为这道题生成一版答案。");
}

async function stopGeneration() {
  const tid = generatingThreadId;
  if (!tid || aiStopping) return;
  aiStopping = true;
  renderAI();
  try {
    await window.cm.fetchJSON(`/api/ai-threads/${tid}/stop`, {
      method: "POST",
    });
    disconnectStream();
    generatingThreadId = null;
    await refreshCardQuietly();
    await loadThreads(activeThreadId);
    showToast("已停止生成");
  } catch (error) {
    showToast(error.message || "停止失败", true);
  } finally {
    aiStopping = false;
    renderAI();
  }
}

async function newThread() {
  if (isBusy()) return;
  try {
    await createThread("");
    aiInput.focus();
  } catch (error) {
    showToast(error.message || "创建对话失败", true);
  }
}

async function deleteThread() {
  if (!activeThreadId || isViewingGeneratingThread() || aiRequestPending) {
    return;
  }
  if (!window.confirm("删除这个对话？当前答案不会受影响。")) return;
  try {
    await window.cm.fetchJSON(`/api/ai-threads/${activeThreadId}`, {
      method: "DELETE",
    });
    const deletedId = activeThreadId;
    aiThreads = aiThreads.filter((thread) => thread.id !== deletedId);
    activeThreadId = null;
    saveRememberedThreadId(null);
    await loadThreads();
    showToast("已删除对话");
  } catch (error) {
    showToast(error.message || "删除失败", true);
  }
}

export function initAIChat({ getBack, setBack }) {
  editorHandlers = { getBack, setBack };

  if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", syncDrawerToViewport);
    window.visualViewport.addEventListener("scroll", syncDrawerToViewport);
  }
  window.addEventListener("resize", syncDrawerToViewport);

  aiOpen.addEventListener("click", openAIDrawer);
  aiDrawerClose.addEventListener("click", closeAIDrawer);
  aiDrawerBackdrop.addEventListener("click", closeAIDrawer);
  aiGenerate.addEventListener("click", generateAnswer);
  aiThreadNew.addEventListener("click", newThread);
  aiThreadDelete.addEventListener("click", deleteThread);
  aiThreadSelect.addEventListener("change", () => {
    if (!aiThreadSelect.value) return;
    openThread(Number(aiThreadSelect.value));
  });
  aiComposer.addEventListener("submit", (event) => {
    event.preventDefault();
    sendMessageText(aiInput.value);
  });
  aiInput.addEventListener("keydown", (event) => {
    if (
      event.key === "Enter" &&
      event.metaKey &&
      !event.isComposing &&
      !aiSend.disabled
    ) {
      event.preventDefault();
      aiComposer.requestSubmit();
    }
  });
  aiStop.addEventListener("click", stopGeneration);
  aiMessages.addEventListener("scroll", () => {
    aiMessagesPinned =
      aiMessages.scrollHeight - aiMessages.scrollTop - aiMessages.clientHeight <
      40;
  });
}
