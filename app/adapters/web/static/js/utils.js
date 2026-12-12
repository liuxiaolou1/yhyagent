/**
 * 纯工具函数、通用 DOM/Markdown/思考链/工具记录渲染、SSE 流解析器与剪贴板降级复制。
 */

export function generateClientId(prefix = "id") {
  if (globalThis.crypto && typeof globalThis.crypto.randomUUID === "function") {
    return `${prefix}_${globalThis.crypto.randomUUID()}`;
  }
  if (globalThis.crypto && typeof globalThis.crypto.getRandomValues === "function") {
    const bytes = new Uint8Array(16);
    globalThis.crypto.getRandomValues(bytes);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
    return `${prefix}_${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  }
  return `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
}

export function formatFileSize(bytes) {
  const n = Number(bytes) || 0;
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  if (n >= 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${n} B`;
}

export function fileKindIcon(kind, filename = "") {
  const lower = String(filename || "").toLowerCase();
  if (kind === "image") return "🖼️";
  if (kind === "table" || lower.endsWith(".csv") || lower.endsWith(".tsv") || lower.endsWith(".xlsx")) return "📊";
  if (kind === "code" || /\.(py|js|ts|tsx|jsx|json|yaml|yml|sql|go|rs|java|c|cpp|html|css|sh)$/.test(lower)) return "💻";
  if (kind === "generated") return "✨";
  return "📄";
}

export function fileBadgeMeta(kind, filename = "") {
  const lower = String(filename || "").toLowerCase();
  if (kind === "image") return { cls: "image", label: "IMG" };
  if (kind === "table" || lower.endsWith(".csv") || lower.endsWith(".tsv") || lower.endsWith(".xlsx")) {
    return { cls: "table", label: lower.endsWith(".xlsx") ? "XLS" : "CSV" };
  }
  if (kind === "code" || /\.(py|js|ts|tsx|jsx|json|yaml|yml|sql|go|rs|java|c|cpp|html|css|sh)$/.test(lower)) {
    return { cls: "code", label: "</>" };
  }
  if (kind === "generated") return { cls: "generated", label: "AI" };
  if (lower.endsWith(".pdf")) return { cls: "doc", label: "PDF" };
  if (lower.endsWith(".docx") || lower.endsWith(".doc")) return { cls: "doc", label: "DOC" };
  if (lower.endsWith(".md") || lower.endsWith(".markdown")) return { cls: "doc", label: "MD" };
  return { cls: "doc", label: "TXT" };
}

export function downloadIconSvg() {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "2");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  const p1 = document.createElementNS(ns, "path");
  p1.setAttribute("d", "M12 3v12");
  const p2 = document.createElementNS(ns, "path");
  p2.setAttribute("d", "m7 10 5 5 5-5");
  const p3 = document.createElementNS(ns, "path");
  p3.setAttribute("d", "M5 20h14");
  svg.append(p1, p2, p3);
  return svg;
}

export function excelColumnLetter(index) {
  let num = index;
  let result = "";
  while (num >= 0) {
    result = String.fromCharCode((num % 26) + 65) + result;
    num = Math.floor(num / 26) - 1;
  }
  return result;
}

export function node(tag, className, text) {
  const element = document.createElement(tag);
  if (className) element.className = className;
  if (text !== undefined) element.textContent = text;
  return element;
}

export function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("class", "ui-icon");
  svg.setAttribute("aria-hidden", "true");
  const use = document.createElementNS(ns, "use");
  use.setAttribute("href", "#icon-" + name);
  svg.append(use);
  return svg;
}

export function sessionPath(id) {
  return `/api/sessions/${encodeURIComponent(id)}`;
}

export function compactTokens(tokens) {
  if (tokens >= 1_000_000) return `${(tokens / 1_000_000).toFixed(1)}M`;
  if (tokens >= 1_000) return `${(tokens / 1_000).toFixed(1)}K`;
  return String(tokens);
}

export function formatPercent(ratio) {
  const pct = (Number(ratio) || 0) * 100;
  if (pct > 0 && pct < 0.1) return "<0.1%";
  return `${pct.toFixed(1)}%`;
}

export function formatThinkingDuration(ms) {
  const sec = Math.max(0.1, (Number(ms) || 0) / 1000);
  return `${sec.toFixed(1)}s`;
}

export function buildReasoningBox(reasoningText, options = {}) {
  const { streaming = false, elapsedMs = 0, open = false, onUserToggle = null } = options;
  const details = node("details", "reasoning-box");
  details.dataset.streaming = String(Boolean(streaming));
  details.open = Boolean(open);

  const summary = node("summary", "reasoning-summary");
  const pulse = node("span", "reasoning-pulse");
  pulse.setAttribute("aria-hidden", "true");
  let labelText = "已深度思考";
  if (streaming) {
    labelText = `思考中… (${formatThinkingDuration(elapsedMs)})`;
  } else if (elapsedMs > 0) {
    labelText = `已深度思考（${formatThinkingDuration(elapsedMs)}）`;
  }
  const label = node("span", "reasoning-label", labelText);
  summary.append(pulse, label);
  if (typeof onUserToggle === "function") {
    summary.addEventListener("click", () => {
      onUserToggle(!details.open);
    });
  }

  const content = node("div", "reasoning-content", reasoningText);
  details.append(summary, content);
  return details;
}

export function stopReasoningTimer(target) {
  if (target.streamReasoningTimer) {
    clearInterval(target.streamReasoningTimer);
    target.streamReasoningTimer = null;
  }
}

export function startReasoningTimer(target, containerEl) {
  stopReasoningTimer(target);
  target.streamReasoningTimer = setInterval(() => {
    if (!target.streamReasoningStartedAt || target.streamText) {
      stopReasoningTimer(target);
      return;
    }
    const elapsed = Date.now() - target.streamReasoningStartedAt;
    target.streamReasoningElapsedMs = elapsed;
    const label = containerEl?.querySelector('.reasoning-box[data-streaming="true"] .reasoning-label');
    if (label) {
      label.textContent = `思考中… (${formatThinkingDuration(elapsed)})`;
    }
  }, 200);
}

export function resetStreamReasoning(target) {
  stopReasoningTimer(target);
  target.streamReasoning = "";
  target.streamReasoningStartedAt = 0;
  target.streamReasoningElapsedMs = 0;
  target.streamReasoningOpen = true;
  target.streamReasoningUserToggled = false;
}

export function appendInline(target, text) {
  const tokens = /\*\*([^*\r\n]+)\*\*|`([^`\r\n]+)`|\[([^\]\r\n]+)\]\((https?:\/\/[^\s)]+)\)/g;
  let offset = 0;
  for (const token of text.matchAll(tokens)) {
    target.append(text.slice(offset, token.index));
    if (token[1]) {
      target.append(node("strong", "", token[1]));
    } else if (token[2]) {
      target.append(node("code", "", token[2]));
    } else {
      const link = node("a", "", token[3]);
      link.href = token[4];
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      target.append(link);
    }
    offset = token.index + token[0].length;
  }
  target.append(text.slice(offset));
}

function appendText(reply, text) {
  // 仅生成受支持的节点，模型返回的 HTML 始终作为纯文本处理。
  const heading = /^#{1,6} +(.+?)\r?$/gm;
  let offset = 0;
  for (const match of text.matchAll(heading)) {
    appendInline(reply, text.slice(offset, match.index).replace(/\r?\n$/, ""));
    const level = Math.min(4, match[0].indexOf(" ") + 1);
    const title = node("h" + level);
    appendInline(title, match[1]);
    reply.append(title);
    offset = match.index + match[0].length;
    if (text[offset] === "\n") offset++;
  }
  appendInline(reply, text.slice(offset));
}

function codeBlock(language, text) {
  const block = node("div", "code-block");
  const toolbar = node("div", "code-toolbar");
  const copy = node("button", "", "复制代码");
  copy.type = "button";
  const pre = node("pre");
  const code = node("code", "", text);
  pre.append(code);
  copy.addEventListener("click", async () => {
    const copied = await copyTextWithFallback(text, code);
    copy.textContent = copied ? "已复制" : "请手动复制";
    setTimeout(() => { copy.textContent = "复制代码"; }, 1800);
  });
  toolbar.append(node("span", "", language || "代码"), copy);
  block.append(toolbar, pre);
  return block;
}

export function renderReply(content) {
  const reply = node("div", "reply");
  const fences = /(?:^|\r?\n)```([^\r\n]*)\r?\n([\s\S]*?)\r?\n```(?=\r?\n|$)/g;
  let offset = 0;
  for (const match of content.matchAll(fences)) {
    appendText(reply, content.slice(offset, match.index));
    reply.append(codeBlock(match[1].trim(), match[2]));
    offset = match.index + match[0].length;
  }
  appendText(reply, content.slice(offset));
  return reply;
}

export function toolDetails(messages) {
  const details = node("details", "tools");
  details.append(node("summary", "", `工具记录（${messages.length}）`));
  const list = node("ul", "tool-list");
  for (const message of messages) {
    const item = node("li");
    const content = message.content;
    let status = "已完成";
    let kind = "success";
    if (content.startsWith("[REJECTED]")) {
      status = "已拦截";
      kind = "rejected";
    } else if (content.startsWith("[ERROR]")) {
      status = "执行失败";
      kind = "failed";
    }
    item.append(
      node("code", "", message.tool_name || "工具"),
      node("span", `tool-state ${kind}`, status),
      node("p", "", content.replace(/^\[(REJECTED|ERROR)\]\s*/, "")),
    );
    list.append(item);
  }
  details.append(list);
  return details;
}

export function formatStreamToolContent(ev) {
  if (!ev.approved) return `[REJECTED] ${ev.summary || "审核未通过"}`;
  if (!ev.success) return `[ERROR] ${ev.summary || "执行失败"}`;
  return ev.summary || "";
}

export async function copyTextWithFallback(text, fallbackEl = null) {
  if (window.isSecureContext && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // 某些浏览器策略拦截 Clipboard API 时继续走 execCommand 降级
    }
  }
  try {
    const textarea = document.createElement("textarea");
    textarea.value = text;
    textarea.setAttribute("readonly", "");
    textarea.style.position = "fixed";
    textarea.style.top = "-9999px";
    textarea.style.left = "-9999px";
    textarea.style.opacity = "0";
    document.body.append(textarea);
    textarea.focus();
    textarea.select();
    textarea.setSelectionRange(0, text.length);
    const copied = document.execCommand("copy");
    textarea.remove();
    if (copied) return true;
  } catch {
    // 降级为高亮选中方便 Ctrl+C
  }
  if (fallbackEl && window.getSelection) {
    try {
      const range = document.createRange();
      range.selectNodeContents(fallbackEl);
      const sel = window.getSelection();
      sel?.removeAllRanges();
      sel?.addRange(range);
    } catch {
      // 忽略选区异常
    }
  }
  return false;
}

export async function consumeSSE(path, payload, handlers, options = {}) {
  const { signal, getHeaders = (extra) => extra, onUnauthorized = null } = options;
  const response = await fetch(path, {
    method: "POST",
    headers: getHeaders({
      "Content-Type": "application/json",
      Accept: "text/event-stream",
    }),
    body: JSON.stringify(payload),
    signal,
  });
  if (!response.ok) {
    let data = {};
    try {
      data = await response.json();
    } catch {
      // 非 JSON 错误体
    }
    if (response.status === 401 && typeof onUnauthorized === "function") {
      onUnauthorized(data.error || "请先登录后再发送消息。");
    }
    const error = new Error(data.error || "请求失败。");
    error.status = response.status;
    throw error;
  }
  if (!response.body) {
    throw new Error("浏览器不支持流式响应读取。");
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  const onAbort = () => {
    void reader.cancel().catch(() => {});
  };
  if (signal) {
    if (signal.aborted) {
      onAbort();
      const abortErr = new Error("Aborted");
      abortErr.name = "AbortError";
      throw abortErr;
    }
    signal.addEventListener("abort", onAbort, { once: true });
  }

  const dispatchFrame = (rawFrame) => {
    let eventName = "message";
    const dataLines = [];
    for (const line of rawFrame.split(/\r?\n/)) {
      if (!line || line.startsWith(":")) continue;
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataLines.push(line.slice(5).trimStart());
      }
    }
    if (!dataLines.length) return;
    const dataText = dataLines.join("\n");
    let parsed = dataText;
    try {
      parsed = JSON.parse(dataText);
    } catch {
      // 保留纯文本
    }
    handlers[eventName]?.(parsed);
  };

  try {
    while (true) {
      const { done, value } = await reader.read();
      if (signal?.aborted) {
        const abortErr = new Error("Aborted");
        abortErr.name = "AbortError";
        throw abortErr;
      }
      buffer += decoder.decode(value || new Uint8Array(), { stream: !done });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop() || "";
      for (const frame of frames) {
        if (frame.trim()) dispatchFrame(frame);
      }
      if (done) {
        if (buffer.trim()) dispatchFrame(buffer);
        break;
      }
    }
  } finally {
    if (signal) signal.removeEventListener("abort", onAbort);
  }
}
