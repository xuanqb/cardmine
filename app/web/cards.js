const state = {
  moduleId: null,
  statuses: [],
  flagged: false,
  compound: false,
  sort: "updated_desc",
  q: "",
  page: 1,
  pageSize: 20,
  total: 0,
};

const treeBox = document.getElementById("module-tree");
const listBox = document.getElementById("card-list");
const searchInput = document.getElementById("search");
const statusFilter = document.getElementById("status-filter");
const flagFilter = document.getElementById("flag-filter");
const compoundFilter = document.getElementById("compound-filter");
const sortSelect = document.getElementById("sort");
const prevButton = document.getElementById("prev");
const nextButton = document.getElementById("next");
const pageInfo = document.getElementById("page-info");
const treeAll = document.getElementById("tree-all");
const mergeButton = document.getElementById("merge-button");
const archiveButton = document.getElementById("archive-button");
const readyButton = document.getElementById("ready-button");
const selectionInfo = document.getElementById("selection-info");
const selectionCount = document.getElementById("selection-count");
const selectAllButton = document.getElementById("select-all-button");
const clearSelectionButton = document.getElementById("clear-selection");
const toast = document.getElementById("toast");
const mergeModal = document.getElementById("merge-modal");
const mergeCardList = document.getElementById("merge-card-list");
const mergeOptions = document.getElementById("merge-options");
const mergeWarnings = document.getElementById("merge-warnings");
const mergeCancel = document.getElementById("merge-cancel");
const mergeConfirm = document.getElementById("merge-confirm");
const newGroupButton = document.getElementById("new-group-button");
const moveModuleButton = document.getElementById("move-module-button");
const moduleModal = document.getElementById("module-modal");
const moduleModalTitle = document.getElementById("module-modal-title");
const moduleModalHint = document.getElementById("module-modal-hint");
const moduleModalBody = document.getElementById("module-modal-body");
const moduleModalCancel = document.getElementById("module-modal-cancel");
const moduleModalConfirm = document.getElementById("module-modal-confirm");
const cardModuleModal = document.getElementById("card-module-modal");
const cardModuleSelect = document.getElementById("card-module-select");
const cardModuleCancel = document.getElementById("card-module-cancel");
const cardModuleConfirm = document.getElementById("card-module-confirm");

const MODULE_NAME_MAX = 40;
const MODULE_NAME_HINT = "名称不能为空、最长 40 个字符，且不能包含 / 或 ::。";

const selectedIds = new Set();
let archiveBusy = false;
let readyBusy = false;
let selectAllBusy = false;
let toastTimer = null;
let mergeDetails = [];
let mergeSurvivorId = null;
let mergeBusy = false;
let mergeDoneRedirectUrl = null;
let deleteUnclaimedNotes = false;
let lastCheckedIndex = null;
let renderedItems = [];
let moduleIndex = new Map();
let moduleMenu = null;
let moduleMenuAnchor = null;
let moduleModalSubmit = null;
let moduleModalBusy = false;
let cardMoveBusy = false;
let cardMoveTargetId = null;

const FILTER_KEY = "cardmine.cards.filters";
const SELECTION_KEY = "cardmine.cards.selection";
const COLLAPSED_KEY = "cardmine.cards.collapsed";
const SORT_VALUES = new Set(["updated_desc", "mentions_desc", "recent_desc"]);
const STATUS_VALUES = new Set(["draft", "ready", "archived"]);

let collapsedModules = loadCollapsedModules();

function loadCollapsedModules() {
  try {
    const stored = JSON.parse(localStorage.getItem(COLLAPSED_KEY) || "[]");
    if (!Array.isArray(stored)) return new Set();
    return new Set(
      stored.map(Number).filter((value) => Number.isInteger(value)),
    );
  } catch {
    return new Set();
  }
}

function saveCollapsedModules() {
  try {
    localStorage.setItem(COLLAPSED_KEY, JSON.stringify([...collapsedModules]));
  } catch {
    // 存储不可用时只影响持久化
  }
}

function restoreState() {
  const params = new URLSearchParams(window.location.search);
  const hasQuery = [...params.keys()].length > 0;
  let saved = null;
  if (!hasQuery) {
    try {
      saved = JSON.parse(sessionStorage.getItem(FILTER_KEY) || "null");
    } catch {
      saved = null;
    }
  }

  const source = hasQuery
    ? {
        moduleId: params.has("module_id")
          ? Number(params.get("module_id"))
          : null,
        statuses: params
          .getAll("status")
          .filter((value) => STATUS_VALUES.has(value)),
        flagged: params.get("flagged") === "1",
        compound: params.get("compound") === "1",
        sort: params.get("sort") || state.sort,
        q: params.get("q") || "",
        page: Number(params.get("page") || 1),
      }
    : saved;
  if (!source) return;

  if (Number.isInteger(source.moduleId) && source.moduleId > 0) {
    state.moduleId = source.moduleId;
  }
  const statuses = Array.isArray(source.statuses)
    ? source.statuses
    : typeof source.status === "string" && source.status
      ? [source.status]
      : [];
  state.statuses = [...new Set(statuses.filter((s) => STATUS_VALUES.has(s)))];
  state.flagged = source.flagged === true;
  state.compound = source.compound === true;
  if (SORT_VALUES.has(source.sort)) state.sort = source.sort;
  if (typeof source.q === "string") state.q = source.q;
  if (Number.isInteger(source.page) && source.page > 0)
    state.page = source.page;
}

function persistState() {
  const params = new URLSearchParams();
  if (state.moduleId !== null) params.set("module_id", String(state.moduleId));
  for (const status of state.statuses) params.append("status", status);
  if (state.flagged) params.set("flagged", "1");
  if (state.compound) params.set("compound", "1");
  if (state.q) params.set("q", state.q);
  params.set("sort", state.sort);
  params.set("page", String(state.page));
  window.history.replaceState(null, "", `/cards?${params.toString()}`);
  try {
    sessionStorage.setItem(FILTER_KEY, JSON.stringify(state));
  } catch {
    /* 隐私模式下忽略 */
  }
}

function restoreSelection() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(SELECTION_KEY) || "[]");
    if (!Array.isArray(saved)) return;
    for (const id of saved) {
      if (Number.isInteger(id) && id > 0) selectedIds.add(id);
    }
  } catch {
    /* 隐私模式下忽略 */
  }
}

