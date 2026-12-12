/**
 * 侧边追问分支（Side Question / /btw）、划词引用浮窗（Quote Ctrl+L / Side Ctrl+E）
 * 与右侧工作区拖拽调宽。
 */

import { authHeaders, handleUnauthorized, request } from "./auth.js";
import { selectedModel } from "./models.js";
import { actions, elements, mobile, rightTabsState, sideState, state } from "./state.js";
import {
  buildReasoningBox,
  consumeSSE,
  formatStreamToolContent,
  node,
  renderReply,
  resetStreamReasoning,
  sessionPath,
  startReasoningTimer,
  stopReasoningTimer,
  toolDetails,
} from "./utils.js";
import {
  activePreviewFileTab,
  renderRightTabs,
  setRightPanelFullscreen,
  switchRightTab,
} from "./workspace.js";

const SIDE_WIDTH_STORAGE_KEY = "myagent.side-width";
const DEFAULT_SIDE_WIDTH = 440;
const MIN_SIDE_WIDTH = 300;

export function cancelSideStream() {
  if (!sideState.pending && !sideState.controller) return false;
  sideState.aborted = true;
  stopReasoningTimer(sideState);
  try {
    sideState.controller?.abort();
  } catch {
    // 忽略重复 abort
  }
  return true;
}

export function currentParentSessionId() {
  return state.active?.id || "standalone";
}

export function setMainQuote(text) {
  state.quote = (text || "").trim();
  const hasQuote = Boolean(state.quote);
  elements["quote-bar"].hidden = !hasQuote;
  elements["quote-bar-text"].textContent = state.quote;
}

export function setSideQuote(text, fileIds = null) {
  sideState.quote = (text || "").trim();
  if (Array.isArray(fileIds)) {
    sideState.fileIds = fileIds.filter(Boolean);
  } else if (!sideState.quote) {
    sideState.fileIds = [];
  }
  const hasQuote = Boolean(sideState.quote);
  elements["side-quote-card"].hidden = !hasQuote;
  elements["side-quote-text"].textContent = sideState.quote;
  if (elements["side-quote-label"]) {
    elements["side-quote-label"].textContent = sideState.fileIds.length
      ? "文件引用片段（已关联原文件）"
      : "引用片段";
  }
}

export function showSideError(text = "") {
  elements["side-error"].textContent = text;
  elements["side-error"].hidden = !text;
}

export function renderSideBranches() {
  const select = elements["side-branch-select"];
  const delBtn = elements["delete-side-branch"];
  const options = [];
  const blank = document.createElement("option");
  blank.value = "";
  blank.textContent = sideState.branches.length
    ? `新分支（已有 ${sideState.branches.length} 个独立分支）`
    : "新分支";
  options.push(blank);
  for (const b of sideState.branches) {
    const opt = document.createElement("option");
    opt.value = b.id;
    opt.textContent = `${b.title || b.id} (${b.message_count || 0})`;
    options.push(opt);
  }
  select.replaceChildren(...options);
  select.value = sideState.sideId || "";
  select.disabled = false;
  delBtn.hidden = !sideState.sideId;
  delBtn.disabled = sideState.pending;
  renderRightTabs();
}

export function resetSideDraft(keepQuote = false) {
  state.sideSelectReqSeq += 1;
  if (sideState.pending) {
    state.sideStreamSeq += 1;
    cancelSideStream();
    sideState.pending = false;
    sideState.controller = null;
    sideState.aborted = false;
  }
  sideState.sideId = null;
  sideState.messages = [];
  sideState.streamText = "";
  sideState.streamTools = [];
  resetStreamReasoning(sideState);
  if (!keepQuote) setSideQuote("", []);
  showSideError();
  renderSideBranches();
  renderSideConversation();
  updateSideComposer();
}

