export function parseSSE(block) {
  let name = "message";
  const dataLines = [];
  for (const line of block.split("\n")) {
    if (line.startsWith("event:")) {
      name = line.slice(6).trim();
    } else if (line.startsWith("data:")) {
      dataLines.push(line.slice(5).trimStart());
    }
  }
  if (!dataLines.length) return null;
  try {
    return { name, data: JSON.parse(dataLines.join("\n")) };
  } catch (error) {
    return null;
  }
}

export async function readSSE(response, onEvent) {
  if (!response.body) throw new Error("浏览器不支持流式响应");
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let index;
    while ((index = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, index);
      buffer = buffer.slice(index + 2);
      const parsed = parseSSE(block);
      if (parsed) onEvent(parsed);
    }
  }
  if (buffer.trim()) {
    const parsed = parseSSE(buffer);
    if (parsed) onEvent(parsed);
  }
}

export function readRememberedThreadId(key) {
  try {
    const raw = sessionStorage.getItem(key);
    const id = Number(raw);
    return Number.isInteger(id) && id > 0 ? id : null;
  } catch (error) {
    return null;
  }
}

export function saveRememberedThreadId(key, threadId) {
  try {
    if (threadId) {
      sessionStorage.setItem(key, String(threadId));
    } else {
      sessionStorage.removeItem(key);
    }
  } catch (error) {
    /* 忽略受限存储环境 */
  }
}
