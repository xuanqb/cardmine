import { showToast } from "./state.js";

let markdown = null;

function ensureMarkdown() {
  if (markdown) return markdown;
  markdown = window.markdownit({
    html: true,
    linkify: true,
    breaks: false,
    highlight(code, lang) {
      const escaped = markdown.utils.escapeHtml(code);
      if (lang && window.hljs && window.hljs.getLanguage(lang)) {
        try {
          const value = window.hljs.highlight(code, {
            language: lang,
            ignoreIllegals: true,
          }).value;
          return `<pre class="hljs"><code>${value}</code></pre>`;
        } catch (error) {
          return `<pre class="hljs"><code>${escaped}</code></pre>`;
        }
      }
      return `<pre class="hljs"><code>${escaped}</code></pre>`;
    },
  });
  markdown.core.ruler.push("source_line", (mdState) => {
    for (const token of mdState.tokens) {
      if (token.map && token.map.length) {
        token.attrSet("data-source-line", String(token.map[0]));
      }
    }
  });
  const fence = markdown.renderer.rules.fence;
  markdown.renderer.rules.fence = (tokens, idx, options, env, self) => {
    const html = fence(tokens, idx, options, env, self);
    const token = tokens[idx];
    if (!token.map || !token.map.length) return html;
    return html.replace(
      /^(\s*<pre)/,
      `$1 data-source-line="${token.map[0]}"`,
    );
  };
  return markdown;
}

function pickMedia(name, source, target) {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = "image/*,audio/*";
  input.addEventListener("change", async () => {
    const file = input.files && input.files[0];
    if (!file) return;
    const form = new FormData();
    form.append("file", file);
    try {
      await window.cm.fetchJSON(
        `/api/media/upload?filename=${encodeURIComponent(name)}`,
        { method: "POST", body: form },
      );
      renderMarkdown(source, target);
    } catch (error) {
      showToast(error.message || "上传失败", true);
    }
  });
  input.click();
}

const IMAGE_EXTENSIONS = new Set([".png", ".jpg", ".jpeg", ".gif", ".webp"]);

function extensionOf(name) {
  const index = name.lastIndexOf(".");
  return index === -1 ? "" : name.slice(index).toLowerCase();
}

async function mediaName(file) {
  let extension = extensionOf(file.name || "");
  if (!extension) {
    const subtype = (file.type.split("/")[1] || "").toLowerCase();
    extension = subtype ? `.${subtype === "jpeg" ? "jpg" : subtype}` : ".png";
  }
  let digest = "";
  if (window.crypto && window.crypto.subtle && file.arrayBuffer) {
    const hashed = await window.crypto.subtle.digest(
      "SHA-256",
      await file.arrayBuffer(),
    );
    digest = [...new Uint8Array(hashed)]
      .slice(0, 4)
      .map((byte) => byte.toString(16).padStart(2, "0"))
      .join("");
  }
  if (!digest) digest = Math.random().toString(36).slice(2, 10);
  return `${digest}${extension}`;
}

export async function uploadMediaFile(file) {
  const name = await mediaName(file);
  const form = new FormData();
  form.append("file", file);
  const result = await window.cm.fetchJSON(
    `/api/media/upload?filename=${encodeURIComponent(name)}`,
    { method: "POST", body: form },
  );
  return result.filename || name;
}

export async function importMediaUrl(url) {
  const result = await window.cm.fetchJSON("/api/media/fetch-url", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url }),
  });
  return result.filename;
}

export function mediaMarkdown(name) {
  return IMAGE_EXTENSIONS.has(extensionOf(name))
    ? `![](${name})`
    : `[sound:${name}]`;
}

export function renderMarkdown(source, target) {
  if (!window.markdownit) {
    target.textContent = source;
    return;
  }
  const md = ensureMarkdown();
  if (window.DOMPurify) {
    target.innerHTML = window.DOMPurify.sanitize(md.render(source), {
      ADD_TAGS: ["font"],
      ADD_ATTR: ["data-source-line"],
      FORBID_TAGS: [
        "style",
        "form",
        "input",
        "button",
        "textarea",
        "select",
        "option",
      ],
      FORBID_ATTR: ["srcdoc"],
    });
  } else {
    target.innerHTML = window
      .markdownit({ html: false, linkify: true })
      .render(source);
  }
  target.querySelectorAll("img").forEach((image) => {
    const src = image.getAttribute("src") || "";
    if (!src || /^(?:[a-z]+:|\/|#)/i.test(src)) return;
    const name = src.split(/[?#]/, 1)[0];
    image.src = `/media/${encodeURIComponent(name)}`;
    image.addEventListener(
      "error",
      () => {
        const placeholder = document.createElement("span");
        placeholder.className = "media-missing";
        placeholder.textContent = `图片缺失：${name} `;
        const upload = document.createElement("button");
        upload.type = "button";
        upload.className = "link-button";
        upload.textContent = "上传";
        upload.addEventListener("click", () => pickMedia(name, source, target));
        placeholder.append(upload);
        image.replaceWith(placeholder);
      },
      { once: true },
    );
  });
}