export function syncSideSession(nextSessionId, savedSnapshot = null) {
  const targetParent = nextSessionId || "standalone";
  state.sideBranchReqSeq += 1;
  state.sideSelectReqSeq += 1;
  if (sideState.pending) {
    state.sideStreamSeq += 1;
    cancelSideStream();
    sideState.pending = false;
    sideState.controller = null;
    sideState.aborted = false;
  }
  sideState.parentId = targetParent;
  sideState.branches = [];
  sideState.sideId = null;
  sideState.messages = [];
  sideState.streamText = "";
  sideState.streamTools = [];
  resetStreamReasoning(sideState);
  setSideQuote(savedSnapshot?.quote || "", Array.isArray(savedSnapshot?.fileIds) ? savedSnapshot.fileIds : []);
  if (elements["side-prompt"]) {
    elements["side-prompt"].value = savedSnapshot?.promptDraft || "";
  }
  showSideError();
  renderSideBranches();
  renderSideConversation();
  updateSideComposer();

  if (nextSessionId) {
    const savedSideId = savedSnapshot?.sideId || "";
    void loadSideBranches(nextSessionId, savedSideId, { autoLoadBranch: Boolean(savedSideId) });
  }
}

export async function loadSideBranches(parentId = currentParentSessionId(), selectSideId = "", options = {}) {
  const targetParent = parentId || "standalone";
  const seq = ++state.sideBranchReqSeq;
  const switchedParent = sideState.parentId !== targetParent;
  sideState.parentId = targetParent;
  if (switchedParent) {
    sideState.branches = [];
    if (!selectSideId) {
      resetSideDraft(false);
    }
  }
  if (targetParent === "standalone" && !selectSideId && !sideState.sideId) {
    sideState.branches = [];
    renderSideBranches();
    renderSideConversation();
    updateSideComposer();
    return;
  }
  try {
    const branches = await request(`${sessionPath(targetParent)}/side-chats`);
    if (seq !== state.sideBranchReqSeq || currentParentSessionId() !== targetParent) return;
    sideState.branches = Array.isArray(branches) ? branches : [];
    const hasSelectTarget = Boolean(selectSideId && sideState.branches.some((b) => b.id === selectSideId));
    if (hasSelectTarget) {
      sideState.sideId = selectSideId;
      renderSideBranches();
      if (options.autoLoadBranch) {
        void selectSideBranch(selectSideId);
      }
      return;
    }
    if (sideState.sideId && !sideState.branches.some((b) => b.id === sideState.sideId)) {
      sideState.sideId = null;
      sideState.messages = [];
      setSideQuote("", []);
      renderSideConversation();
      updateSideComposer();
    }
    renderSideBranches();
  } catch {
    if (seq !== state.sideBranchReqSeq || currentParentSessionId() !== targetParent) return;
    sideState.branches = [];
    if (sideState.sideId) {
      sideState.sideId = null;
      sideState.messages = [];
      setSideQuote("", []);
      renderSideConversation();
      updateSideComposer();
    }
    renderSideBranches();
  }
}

export async function selectSideBranch(sideId) {
  const selectSeq = ++state.sideSelectReqSeq;
  const expectedParent = currentParentSessionId();
  if (sideState.pending) {
    state.sideStreamSeq += 1;
    cancelSideStream();
    sideState.pending = false;
    sideState.controller = null;
    sideState.aborted = false;
    sideState.streamText = "";
    sideState.streamTools = [];
    resetStreamReasoning(sideState);
  }
  if (!sideId) {
    resetSideDraft(false);
    elements["side-prompt"].focus();
    return;
  }
  showSideError();
  try {
    const detail = await request(`/api/side-chats/${encodeURIComponent(sideId)}`);
    if (
      selectSeq !== state.sideSelectReqSeq
      || currentParentSessionId() !== expectedParent
      || (detail.parent_session_id && detail.parent_session_id !== expectedParent)
    ) {
      return;
    }
    sideState.sideId = detail.id;
    sideState.messages = Array.isArray(detail.messages) ? detail.messages : [];
    setSideQuote(detail.quote || "", []);
    renderSideBranches();
    renderSideConversation();
    updateSideComposer();
    elements["side-prompt"].focus();
  } catch (error) {
    if (selectSeq !== state.sideSelectReqSeq || currentParentSessionId() !== expectedParent) return;
    showSideError(error.message || "无法加载该侧边分支。");
  }
}