function persistSelection() {
  try {
    sessionStorage.setItem(SELECTION_KEY, JSON.stringify([...selectedIds]));
  } catch {
    /* 隐私模式下忽略 */
  }
}

function showToast(message, isError = false) {
  toast.textContent = message;
  toast.classList.toggle("error", isError);
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toast.hidden = true;
  }, 3200);
}

function syncControls() {
  searchInput.value = state.q;
  document.querySelectorAll("#status-filter .chip").forEach((chip) => {
    const value = chip.dataset.status;
    chip.classList.toggle(
      "active",
      value === ""
        ? state.statuses.length === 0
        : state.statuses.includes(value),
    );
  });
  flagFilter.classList.toggle("active", state.flagged);
  flagFilter.setAttribute("aria-pressed", String(state.flagged));
  compoundFilter.classList.toggle("active", state.compound);
  compoundFilter.setAttribute("aria-pressed", String(state.compound));
  sortSelect.value = state.sort;
}

function setActiveTreeById(moduleId) {
  treeAll.classList.toggle("active", moduleId === null);
  document.querySelectorAll(".tree-item[data-module-id]").forEach((item) => {
    item.classList.toggle("active", Number(item.dataset.moduleId) === moduleId);
  });
}

function setActiveTree(button) {
  document
    .querySelectorAll(".tree-item.active")
    .forEach((item) => item.classList.remove("active"));
  button.classList.add("active");
}

function buildTree(nodes, depth = 0) {
  const fragment = document.createDocumentFragment();
  for (const node of nodes) {
    const wrapper = document.createElement("div");
    wrapper.className = "tree-node";

    const row = document.createElement("div");
    row.className = "tree-row";
    row.style.paddingLeft = `${depth * 14}px`;

    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "tree-toggle";

    const button = document.createElement("button");
    button.type = "button";
    button.className = "tree-item";
    button.dataset.moduleId = String(node.id);

    const name = document.createElement("span");
    name.textContent = node.name;
    const count = document.createElement("span");
    count.className = "tree-count";
    count.textContent = node.card_count;

    button.append(name, count);
    button.addEventListener("click", () => {
      state.moduleId = node.id;
      state.page = 1;
      setActiveTree(button);
      loadCards();
    });

    const actions = document.createElement("button");
    actions.type = "button";
    actions.className = "tree-actions";
    actions.textContent = "⋯";
    actions.setAttribute("aria-label", `${node.name} 的更多操作`);
    actions.setAttribute("aria-haspopup", "menu");
    actions.addEventListener("click", (event) => {
      event.stopPropagation();
      toggleModuleMenu(node, actions);
    });

    const children = node.children || [];
    if (children.length) {
      const childBox = document.createElement("div");
      childBox.className = "tree-children";
      childBox.appendChild(buildTree(children, depth + 1));
      wrapper.appendChild(row);
      wrapper.appendChild(childBox);

      const moduleId = Number(node.id);
      const collapsed = collapsedModules.has(moduleId);
      wrapper.classList.toggle("collapsed", collapsed);
      toggle.setAttribute("aria-expanded", String(!collapsed));
      toggle.setAttribute(
        "aria-label",
        `${collapsed ? "展开" : "折叠"} ${node.name}`,
      );
      toggle.addEventListener("click", () => {
        const isCollapsed = wrapper.classList.toggle("collapsed");
        if (isCollapsed) {
          collapsedModules.add(moduleId);
        } else {
          collapsedModules.delete(moduleId);
        }
        saveCollapsedModules();
        toggle.setAttribute("aria-expanded", String(!isCollapsed));
        toggle.setAttribute(
          "aria-label",
          `${isCollapsed ? "展开" : "折叠"} ${node.name}`,
        );
      });
      row.append(toggle, button, actions);
    } else {
      toggle.classList.add("tree-toggle-empty");
      toggle.tabIndex = -1;
      toggle.setAttribute("aria-hidden", "true");
      row.append(toggle, button, actions);
      wrapper.appendChild(row);
    }

    fragment.appendChild(wrapper);
  }
  return fragment;
}

function setCardSelected(id, checked, rowEl, checkbox) {
  if (checked) {
    selectedIds.add(id);
  } else {
    selectedIds.delete(id);
  }
  checkbox.checked = checked;
  rowEl.classList.toggle("selected", checked);
}

function renderCardRow(item, index) {
  const wrapper = document.createElement("div");
  wrapper.className = "card-item";

  const selectWrap = document.createElement("label");
  selectWrap.className = "card-select-wrap";
  selectWrap.setAttribute("aria-label", "选择该卡片");

  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.className = "card-select";
  checkbox.checked = selectedIds.has(item.id);
  checkbox.addEventListener("click", (event) => {
    const checked = checkbox.checked;
    if (event.shiftKey && lastCheckedIndex !== null) {
      const start = Math.min(lastCheckedIndex, index);
      const end = Math.max(lastCheckedIndex, index);
      for (let i = start; i <= end; i += 1) {
        const entry = renderedItems[i];
        if (entry)
          setCardSelected(entry.id, checked, entry.wrapper, entry.checkbox);
      }
    } else {
      setCardSelected(item.id, checked, wrapper, checkbox);
    }
    lastCheckedIndex = index;
    persistSelection();
    updateSelectionUI();
  });
  wrapper.classList.toggle("selected", checkbox.checked);
  selectWrap.append(checkbox);

  const row = document.createElement("a");
  row.className = "card-row";
  row.href = `/cards/${item.id}`;

  const main = document.createElement("div");
  main.className = "card-main";

  const front = document.createElement("div");
  front.className = "card-front";
  front.textContent = item.front_md.replace(/\s+/g, " ").slice(0, 160);

  const meta = document.createElement("div");
  meta.className = "card-meta";
  const parts = [
    item.module_path ? item.module_path.replaceAll("/", " / ") : "未分类",
    `出现 ${item.mention_count} 次`,
    `更新于 ${window.cm.formatTime(item.updated_at)}`,
  ];
  meta.textContent = parts.join(" · ");

  main.append(front, meta);

  const status = window.cm.statusMeta(item.status);
  const badge = document.createElement("span");
  badge.className = `badge ${status.className}`;
  badge.textContent = status.label;

  const right = document.createElement("div");
  right.className = "card-badges";
  if (item.flag_clear_pending) {
    const pendingBadge = document.createElement("span");
    pendingBadge.className = "badge flag-pending";
    pendingBadge.textContent = "待清除同步";
    right.appendChild(pendingBadge);
  } else if (item.anki_flag) {
    const flag = window.cm.flagMeta(item.anki_flag);
    const flagBadge = document.createElement("span");
    flagBadge.className = `badge ${flag.className}`;
    flagBadge.textContent = flag.label;
    right.appendChild(flagBadge);
  }
  const origin = window.cm.originMeta(item.origin);
  const originBadge = document.createElement("span");
  originBadge.className = `badge ${origin.className}`;
  originBadge.textContent = origin.label;
  right.appendChild(originBadge);
  if (item.has_ai_answer) {
    const aiBadge = document.createElement("span");
    aiBadge.className = "badge ai";
    aiBadge.textContent = "AI";
    right.appendChild(aiBadge);
  }
  right.appendChild(badge);

  row.append(main, right);
  wrapper.append(selectWrap, row);
  renderedItems.push({ id: item.id, wrapper, checkbox });
  return wrapper;
}

