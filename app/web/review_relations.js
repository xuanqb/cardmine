/* 审核页关系标签与专项动作（挂靠拆差集 / 保持独立并降级别名 / 仅精确静默吸收）。 */
(function attachReviewRelations() {
  const RELATION_META = {
    equivalent: { label: "等价确认", className: "candidate-tag ai" },
    new_contains_existing: {
      label: "新卡包含旧卡",
      className: "candidate-tag warn",
    },
    existing_contains_new: {
      label: "旧卡包含新卡",
      className: "candidate-tag warn",
    },
    alias_suspect: {
      label: "疑似别名污染",
      className: "candidate-tag warn",
    },
  };

  function effectiveRelation(item) {
    if (item.relation) return item.relation;
    if (item.trigger_alias_id && (item.reason || "").includes("疑似别名污染")) {
      return "alias_suspect";
    }
    return null;
  }

  function renderRelationBadge(item) {
    const key = effectiveRelation(item);
    const meta = key ? RELATION_META[key] : null;
    if (!meta) return null;
    const tag = document.createElement("span");
    tag.className = meta.className;
    tag.textContent = meta.label;
    return tag;
  }

  function renderAnchorNote(item) {
    if (!item.trigger_alias_id) return null;
    if (item.sim_primary === null || item.sim_primary === undefined)
      return null;
    if (effectiveRelation(item) !== "alias_suspect") return null;
    const note = document.createElement("p");
    note.className = "candidate-anchor-note";
    const sp = (item.sim_primary * 100).toFixed(1);
    const sa =
      item.sim_alias !== null && item.sim_alias !== undefined
        ? `${(item.sim_alias * 100).toFixed(1)}%`
        : "—";
    const aliasText = item.trigger_alias_front
      ? `「${item.trigger_alias_front}」`
      : `#${item.trigger_alias_id}`;
    note.textContent = `触发别名 ${aliasText} 相似度 ${sa}，但与主卡正面仅 ${sp}%`;
    return note;
  }

  function renderRelationPanel(item, callbacks) {
    const rel = effectiveRelation(item);
    if (rel === "new_contains_existing") {
      const wrap = document.createElement("div");
      wrap.className = "relation-panel";

      const label = document.createElement("p");
      label.className = "relation-panel-label";
      const targetCount = (item.matched_kp_ids || []).length || 1;
      label.textContent = `挂靠到已有 ${targetCount} 张卡，并按以下行拆出差集新卡（每行 1 题，可微调或留空）：`;

      const textarea = document.createElement("textarea");
      textarea.className = "relation-residuals";
      textarea.rows = Math.max(2, (item.residual_questions || []).length || 2);
      textarea.value = (item.residual_questions || []).join("\n");

      const actions = document.createElement("div");
      actions.className = "candidate-actions";

      const primary = document.createElement("button");
      primary.type = "button";
      primary.textContent = "挂靠并拆出差集";
      primary.addEventListener("click", () => {
        const residuals = textarea.value
          .split("\n")
          .map((line) => line.trim())
          .filter(Boolean);
        callbacks.runAction(
          item.id,
          `/api/dup-candidates/${item.id}/attach-split`,
          {
            residual_questions: residuals,
            target_kp_ids: item.matched_kp_ids || [item.left_kp_id],
          },
          "已挂靠并拆出差集",
        );
      });

      const keep = document.createElement("button");
      keep.type = "button";
      keep.className = "ghost";
      keep.textContent = "保持独立";
      keep.addEventListener("click", () =>
        callbacks.resolveOne(item.id, "keep"),
      );

      const ignore = document.createElement("button");
      ignore.type = "button";
      ignore.className = "ghost";
      ignore.textContent = "忽略该问题";
      ignore.addEventListener("click", () =>
        callbacks.resolveOne(item.id, "ignore"),
      );

      actions.append(primary, keep, ignore);
      wrap.append(label, textarea, actions);
      return wrap;
    }

    if (rel === "existing_contains_new") {
      const wrap = document.createElement("div");
      wrap.className = "relation-panel";

      const hint = document.createElement("p");
      hint.className = "relation-panel-label";
      hint.textContent = item.left_has_anki
        ? "左侧旧卡已推送 Anki，不能拆卡。独立子考点建议保持独立；纯子集可仅精确静默吸收。"
        : "左侧旧卡尚未推送 Anki，建议前往左卡拆卡，避免复合卡继续污染。";

      const actions = document.createElement("div");
      actions.className = "candidate-actions";

      if (item.left_has_anki) {
        const keep = document.createElement("button");
        keep.type = "button";
        keep.textContent = "保持独立";
        keep.addEventListener("click", () =>
          callbacks.resolveOne(item.id, "keep"),
        );

        const absorb = document.createElement("button");
        absorb.type = "button";
        absorb.className = "ghost";
        absorb.textContent = "静默吸收（仅精确）";
        absorb.title = "仅以 exact_only 别名吸收，不参与向量召回";
        absorb.addEventListener("click", () =>
          callbacks.runAction(
            item.id,
            `/api/dup-candidates/${item.id}/absorb-exact-only`,
            {},
            "已按仅精确模式吸收",
          ),
        );

        const ignore = document.createElement("button");
        ignore.type = "button";
        ignore.className = "ghost";
        ignore.textContent = "忽略该问题";
        ignore.addEventListener("click", () =>
          callbacks.resolveOne(item.id, "ignore"),
        );

        actions.append(keep, absorb, ignore);
      } else {
        const splitLink = document.createElement("a");
        splitLink.className = "relation-primary-link";
        splitLink.href = `/cards/${item.left_kp_id}`;
        splitLink.textContent = "去左卡拆卡";

        const keep = document.createElement("button");
        keep.type = "button";
        keep.className = "ghost";
        keep.textContent = "保持独立";
        keep.addEventListener("click", () =>
          callbacks.resolveOne(item.id, "keep"),
        );

        const ignore = document.createElement("button");
        ignore.type = "button";
        ignore.className = "ghost";
        ignore.textContent = "忽略该问题";
        ignore.addEventListener("click", () =>
          callbacks.resolveOne(item.id, "ignore"),
        );

        actions.append(splitLink, keep, ignore);
      }

      wrap.append(hint, actions);
      return wrap;
    }

    if (rel === "alias_suspect" && item.trigger_alias_id) {
      const actions = document.createElement("div");
      actions.className = "candidate-actions";

      const demote = document.createElement("button");
      demote.type = "button";
      demote.textContent = "保持独立并降级别名";
      demote.title =
        "把触发本次误召回的别名降级为 audit_only，退出所有自动去重";
      demote.addEventListener("click", () =>
        callbacks.runAction(
          item.id,
          `/api/dup-candidates/${item.id}/keep-demote-alias`,
          {},
          "已保持独立并降级污染别名",
        ),
      );

      const keep = document.createElement("button");
      keep.type = "button";
      keep.className = "ghost";
      keep.textContent = "仅保持独立";
      keep.addEventListener("click", () =>
        callbacks.resolveOne(item.id, "keep"),
      );

      const merge = document.createElement("button");
      merge.type = "button";
      merge.className = "ghost";
      merge.textContent = "仍要合并";
      merge.addEventListener("click", () =>
        callbacks.resolveOne(item.id, "merge"),
      );

      actions.append(demote, keep, merge);
      return actions;
    }

    return null;
  }

  window.cmReviewRelations = {
    ACTION_LABELS: {
      attach_and_split: "挂靠拆差集",
      keep_and_demote_alias: "独立并降级别名",
      absorb_exact_only: "仅精确吸收",
    },
    badge(text, className) {
      const span = document.createElement("span");
      span.className = `badge ${className || ""}`.trim();
      span.textContent = text;
      return span;
    },
    excerpt(markdown, max = 180) {
      const text = (markdown || "")
        .replace(/```[\s\S]*?```/g, " [代码] ")
        .replace(/!\[[^\]]*\]\([^)]*\)/g, " ")
        .replace(/[#>*_`~|[\]()!-]/g, " ")
        .replace(/\s+/g, " ")
        .trim();
      if (!text) return "（背面为空）";
      return text.length > max ? `${text.slice(0, max)}…` : text;
    },
    parseCandidateReason(raw) {
      const source = (raw || "").trim();
      if (!source) return { aiStatus: "none", text: "" };
      const aliasMatch = source.match(/与已合并来源「([\s\S]*?)」/);
      const aliasNote = aliasMatch ? `匹配到别名「${aliasMatch[1]}」` : "";
      const withAlias = (text) =>
        aliasNote ? (text ? `${text}（${aliasNote}）` : aliasNote) : text;
      const text = source
        .replace(/（未 AI 复核；与已合并来源「[\s\S]*?」相似）/g, "")
        .replace(/（未 AI 复核）/g, "")
        .replace(
          /^与已合并来源「[\s\S]*?」相似度\s*\d+(?:\.\d+)?(?:；\s*)?/,
          "",
        )
        .replace(/（与已合并来源「[\s\S]*?」相似）$/, "")
        .trim();
      if (source.includes("未 AI 复核")) {
        return { aiStatus: "none", text: aliasNote };
      }
      if (text.startsWith("LLM 复核失败")) {
        return { aiStatus: "failed", text: withAlias(text) };
      }
      if (!text || /^相似度\s*\d+(?:\.\d+)?$/.test(text)) {
        return { aiStatus: "none", text: aliasNote };
      }
      return { aiStatus: "done", text: withAlias(text) };
    },
    renderRelationBadge,
    renderAnchorNote,
    renderRelationPanel,
  };
})();