export async function deleteActiveSideBranch() {
  if (!sideState.sideId || sideState.pending) return;
  const targetId = sideState.sideId;
  showSideError();
  try {
    await request(`/api/side-chats/${encodeURIComponent(targetId)}`, { method: "DELETE" });
    sideState.branches = sideState.branches.filter((b) => b.id !== targetId);
    resetSideDraft(false);
  } catch (error) {
    showSideError(error.message || "删除侧边分支失败。");
  }
}

export function setSidePanel(open, options = {}) {
  sideState.open = Boolean(open);
  elements["side-panel"].hidden = !sideState.open;
  elements.workspace.dataset.sideOpen = String(sideState.open);
  if (sideState.open) {
    actions.setPickerPanel();
    actions.setContextPopover(false);
    if (!options.keepActiveTab) {
      rightTabsState.activeTabId = "side:active";
    }
    renderRightTabs();
    const activeParent = currentParentSessionId();
    const keepSideId = sideState.parentId === activeParent ? (sideState.sideId || "") : "";
    void loadSideBranches(activeParent, keepSideId);
    if (rightTabsState.activeTabId === "side:active") {
      renderSideConversation();
      updateSideComposer();
      elements["side-prompt"].focus();
    }
    if (mobile.matches && rightTabsState.activeTabId !== "side:active") elements["close-side"].focus();
  } else {
    setRightPanelFullscreen(false);
    hideSelectionToolbar();
    for (const id of ["toggle-side", "show-files", "show-changes"]) {
      elements[id].setAttribute("aria-expanded", "false");
    }
  }
  syncMobilePanel();
}

function syncMobilePanel() {
  const covered = sideState.open && mobile.matches;
  elements.main.inert = covered || elements.sidebar.dataset.open === "true";
  elements.sidebar.inert = covered;
}

export function updateSideComposer() {
  const busy = sideState.pending;
  elements["side-prompt"].readOnly = false;
  if (busy) {
    elements["side-send"].type = "button";
    elements["side-send"].disabled = false;
    elements["side-send"].classList.add("stop-btn");
    elements["side-send"].textContent = "■ 停止";
    elements["side-send"].title = "停止侧边追问生成";
  } else {
    elements["side-send"].type = "submit";
    elements["side-send"].classList.remove("stop-btn");
    elements["side-send"].disabled = !selectedModel() || !elements["side-prompt"].value.trim();
    elements["side-send"].textContent = "发送";
    elements["side-send"].title = "";
  }
  elements["clear-side"].disabled = false;
  elements["side-branch-select"].disabled = false;
  elements["delete-side-branch"].disabled = busy;
}

export function renderSideConversation() {
  const list = elements["side-conversation"];
  const hasAny = sideState.messages.length > 0 || sideState.pending;
  elements["side-empty"].hidden = hasAny;
  list.hidden = !hasAny;

  const rows = [];
  let tools = [];
  for (const msg of sideState.messages) {
    if (msg.role === "tool") {
      tools.push(msg);
      continue;
    }
    if (msg.intermediate) continue;
    if (tools.length) {
      rows.push(toolDetails(tools));
      tools = [];
    }
    if (msg.role === "user") {
      rows.push(node("article", "side-msg user", msg.content));
    } else if (msg.role === "assistant" && (msg.content || msg.reasoning)) {
      const box = node("article", "side-msg assistant");
      const reply = renderReply(msg.content || "");
      if (msg.reasoning && String(msg.reasoning).trim()) {
        reply.prepend(buildReasoningBox(msg.reasoning, { streaming: false, open: false }));
      }
      if (msg.model_name) reply.append(node("div", "reply-model", `模型：${msg.model_name}`));
      box.append(reply);
      rows.push(box);
    }
  }
  if (tools.length) rows.push(toolDetails(tools));
  if (sideState.pending) {
    if (sideState.streamTools.length) rows.push(toolDetails(sideState.streamTools));
    const box = node("article", "side-msg assistant");
    if (sideState.streamText || sideState.streamReasoning) {
      const reply = renderReply(sideState.streamText || "");
      if (sideState.streamReasoning) {
        const stillThinking = Boolean(!sideState.streamText);
        const elapsedMs = stillThinking && sideState.streamReasoningStartedAt
          ? Date.now() - sideState.streamReasoningStartedAt
          : sideState.streamReasoningElapsedMs || 0;
        reply.prepend(
          buildReasoningBox(sideState.streamReasoning, {
            streaming: stillThinking,
            elapsedMs,
            open: sideState.streamReasoningOpen,
            onUserToggle: (nextOpen) => {
              sideState.streamReasoningOpen = nextOpen;
              sideState.streamReasoningUserToggled = true;
            },
          }),
        );
      }
      box.append(reply);
    } else {
      box.append(node("div", "pending", "正在思考…"));
    }
    rows.push(box);
  }
  list.replaceChildren(...rows);
  elements["side-viewport"].scrollTop = elements["side-viewport"].scrollHeight;
}

