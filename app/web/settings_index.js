(function initVectorIndexMaintenance() {
  const panel = document.getElementById("tab-maintenance");
  const frontStat = document.getElementById("index-front-stat");
  const backStat = document.getElementById("index-back-stat");
  const frontBtn = document.getElementById("index-front-refresh");
  const backBtn = document.getElementById("index-back-refresh");
  const resultEl = document.getElementById("index-result");
  const maintenanceTab = document.querySelector(
    '.settings-tab[data-tab="maintenance"]',
  );
  if (!panel || !frontBtn || !backBtn) return;

  let loaded = false;
  let running = false;

  function setResult(text, isError = false) {
    if (!resultEl) return;
    resultEl.textContent = text;
    resultEl.classList.toggle("is-error", isError);
    resultEl.hidden = !text;
  }

  function renderStat(el, text, pendingCount, pendingLabel) {
    if (!el) return;
    el.replaceChildren(text);
    if (pendingCount > 0) {
      const badge = document.createElement("span");
      badge.className = "similar-stale-pill";
      badge.textContent = `${pendingCount} ${pendingLabel}`;
      el.append(" ", badge);
    }
  }

  function renderStatus(data) {
    const front = data.front || {};
    const fIndexed = Number(front.indexed_cards || 0);
    const fTotal = Number(front.total_cards || 0);
    const fMissing = Number(front.missing_cards || 0);
    renderStat(frontStat, `${fIndexed} / ${fTotal}`, fMissing, "待补齐");

    const bIndexed = Number(data.indexed_cards || 0);
    const bTotal = Number(data.answered_cards || 0);
    const bStale = Number(data.stale_cards || 0);
    const bChunks = Number(data.chunks || 0);
    renderStat(
      backStat,
      `${bIndexed} / ${bTotal}（${bChunks} 块）`,
      bStale,
      "待更新",
    );
  }

  async function loadStatus() {
    try {
      const data = await window.cm.fetchJSON("/api/similar/index-status");
      loaded = true;
      renderStatus(data);
    } catch (error) {
      if (frontStat) frontStat.textContent = "加载失败";
      if (backStat) backStat.textContent = "加载失败";
      setResult(error.message || "读取索引状态失败", true);
    }
  }

  async function runAction(btn, url, busyLabel, idleLabel, summarize) {
    if (running) return;
    running = true;
    frontBtn.disabled = true;
    backBtn.disabled = true;
    btn.textContent = busyLabel;
    setResult("");
    try {
      const res = await window.cm.fetchJSON(url, { method: "POST" });
      const msg = summarize(res);
      setResult(msg, false);
      if (typeof window.showToast === "function") window.showToast(msg);
      await loadStatus();
    } catch (error) {
      const msg = error.message || "索引刷新失败";
      setResult(msg, true);
      if (typeof window.showToast === "function") window.showToast(msg, true);
    } finally {
      running = false;
      frontBtn.disabled = false;
      backBtn.disabled = false;
      btn.textContent = idleLabel;
    }
  }

  frontBtn.addEventListener("click", () => {
    runAction(
      frontBtn,
      "/api/similar/front-index-refresh",
      "补齐中…",
      "补齐正面向量",
      (res) =>
        `正面向量已补齐 ${res.embedded_cards || 0} 张（耗时 ${res.elapsed_ms || 0} ms）`,
    );
  });

  backBtn.addEventListener("click", () => {
    runAction(
      backBtn,
      "/api/similar/index-refresh",
      "刷新中…",
      "刷新背面索引",
      (res) =>
        `背面索引已处理 ${res.chunked_cards || 0} 张，新增 ${res.embedded_chunks || 0} 块（耗时 ${res.elapsed_ms || 0} ms）`,
    );
  });

  if (maintenanceTab) {
    maintenanceTab.addEventListener("click", () => {
      if (!loaded) loadStatus();
    });
  }
  if (!panel.hidden) loadStatus();
})();