function updateSelectionUI() {
  const count = selectedIds.size;
  mergeButton.disabled = count < 2;
  mergeButton.textContent = count ? `合并所选（${count}）` : "合并所选";
  archiveButton.disabled = count === 0 || archiveBusy;
  archiveButton.textContent = archiveBusy
    ? "归档中…"
    : count
      ? `归档所选（${count}）`
      : "归档所选";
  readyButton.disabled = count === 0 || readyBusy;
  readyButton.textContent = readyBusy
    ? "整理中…"
    : count
      ? `标记已整理（${count}）`
      : "标记已整理";
  moveModuleButton.disabled = count === 0 || cardMoveBusy;
  moveModuleButton.textContent = cardMoveBusy
    ? "移动中…"
    : count
      ? `移动模块（${count}）`
      : "移动模块";
  selectionInfo.hidden = count === 0;
  selectionCount.textContent = String(count);
  clearSelectionButton.hidden = count === 0;
}

function removeFromSelection(ids) {
  for (const id of ids) selectedIds.delete(id);
  persistSelection();
  updateSelectionUI();
}

async function archiveSelected() {
  if (archiveBusy || selectedIds.size === 0) return;
  const ids = [...selectedIds];
  archiveBusy = true;
  updateSelectionUI();
  try {
    const check = await window.cm.fetchJSON("/api/cards/archive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids, dry_run: true }),
    });

    if (check.to_archive === 0) {
      removeFromSelection(ids);
      const parts = ["没有需要归档的卡片"];
      if (check.skipped) parts.push(`${check.skipped} 张已归档`);
      if (check.failed) parts.push(`${check.failed} 张不存在`);
      showToast(parts.join("，"));
      return;
    }

    if (check.linked_notes > 0) {
      const confirmed = window.confirm(
        `将归档 ${check.to_archive} 张卡片，其中 ${check.linked_notes} 张已关联 Anki 笔记，` +
          "下次推送时会从 Anki 删除对应笔记。归档后可在「已归档」筛选中改回原状态。确认继续？",
      );
      if (!confirmed) return;
    }

    const result = await window.cm.fetchJSON("/api/cards/archive", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids, dry_run: false }),
    });

    removeFromSelection([
      ...result.archived_ids,
      ...result.skipped_ids,
      ...result.failed.map((item) => item.id),
    ]);

    const parts = [`已归档 ${result.archived_ids.length} 张`];
    if (result.skipped_ids.length) {
      parts.push(`跳过 ${result.skipped_ids.length} 张`);
    }
    if (result.failed.length) parts.push(`${result.failed.length} 张不存在`);
    showToast(parts.join("，"));
    await loadCards();
  } catch (error) {
    showToast(error.message || "归档失败", true);
  } finally {
    archiveBusy = false;
    updateSelectionUI();
  }
}

async function markSelectedReady() {
  const ids = [...selectedIds];
  if (!ids.length || readyBusy) return;

  readyBusy = true;
  updateSelectionUI();
  try {
    const result = await window.cm.fetchJSON("/api/cards/ready", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids }),
    });

    removeFromSelection([
      ...result.updated_ids,
      ...result.skipped_ids,
      ...result.failed.map((item) => item.id),
    ]);

    const parts = [`已整理 ${result.updated_ids.length} 张`];
    if (result.skipped_ids.length) {
      parts.push(`跳过 ${result.skipped_ids.length} 张（非草稿）`);
    }
    if (result.failed.length) parts.push(`${result.failed.length} 张不存在`);
    showToast(parts.join("，"));
    await loadCards();
  } catch (error) {
    showToast(error.message || "标记失败", true);
  } finally {
    readyBusy = false;
    updateSelectionUI();
  }
}

async function selectAllFiltered() {
  if (selectAllBusy || state.total === 0) return;

  selectAllBusy = true;
  renderPager();
  try {
    const params = buildFilterParams();
    params.set("page_size", "100");
    let page = 1;
    let fetched = 0;
    while (fetched < state.total) {
      params.set("page", String(page));
      const data = await window.cm.fetchJSON(`/api/cards?${params.toString()}`);
      if (!data.items.length) break;
      for (const item of data.items) selectedIds.add(item.id);
      fetched += data.items.length;
      page += 1;
    }
    persistSelection();
    updateSelectionUI();
    await loadCards();
    showToast(
      `已全选当前筛选的 ${state.total} 张，共选中 ${selectedIds.size} 张`,
    );
  } catch (error) {
    showToast(error.message || "全选失败", true);
  } finally {
    selectAllBusy = false;
    renderPager();
  }
}

function renderPager() {
  const pages = Math.max(1, Math.ceil(state.total / state.pageSize));
  pageInfo.textContent = `第 ${state.page} / ${pages} 页 · 共 ${state.total} 张`;
  prevButton.disabled = state.page <= 1;
  nextButton.disabled = state.page >= pages;
  selectAllButton.disabled = state.total === 0 || selectAllBusy;
  selectAllButton.textContent = selectAllBusy
    ? "选择中…"
    : state.total
      ? `全选结果（${state.total}）`
      : "全选结果";
}

function buildFilterParams() {
  const params = new URLSearchParams({ sort: state.sort });
  if (state.moduleId !== null) params.set("module_id", String(state.moduleId));
  for (const status of state.statuses) params.append("status", status);
  if (state.flagged) params.set("flagged", "1");
  if (state.compound) params.set("compound", "1");
  if (state.q) params.set("q", state.q);
  return params;
}

