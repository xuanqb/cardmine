import {
  closeAIDrawer,
  initAIChat,
  isAIDrawerOpen,
  loadThreads,
  renderAI,
} from "./card/chat.js";
import {
  canSave,
  closeMediaUrlModal,
  getBack,
  initEditor,
  isMediaUrlOpen,
  markClean,
  renderPreview,
  save,
  setBack,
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
import { closeSplit, initSplitModal, isSplitOpen } from "./card/split.js";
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
    initAIChat({ getBack, setBack });

    renderCardSections();
    renderModuleOptions(modules);
    renderCardQueueNav();
    renderPreview();
    markClean();
    await loadThreads();

    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && isMediaUrlOpen()) {
        closeMediaUrlModal();
        return;
      }
      if (event.key === "Escape" && isSplitOpen()) {
        closeSplit();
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