export async function sendSideMessage(event) {
  event.preventDefault();
  if (sideState.pending) {
    cancelSideStream();
    return;
  }
  const question = elements["side-prompt"].value.trim();
  const activeModel = selectedModel();
  if (!question || !activeModel) return;

  const mySeq = ++state.sideStreamSeq;
  const previousMessages = [...sideState.messages];
  const parentId = currentParentSessionId();
  const controller = new AbortController();
  sideState.parentId = parentId;
  sideState.messages.push({ role: "user", content: question });
  sideState.pending = true;
  sideState.controller = controller;
  sideState.aborted = false;
  sideState.streamText = "";
  sideState.streamTools = [];
  resetStreamReasoning(sideState);
  elements["side-prompt"].value = "";
  showSideError();
  renderSideBranches();
  renderSideConversation();
  updateSideComposer();

  let streamCycle = 0;
  let streamError = null;
  let doneData = null;
  try {
    await consumeSSE(
      "/api/side-chat/stream",
      {
        question,
        quote: sideState.quote,
        session_id: state.active?.id || null,
        side_id: sideState.sideId,
        file_ids: sideState.fileIds || [],
        provider: activeModel.provider,
        model: activeModel.model,
        enable_thinking: state.thinkingEnabled,
      },
      {
        session(data) {
          if (mySeq !== state.sideStreamSeq || currentParentSessionId() !== parentId) return;
          if (data?.side_id) sideState.sideId = data.side_id;
        },
        reasoning(data) {
          if (mySeq !== state.sideStreamSeq || currentParentSessionId() !== parentId) return;
          if (typeof data?.cycle === "number" && data.cycle !== streamCycle) {
            streamCycle = data.cycle;
            sideState.streamText = "";
            resetStreamReasoning(sideState);
          }
          if (typeof data?.content === "string" && data.content) {
            if (!sideState.streamReasoningStartedAt) {
              sideState.streamReasoningStartedAt = Date.now();
              if (!sideState.streamReasoningUserToggled) sideState.streamReasoningOpen = true;
              startReasoningTimer(sideState, elements["side-conversation"]);
            }
            sideState.streamReasoning += data.content;
            renderSideConversation();
          }
        },
        delta(data) {
          if (mySeq !== state.sideStreamSeq || currentParentSessionId() !== parentId) return;
          if (typeof data?.cycle === "number" && data.cycle !== streamCycle) {
            streamCycle = data.cycle;
            sideState.streamText = "";
            resetStreamReasoning(sideState);
          }
          if (typeof data?.content === "string" && data.content) {
            if (sideState.streamReasoning && !sideState.streamText) {
              if (sideState.streamReasoningStartedAt) {
                sideState.streamReasoningElapsedMs = Date.now() - sideState.streamReasoningStartedAt;
              }
              stopReasoningTimer(sideState);
              if (!sideState.streamReasoningUserToggled) sideState.streamReasoningOpen = false;
            }
            sideState.streamText += data.content;
            renderSideConversation();
          }
        },
        tool(data) {
          if (mySeq !== state.sideStreamSeq || currentParentSessionId() !== parentId) return;
          sideState.streamTools.push({
            role: "tool",
            tool_name: data?.tool_name || "工具",
            content: formatStreamToolContent(data || {}),
          });
          sideState.streamText = "";
          resetStreamReasoning(sideState);
          renderSideConversation();
        },
        done(data) {
          if (mySeq !== state.sideStreamSeq || currentParentSessionId() !== parentId) return;
          stopReasoningTimer(sideState);
          doneData = data;
        },
        error(data) {
          streamError = new Error(data?.error || "侧边追问失败，请重试。");
        },
      },
      {
        signal: controller.signal,
        getHeaders: authHeaders,
        onUnauthorized: handleUnauthorized,
      },
    );
    if (mySeq !== state.sideStreamSeq) return;
    if (streamError) throw streamError;
    if (doneData) {
      if (doneData.side_id) sideState.sideId = doneData.side_id;
      if (Array.isArray(doneData.messages)) {
        sideState.messages = doneData.messages;
      } else {
        sideState.messages.push({
          role: "assistant",
          content: doneData.reply || sideState.streamText,
          reasoning: sideState.streamReasoning || "",
          model_name: doneData.model_name || "",
        });
      }
      await loadSideBranches(parentId, sideState.sideId || "");
    } else if (sideState.streamText || sideState.streamReasoning) {
      sideState.messages.push({
        role: "assistant",
        content: sideState.streamText,
        reasoning: sideState.streamReasoning || "",
        model_name: "",
      });
    }
  } catch (error) {
    if (mySeq !== state.sideStreamSeq) return;
    const isAbort = sideState.aborted || error?.name === "AbortError";
    if (isAbort) {
      if (sideState.streamText || sideState.streamReasoning || sideState.streamTools.length) {
        sideState.messages.push(
          ...sideState.streamTools,
          {
            role: "assistant",
            content: sideState.streamText ? `${sideState.streamText}\n\n（已停止生成）` : "（已停止生成）",
            reasoning: sideState.streamReasoning || "",
            model_name: `${activeModel.provider}/${activeModel.model}`,
          },
        );
      } else {
        sideState.messages = previousMessages;
        if (!elements["side-prompt"].value.trim()) elements["side-prompt"].value = question;
      }
      showSideError();
    } else {
      sideState.messages = previousMessages;
      elements["side-prompt"].value = question;
      showSideError(error.message || "侧边追问连接中断，请重试。");
    }
  } finally {
    if (mySeq !== state.sideStreamSeq) return;
    sideState.pending = false;
    sideState.controller = null;
    sideState.aborted = false;
    sideState.streamText = "";
    sideState.streamTools = [];
    resetStreamReasoning(sideState);
    renderSideBranches();
    renderSideConversation();
    updateSideComposer();
    elements["side-prompt"].focus();
  }
}