function saveCardQueue(payload) {
  try {
    sessionStorage.setItem("cardmine.cards.queue", JSON.stringify(payload));
  } catch {
    /* 隐私模式下忽略 */
  }
}

async function loadCards() {
  persistState();
  const filterParams = buildFilterParams();
  const filterQuery = filterParams.toString();
  const params = new URLSearchParams(filterParams);
  params.set("page", String(state.page));
  params.set("page_size", String(state.pageSize));

  listBox.replaceChildren();
  const loading = document.createElement("p");
  loading.className = "empty-state";
  loading.textContent = "加载中…";
  listBox.appendChild(loading);

  try {
    const data = await window.cm.fetchJSON(`/api/cards?${params.toString()}`);
    state.total = data.total;
    const pages = Math.max(1, Math.ceil(state.total / state.pageSize));
    if (state.page > pages) {
      state.page = pages;
      persistState();
      return loadCards();
    }
    listBox.replaceChildren();
    renderedItems = [];
    lastCheckedIndex = null;
    const pageIds = data.items.map((item) => item.id);
    const baseOffset = (state.page - 1) * state.pageSize;
    saveCardQueue({
      ids: pageIds,
      query: filterQuery,
      pageSize: state.pageSize,
      baseOffset,
      total: data.total,
      headCursor: data.head_cursor || null,
      tailCursor: data.tail_cursor || null,
      hasPrev: state.page > 1 && pageIds.length > 0,
      hasNext: baseOffset + pageIds.length < data.total,
    });
    if (data.items.length === 0) {
      const empty = document.createElement("p");
      empty.className = "empty-state";
      empty.textContent = "没有符合条件的卡片";
      listBox.appendChild(empty);
    } else {
      data.items.forEach((item, index) => {
        listBox.appendChild(renderCardRow(item, index));
      });
    }
    renderPager();
  } catch (error) {
    listBox.replaceChildren();
    const failed = document.createElement("p");
    failed.className = "empty-state";
    failed.textContent = error.message;
    listBox.appendChild(failed);
  }
}

async function loadModules() {
  try {
    const tree = await window.cm.fetchJSON("/api/modules");
    moduleIndex = indexModules(tree);
    treeBox.replaceChildren(buildTree(tree));
    if (
      state.moduleId !== null &&
      !treeBox.querySelector(`[data-module-id="${state.moduleId}"]`)
    ) {
      state.moduleId = null;
      persistState();
    }
    setActiveTreeById(state.moduleId);
  } catch (error) {
    treeBox.textContent = "模块加载失败";
  }
}

function indexModules(nodes, parentId = null, depth = 0) {
  const index = new Map();
  for (const node of nodes) {
    index.set(node.id, { node, parentId, depth });
    const children = indexModules(node.children || [], node.id, depth + 1);
    for (const [key, value] of children) index.set(key, value);
  }
  return index;
}

function rootGroupNode(moduleId) {
  let current = moduleId;
  for (let guard = 0; guard < 64; guard += 1) {
    const entry = moduleIndex.get(current);
    if (!entry) return null;
    if (entry.parentId === null) return entry.node;
    current = entry.parentId;
  }
  return null;
}

function collectSubtreeIds(node) {
  const ids = new Set([node.id]);
  for (const child of node.children || []) {
    for (const id of collectSubtreeIds(child)) ids.add(id);
  }
  return ids;
}

function closeModuleMenu() {
  if (moduleMenu) moduleMenu.remove();
  if (moduleMenuAnchor) {
    moduleMenuAnchor.closest(".tree-row")?.classList.remove("menu-open");
  }
  moduleMenu = null;
  moduleMenuAnchor = null;
}

function toggleModuleMenu(node, anchor) {
  if (moduleMenu && moduleMenuAnchor === anchor) {
    closeModuleMenu();
    return;
  }
  closeModuleMenu();

  const isGroup = node.parent_id === null;
  const items = [
    { label: "新建子模块", run: () => openCreateSubmodule(node) },
    { label: "重命名", run: () => openRenameModule(node) },
  ];
  if (!isGroup) {
    items.push({ label: "移动 / 合并到…", run: () => openMoveModule(node) });
  }
  items.push({
    label: "删除",
    danger: true,
    run: () => openDeleteModule(node),
  });

  const menu = document.createElement("div");
  menu.className = "module-menu";
  menu.setAttribute("role", "menu");
  for (const item of items) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = item.danger
      ? "module-menu-item danger"
      : "module-menu-item";
    button.setAttribute("role", "menuitem");
    button.textContent = item.label;
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      closeModuleMenu();
      item.run();
    });
    menu.appendChild(button);
  }
  document.body.appendChild(menu);

  const rect = anchor.getBoundingClientRect();
  const width = menu.offsetWidth || 144;
  const height = menu.offsetHeight || 152;
  const left = Math.max(
    8,
    Math.min(rect.right - width, window.innerWidth - width - 8),
  );
  const top =
    rect.bottom + height + 8 <= window.innerHeight
      ? rect.bottom + 4
      : Math.max(8, rect.top - height - 4);
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;

  anchor.closest(".tree-row")?.classList.add("menu-open");
  moduleMenu = menu;
  moduleMenuAnchor = anchor;
}

function moduleField(labelText, control) {
  const wrapper = document.createElement("div");
  wrapper.className = "module-field";
  const text = document.createElement("span");
  text.textContent = labelText;
  wrapper.append(text, control);
  return wrapper;
}

function moduleNameInput(value = "") {
  const input = document.createElement("input");
  input.type = "text";
  input.maxLength = MODULE_NAME_MAX;
  input.value = value;
  input.placeholder = "例如：Java 并发";
  input.autocomplete = "off";
  return input;
}

function impactLine(impact) {
  const parts = [
    `${impact.cards} 张卡片`,
    `${impact.submodules} 个子模块`,
    `${impact.synced_cards} 张已同步 Anki`,
  ];
  if (impact.is_group) {
    parts.push(
      `${impact.feeds} 个 RSS 来源`,
      `${impact.targets} 个同步目标映射`,
    );
  }
  return parts.join(" · ");
}

