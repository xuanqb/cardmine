import { renderMarkdown } from "./markdown.js";

function appendRetryButton(container, label, onRetry) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "ghost link-button";
  button.textContent = label;
  button.addEventListener("click", () => onRetry());
  container.append(button);
}

export function createMessageElement(
  message,
  {
    allowRetry = false,
    currentAnswerMessageId = null,
    onSetCurrent,
    onAdopt,
    onAppend,
    onClear,
    onRetry,
  } = {},
) {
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
  if (message.role === "assistant" && message.model_label) {
    const model = document.createElement("span");
    model.className = "ai-message-model";
    model.textContent = `· ${message.model_label}`;
    head.append(model);
  }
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
    message.role === "assistant" && currentAnswerMessageId === message.id;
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
    button.addEventListener("click", () => onSetCurrent(message.id, button));
    actions.append(button);
    if (isCurrent) {
      const adopt = document.createElement("button");
      adopt.type = "button";
      adopt.className = "ghost link-button";
      adopt.textContent = "覆盖背面";
      adopt.addEventListener("click", onAdopt);

      const append = document.createElement("button");
      append.type = "button";
      append.className = "ghost link-button";
      append.textContent = "追加到背面";
      append.addEventListener("click", onAppend);

      const clear = document.createElement("button");
      clear.type = "button";
      clear.className = "ghost link-button";
      clear.textContent = "清空答案";
      clear.addEventListener("click", () => onClear(clear));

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
    appendRetryButton(actions, "重试", onRetry);
    article.append(actions);
  } else if (allowRetry && message.role === "user") {
    const actions = document.createElement("div");
    actions.className = "ai-message-actions";
    appendRetryButton(actions, "重新生成", onRetry);
    article.append(actions);
  }
  return article;
}