export function getConversationSelection() {
  const sel = window.getSelection();
  if (!sel || sel.isCollapsed || sel.rangeCount === 0) return null;
  const text = sel.toString().trim();
  if (!text) return null;
  const range = sel.getRangeAt(0);
  const container = range.commonAncestorContainer;
  const host = container.nodeType === Node.TEXT_NODE ? container.parentElement : container;
  if (!host) return null;

  let source = null;
  if (elements.conversation.contains(host)) {
    source = null;
  } else if (elements["preview-body"] && elements["preview-body"].contains(host)) {
    const tab = activePreviewFileTab();
    if (!tab) return null;
    source = { filename: tab.filename, fileId: tab.id };
  } else if (elements["changes-body"] && elements["changes-body"].contains(host)) {
    const viewer = host.closest?.(".diff-viewer");
    if (!viewer) return null;
    source = {
      filename: viewer.dataset.filename || "变更文件",
      fileId: viewer.dataset.fileId || "",
    };
  } else {
    return null;
  }

  const rect = range.getBoundingClientRect();
  if (!rect || (rect.width === 0 && rect.height === 0)) return null;
  return { text, rect, source };
}

export function showSelectionToolbarAt(rect, text, source = null) {
  state.activeSelectionText = text;
  state.activeSelectionSource = source;
  const bar = elements["selection-toolbar"];
  bar.hidden = false;
  const barRect = bar.getBoundingClientRect();
  const centerX = rect.left + rect.width / 2;
  const left = Math.max(12, Math.min(window.innerWidth - barRect.width - 12, centerX - barRect.width / 2));
  let top = rect.bottom + 8;
  if (top + barRect.height + 12 > window.innerHeight) {
    top = Math.max(12, rect.top - barRect.height - 8);
  }
  bar.style.left = `${Math.round(left)}px`;
  bar.style.top = `${Math.round(top)}px`;
}

