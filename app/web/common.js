window.cm = (() => {
  const STATUS = {
    draft: { label: "草稿", className: "draft" },
    ready: { label: "已整理", className: "ready" },
    archived: { label: "已归档", className: "archived" },
  };

  const ORIGIN = {
    crawl: { label: "RSS 抓取", className: "origin-crawl" },
    apkg: { label: "apkg 导入", className: "origin-apkg" },
    manual: { label: "手动导入", className: "origin-manual" },
  };

  const FLAGS = {
    1: { label: "红旗", className: "flag-red" },
    2: { label: "橙旗", className: "flag-orange" },
    3: { label: "绿旗", className: "flag-green" },
    4: { label: "蓝旗", className: "flag-blue" },
    5: { label: "粉旗", className: "flag-pink" },
    6: { label: "青旗", className: "flag-teal" },
    7: { label: "紫旗", className: "flag-purple" },
  };

  async function fetchJSON(url, options = {}) {
    const response = await fetch(url, options);
    if (!response.ok) {
      let message = `HTTP ${response.status}`;
      try {
        const data = await response.json();
        if (data.detail) {
          message =
            typeof data.detail === "string"
              ? data.detail
              : JSON.stringify(data.detail);
        }
      } catch (error) {
        // 保留 HTTP 状态码提示
      }
      throw new Error(message);
    }
    return response.json();
  }

  function debounce(fn, wait = 250) {
    let timer = null;
    return (...args) => {
      clearTimeout(timer);
      timer = setTimeout(() => fn(...args), wait);
    };
  }

  // 弹窗关闭语义：取消按钮、Esc，或按下与松开都落在蒙层上的点击。
  // 只在蒙层上松手不算：在弹窗内选中文字后拖到蒙层松手，浏览器仍会派发一次
  // target 为蒙层的 click，按 click 判定会误关弹窗。
  function bindModalDismiss(backdrop, close) {
    if (!backdrop) return;
    let pressOnBackdrop = false;
    backdrop.addEventListener("pointerdown", (event) => {
      pressOnBackdrop = event.target === backdrop;
    });
    backdrop.addEventListener("pointerup", (event) => {
      pressOnBackdrop = pressOnBackdrop && event.target === backdrop;
    });
    backdrop.addEventListener("click", (event) => {
      const onBackdrop = pressOnBackdrop && event.target === backdrop;
      pressOnBackdrop = false;
      if (onBackdrop) close();
    });
    document.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || event.isComposing) return;
      if (backdrop.hidden) return;
      close();
    });
  }

  function formatTime(value) {
    if (!value) return "—";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return date.toLocaleString("zh-CN", {
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function flattenModules(tree, depth = 0, out = []) {
    for (const node of tree) {
      out.push({ ...node, depth });
      flattenModules(node.children || [], depth + 1, out);
    }
    return out;
  }

  function statusMeta(status) {
    return STATUS[status] || { label: status, className: "" };
  }

  function originMeta(origin) {
    return ORIGIN[origin] || { label: origin || "未知", className: "" };
  }

  function flagMeta(flag) {
    return FLAGS[Number(flag)] || { label: `旗帜 ${flag}`, className: "" };
  }

  function ankiProbeMeta(anki) {
    const state = anki && anki.state;
    const total = Number((anki && anki.total) || 0);
    const count = Number((anki && anki.connected_count) || 0);
    if (state === "unconfigured" || total === 0) {
      return {
        tone: "idle",
        title: "未配置",
        detail: "暂无启用的同步目标",
        note: "未配置启用的同步目标",
      };
    }
    if (state === "connected") {
      const ratio = total > 1 ? ` (${count}/${total})` : "";
      const ver = anki.version ? `v${anki.version}` : "在线";
      return {
        tone: "ok",
        title: `已连接${ratio}`,
        detail: `已连接${ratio} · ${ver}`,
        note:
          total > 1
            ? `${ver} · 共 ${total} 个目标`
            : `${ver} · ${anki.model || ""}`,
      };
    }
    if (state === "partial") {
      return {
        tone: "warning",
        title: `部分异常 (${count}/${total})`,
        detail: `部分连接 (${count}/${total})`,
        note: anki.error || "部分同步目标不可用",
      };
    }
    return {
      tone: "error",
      title: "未连接",
      detail: total > 1 ? `未连接 (0/${total})` : "未连接",
      note: anki.error || "无法连接 Anki 容器",
    };
  }

  const NOTIFY_CHANNEL_NAME = "cardmine-notify";
  const CROSS_TAB_TOAST_MS = 3600;
  const activeNotifications = new Map();
  let titlePrefix = "";
  let titleBase = "";
  let titleNotifyTag = null;
  let notifyPermissionRequested = false;
  let crossTabToastTimer = null;
  let notifyChannel = null;

  function stripTitlePrefix(title) {
    if (!titlePrefix) return title;
    const prefixWithSpace = `${titlePrefix} `;
    return title.startsWith(prefixWithSpace)
      ? title.slice(prefixWithSpace.length)
      : title;
  }

  function applyDocumentTitle() {
    if (!titleBase) return;
    document.title = titlePrefix ? `${titlePrefix} ${titleBase}` : titleBase;
  }

  function setDocumentTitle(baseTitle) {
    titleBase = baseTitle || "";
    applyDocumentTitle();
  }

  function setTitlePrefix(prefix, tag = null) {
    if (!titleBase) {
      titleBase = stripTitlePrefix(document.title);
    }
    titlePrefix = prefix || "";
    titleNotifyTag = titlePrefix ? tag : null;
    applyDocumentTitle();
  }

  function clearTitlePrefix(tag = null) {
    if (tag !== null && titleNotifyTag !== null && titleNotifyTag !== tag) {
      return;
    }
    if (!titlePrefix) return;
    titlePrefix = "";
    titleNotifyTag = null;
    applyDocumentTitle();
  }

  function isPageForeground() {
    if (document.hidden) return false;
    if (typeof document.hasFocus === "function") {
      return document.hasFocus();
    }
    return true;
  }

  function canUseNativeNotification() {
    return (
      typeof Notification !== "undefined" && Boolean(window.isSecureContext)
    );
  }

  function requestNotifyPermission() {
    if (notifyPermissionRequested || !canUseNativeNotification()) return;
    if (Notification.permission !== "default") return;
    notifyPermissionRequested = true;
    try {
      const result = Notification.requestPermission();
      if (result && typeof result.catch === "function") {
        result.catch(() => {});
      }
    } catch {
      // 忽略受限环境抛出的权限异常
    }
  }

  function showPageToast(
    message,
    isError = false,
    duration = CROSS_TAB_TOAST_MS,
  ) {
    const toast = document.getElementById("toast");
    if (!toast) return;
    toast.textContent = message;
    toast.classList.toggle("error", Boolean(isError));
    toast.hidden = false;
    clearTimeout(crossTabToastTimer);
    crossTabToastTimer = setTimeout(() => {
      toast.hidden = true;
    }, duration);
  }

  function getNotifyChannel() {
    if (notifyChannel || typeof BroadcastChannel === "undefined") {
      return notifyChannel;
    }
    try {
      notifyChannel = new BroadcastChannel(NOTIFY_CHANNEL_NAME);
      notifyChannel.addEventListener("message", (event) => {
        const data = event.data;
        if (!data || data.type !== "notify") return;
        if (!isPageForeground()) return;
        const text =
          data.toastText ||
          (data.body ? `${data.title}：${data.body}` : data.title);
        if (text) showPageToast(text, Boolean(data.isError));
      });
    } catch {
      notifyChannel = null;
    }
    return notifyChannel;
  }

  function closeNativeNotification(tag) {
    const existing = activeNotifications.get(tag);
    if (!existing) return;
    activeNotifications.delete(tag);
    try {
      existing.close();
    } catch {
      // 忽略已关闭通知
    }
  }

  function clearNotification(tag = null) {
    clearTitlePrefix(tag);
    if (tag) {
      closeNativeNotification(tag);
      return;
    }
    for (const key of Array.from(activeNotifications.keys())) {
      closeNativeNotification(key);
    }
  }

  function notify({
    title,
    body = "",
    isError = false,
    tag = null,
    prefix = "",
    toastText = "",
    showToastFn = null,
    onClick = null,
    crossTab = false,
  }) {
    const resolvedToast = toastText || (body ? `${title}：${body}` : title);
    const foreground = isPageForeground();

    if (prefix) {
      setTitlePrefix(prefix, tag);
    }

    if (foreground) {
      if (showToastFn) showToastFn(resolvedToast, Boolean(isError));
      else showPageToast(resolvedToast, Boolean(isError));
      return;
    }

    if (canUseNativeNotification() && Notification.permission === "granted") {
      try {
        if (tag) closeNativeNotification(tag);
        const options = { body };
        if (tag) options.tag = tag;
        const notification = new Notification(title, options);
        if (tag) activeNotifications.set(tag, notification);
        notification.addEventListener("click", () => {
          try {
            window.focus();
          } catch {
            // 忽略聚焦限制
          }
          if (onClick) onClick();
          clearNotification(tag);
        });
        notification.addEventListener("close", () => {
          if (tag && activeNotifications.get(tag) === notification) {
            activeNotifications.delete(tag);
          }
        });
      } catch {
        // 忽略受限环境通知构造异常
      }
    }

    if (crossTab) {
      const channel = getNotifyChannel();
      if (channel) {
        try {
          channel.postMessage({
            type: "notify",
            title,
            body,
            toastText: resolvedToast,
            isError: Boolean(isError),
            tag,
          });
        } catch {
          // 忽略广播异常
        }
      }
    }
  }

  function initShell() {
    getNotifyChannel();
    const SIDEBAR_KEY = "cardmine.sidebar.collapsed";
    const toggle = document.getElementById("sidebar-toggle");
    const close = document.getElementById("sidebar-close");
    const backdrop = document.getElementById("sidebar-backdrop");
    const collapse = document.getElementById("sidebar-collapse");

    const syncCollapseButton = () => {
      if (!collapse) return;
      const collapsed =
        document.documentElement.classList.contains("sidebar-collapsed");
      const label = collapsed ? "展开侧边栏" : "收起侧边栏";
      collapse.setAttribute("aria-label", label);
      collapse.setAttribute("title", label);
      collapse.setAttribute("aria-expanded", String(!collapsed));
    };

    if (collapse) {
      syncCollapseButton();
      collapse.addEventListener("click", () => {
        const collapsed =
          document.documentElement.classList.toggle("sidebar-collapsed");
        try {
          localStorage.setItem(SIDEBAR_KEY, collapsed ? "1" : "0");
        } catch {
          // 存储不可用时忽略
        }
        syncCollapseButton();
        window.dispatchEvent(new Event("resize"));
      });
    }

    const openSidebar = () => {
      document.body.classList.add("sidebar-open");
      if (backdrop) backdrop.hidden = false;
      if (toggle) toggle.setAttribute("aria-expanded", "true");
    };

    const closeSidebar = () => {
      document.body.classList.remove("sidebar-open");
      if (backdrop) backdrop.hidden = true;
      if (toggle) toggle.setAttribute("aria-expanded", "false");
    };

    if (toggle) toggle.addEventListener("click", openSidebar);
    if (close) close.addEventListener("click", closeSidebar);
    if (backdrop) backdrop.addEventListener("click", closeSidebar);

    document.addEventListener("keydown", (event) => {
      if (
        event.key === "Escape" &&
        document.body.classList.contains("sidebar-open")
      ) {
        closeSidebar();
      }
    });

    document.querySelectorAll(".file-dropzone").forEach((zone) => {
      const input = zone.querySelector('input[type="file"]');
      const nameEl = zone.querySelector(".file-dropzone-name");
      if (!input || !nameEl) return;

      const defaultLabel = nameEl.textContent;
      const updateName = () => {
        const file = input.files && input.files[0];
        if (file) {
          nameEl.textContent = file.name;
          zone.classList.add("has-file");
        } else {
          nameEl.textContent = defaultLabel;
          zone.classList.remove("has-file");
        }
      };

      input.addEventListener("change", updateName);
      zone.addEventListener("dragover", (event) => {
        event.preventDefault();
        zone.classList.add("drag-over");
      });
      zone.addEventListener("dragleave", () => {
        zone.classList.remove("drag-over");
      });
      zone.addEventListener("drop", (event) => {
        event.preventDefault();
        zone.classList.remove("drag-over");
        const files = event.dataTransfer && event.dataTransfer.files;
        if (!files || !files.length) return;
        const dt = new DataTransfer();
        dt.items.add(files[0]);
        input.files = dt.files;
        input.dispatchEvent(new Event("change", { bubbles: true }));
      });
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initShell);
  } else {
    initShell();
  }

  return {
    fetchJSON,
    debounce,
    bindModalDismiss,
    formatTime,
    flattenModules,
    statusMeta,
    originMeta,
    flagMeta,
    ankiProbeMeta,
    setDocumentTitle,
    setTitlePrefix,
    clearTitlePrefix,
    isPageForeground,
    requestNotifyPermission,
    notify,
    clearNotification,
  };
})();
