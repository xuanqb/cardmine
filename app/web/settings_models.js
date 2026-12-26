(function initChatModelPresets() {
  const form = document.getElementById("settings-form");
  const section = document.getElementById("ai-models-section");
  const manageBtn = document.getElementById("ai-models-manage");
  const dirtyBadge = document.getElementById("ai-models-dirty");
  const selectedEl = document.getElementById("ai-models-selected");

  const modalBackdrop = document.getElementById("ai-models-modal");
  const modalCloseBtn = document.getElementById("ai-models-modal-close");
  const modalCancelBtn = document.getElementById("ai-models-modal-cancel");
  const modalApplyBtn = document.getElementById("ai-models-modal-apply");
  const gatewayEl = document.getElementById("ai-models-gateway");
  const fetchBtn = document.getElementById("ai-models-fetch");
  const statusEl = document.getElementById("ai-models-status");
  const manualInput = document.getElementById("ai-models-manual-input");
  const manualAddBtn = document.getElementById("ai-models-manual-add");
  const searchInput = document.getElementById("ai-models-search");
  const filterAllBtn = document.getElementById("ai-models-filter-all");
  const filterCheckedBtn = document.getElementById("ai-models-filter-checked");
  const candidatesCount = document.getElementById("ai-models-candidates-count");
  const candidatesEl = document.getElementById("ai-models-candidates");
  const modalSummaryEl = document.getElementById("ai-models-modal-summary");

  if (!form || !section || !manageBtn || !selectedEl || !modalBackdrop) return;

  const CACHE_PREFIX = "cardmine.aiModelsCache.";
  const EFFORT_OPTIONS = [
    ["", "默认（不传）"],
    ["low", "低（low）"],
    ["medium", "中（medium）"],
    ["high", "高（high）"],
    ["xhigh", "超高（xhigh）"],
    ["max", "最高（max）"],
  ];

  let presets = [];
  let savedSnapshot = "[]";
  let draftPresets = [];
  let fetchedModels = [];
  let fetchedModelSet = null;
  let fetchedAt = null;
  let activeFilter = "all";
  let fetching = false;
  let defaultDirty = false;

  function showStatus(text, isError = false) {
    if (!statusEl) return;
    statusEl.textContent = text;
    statusEl.classList.toggle("is-error", isError);
    statusEl.hidden = !text;
  }

  function notify(text, isError = false) {
    if (typeof window.showToast === "function") {
      window.showToast(text, isError);
    } else if (window.cm && typeof window.cm.showToast === "function") {
      window.cm.showToast(text, isError);
    }
  }

  function cloneList(list) {
    return list.map((item) => ({
      id: item.id,
      model: item.model || "",
      label: item.label || "",
      reasoning_effort: item.reasoning_effort || "",
      enabled: Boolean(item.enabled),
    }));
  }

  function serializePresets(list = presets) {
    return list.map((item) => ({
      id: item.id,
      model: (item.model || "").trim(),
      label: (item.label || "").trim(),
      reasoning_effort: (item.reasoning_effort || "").trim(),
      enabled: Boolean(item.enabled),
    }));
  }

  function updateDirtyBadge() {
    if (!dirtyBadge) return;
    const isDirty =
      defaultDirty ||
      JSON.stringify(serializePresets(presets)) !== savedSnapshot;
    dirtyBadge.hidden = !isDirty;
  }

  function effectiveGatewayUrl() {
    const answerUrl = (
      form.elements.namedItem("ai_answer_base_url")?.value || ""
    )
      .trim()
      .replace(/\/+$/, "");
    const chatUrl = (form.elements.namedItem("ai_base_url")?.value || "")
      .trim()
      .replace(/\/+$/, "");
    return answerUrl || chatUrl;
  }

  function defaultModelInfo() {
    const answerModel = (
      form.elements.namedItem("ai_answer_model")?.value || ""
    ).trim();
    const chatModel = (
      form.elements.namedItem("ai_chat_model")?.value || ""
    ).trim();
    const effort = (
      form.elements.namedItem("ai_answer_reasoning_effort")?.value || ""
    ).trim();
    return { model: answerModel || chatModel, effort };
  }

  function isDefaultPreset(preset, def = defaultModelInfo()) {
    return Boolean(
      def.model &&
      preset.model === def.model &&
      (preset.reasoning_effort || "") === def.effort,
    );
  }

  function hasCustomFields(entry) {
    return Boolean(
      (entry.label || "").trim() || (entry.reasoning_effort || "").trim(),
    );
  }

  function makeId(model, list = presets) {
    const used = new Set(list.map((item) => item.id));
    used.add("default");
    const base =
      (model || "model")
        .trim()
        .replace(/[^a-zA-Z0-9._-]+/g, "-")
        .replace(/^[-._]+|[-._]+$/g, "")
        .slice(0, 68) || "model";
    let candidate = base;
    let suffix = 2;
    while (used.has(candidate)) {
      candidate = `${base}-${suffix}`;
      suffix += 1;
    }
    return candidate;
  }

  function readCache(gatewayUrl) {
    if (!gatewayUrl) return null;
    try {
      const raw = window.sessionStorage.getItem(CACHE_PREFIX + gatewayUrl);
      if (!raw) return null;
      const parsed = JSON.parse(raw);
      if (!Array.isArray(parsed?.models)) return null;
      return parsed;
    } catch (error) {
      return null;
    }
  }

  function writeCache(gatewayUrl, models) {
    if (!gatewayUrl) return;
    try {
      window.sessionStorage.setItem(
        CACHE_PREFIX + gatewayUrl,
        JSON.stringify({ models, fetchedAt: new Date().toISOString() }),
      );
    } catch (error) {
      /* sessionStorage 不可用时仅保留内存 */
    }
  }

  function formatShortTime(iso) {
    if (!iso) return "";
    const date = new Date(iso);
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleTimeString("zh-CN", {
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function makeActionButton(label, title, onClick, disabled = false) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "ghost ai-model-action";
    btn.textContent = label;
    btn.title = title;
    btn.setAttribute("aria-label", title);
    btn.disabled = disabled;
    btn.addEventListener("click", onClick);
    return btn;
  }

  function applyDefaultFromPreset(preset) {
    const modelInput = form.elements.namedItem("ai_answer_model");
    const effortSelect = form.elements.namedItem("ai_answer_reasoning_effort");
    if (modelInput) {
      modelInput.value = preset.model;
      modelInput.dispatchEvent(new Event("input", { bubbles: true }));
    }
    if (effortSelect) {
      effortSelect.value = preset.reasoning_effort || "";
      effortSelect.dispatchEvent(new Event("change", { bubbles: true }));
    }
    defaultDirty = true;
    updateDirtyBadge();
    renderSelected();
    notify(`已设为默认：${preset.model}（记得保存设置）`);
  }

  function renderSelected() {
    selectedEl.replaceChildren();
    if (!presets.length) {
      const empty = document.createElement("p");
      empty.className = "hint ai-models-empty";
      empty.textContent =
        "尚未添加额外对话模型。点击右上角「管理模型」拉取勾选或手动补录。";
      selectedEl.append(empty);
      return;
    }

    const def = defaultModelInfo();
    const cached = readCache(effectiveGatewayUrl());
    const knownSet =
      fetchedModelSet ||
      (cached ? new Set(cached.models.map((item) => item.id)) : null);

    presets.forEach((preset, index) => {
      const isDefault = isDefaultPreset(preset, def);
      const card = document.createElement("div");
      card.className = "ai-model-row";
      if (!preset.enabled) card.classList.add("is-disabled");

      const main = document.createElement("div");
      main.className = "ai-model-row-main";

      const toggleLabel = document.createElement("label");
      toggleLabel.className = "checkbox ai-model-toggle";
      const toggle = document.createElement("input");
      toggle.type = "checkbox";
      toggle.checked = Boolean(preset.enabled);
      toggle.setAttribute("aria-label", `启用 ${preset.model}`);
      toggle.addEventListener("change", () => {
        preset.enabled = toggle.checked;
        card.classList.toggle("is-disabled", !preset.enabled);
        updateDirtyBadge();
      });
      toggleLabel.append(toggle);

      const identity = document.createElement("div");
      identity.className = "ai-model-identity";
      const code = document.createElement("span");
      code.className = "ai-model-id";
      code.textContent = preset.model;
      identity.append(code);

      if (isDefault) {
        const badge = document.createElement("span");
        badge.className = "ai-model-badge default";
        badge.textContent = "默认";
        identity.append(badge);
      }
      if (knownSet && !knownSet.has(preset.model)) {
        const badge = document.createElement("span");
        badge.className = "ai-model-badge missing";
        badge.textContent = "未在当前列表";
        identity.append(badge);
      }

      const actions = document.createElement("div");
      actions.className = "ai-model-row-actions";
      if (!isDefault) {
        actions.append(
          makeActionButton(
            "设为默认",
            `把 ${preset.model} 设为默认答案模型`,
            () => applyDefaultFromPreset(preset),
          ),
        );
      }
      actions.append(
        makeActionButton(
          "↑",
          `上移 ${preset.model}`,
          () => {
            const [item] = presets.splice(index, 1);
            presets.splice(index - 1, 0, item);
            updateDirtyBadge();
            renderSelected();
          },
          index === 0,
        ),
        makeActionButton(
          "↓",
          `下移 ${preset.model}`,
          () => {
            const [item] = presets.splice(index, 1);
            presets.splice(index + 1, 0, item);
            updateDirtyBadge();
            renderSelected();
          },
          index === presets.length - 1,
        ),
        makeActionButton(
          "复制",
          `复制 ${preset.model} 以配置另一档思考强度`,
          () => {
            presets.splice(index + 1, 0, {
              id: makeId(preset.model, presets),
              model: preset.model,
              label: "",
              reasoning_effort: preset.reasoning_effort || "",
              enabled: true,
            });
            updateDirtyBadge();
            renderSelected();
          },
        ),
        makeActionButton("移除", `移除 ${preset.model}`, () => {
          presets.splice(index, 1);
          updateDirtyBadge();
          renderSelected();
        }),
      );

      main.append(toggleLabel, identity, actions);

      const fields = document.createElement("div");
      fields.className = "ai-model-row-fields";

      const labelInput = document.createElement("input");
      labelInput.type = "text";
      labelInput.className = "ai-model-label-input";
      labelInput.placeholder = "显示名（可选，默认展示模型 ID）";
      labelInput.value = preset.label || "";
      labelInput.maxLength = 80;
      labelInput.setAttribute("aria-label", `${preset.model} 显示名`);
      labelInput.addEventListener("input", () => {
        preset.label = labelInput.value;
        updateDirtyBadge();
      });

      const effortSelect = document.createElement("select");
      effortSelect.className = "ai-model-effort-select";
      effortSelect.setAttribute("aria-label", `${preset.model} 思考强度`);
      for (const [val, text] of EFFORT_OPTIONS) {
        effortSelect.append(new Option(text, val));
      }
      effortSelect.value = preset.reasoning_effort || "";
      effortSelect.addEventListener("change", () => {
        preset.reasoning_effort = effortSelect.value;
        updateDirtyBadge();
        renderSelected();
      });

      fields.append(labelInput, effortSelect);
      card.append(main, fields);
      selectedEl.append(card);
    });
  }

  function draftMatches(modelId) {
    return draftPresets.filter((item) => item.model === modelId);
  }

  function isModelChecked(modelId) {
    return draftMatches(modelId).some((item) => item.enabled);
  }

  function setModelChecked(modelId, checked) {
    if (checked) {
      const existing = draftMatches(modelId);
      if (existing.length) {
        for (const entry of existing) entry.enabled = true;
      } else {
        draftPresets.push({
          id: makeId(modelId, draftPresets),
          model: modelId,
          label: "",
          reasoning_effort: "",
          enabled: true,
        });
      }
      return;
    }
    const next = [];
    for (const entry of draftPresets) {
      if (entry.model !== modelId) {
        next.push(entry);
      } else if (hasCustomFields(entry)) {
        next.push({ ...entry, enabled: false });
      }
    }
    draftPresets = next;
  }

  function renderFilterTabs() {
    filterAllBtn?.classList.toggle("active", activeFilter === "all");
    filterAllBtn?.setAttribute(
      "aria-selected",
      activeFilter === "all" ? "true" : "false",
    );
    filterCheckedBtn?.classList.toggle("active", activeFilter === "checked");
    filterCheckedBtn?.setAttribute(
      "aria-selected",
      activeFilter === "checked" ? "true" : "false",
    );
  }

  function renderCandidates() {
    if (!candidatesEl) return;
    renderFilterTabs();

    const query = (searchInput?.value || "").trim().toLowerCase();
    const fetchedById = new Map(fetchedModels.map((item) => [item.id, item]));
    const rows = [];
    const seen = new Set();

    if (activeFilter === "checked") {
      for (const entry of draftPresets) {
        if (!entry.enabled || seen.has(entry.model)) continue;
        seen.add(entry.model);
        const remote = fetchedById.get(entry.model);
        rows.push({
          id: entry.model,
          owned_by: remote?.owned_by || "",
          missing: Boolean(
            fetchedModelSet && !fetchedModelSet.has(entry.model),
          ),
        });
      }
    } else {
      for (const item of fetchedModels) {
        seen.add(item.id);
        rows.push({ ...item, missing: false });
      }
      for (const entry of draftPresets) {
        if (!entry.enabled || seen.has(entry.model)) continue;
        seen.add(entry.model);
        rows.push({
          id: entry.model,
          owned_by: "",
          missing: Boolean(fetchedModelSet),
        });
      }
    }

    const filtered = rows.filter((item) => {
      if (!query) return true;
      return (
        item.id.toLowerCase().includes(query) ||
        (item.owned_by || "").toLowerCase().includes(query)
      );
    });

    if (candidatesCount) {
      candidatesCount.textContent = `${filtered.length} / ${rows.length}`;
    }
    const enabledCount = draftPresets.filter((item) => item.enabled).length;
    if (modalSummaryEl) {
      modalSummaryEl.textContent = `当前草稿已启用 ${enabledCount} 个预设`;
    }

    candidatesEl.replaceChildren();
    if (!filtered.length) {
      const empty = document.createElement("p");
      empty.className = "hint ai-models-empty-modal";
      if (!fetchedModels.length && activeFilter === "all") {
        empty.textContent =
          "尚未拉取模型列表。点击右上角「拉取模型」，或直接在上方手动补录。";
      } else if (activeFilter === "checked") {
        empty.textContent = "暂无已勾选的模型。";
      } else {
        empty.textContent = "没有匹配的模型。";
      }
      candidatesEl.append(empty);
      return;
    }

    for (const item of filtered) {
      const label = document.createElement("label");
      label.className = "ai-model-candidate";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = isModelChecked(item.id);
      checkbox.addEventListener("change", () => {
        setModelChecked(item.id, checkbox.checked);
        renderCandidates();
      });

      const name = document.createElement("span");
      name.className = "ai-model-candidate-id";
      name.textContent = item.id;
      label.append(checkbox, name);
      if (item.missing) {
        const badge = document.createElement("span");
        badge.className = "ai-model-badge missing";
        badge.textContent = "未在当前列表";
        label.append(badge);
      }
      if (item.owned_by) {
        const owner = document.createElement("span");
        owner.className = "ai-model-candidate-owner";
        owner.textContent = item.owned_by;
        label.append(owner);
      }
      candidatesEl.append(label);
    }
  }

  function addManualModel() {
    const model = (manualInput?.value || "").trim();
    if (!model) {
      notify("请输入模型 ID", true);
      return;
    }
    draftPresets.push({
      id: makeId(model, draftPresets),
      model,
      label: "",
      reasoning_effort: "",
      enabled: true,
    });
    if (manualInput) manualInput.value = "";
    renderCandidates();
  }

  async function fetchGatewayModels() {
    if (fetching) return;
    fetching = true;
    fetchBtn.disabled = true;
    fetchBtn.textContent = "拉取中…";
    showStatus("");
    const baseUrl = (
      form.elements.namedItem("ai_answer_base_url")?.value || ""
    ).trim();
    const apiKey = (
      form.elements.namedItem("ai_answer_api_key")?.value || ""
    ).trim();
    try {
      const data = await window.cm.fetchJSON("/api/ai/models", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ base_url: baseUrl, api_key: apiKey }),
      });
      fetchedModels = Array.isArray(data.models) ? data.models : [];
      fetchedModelSet = new Set(fetchedModels.map((item) => item.id));
      fetchedAt = new Date().toISOString();
      writeCache(data.base_url || effectiveGatewayUrl(), fetchedModels);
      if (gatewayEl) {
        gatewayEl.textContent = `当前网关：${data.base_url || "未配置"}`;
      }
      const missingCount = draftPresets.filter(
        (item) => item.enabled && !fetchedModelSet.has(item.model),
      ).length;
      const summary = `已拉取 ${fetchedModels.length} 个模型（${formatShortTime(fetchedAt)}）`;
      showStatus(
        missingCount > 0
          ? `${summary}；有 ${missingCount} 个已启用模型未在当前列表出现，已保留`
          : summary,
      );
      renderCandidates();
    } catch (error) {
      showStatus(error.message || "拉取模型失败", true);
      notify(error.message || "拉取模型失败", true);
    } finally {
      fetching = false;
      fetchBtn.disabled = false;
      fetchBtn.textContent = fetchedModels.length ? "重新拉取" : "拉取模型";
    }
  }

  function openModal() {
    draftPresets = cloneList(presets);
    activeFilter = "all";
    if (searchInput) searchInput.value = "";
    if (manualInput) manualInput.value = "";

    const gatewayUrl = effectiveGatewayUrl();
    if (gatewayEl) {
      gatewayEl.textContent = `当前网关：${gatewayUrl || "未配置（请先填写答案或 Chat Base URL）"}`;
    }
    const cached = readCache(gatewayUrl);
    if (cached) {
      fetchedModels = cached.models;
      fetchedModelSet = new Set(fetchedModels.map((item) => item.id));
      fetchedAt = cached.fetchedAt || null;
      const timeLabel = formatShortTime(fetchedAt);
      showStatus(
        `已加载本会话缓存的 ${fetchedModels.length} 个模型${timeLabel ? `（拉取于 ${timeLabel}）` : ""}`,
      );
    } else {
      fetchedModels = [];
      fetchedModelSet = null;
      fetchedAt = null;
      showStatus("");
    }
    if (fetchBtn) {
      fetchBtn.textContent = fetchedModels.length ? "重新拉取" : "拉取模型";
    }
    renderCandidates();
    modalBackdrop.hidden = false;
    searchInput?.focus();
  }

  function closeModal() {
    modalBackdrop.hidden = true;
    draftPresets = [];
  }

  function applyModal() {
    presets = cloneList(draftPresets);
    modalBackdrop.hidden = true;
    draftPresets = [];
    updateDirtyBadge();
    renderSelected();
  }

  async function loadPresets() {
    try {
      const data = await window.cm.fetchJSON("/api/settings");
      presets = Array.isArray(data.ai_answer_models)
        ? cloneList(data.ai_answer_models)
        : [];
      savedSnapshot = JSON.stringify(serializePresets(presets));
      defaultDirty = false;
      updateDirtyBadge();
      renderSelected();
    } catch (error) {
      notify(error.message || "读取模型预设失败", true);
    }
  }

  manageBtn.addEventListener("click", openModal);
  modalCloseBtn?.addEventListener("click", closeModal);
  modalCancelBtn?.addEventListener("click", closeModal);
  modalApplyBtn?.addEventListener("click", applyModal);
  window.cm?.bindModalDismiss?.(modalBackdrop, closeModal);

  fetchBtn?.addEventListener("click", fetchGatewayModels);
  manualAddBtn?.addEventListener("click", addManualModel);
  manualInput?.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      addManualModel();
    }
  });
  searchInput?.addEventListener("input", renderCandidates);
  filterAllBtn?.addEventListener("click", () => {
    activeFilter = "all";
    renderCandidates();
  });
  filterCheckedBtn?.addEventListener("click", () => {
    activeFilter = "checked";
    renderCandidates();
  });

  for (const fieldName of [
    "ai_answer_model",
    "ai_chat_model",
    "ai_answer_reasoning_effort",
  ]) {
    form.elements
      .namedItem(fieldName)
      ?.addEventListener("input", renderSelected);
    form.elements
      .namedItem(fieldName)
      ?.addEventListener("change", renderSelected);
  }

  form.addEventListener("submit", async () => {
    try {
      const saved = await window.cm.fetchJSON("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ai_answer_models: serializePresets(presets) }),
      });
      if (Array.isArray(saved.ai_answer_models)) {
        presets = cloneList(saved.ai_answer_models);
      }
      savedSnapshot = JSON.stringify(serializePresets(presets));
      defaultDirty = false;
      updateDirtyBadge();
      renderSelected();
    } catch (error) {
      notify(error.message || "模型预设保存失败", true);
    }
  });

  loadPresets();
})();
