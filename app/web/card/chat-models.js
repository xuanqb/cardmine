export function createModelController(selectEl, getActiveThread = () => null) {
  let models = [];
  let defaultId = "default";
  let selectedId = "default";

  function hasId(id) {
    return models.some((item) => item.id === id);
  }

  function render() {
    if (!selectEl) return;
    selectEl.replaceChildren();
    if (models.length < 2) {
      selectEl.hidden = true;
      return;
    }
    for (const item of models) {
      const label = item.display_label || item.label || item.model || item.id;
      const text = item.is_default ? `${label}（默认）` : label;
      selectEl.append(new Option(text, item.id));
    }
    if (!hasId(selectedId)) selectedId = defaultId;
    selectEl.value = selectedId;
    selectEl.hidden = false;
  }

  async function load() {
    try {
      const data = await window.cm.fetchJSON("/api/ai/chat-models");
      models = Array.isArray(data?.models) ? data.models : [];
      defaultId = data?.default_id || models[0]?.id || "default";
      syncForThread(getActiveThread());
    } catch (error) {
      models = [];
      render();
    }
  }

  function syncForThread(thread) {
    const target = thread?.model_preset_id;
    selectedId = target && hasId(target) ? target : defaultId;
    render();
  }

  function resetToDefault() {
    selectedId = defaultId;
    render();
  }

  function setSelectedId(id) {
    selectedId = id && hasId(id) ? id : defaultId;
    if (selectEl && !selectEl.hidden) selectEl.value = selectedId;
    return selectedId;
  }

  function getSelectedId() {
    if (models.length < 2) return null;
    return selectedId || defaultId;
  }

  function setDisabled(disabled) {
    if (selectEl) selectEl.disabled = Boolean(disabled);
  }

  return {
    load,
    syncForThread,
    resetToDefault,
    setSelectedId,
    getSelectedId,
    setDisabled,
  };
}