export function hideSelectionToolbar() {
  state.activeSelectionText = "";
  state.activeSelectionSource = null;
  elements["selection-toolbar"].hidden = true;
}

export function updateSelectionToolbar() {
  const found = getConversationSelection();
  if (!found) {
    const activeFile = activePreviewFileTab();
    const selectedRows = activeFile ? rightTabsState.selectedRowsByFile.get(activeFile.id) : null;
    if (selectedRows && selectedRows.size > 0) return;
    hideSelectionToolbar();
    return;
  }
  showSelectionToolbarAt(found.rect, found.text, found.source);
}

function formatQuotedWithSource(text, source) {
  const clean = (text || "").trim();
  if (!clean) return "";
  if (source?.filename) {
    return `[来自 ${source.filename}]\n${clean}`;
  }
  return clean;
}

export function triggerQuoteFromSelection(explicitText = "") {
  const live = getConversationSelection();
  const rawText = (explicitText || state.activeSelectionText || live?.text || "").trim();
  const source = state.activeSelectionSource || live?.source || null;
  if (!rawText) return false;
  setMainQuote(formatQuotedWithSource(rawText, source));
  hideSelectionToolbar();
  window.getSelection()?.removeAllRanges();
  elements.prompt.focus();
  return true;
}

export function triggerSideFromSelection(explicitText = "") {
  const live = getConversationSelection();
  const rawText = (explicitText || state.activeSelectionText || live?.text || "").trim();
  const source = state.activeSelectionSource || live?.source || null;
  hideSelectionToolbar();
  window.getSelection()?.removeAllRanges();
  if (rawText) {
    const formatted = formatQuotedWithSource(rawText, source);
    if (sideState.quote !== formatted && !sideState.pending) {
      resetSideDraft(false);
    }
    setSideQuote(formatted, source?.fileId ? [source.fileId] : []);
    switchRightTab("side:active");
    setSidePanel(true, { keepActiveTab: true });
    elements["side-prompt"].focus();
    return true;
  }
  setSidePanel(!sideState.open);
  return true;
}

function maxSideWidth() {
  if (window.innerWidth <= 1080) return Math.max(MIN_SIDE_WIDTH, Math.floor(window.innerWidth * 0.92));
  return Math.max(MIN_SIDE_WIDTH, Math.min(Math.floor(window.innerWidth * 0.72), window.innerWidth - elements.sidebar.getBoundingClientRect().width - 340));
}

function clampSideWidth(px) {
  const num = Number(px);
  const target = Number.isFinite(num) ? num : DEFAULT_SIDE_WIDTH;
  return Math.round(Math.max(MIN_SIDE_WIDTH, Math.min(maxSideWidth(), target)));
}

function applySideWidth(px, persist = false) {
  const width = clampSideWidth(px);
  document.documentElement.style.setProperty("--side-width", `${width}px`);
  elements["side-resizer"]?.setAttribute("aria-valuenow", String(width));
  if (persist) {
    try {
      localStorage.setItem(SIDE_WIDTH_STORAGE_KEY, String(width));
    } catch {
      // 忽略本地存储不可用
    }
  }
  return width;
}

function readSavedSideWidth() {
  try {
    const raw = localStorage.getItem(SIDE_WIDTH_STORAGE_KEY);
    if (raw) return clampSideWidth(Number(raw));
  } catch {
    // 忽略本地存储不可用
  }
  return clampSideWidth(DEFAULT_SIDE_WIDTH);
}

