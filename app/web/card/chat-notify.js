const FRONT_SUMMARY_LEN = 40;
const ERROR_SUMMARY_LEN = 60;

export function summarizeText(text, maxLen = FRONT_SUMMARY_LEN) {
  const line = String(text || "")
    .replace(/\s+/g, " ")
    .trim();
  if (!line) return "";
  return line.length > maxLen ? `${line.slice(0, maxLen)}…` : line;
}

export function aiNotifyTag(cardId, threadId) {
  return `cardmine-ai-${cardId}-${threadId}`;
}

export function isPageForeground() {
  const cm = window.cm;
  if (cm && typeof cm.isPageForeground === "function") {
    return cm.isPageForeground();
  }
  if (document.hidden) return false;
  if (typeof document.hasFocus === "function") {
    return document.hasFocus();
  }
  return true;
}

export function requestAIPermission() {
  window.cm?.requestNotifyPermission?.();
}

export function clearAIChatNotification(cardId, threadId = null) {
  const tag = threadId ? aiNotifyTag(cardId, threadId) : null;
  window.cm?.clearNotification?.(tag);
}

export function notifyAIChatResult({
  kind,
  cardId,
  cardFront,
  threadId,
  isOtherThread = false,
  error = "",
  onOpenThread,
}) {
  if (kind !== "done" && kind !== "error") return false;
  if (typeof window.cm?.notify !== "function") return false;

  const isError = kind === "error";
  const frontSummary = summarizeText(cardFront, FRONT_SUMMARY_LEN);
  const errorSummary = summarizeText(error, ERROR_SUMMARY_LEN);
  const title = isError ? "AI 生成失败" : "AI 回复已生成";
  const body = isError ? errorSummary || frontSummary : frontSummary;
  const prefix = isError ? "[失败]" : "[完成]";
  const scopeLabel = isOtherThread ? "另一对话的 " : "";
  const toastText = isError
    ? `${scopeLabel}AI 生成失败${errorSummary ? `：${errorSummary}` : ""}`
    : `${scopeLabel}AI 回复已生成${frontSummary ? `：${frontSummary}` : ""}`;

  window.cm.notify({
    title,
    body,
    isError,
    tag: aiNotifyTag(cardId, threadId),
    prefix,
    toastText,
    crossTab: true,
    onClick: () => {
      if (onOpenThread) onOpenThread(threadId);
    },
  });
  return true;
}

export function createNotificationTracker({
  cardId,
  isViewingThread,
  onOpenThread,
}) {
  let notifiedThreadId = null;

  const clear = (threadId = null) => {
    const target = threadId ?? notifiedThreadId;
    if (target === null) {
      clearAIChatNotification(cardId, null);
      return;
    }
    if (threadId === null || notifiedThreadId === threadId) {
      notifiedThreadId = null;
    }
    clearAIChatNotification(cardId, target);
  };

  const maybeClear = () => {
    if (notifiedThreadId === null) return;
    if (!isViewingThread(notifiedThreadId) || document.hidden) return;
    clear(notifiedThreadId);
  };

  const emit = ({ kind, cardFront, threadId, isOtherThread, error }) => {
    if (isViewingThread(threadId) && isPageForeground()) return;
    const sent = notifyAIChatResult({
      kind,
      cardId,
      cardFront,
      threadId,
      isOtherThread,
      error,
      onOpenThread: (tid) => {
        clear(tid);
        if (onOpenThread) onOpenThread(tid);
      },
    });
    if (sent) {
      notifiedThreadId = threadId;
    }
  };

  const bindAutoClear = () => {
    document.addEventListener("visibilitychange", maybeClear);
    window.addEventListener("focus", maybeClear);
  };

  return { clear, maybeClear, emit, bindAutoClear };
}
