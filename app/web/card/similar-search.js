import { cardId } from "./state.js";

const DEFAULT_SEARCH_LIMIT = 20;
const DEFAULT_MAX_LIMIT = 200;
const SEARCH_DEBOUNCE_MS = 250;

export function createSimilarSearchController({
  inputEl,
  clearEl,
  getActiveStatus,
  isLocked,
  isModalOpen,
  loadMoreStep,
  onStateChange,
  onResults,
  onModeExit,
}) {
  const cache = new Map();
  let query = "";
  let timer = null;
  let isComposing = false;
  let loadingKey = null;
  let loadingMoreKey = null;
  let loadMoreError = "";
  let error = "";
  let requestToken = 0;

  const keyOf = (status = getActiveStatus(), q = query) => `${status}\0${q}`;
  const isActive = () => query.length > 0;

  function cancelTimer() {
    if (timer) {
      clearTimeout(timer);
      timer = null;
    }
  }

  function syncControls() {
    const locked = isLocked();
    if (inputEl) inputEl.disabled = locked;
    if (clearEl) {
      const hasText = Boolean((inputEl && inputEl.value) || query);
      clearEl.hidden = !hasText;
      clearEl.disabled = locked;
    }
  }

  function getEntry(status = getActiveStatus()) {
    return isActive() ? cache.get(keyOf(status, query)) || null : null;
  }

  function getSnapshot() {
    const key = keyOf();
    const entry = getEntry();
    return {
      active: isActive(),
      query,
      entry,
      isLoading: isActive() && loadingKey === key && !entry,
      isLoadingMore: isActive() && loadingMoreKey === key,
      error,
      loadMoreError,
      busy: loadingKey !== null,
    };
  }

  async function fetchSearch(
    status,
    q,
    { force = false, limit = DEFAULT_SEARCH_LIMIT } = {},
  ) {
    const key = keyOf(status, q);
    if (!force && cache.has(key)) return cache.get(key);
    const params = new URLSearchParams();
    params.set("q", q);
    if (status) params.set("status", status);
    if (limit !== DEFAULT_SEARCH_LIMIT) params.set("limit", String(limit));
    const data = await window.cm.fetchJSON(
      `/api/cards/${cardId}/search?${params.toString()}`,
    );
    const maxLimit =
      typeof data.max_limit === "number" ? data.max_limit : DEFAULT_MAX_LIMIT;
    const entry = {
      items: data.items || [],
      total: Number(data.total || 0),
      limit,
      hasMore: Boolean(data.has_more),
      maxLimit,
    };
    cache.set(key, entry);
    return entry;
  }

  async function load(status = getActiveStatus(), q = query, force = false) {
    const key = keyOf(status, q);
    if (!force && cache.has(key)) {
      requestToken += 1;
      loadingKey = null;
      loadingMoreKey = null;
      loadMoreError = "";
      error = "";
      if (isModalOpen() && isActive() && keyOf() === key) {
        onResults(cache.get(key).items);
      }
      onStateChange();
      return;
    }

    const token = ++requestToken;
    loadingKey = key;
    loadingMoreKey = null;
    loadMoreError = "";
    error = "";
    onStateChange(true);
    try {
      const entry = await fetchSearch(status, q, { force });
      if (token !== requestToken) return;
      if (isModalOpen() && isActive() && keyOf() === key) {
        onResults(entry.items);
      }
    } catch (err) {
      if (token !== requestToken) return;
      error = err.message || "搜索卡片失败";
      if (isModalOpen() && isActive() && keyOf() === key) {
        onStateChange(true);
      }
    } finally {
      if (token === requestToken) {
        loadingKey = null;
        onStateChange();
      }
    }
  }

  async function loadMore() {
    if (isLocked() || !isActive()) return;
    const status = getActiveStatus();
    const q = query;
    const key = keyOf(status, q);
    const entry = cache.get(key);
    if (
      !entry ||
      !entry.hasMore ||
      entry.limit >= entry.maxLimit ||
      loadingKey === key ||
      loadingMoreKey === key
    ) {
      return;
    }
    const nextLimit = Math.min(entry.maxLimit, entry.limit + loadMoreStep);
    const token = ++requestToken;
    loadingMoreKey = key;
    loadMoreError = "";
    onStateChange();
    try {
      await fetchSearch(status, q, { force: true, limit: nextLimit });
      if (token !== requestToken) return;
      if (isModalOpen() && isActive() && keyOf() === key) {
        onStateChange(true);
      }
    } catch (err) {
      if (token !== requestToken) return;
      loadMoreError = err.message || "加载更多失败";
      if (isModalOpen() && isActive() && keyOf() === key) {
        onStateChange();
      }
    } finally {
      if (token === requestToken) {
        loadingMoreKey = null;
        onStateChange();
      }
    }
  }

  function applyQuery(raw, force = false) {
    cancelTimer();
    const next = (raw || "").trim();
    if (!next) {
      const hadQuery = Boolean(query);
      query = "";
      requestToken += 1;
      loadingKey = null;
      loadingMoreKey = null;
      loadMoreError = "";
      error = "";
      syncControls();
      if (hadQuery || force) onModeExit();
      return;
    }
    const changed = next !== query;
    query = next;
    syncControls();
    if (changed || force) {
      load(getActiveStatus(), next, force);
    }
  }

  function schedule(immediate = false) {
    cancelTimer();
    if (immediate) {
      applyQuery(inputEl ? inputEl.value : "", false);
      return;
    }
    timer = setTimeout(() => {
      timer = null;
      if (isLocked()) return;
      applyQuery(inputEl ? inputEl.value : "", false);
    }, SEARCH_DEBOUNCE_MS);
  }

  function clear() {
    cancelTimer();
    if (inputEl) inputEl.value = "";
    applyQuery("", false);
  }

  function refresh() {
    if (!isActive()) return false;
    cache.delete(keyOf());
    loadingMoreKey = null;
    loadMoreError = "";
    load(getActiveStatus(), query, true);
    return true;
  }

  function switchStatus() {
    if (!isActive()) return false;
    loadingMoreKey = null;
    loadMoreError = "";
    error = "";
    load(getActiveStatus(), query, false);
    return true;
  }

  function open() {
    syncControls();
    if (!isActive()) return false;
    const entry = getEntry();
    if (!entry) {
      load(getActiveStatus(), query, false);
      return true;
    }
    onResults(entry.items);
    onStateChange();
    return true;
  }

  function bind() {
    if (inputEl) {
      inputEl.addEventListener("compositionstart", () => {
        isComposing = true;
        cancelTimer();
      });
      inputEl.addEventListener("compositionend", () => {
        isComposing = false;
        syncControls();
        if (!isLocked()) schedule(false);
      });
      inputEl.addEventListener("input", () => {
        syncControls();
        if (isComposing || isLocked()) return;
        schedule(false);
      });
      inputEl.addEventListener("search", () => {
        syncControls();
        if (isComposing || isLocked()) return;
        if (!inputEl.value && query) clear();
      });
      inputEl.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.isComposing) {
          event.preventDefault();
          if (!isLocked()) applyQuery(inputEl.value, true);
          return;
        }
        if (event.key === "Escape" && !event.isComposing) {
          if ((inputEl.value || query) && !isLocked()) {
            event.preventDefault();
            event.stopPropagation();
            clear();
          }
        }
      });
    }
    if (clearEl) {
      clearEl.addEventListener("click", () => {
        if (isLocked()) return;
        clear();
        if (inputEl) inputEl.focus();
      });
    }
    syncControls();
  }

  return {
    bind,
    isActive,
    getSnapshot,
    syncControls,
    retry: () => load(getActiveStatus(), query, true),
    loadMore,
    refresh,
    switchStatus,
    open,
  };
}