export function bindSideChatEvents() {
  let currentSideWidth = applySideWidth(readSavedSideWidth(), false);
  const resizer = elements["side-resizer"];
  if (resizer) {
    let activePointerId = null;

    const stopDrag = () => {
      if (activePointerId === null) return;
      activePointerId = null;
      resizer.dataset.dragging = "false";
      document.body.classList.remove("resizing-side");
      applySideWidth(currentSideWidth, true);
    };

    resizer.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      activePointerId = event.pointerId;
      resizer.setPointerCapture?.(event.pointerId);
      resizer.dataset.dragging = "true";
      document.body.classList.add("resizing-side");
    });

    resizer.addEventListener("pointermove", (event) => {
      if (activePointerId !== event.pointerId) return;
      currentSideWidth = applySideWidth(window.innerWidth - event.clientX, false);
    });

    resizer.addEventListener("pointerup", (event) => {
      if (activePointerId !== event.pointerId) return;
      resizer.releasePointerCapture?.(event.pointerId);
      stopDrag();
    });

    resizer.addEventListener("pointercancel", stopDrag);
    resizer.addEventListener("dblclick", () => {
      currentSideWidth = applySideWidth(DEFAULT_SIDE_WIDTH, true);
    });
    resizer.addEventListener("keydown", (event) => {
      if (event.key === "ArrowLeft") {
        event.preventDefault();
        currentSideWidth = applySideWidth(currentSideWidth + 24, true);
      } else if (event.key === "ArrowRight") {
        event.preventDefault();
        currentSideWidth = applySideWidth(currentSideWidth - 24, true);
      } else if (event.key === "Home") {
        event.preventDefault();
        currentSideWidth = applySideWidth(DEFAULT_SIDE_WIDTH, true);
      }
    });
    window.addEventListener("resize", () => {
      currentSideWidth = applySideWidth(currentSideWidth, false);
    });
  }

  elements["new-side-tab"]?.addEventListener("click", () => {
    resetSideDraft(false);
    switchRightTab("side:active");
    setSidePanel(true, { keepActiveTab: true });
    elements["side-prompt"].focus();
  });
  elements["selection-toolbar"]?.addEventListener("mousedown", (event) => event.preventDefault());
  elements["selection-quote"]?.addEventListener("click", () => triggerQuoteFromSelection());
  elements["selection-side"]?.addEventListener("click", () => triggerSideFromSelection());
  elements["clear-quote"]?.addEventListener("click", () => {
    setMainQuote("");
    elements.prompt.focus();
  });
  mobile.addEventListener("change", syncMobilePanel);
  elements["toggle-side"]?.addEventListener("click", () => {
    setSidePanel(!sideState.open || rightTabsState.activeTabId !== "side:active");
  });
  elements["side-panel"].addEventListener("keydown", event => {
    if (event.key !== "Escape" || event.defaultPrevented || event.isComposing) return;
    if (rightTabsState.fullscreen) setRightPanelFullscreen(false);
    else elements["close-side"].click();
  });
  elements["close-side"]?.addEventListener("click", () => {
    setSidePanel(false);
    elements["toggle-side"].focus();
  });
  elements["clear-side-quote"]?.addEventListener("click", () => setSideQuote(""));
  elements["clear-side"]?.addEventListener("click", () => {
    resetSideDraft(false);
    elements["side-prompt"].focus();
  });
  elements["side-branch-select"]?.addEventListener("change", (event) => {
    void selectSideBranch(event.target.value);
  });
  elements["delete-side-branch"]?.addEventListener("click", () => {
    void deleteActiveSideBranch();
  });
  elements["side-form"]?.addEventListener("submit", sendSideMessage);
  elements["side-send"]?.addEventListener("click", (event) => {
    if (sideState.pending) {
      event.preventDefault();
      cancelSideStream();
    }
  });
  elements["side-prompt"]?.addEventListener("input", updateSideComposer);
  elements["side-prompt"]?.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      if (!sideState.pending && !elements["side-send"].disabled) elements["side-form"].requestSubmit();
    }
  });
  elements.conversation.addEventListener("mouseup", () => queueMicrotask(updateSelectionToolbar));
  elements.conversation.addEventListener("keyup", () => queueMicrotask(updateSelectionToolbar));
  elements.viewport.addEventListener("scroll", hideSelectionToolbar, { passive: true });
  document.addEventListener("selectionchange", () => {
    if (!getConversationSelection()) {
      const activeFile = activePreviewFileTab();
      const selectedRows = activeFile ? rightTabsState.selectedRowsByFile.get(activeFile.id) : null;
      if (!selectedRows || selectedRows.size === 0) hideSelectionToolbar();
    }
  });
}