function impactSummary(impact, isWarning = false) {
  const box = document.createElement("div");
  box.className = isWarning ? "module-impact warning" : "module-impact";
  const title = document.createElement("span");
  title.className = "module-impact-title";
  title.textContent = isWarning ? "当前阻塞项" : "影响范围";
  const detail = document.createElement("span");
  detail.textContent = impactLine(impact);
  box.append(title, detail);
  return box;
}

function renderModulePicker(container, items, initialId, onChange) {
  container.replaceChildren();
  let selectedId = initialId;
  if (!items.some((item) => item.id === selectedId)) {
    selectedId = items[0] ? items[0].id : null;
  }

  const syncActive = () => {
    container.querySelectorAll(".module-picker-item").forEach((button) => {
      const active = Number(button.dataset.moduleId) === selectedId;
      button.classList.toggle("active", active);
      button.setAttribute("aria-selected", String(active));
    });
  };

  for (const item of items) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "module-picker-item";
    button.setAttribute("role", "option");
    button.dataset.moduleId = String(item.id);
    button.style.paddingLeft = `${10 + item.depth * 16}px`;

    const main = document.createElement("span");
    main.className = "module-picker-main";
    const nameEl = document.createElement("span");
    nameEl.className = "module-picker-name";
    nameEl.textContent = item.name;
    main.appendChild(nameEl);

    if (item.depth > 0 && item.path.includes("/")) {
      const parentPath = item.path
        .slice(0, item.path.lastIndexOf("/"))
        .replaceAll("/", " / ");
      const pathEl = document.createElement("span");
      pathEl.className = "module-picker-path";
      pathEl.textContent = parentPath;
      main.appendChild(pathEl);
    }

    const countEl = document.createElement("span");
    countEl.className = "tree-count";
    countEl.textContent = item.card_count;

    button.append(main, countEl);
    button.addEventListener("click", () => {
      selectedId = item.id;
      syncActive();
      onChange(selectedId);
    });
    container.appendChild(button);
  }

  syncActive();
  const activeEl = container.querySelector(".module-picker-item.active");
  if (activeEl && typeof activeEl.scrollIntoView === "function") {
    activeEl.scrollIntoView({ block: "nearest" });
  }
  return selectedId;
}

function appendModuleError(message) {
  const error = document.createElement("p");
  error.className = "merge-error module-error";
  error.textContent = message;
  moduleModalBody.appendChild(error);
}

function showModuleModal(config) {
  moduleModalTitle.textContent = config.title;
  moduleModalHint.textContent = config.hint || "";
  moduleModalHint.hidden = !config.hint;
  moduleModalBody.replaceChildren();
  moduleModalConfirm.textContent = config.confirmLabel || "确定";
  moduleModalConfirm.disabled = Boolean(config.confirmDisabled);
  moduleModalConfirm.classList.toggle("danger", Boolean(config.confirmDanger));
  moduleModalSubmit = config.submit || null;
  if (config.render) config.render(moduleModalBody);
  moduleModal.hidden = false;
  const focusTarget = moduleModalBody.querySelector(
    "input, select, textarea, button",
  );
  if (focusTarget) focusTarget.focus();
}

function closeModuleModal() {
  if (moduleModalBusy) return;
  moduleModal.hidden = true;
  moduleModalConfirm.classList.remove("danger");
  moduleModalBody.replaceChildren();
  moduleModalSubmit = null;
}

async function confirmModuleModal() {
  if (moduleModalBusy || !moduleModalSubmit) return;
  moduleModalBusy = true;
  moduleModalConfirm.disabled = true;
  const label = moduleModalConfirm.textContent;
  moduleModalConfirm.textContent = "处理中…";
  try {
    const done = await moduleModalSubmit();
    if (done !== false) {
      moduleModal.hidden = true;
      moduleModalConfirm.classList.remove("danger");
      moduleModalBody.replaceChildren();
      moduleModalSubmit = null;
    }
  } catch (error) {
    appendModuleError(error.message || "操作失败");
  } finally {
    moduleModalBusy = false;
    if (!moduleModal.hidden) {
      moduleModalConfirm.disabled = false;
      moduleModalConfirm.textContent = label;
    }
  }
}

function openCreateGroup() {
  const input = moduleNameInput();
  showModuleModal({
    title: "新建组",
    hint: `组是独立的题库范围，组内去重与 Anki 同步相互隔离。${MODULE_NAME_HINT}`,
    confirmLabel: "新建组",
    render: (body) => body.appendChild(moduleField("组名", input)),
    submit: async () => {
      const name = input.value.trim();
      if (!name) {
        input.focus();
        return false;
      }
      const result = await window.cm.fetchJSON("/api/modules", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      showToast(`已新建组「${result.name}」`);
      await loadModules();
      await loadCards();
      return true;
    },
  });
}

function openCreateSubmodule(node) {
  const input = moduleNameInput();
  showModuleModal({
    title: "新建子模块",
    hint: `将在「${node.path.replaceAll("/", " / ")}」下新建子模块。${MODULE_NAME_HINT}`,
    confirmLabel: "新建",
    render: (body) => body.appendChild(moduleField("子模块名称", input)),
    submit: async () => {
      const name = input.value.trim();
      if (!name) {
        input.focus();
        return false;
      }
      const result = await window.cm.fetchJSON("/api/modules", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, parent_id: node.id }),
      });
      showToast(`已新建子模块「${result.path.replaceAll("/", " / ")}」`);
      await loadModules();
      await loadCards();
      return true;
    },
  });
}

