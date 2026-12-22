import {
  closeAIDrawer,
  initAIChat,
  isAIDrawerOpen,
  loadThreads,
  renderAI,
} from "./card/chat.js";
import {
  canSave,
  getBack,
  initEditor,
  isDirty,
  markClean,
  renderPreview,
  save,
  setBack,
  updateDirty,
} from "./card/editor.js";
import {
  initInfoFoldState,
  renderAliases,
  renderConflicts,
  renderInfo,
  renderModuleOptions,
  renderSources,
  renderVariants,
} from "./card/info.js";
import { renderCardQueueNav } from "./card/queue.js";
import { initSimilarPanel, isSimilarModalOpen } from "./card/similar.js";
import { initSplitModal } from "./card/split.js";
import { cardId, showToast, state } from "./card/state.js";

function renderCardSections() {
  renderInfo();
  renderVariants();
  renderAliases();
  renderConflicts();
  renderSources();
  renderAI();
}

async function init() {
  try {
    initInfoFoldState();
    const [detail, modules] = await Promise.all([
      window.cm.fetchJSON(`/api/cards/${cardId}`),
      window.cm.fetchJSON("/api/modules"),
    ]);
    state.card = detail;

    initEditor({ onSaved: renderCardSections });
    initSplitModal({ getBack, markClean });
    initSimilarPanel({
      getBack,
      setBack,
      updateDirty,
      isDirty,
      saveCard: () => save(undefined, renderCardSections),
    });
    initAIChat({ getBack, setBack });

    renderCardSections();
    renderModuleOptions(modules);
    renderCardQueueNav();
    renderPreview();
    markClean();
    await loadThreads();

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && isSimilarModalOpen()) {
        return;
      }
      if (event.key === "Escape" && isAIDrawerOpen()) {
        closeAIDrawer();
        return;
      }
      if (
        (event.metaKey || event.ctrlKey) &&
        !event.altKey &&
        event.key.toLowerCase() === "s"
      ) {
        event.preventDefault();
        if (!canSave()) return;
        save(event.shiftKey ? "ready" : undefined, renderCardSections);
      }
    });
  } catch (error) {
    showToast(error.message || "卡片加载失败", true);
  }
}

init();
