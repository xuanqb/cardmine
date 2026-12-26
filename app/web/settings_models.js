(function initChatModelPresets() {
  const form = document.getElementById("settings-form");
  const section = document.getElementById("ai-models-section");
  const fetchBtn = document.getElementById("ai-models-fetch");
  const statusEl = document.getElementById("ai-models-status");
  const manualInput = document.getElementById("ai-models-manual-input");
  const manualAddBtn = document.getElementById("ai-models-manual-add");
  const candidatesBox = document.getElementById("ai-models-candidates-box");
  const searchInput = document.getElementById("ai-models-search");
  const candidatesCount = document.getElementById("ai-models-candidates-count");
  const candidatesEl = document.getElementById("ai-models-candidates");
  const selectedEl = document.getElementById("ai-models-selected");
  if (!form || !section || !fetchBtn || !selectedEl) return;

  const EFFORT_OPTIONS = [
    ["", "默认（不传）"],
    ["low", "低（low）"],
    ["medium", "中（medium）"],
    ["high", "高（high）"],
    ["xhigh", "超高（xhigh）"],
    ["max", "最高（max）"],
  ];

  let presets = [];
  let fetchedModels = [];
  let fetchedModelSet = null;
  let fetching = false;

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

  function makeId(model) {
    const used = new Set(presets.map((item) => item.id));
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

  function findByModel(modelId) {
    return presets.filter((item) => item.model === modelId);
  }

  function renderSelected() {
    selectedEl.replaceChildren();
    if (!presets.length) {
      const empty = document.createElement("p");
      empty.className = "hint ai-models-empty";
      empty.textContent =
        "尚未添加额外对话模型。可点击「拉取模型」勾选启用，或在上方手动补录。";
      selectedEl.append(empty);
      return;
    }

    const def = defaultModelInfo();
    presets.forEach((preset, index) => {
      const row = document.createElement("div");
      row.className = "ai-model-row";
      if (!preset.enabled) row.classList.add("is-disabled");

      const toggleLabel = document.createElement("label");
      toggleLabel.className = "checkbox ai-model-toggle";
      const toggle = document.createElement("input");
      toggle.type = "checkbox";
      toggle.checked = Boolean(preset.enabled);
      toggle.setAttribute("aria-label", `启用 ${preset.model}`);
      toggle.addEventListener("change", () => {
        preset.enabled = toggle.checked;
        row.classList.toggle("is-disabled", !preset.enabled);
        renderCandidates();
      });
      toggleLabel.append(toggle);

      const identity = document.createElement("div");
      identity.className = "ai-model-identity";
      const code = document.createElement("span");
      code.className = "ai-model-id";
      code.textContent = preset.model;
      identity.append(code);

      if (
        def.model &&
        preset.model === def.model &&
        (preset.reasoning_effort || "") === def.effort
      ) {
        const badge = document.createElement("span");
        badge.className = "ai-model-badge default";
        badge.textContent = "默认";
        identity.append(badge);
      }
      if (fetchedModelSet && !fetchedModelSet.has(preset.model)) {
        const badge = document.createElement("span");
        badge.className = "ai-model-badge missing";
        badge.textContent = "未在当前列表";
        identity.append(badge);
      }

      const labelInput = document.createElement("input");
      labelInput.type = "text";
      labelInput.className = "ai-model-label-input";
      labelInput.placeholder = "显示名（可选）";
      labelInput.value = preset.label || "";
      labelInput.maxLength = 80;
      labelInput.setAttribute("aria-label", `${preset.model} 显示名`);
      labelInput.addEventListener("input", () => {
        preset.label = labelInput.value;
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
        renderSelected();
      });

      const removeBtn = document.createElement("button");
      removeBtn.type = "button";
      removeBtn.className = "ghost ai-model-remove";
      removeBtn.textContent = "移除";
      removeBtn.addEventListener("click", () => {
        presets.splice(index, 1);
        renderSelected();
        renderCandidates();
      });

      row.append(toggleLabel, identity, labelInput, effortSelect, removeBtn);
      selectedEl.append(row);
    });
  }

  function renderCandidates() {
    if (!candidatesBox || !candidatesEl) return;
    if (!fetchedModels.length) {
      candidatesBox.hidden = true;
      return;
    }
    candidatesBox.hidden = false;
    const query = (searchInput?.value || "").trim().toLowerCase();
    const filtered = fetchedModels.filter((item) =>
      query ? item.id.toLowerCase().includes(query) : true,
    );
    if (candidatesCount) {
      candidatesCount.textContent = `${filtered.length} / ${fetchedModels.length}`;
    }

    candidatesEl.replaceChildren();
    if (!filtered.length) {
      const empty = document.createElement("p");
      empty.className = "hint ai-models-empty";
      empty.textContent = "没有匹配的模型";
      candidatesEl.append(empty);
      return;
    }

    for (const item of filtered) {
      const label = document.createElement("label");
      label.className = "ai-model-candidate";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      const matches = findByModel(item.id);
      checkbox.checked = matches.some((entry) => entry.enabled);
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) {
          const existing = findByModel(item.id);
          if (existing.length) {
            for (const entry of existing) entry.enabled = true;
          } else {
            presets.push({
              id: makeId(item.id),
              model: item.id,
              label: "",
              reasoning_effort: "",
              enabled: true,
            });
          }
        } else {
          for (const entry of findByModel(item.id)) {
            entry.enabled = false;
          }
        }
        renderSelected();
      });

      const name = document.createElement("span");
      name.className = "ai-model-candidate-id";
      name.textContent = item.id;
      label.append(checkbox, name);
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
    presets.push({
      id: makeId(model),
      model,
      label: "",
      reasoning_effort: "",
      enabled: true,
    });
    if (manualInput) manualInput.value = "";
    renderSelected();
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
      const missingCount = presets.filter(
        (item) => item.enabled && !fetchedModelSet.has(item.model),
      ).length;
      const summary = `已从 ${data.base_url} 拉取 ${fetchedModels.length} 个模型`;
      showStatus(
        missingCount > 0
          ? `${summary}；有 ${missingCount} 个已启用模型未在当前列表出现，已保留供手动确认`
          : summary,
      );
      renderSelected();
      renderCandidates();
    } catch (error) {
      showStatus(error.message || "拉取模型失败", true);
      notify(error.message || "拉取模型失败", true);
    } finally {
      fetching = false;
      fetchBtn.disabled = false;
      fetchBtn.textContent = "拉取模型";
    }
  }

  function serializePresets() {
    return presets.map((item) => ({
      id: item.id,
      model: (item.model || "").trim(),
      label: (item.label || "").trim(),
      reasoning_effort: (item.reasoning_effort || "").trim(),
      enabled: Boolean(item.enabled),
    }));
  }

  async function loadPresets() {
    try {
      const data = await window.cm.fetchJSON("/api/settings");
      presets = Array.isArray(data.ai_answer_models)
        ? data.ai_answer_models.map((item) => ({ ...item }))
        : [];
      renderSelected();
    } catch (error) {
      showStatus(error.message || "读取模型预设失败", true);
    }
  }

  fetchBtn.addEventListener("click", fetchGatewayModels);
  manualAddBtn?.addEventListener("click", addManualModel);
  manualInput?.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      addManualModel();
    }
  });
  searchInput?.addEventListener("input", renderCandidates);

  for (const fieldName of [
    "ai_answer_model",
    "ai_chat_model",
    "ai_answer_reasoning_effort",
  ]) {
    form.elements
      .namedItem(fieldName)
      ?.addEventListener("change", renderSelected);
  }

  form.addEventListener("submit", async () => {
    try {
      const saved = await window.cm.fetchJSON("/api/settings", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ai_answer_models: serializePresets() }),
      });
      if (Array.isArray(saved.ai_answer_models)) {
        presets = saved.ai_answer_models.map((item) => ({ ...item }));
        renderSelected();
        renderCandidates();
      }
    } catch (error) {
      notify(error.message || "模型预设保存失败", true);
    }
  });

  loadPresets();
})();