async function openRenameModule(node) {
  let impact;
  try {
    impact = await window.cm.fetchJSON(`/api/modules/${node.id}/impact`);
  } catch (error) {
    showToast(error.message || "读取模块信息失败", true);
    return;
  }
  const input = moduleNameInput(node.name);
  showModuleModal({
    title: `重命名${node.parent_id === null ? "组" : "子模块"}`,
    hint:
      "重命名会级联更新所有子模块路径；路径变化留待下次推送同步到 Anki。" +
      MODULE_NAME_HINT,
    confirmLabel: "保存",
    render: (body) => {
      body.append(moduleField("名称", input), impactSummary(impact));
    },
    submit: async () => {
      const name = input.value.trim();
      if (!name) {
        input.focus();
        return false;
      }
      const result = await window.cm.fetchJSON(`/api/modules/${node.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      showToast(`已重命名为「${result.name}」`);
      await loadModules();
      await loadCards();
      return true;
    },
  });
}

async function openMoveModule(node) {
  const groupNode = rootGroupNode(node.id);
  if (!groupNode) {
    showToast("未找到所属组，无法移动", true);
    return;
  }
  const excluded = collectSubtreeIds(node);
  const candidates = window.cm
    .flattenModules([groupNode])
    .filter((item) => !excluded.has(item.id));

  if (candidates.length === 0) {
    showToast("组内没有可移动到的目标模块", true);
    return;
  }

  let mode = "move";
  const defaultParent = moduleIndex.get(node.id)?.parentId;
  let targetId =
    defaultParent !== null && defaultParent !== undefined
      ? defaultParent
      : candidates[0].id;

  const modeGroup = document.createElement("div");
  modeGroup.className = "module-mode-group";
  const modeButtons = [
    {
      value: "move",
      title: "移动到目标下方",
      desc: "保留当前模块层级；若撞名则合并",
    },
    {
      value: "merge",
      title: "合并到目标节点",
      desc: "递归并入卡片与子模块并删源节点",
    },
  ].map((opt) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "module-mode-btn";
    const titleEl = document.createElement("span");
    titleEl.textContent = opt.title;
    const descEl = document.createElement("span");
    descEl.textContent = opt.desc;
    btn.append(titleEl, descEl);
    btn.addEventListener("click", () => {
      mode = opt.value;
      syncModeButtons();
      refreshPreview();
    });
    modeGroup.appendChild(btn);
    return { value: opt.value, btn };
  });

  const syncModeButtons = () => {
    for (const entry of modeButtons) {
      entry.btn.classList.toggle("active", entry.value === mode);
    }
  };
  syncModeButtons();

  const picker = document.createElement("div");
  picker.className = "module-picker";
  picker.setAttribute("role", "listbox");
  picker.setAttribute("aria-label", "目标模块");

  const preview = document.createElement("div");
  preview.className = "module-impact";
  preview.textContent = "选择目标后显示影响范围";

  const refreshPreview = async () => {
    if (!targetId) return;
    const endpoint =
      mode === "merge"
        ? `/api/modules/${node.id}/merge`
        : `/api/modules/${node.id}/move`;
    const body =
      mode === "merge"
        ? { target_id: targetId, dry_run: true }
        : { target_parent_id: targetId, dry_run: true };
    try {
      const result = await window.cm.fetchJSON(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      preview.replaceChildren();
      preview.className = "module-impact";
      const titleEl = document.createElement("span");
      titleEl.className = "module-impact-title";
      titleEl.textContent = result.target_path
        ? `目标路径：${result.target_path.replaceAll("/", " / ")}`
        : "影响范围";
      const detailParts = [
        `${result.cards} 张卡片`,
        `${result.submodules} 个子模块`,
        `${result.synced_cards} 张已同步 Anki`,
      ];
      if (result.merge) detailParts.push("将递归合并并删除源模块");
      const detailEl = document.createElement("span");
      detailEl.textContent = detailParts.join(" · ");
      preview.append(titleEl, detailEl);
      moduleModalConfirm.disabled = false;
    } catch (error) {
      preview.className = "module-impact warning";
      preview.textContent = error.message || "无法预览影响范围";
      moduleModalConfirm.disabled = true;
    }
  };

  targetId = renderModulePicker(picker, candidates, targetId, (nextId) => {
    targetId = nextId;
    refreshPreview();
  });

  showModuleModal({
    title: `移动 / 合并「${node.name}」`,
    hint: `只能在「${groupNode.path.replaceAll("/", " / ")}」组内调整结构，跨组移动或顶层组合并会被拒绝。`,
    confirmLabel: "确认执行",
    render: (body) => {
      body.append(
        moduleField("操作方式", modeGroup),
        moduleField("目标模块", picker),
        preview,
      );
      refreshPreview();
    },
    submit: async () => {
      if (!targetId) return false;
      const endpoint =
        mode === "merge"
          ? `/api/modules/${node.id}/merge`
          : `/api/modules/${node.id}/move`;
      const body =
        mode === "merge"
          ? { target_id: targetId }
          : { target_parent_id: targetId };
      const result = await window.cm.fetchJSON(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      if (result.merged_into) {
        showToast(
          `已并入「${result.target_path.replaceAll("/", " / ")}」并删除源模块`,
        );
        if (state.moduleId === node.id) state.moduleId = result.merged_into;
      } else {
        showToast(`已移动到「${result.target_path.replaceAll("/", " / ")}」`);
      }
      await loadModules();
      await loadCards();
      return true;
    },
  });
}

async function openDeleteModule(node) {
  let impact;
  try {
    impact = await window.cm.fetchJSON(`/api/modules/${node.id}/impact`);
  } catch (error) {
    showToast(error.message || "读取模块信息失败", true);
    return;
  }
  const blockers = [];
  if (impact.cards) blockers.push(`${impact.cards} 张卡片`);
  if (impact.submodules) blockers.push(`${impact.submodules} 个子模块`);
  if (impact.blocking_feeds) {
    blockers.push(`${impact.blocking_feeds} 个 RSS 来源`);
  }
  if (impact.targets) blockers.push(`${impact.targets} 个同步目标映射`);

  showModuleModal({
    title:
      node.parent_id === null
        ? `删除组「${node.name}」`
        : `删除子模块「${node.name}」`,
    hint: blockers.length
      ? `无法删除：仍有 ${blockers.join("、")}。请先迁移或清理后再删除。`
      : "只允许删除空节点。删除后不可恢复，历史合并别名会解除该模块关联但保留组归属。",
    confirmLabel: "确认删除",
    confirmDisabled: blockers.length > 0,
    confirmDanger: blockers.length === 0,
    render: (body) =>
      body.appendChild(impactSummary(impact, blockers.length > 0)),
    submit: async () => {
      if (blockers.length) return false;
      await window.cm.fetchJSON(`/api/modules/${node.id}`, {
        method: "DELETE",
      });
      showToast(`已删除「${node.name}」`);
      if (state.moduleId === node.id) state.moduleId = null;
      await loadModules();
      await loadCards();
      return true;
    },
  });
}

async function openCardModuleModal() {
  if (cardMoveBusy || selectedIds.size === 0) return;
  const ids = [...selectedIds];
  let detail;
  try {
    detail = await window.cm.fetchJSON(`/api/cards/${ids[0]}`);
  } catch (error) {
    showToast(error.message || "读取卡片信息失败", true);
    return;
  }
  if (detail.group_id === null || detail.group_id === undefined) {
    showToast("所选卡片未归入任何组，无法移动模块", true);
    return;
  }
  const groupNode = rootGroupNode(detail.group_id);
  if (!groupNode) {
    showToast("未找到卡片所属的组", true);
    return;
  }
  const items = window.cm.flattenModules([groupNode]);
  cardMoveTargetId = renderModulePicker(
    cardModuleSelect,
    items,
    detail.module_id || groupNode.id,
    (nextId) => {
      cardMoveTargetId = nextId;
    },
  );
  cardModuleConfirm.disabled = !cardMoveTargetId;
  cardModuleModal.hidden = false;
}

function closeCardModuleModal() {
  if (cardMoveBusy) return;
  cardModuleModal.hidden = true;
}

async function confirmCardModuleMove() {
  const moduleId = Number(cardMoveTargetId);
  if (!moduleId || cardMoveBusy || selectedIds.size === 0) return;
  cardMoveBusy = true;
  cardModuleConfirm.disabled = true;
  cardModuleConfirm.textContent = "移动中…";
  try {
    const result = await window.cm.fetchJSON("/api/cards/move", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids: [...selectedIds], module_id: moduleId }),
    });
    removeFromSelection([
      ...result.updated_ids,
      ...result.skipped_ids,
      ...result.failed.map((item) => item.id),
    ]);
    const parts = [`已移动 ${result.updated_ids.length} 张`];
    if (result.skipped_ids.length) {
      parts.push(`跳过 ${result.skipped_ids.length} 张（已在该模块）`);
    }
    if (result.failed.length) parts.push(`${result.failed.length} 张不存在`);
    showToast(parts.join("，"));
    cardModuleModal.hidden = true;
    await loadModules();
    await loadCards();
  } catch (error) {
    showToast(error.message || "移动失败", true);
  } finally {
    cardMoveBusy = false;
    cardModuleConfirm.disabled = false;
    cardModuleConfirm.textContent = "移动到该模块";
  }
}

function cardNoteLinks(card) {
  return (card.anki_links || []).filter((link) => link.anki_note_id);
}

function renderMergeChoices() {
  mergeCardList.replaceChildren();
  for (const card of mergeDetails) {
    const label = document.createElement("label");
    label.className = "merge-choice";

    const radio = document.createElement("input");
    radio.type = "radio";
    radio.name = "merge-survivor";
    radio.value = String(card.id);
    radio.checked = card.id === mergeSurvivorId;
    radio.addEventListener("change", () => {
      mergeSurvivorId = card.id;
    });

    const body = document.createElement("div");
    body.className = "merge-choice-body";

    const front = document.createElement("div");
    front.className = "merge-choice-front";
    front.textContent = card.front_md.replace(/\s+/g, " ").slice(0, 140);

    const meta = document.createElement("div");
    meta.className = "merge-choice-meta";
    const status = window.cm.statusMeta(card.status);
    const notes = cardNoteLinks(card).map(
      (link) =>
        `${link.target_name || `目标 ${link.target_id}`} note ${link.anki_note_id}`,
    );
    meta.textContent = [
      card.module_path ? card.module_path.replaceAll("/", " / ") : "未分类",
      status.label,
      notes.length ? notes.join(" · ") : "无 Anki note",
    ].join(" · ");

    body.append(front, meta);
    label.append(radio, body);
    mergeCardList.appendChild(label);
  }
}

function renderMergeOptions() {
  mergeOptions.replaceChildren();
  deleteUnclaimedNotes = false;
  if (!mergeDetails.some((card) => cardNoteLinks(card).length)) return;

  const label = document.createElement("label");
  label.className = "merge-option";

  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.addEventListener("change", () => {
    deleteUnclaimedNotes = checkbox.checked;
  });

  const text = document.createElement("span");
  text.textContent = "同时在 Anki 中删除未被接管的 note（不可逆）";

  label.append(checkbox, text);
  mergeOptions.appendChild(label);
}

function renderMergeWarnings() {
  const modules = new Set(mergeDetails.map((card) => card.module_path || ""));
  const notesByTarget = new Map();
  for (const card of mergeDetails) {
    for (const link of cardNoteLinks(card)) {
      const key = link.target_name || `目标 ${link.target_id}`;
      notesByTarget.set(key, (notesByTarget.get(key) || 0) + 1);
    }
  }
  const warnings = [
    "合并后保留卡会回到草稿状态，请确认背面或手动生成 AI 答案后再同步。",
  ];
  if (modules.size > 1) {
    warnings.push("所选卡片来自多个模块，合并后保留卡仍留在原模块。");
  }
  if (notesByTarget.size > 0) {
    const detail = [...notesByTarget]
      .map(([name, count]) => `${name} ${count} 个`)
      .join("、");
    warnings.push(
      `已关联 Anki note：${detail}。每个目标最多接管 1 个；其余 note 默认不会在 Anki 中自动删除，请手动处理。`,
    );
  }

  mergeWarnings.replaceChildren();
  for (const text of warnings) {
    const p = document.createElement("p");
    p.textContent = text;
    mergeWarnings.appendChild(p);
  }
}

async function openMergeModal() {
  if (mergeBusy || selectedIds.size < 2) return;
  mergeButton.disabled = true;
  mergeButton.textContent = "加载所选卡片…";

  try {
    mergeDetails = await Promise.all(
      [...selectedIds].map((id) => window.cm.fetchJSON(`/api/cards/${id}`)),
    );
  } catch (error) {
    updateSelectionUI();
    const failure = document.createElement("p");
    failure.className = "merge-error";
    failure.textContent = error.message || "加载所选卡片失败";
    listBox.prepend(failure);
    return;
  }

  mergeDetails.sort(
    (a, b) =>
      String(a.created_at || "").localeCompare(String(b.created_at || "")) ||
      a.id - b.id,
  );
  mergeSurvivorId = mergeDetails[0].id;
  mergeDoneRedirectUrl = null;
  mergeCancel.hidden = false;
  mergeConfirm.textContent = "确认合并";
  renderMergeChoices();
  renderMergeOptions();
  renderMergeWarnings();
  mergeModal.hidden = false;
  updateSelectionUI();
}

function closeMergeModal() {
  if (mergeBusy) return;
  if (mergeDoneRedirectUrl) {
    const nextUrl = mergeDoneRedirectUrl;
    mergeDoneRedirectUrl = null;
    window.location.href = nextUrl;
    return;
  }
  mergeModal.hidden = true;
  mergeDetails = [];
  mergeSurvivorId = null;
  mergeCancel.hidden = false;
  mergeConfirm.textContent = "确认合并";
  deleteUnclaimedNotes = false;
  mergeOptions.replaceChildren();
  updateSelectionUI();
}

async function confirmMerge() {
  if (mergeDoneRedirectUrl) {
    const nextUrl = mergeDoneRedirectUrl;
    mergeDoneRedirectUrl = null;
    window.location.href = nextUrl;
    return;
  }
  if (mergeBusy || mergeSurvivorId === null) return;
  const sourceIds = mergeDetails
    .map((card) => card.id)
    .filter((id) => id !== mergeSurvivorId);
  if (sourceIds.length === 0) return;

  if (
    deleteUnclaimedNotes &&
    !window.confirm(
      "将在 Anki 中永久删除未被接管的 note，删除后无法恢复。确认继续合并？",
    )
  ) {
    return;
  }

  mergeBusy = true;
  mergeConfirm.disabled = true;
  mergeConfirm.textContent = "合并中…";
  try {
    const result = await window.cm.fetchJSON("/api/cards/merge", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        survivor_id: mergeSurvivorId,
        source_ids: sourceIds,
        delete_unclaimed_notes: deleteUnclaimedNotes,
      }),
    });
    const errors = result.note_delete_errors || [];
    selectedIds.clear();
    persistSelection();
    const nextUrl = `/cards/${result.card.id}`;
    if (errors.length) {
      mergeWarnings.replaceChildren();
      const failure = document.createElement("p");
      failure.className = "merge-error";
      failure.textContent = `合并已完成，但以下 Anki note 删除失败，请在 Anki 中手动删除：${errors.join("；")}`;
      mergeWarnings.appendChild(failure);
      mergeDoneRedirectUrl = nextUrl;
      mergeCancel.hidden = true;
      mergeConfirm.textContent = "查看合并后的卡片";
      return;
    }
    mergeModal.hidden = true;
    window.location.href = nextUrl;
  } catch (error) {
    mergeWarnings.replaceChildren();
    const failure = document.createElement("p");
    failure.className = "merge-error";
    failure.textContent = error.message || "合并失败";
    mergeWarnings.appendChild(failure);
  } finally {
    mergeBusy = false;
    mergeConfirm.disabled = false;
    if (!mergeDoneRedirectUrl) mergeConfirm.textContent = "确认合并";
  }
}

treeAll.addEventListener("click", () => {
  state.moduleId = null;
  state.page = 1;
  setActiveTree(treeAll);
  loadCards();
});

const reloadAfterSearch = window.cm.debounce(() => loadCards(), 300);

searchInput.addEventListener("input", () => {
  state.q = searchInput.value.trim();
  state.page = 1;
  persistState();
  reloadAfterSearch();
});

statusFilter.addEventListener("click", (event) => {
  const chip = event.target.closest(".chip");
  if (!chip) return;
  const value = chip.dataset.status;
  if (!value) {
    state.statuses = [];
  } else {
    const selected = new Set(state.statuses);
    if (selected.has(value)) {
      selected.delete(value);
    } else {
      selected.add(value);
    }
    state.statuses = [...STATUS_VALUES].filter((item) => selected.has(item));
  }
  syncControls();
  state.page = 1;
  loadCards();
});

flagFilter.addEventListener("click", () => {
  state.flagged = !state.flagged;
  syncControls();
  state.page = 1;
  loadCards();
});

compoundFilter.addEventListener("click", () => {
  state.compound = !state.compound;
  syncControls();
  state.page = 1;
  loadCards();
});

sortSelect.addEventListener("change", () => {
  state.sort = sortSelect.value;
  state.page = 1;
  loadCards();
});

prevButton.addEventListener("click", () => {
  if (state.page > 1) {
    state.page -= 1;
    loadCards();
  }
});

nextButton.addEventListener("click", () => {
  const pages = Math.ceil(state.total / state.pageSize);
  if (state.page < pages) {
    state.page += 1;
    loadCards();
  }
});

mergeButton.addEventListener("click", openMergeModal);
archiveButton.addEventListener("click", archiveSelected);
readyButton.addEventListener("click", markSelectedReady);
moveModuleButton.addEventListener("click", openCardModuleModal);
newGroupButton.addEventListener("click", openCreateGroup);
selectAllButton.addEventListener("click", selectAllFiltered);
clearSelectionButton.addEventListener("click", () => {
  selectedIds.clear();
  lastCheckedIndex = null;
  persistSelection();
  updateSelectionUI();
  document.querySelectorAll(".card-select").forEach((box) => {
    box.checked = false;
    box.closest(".card-item")?.classList.remove("selected");
  });
});
mergeCancel.addEventListener("click", closeMergeModal);
mergeConfirm.addEventListener("click", confirmMerge);
mergeModal.addEventListener("click", (event) => {
  if (event.target === mergeModal) closeMergeModal();
});
moduleModalCancel.addEventListener("click", closeModuleModal);
moduleModalConfirm.addEventListener("click", confirmModuleModal);
moduleModal.addEventListener("click", (event) => {
  if (event.target === moduleModal) closeModuleModal();
});
moduleModalBody.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && event.target.tagName === "INPUT") {
    event.preventDefault();
    confirmModuleModal();
  }
});
cardModuleCancel.addEventListener("click", closeCardModuleModal);
cardModuleConfirm.addEventListener("click", confirmCardModuleMove);
cardModuleModal.addEventListener("click", (event) => {
  if (event.target === cardModuleModal) closeCardModuleModal();
});
document.addEventListener("pointerdown", (event) => {
  if (!moduleMenu) return;
  if (moduleMenu.contains(event.target)) return;
  if (event.target.closest && event.target.closest(".tree-actions")) return;
  closeModuleMenu();
});
window.addEventListener("resize", closeModuleMenu);
window.addEventListener("scroll", closeModuleMenu, true);
document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") return;
  if (!mergeModal.hidden) closeMergeModal();
  if (!moduleModal.hidden) closeModuleModal();
  if (!cardModuleModal.hidden) closeCardModuleModal();
  closeModuleMenu();
});

restoreState();
restoreSelection();
syncControls();
updateSelectionUI();
loadModules();
loadCards();
