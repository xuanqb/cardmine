import { cardId } from "./state.js";

const prevCardLink = document.getElementById("prev-card");
const nextCardLink = document.getElementById("next-card");

const QUEUE_SLICE_LIMIT = 50;
const QUEUE_PREFETCH_MARGIN = 3;

function readCardQueue() {
  try {
    const raw = JSON.parse(
      sessionStorage.getItem("cardmine.cards.queue") || "null",
    );
    if (Array.isArray(raw)) {
      const ids = raw.map(Number).filter(Number.isInteger);
      return {
        ids,
        query: "",
        pageSize: 20,
        baseOffset: 0,
        total: ids.length,
        headCursor: null,
        tailCursor: null,
        hasPrev: false,
        hasNext: false,
      };
    }
    if (raw && Array.isArray(raw.ids)) {
      const ids = raw.ids.map(Number).filter(Number.isInteger);
      return {
        ids,
        query: typeof raw.query === "string" ? raw.query : "",
        pageSize: Number(raw.pageSize) > 0 ? Number(raw.pageSize) : 20,
        baseOffset:
          Number.isInteger(raw.baseOffset) && raw.baseOffset >= 0
            ? raw.baseOffset
            : 0,
        total: Number(raw.total) >= 0 ? Number(raw.total) : ids.length,
        headCursor: typeof raw.headCursor === "string" ? raw.headCursor : null,
        tailCursor: typeof raw.tailCursor === "string" ? raw.tailCursor : null,
        hasPrev: Boolean(raw.hasPrev),
        hasNext: Boolean(raw.hasNext),
      };
    }
  } catch {
    /* 隐私模式下忽略 */
  }
  return {
    ids: [],
    query: "",
    pageSize: 20,
    baseOffset: 0,
    total: 0,
    headCursor: null,
    tailCursor: null,
    hasPrev: false,
    hasNext: false,
  };
}

function saveCardQueue(queue) {
  try {
    sessionStorage.setItem("cardmine.cards.queue", JSON.stringify(queue));
  } catch {
    /* 忽略 */
  }
}

function syncListPageForIndex(globalIndex, pageSize) {
  if (globalIndex < 0) return;
  try {
    const saved = JSON.parse(
      sessionStorage.getItem("cardmine.cards.filters") || "null",
    );
    if (!saved || typeof saved !== "object") return;
    saved.page = Math.floor(globalIndex / pageSize) + 1;
    sessionStorage.setItem("cardmine.cards.filters", JSON.stringify(saved));
  } catch {
    /* 忽略 */
  }
}

function applyCardQueueNav(queue) {
  const { ids, pageSize, baseOffset, total, hasNext } = queue;
  const index = ids.indexOf(cardId);
  if (index === -1) {
    prevCardLink.hidden = true;
    nextCardLink.hidden = true;
    return -1;
  }
  const globalIndex = baseOffset + index;
  syncListPageForIndex(globalIndex, pageSize);
  const displayTotal = hasNext
    ? Math.max(total, baseOffset + ids.length)
    : baseOffset + ids.length;

  if (index > 0) {
    prevCardLink.href = `/cards/${ids[index - 1]}`;
    prevCardLink.title = `上一张（${globalIndex} / ${displayTotal}）`;
    prevCardLink.hidden = false;
  } else {
    prevCardLink.hidden = true;
  }
  if (index < ids.length - 1) {
    nextCardLink.href = `/cards/${ids[index + 1]}`;
    nextCardLink.title = `下一张（${globalIndex + 2} / ${displayTotal}）`;
    nextCardLink.hidden = false;
  } else {
    nextCardLink.hidden = true;
  }
  return index;
}

async function fetchQueueSlice(queue, direction) {
  const cursor = direction === "after" ? queue.tailCursor : queue.headCursor;
  if (!cursor || !queue.query) return;
  const params = new URLSearchParams(queue.query);
  params.set(direction, cursor);
  params.set("limit", String(QUEUE_SLICE_LIMIT));
  const data = await window.cm.fetchJSON(`/api/cards/ids?${params.toString()}`);
  const seen = new Set(queue.ids);
  const incoming = (data.ids || [])
    .map(Number)
    .filter((id) => Number.isInteger(id) && !seen.has(id));
  if (direction === "after") {
    queue.ids = [...queue.ids, ...incoming];
    if (data.tail_cursor) queue.tailCursor = data.tail_cursor;
    queue.hasNext = Boolean(data.has_more);
  } else {
    queue.ids = [...incoming, ...queue.ids];
    queue.baseOffset = Math.max(0, queue.baseOffset - incoming.length);
    if (data.head_cursor) queue.headCursor = data.head_cursor;
    queue.hasPrev = Boolean(data.has_more);
  }
  saveCardQueue(queue);
  applyCardQueueNav(queue);
}

export async function renderCardQueueNav() {
  const queue = readCardQueue();
  const initialIndex = applyCardQueueNav(queue);
  if (initialIndex === -1 || !queue.query) return;

  try {
    if (
      queue.hasNext &&
      queue.tailCursor &&
      queue.ids.length - 1 - initialIndex <= QUEUE_PREFETCH_MARGIN
    ) {
      await fetchQueueSlice(queue, "after");
    }
    const indexAfterTail = queue.ids.indexOf(cardId);
    if (
      indexAfterTail !== -1 &&
      queue.hasPrev &&
      queue.headCursor &&
      indexAfterTail <= QUEUE_PREFETCH_MARGIN
    ) {
      await fetchQueueSlice(queue, "before");
    }
  } catch {
    /* 保留已缓存队列兜底 */
  }
}
