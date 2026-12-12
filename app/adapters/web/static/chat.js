/**
 * MyAgent 前端主入口编排器（ES Module）。
 * 负责主对话流式收发、会话历史与上下文用量环、跨模块动作注册以及全局快捷键绑定。
 */

import {
  authHeaders,
  bindAuthEvents,
  handleUnauthorized,
  openAuthDialog,
  renderAuthButton,
  request,
  syncInviteCodeUi,
} from "./js/auth.js";
import { bindCustomizationsEvents } from "./js/customizations.js";
import {
  bindExecutionEvents,
  buildApprovalCard,
  buildLiveStatusRow,
  buildLiveTerminalCard,
  formatApprovalResolution,
  refreshExecutionCapabilities,
  renderExecutionPanel,
  renderExecutionTrigger,
  startApprovalTimer,
  startCommandTimer,
  startStatusTimer,
  stopApprovalTimer,
  stopCommandTimer,
  stopStatusTimer,
  syncExecutionFromSession,
} from "./js/execution.js";
import {
  bindModelEvents,
  renderModelPicker,
  renderThinkingToggle,
  selectedModel,
  setCatalog,
  setPickerPanel,
} from "./js/models.js";
import {
  bindSideChatEvents,
  cancelSideStream,
  getConversationSelection,
  hideSelectionToolbar,
  loadSideBranches,
  renderSideConversation,
  setMainQuote,
  setSidePanel,
  setSideQuote,
  showSelectionToolbarAt,
  syncSideSession,
  triggerQuoteFromSelection,
  triggerSideFromSelection,
  updateSelectionToolbar,
  updateSideComposer,
} from "./js/side_chat.js";
import {
  actions,
  activeStreams,
  authState,
  contextUsage,
  elements,
  executionState,
  mobile,
  modelState,
  rememberSession,
  rightTabsState,
  showError,
  sideState,
  state,
} from "./js/state.js";
import {
  buildReasoningBox,
  compactTokens,
  consumeSSE,
  formatStreamToolContent,
  generateClientId,
  node,
  renderReply,
  resetStreamReasoning,
  sessionPath,
  startReasoningTimer,
  stopReasoningTimer,
  toolDetails,
} from "./js/utils.js";
import {
  bindWorkspaceEvents,
  clearUserFileUiState,
  countUniqueMessageAttachments,
  loadSessionArtifacts,
  renderArtifactSummaryLinks,
  renderAttachmentsList,
  renderChangesView,
  renderOverviewView,
  renderPendingFiles,
  renderRightTabs,
  switchRightTab,
  switchRightWorkspaceSession,
} from "./js/workspace.js";

// ── 主对话流式任务生命周期 ─────────────────────────────────────────────────

function activeStreamFor(sessionId) {
  return sessionId ? activeStreams.get(sessionId) || null : null;
}

function activeStreamForCurrent() {
  return activeStreamFor(state.active?.id);
}

function isCurrentSessionStreaming() {
  return Boolean(activeStreamForCurrent());
}

function stopStreamTimers(stream) {
  stopReasoningTimer(stream);
  stopApprovalTimer(stream);
  stopCommandTimer(stream);
  stopStatusTimer(stream);
}

function refillQueuedSteersToComposer(stream) {
  if (!stream?.queuedSteers?.length) return;
  const queuedTexts = stream.queuedSteers
    .map((item) => String(item.rawPrompt || item.message || "").trim())
    .filter(Boolean);
  if (queuedTexts.length) {
    const existingDraft = elements.prompt.value.trim();
    const merged = existingDraft ? `${queuedTexts.join("\n")}\n${existingDraft}` : queuedTexts.join("\n");
    elements.prompt.value = merged;
  }
  const existingIds = new Set(state.pendingFiles.map((item) => item.id).filter(Boolean));
  const restoredFiles = [];
  for (const item of stream.queuedSteers) {
    for (const att of item.attachments || []) {
      if (att?.id && !existingIds.has(att.id)) {
        existingIds.add(att.id);
        restoredFiles.push({ ...att, uploading: false });
      }
    }
  }
  if (restoredFiles.length) {
    state.pendingFiles = [...restoredFiles, ...state.pendingFiles];
    renderPendingFiles();
  }
  stream.queuedSteers = [];
  renderSteerQueue();
}

function renderSteerQueue() {
  const box = elements["steer-queue"];
  if (!box) return;
  const stream = activeStreamForCurrent();
  const items = stream?.queuedSteers || [];
  if (!stream || !items.length) {
    box.hidden = true;
    box.replaceChildren();
    return;
  }
  box.hidden = false;

  const header = node("div", "steer-queue-header");
  const dot = node("span", "steer-queue-dot");
  dot.setAttribute("aria-hidden", "true");
  const label = items.length > 1
    ? `排队等待当前步骤完成后注入（${items.length} 条）…`
    : "排队等待当前步骤完成后注入…";
  header.append(dot, node("span", "", label));

  const list = node("div", "steer-queue-list");
  for (const item of items) {
    const row = node("div", "steer-queue-item");
    const preview = String(item.message || item.rawPrompt || "").replace(/\s+/g, " ").trim() || "（附件引导）";
    const textEl = node("span", "steer-queue-text", preview);
    textEl.title = String(item.message || item.rawPrompt || "");
    row.append(textEl);
    if (Array.isArray(item.attachments) && item.attachments.length) {
      row.append(node("span", "steer-queue-files", `📎 ${item.attachments.length}`));
    }
    const cancelBtn = node("button", "steer-queue-cancel", item.cancelling ? "撤回中…" : "× 撤回");
    cancelBtn.type = "button";
    cancelBtn.disabled = Boolean(item.cancelling);
    cancelBtn.setAttribute("aria-label", "撤回此条排队引导消息");
    cancelBtn.addEventListener("click", () => void cancelSteerMessage(stream.id, item.steer_id));
    row.append(cancelBtn);
    list.append(row);
  }
  box.replaceChildren(header, list);
}

async function cancelSteerMessage(sessionId, steerId) {
  const stream = activeStreamFor(sessionId);
  if (!stream || !steerId) return;
  const item = stream.queuedSteers.find((q) => q.steer_id === steerId);
  if (!item || item.cancelling) return;
  item.cancelling = true;
  if (state.active?.id === sessionId) renderSteerQueue();

  try {
    const res = await request(`${sessionPath(sessionId)}/steer/${encodeURIComponent(steerId)}`, {
      method: "DELETE",
    });
    if (res?.cancelled || stream.consumedSteerIds.has(steerId) || !activeStreams.has(sessionId)) {
      stream.queuedSteers = stream.queuedSteers.filter((q) => q.steer_id !== steerId);
    } else {
      item.cancelling = false;
    }
  } catch (error) {
    item.cancelling = false;
    if (state.active?.id === sessionId) {
      showError(error.message || "撤回引导消息失败。");
    }
  } finally {
    if (state.active?.id === sessionId) renderSteerQueue();
  }
}

function cancelSessionStream(sessionId = state.active?.id) {
  const stream = activeStreamFor(sessionId);
  if (!stream) return false;
  if (sessionId === state.active?.id && stream.queuedSteers?.length) {
    refillQueuedSteersToComposer(stream);
  }
  stream.aborted = true;
  stopStreamTimers(stream);
  try {
    stream.controller.abort();
  } catch {
    // 忽略重复 abort
  }
  updateComposer();
  return true;
}

function abortAllMainStreams() {
  for (const stream of activeStreams.values()) {
    stream.aborted = true;
    stream.queuedSteers = [];
    stopStreamTimers(stream);
    try {
      stream.controller.abort();
    } catch {
      // 忽略重复 abort
    }
  }
  activeStreams.clear();
  renderSteerQueue();
}

// ── 上下文使用量浮窗 ───────────────────────────────────────────────────────

function setContextPopover(open, restoreFocus = false) {
  const trigger = elements["context-trigger"];
  elements["context-popover"].hidden = !open;
  trigger.setAttribute("aria-expanded", String(open));
  if (restoreFocus) trigger.focus();
}

function renderContextUsage(message, percent = 0, percentLabel = "") {
  elements["context-popover"].textContent = message;
  elements["context-ring"].style.setProperty("--context-fill", `${Math.max(0, Math.min(100, percent))}%`);
  elements["context-trigger"].setAttribute("aria-label", percentLabel ? `上下文使用量，已使用 ${percentLabel}` : "上下文使用量");
}

function displayContextReport(report, session, model) {
  const useReported = report.usage_source === "reported"
    && Number.isFinite(report.last_prompt_tokens)
    && (!model || model.id === session.last_model);
  const used = useReported ? report.last_prompt_tokens : report.estimated_context_tokens;
  const limit = report.context_window_tokens;
  const qualifier = useReported ? "" : "约 ";
  if (!Number.isFinite(limit) || limit <= 0) {
    renderContextUsage(`已使用 ${qualifier}${compactTokens(used)} tokens · 窗口未知`);
    return;
  }
  const percent = (used / limit) * 100;
  const percentLabel = percent > 0 && percent < 0.1 ? "<0.1%" : `${percent.toFixed(1)}%`;
  renderContextUsage(`${qualifier}${percentLabel} · ${compactTokens(used)} / ${compactTokens(limit)} 上下文已使用`, percent, percentLabel);
}

async function refreshContextUsage(force = false) {
  const session = state.loading ? null : state.active;
  const model = selectedModel();
  const key = state.loading ? null : session ? `${session.id}\0${model?.id || ""}` : "";
  if (!force && key === contextUsage.key && !state.loading) return;

  contextUsage.controller?.abort();
  contextUsage.controller = null;
  contextUsage.key = key;
  contextUsage.failed = false;
  const streamingCurrent = isCurrentSessionStreaming();
  if (!session || streamingCurrent) {
    renderContextUsage(state.loading || streamingCurrent ? "正在更新上下文用量…" : "发送消息后显示上下文用量。");
    return;
  }

  const controller = new AbortController();
  contextUsage.controller = controller;
  const query = model ? `?${new URLSearchParams({ model: model.id })}` : "";
  renderContextUsage("正在更新上下文用量…");
  try {
    const report = await request(`${sessionPath(session.id)}/context-usage${query}`, { signal: controller.signal });
    if (!controller.signal.aborted) displayContextReport(report, session, model);
  } catch {
    if (!controller.signal.aborted) {
      contextUsage.failed = true;
      renderContextUsage("暂时无法读取上下文用量。");
    }
  } finally {
    if (contextUsage.controller === controller) contextUsage.controller = null;
  }
}

// ── 侧栏会话列表与状态加载 ─────────────────────────────────────────────────

function setSidebar(open, restoreFocus = false) {
  if (open) {
    setPickerPanel();
    setContextPopover(false);
  }
  elements.sidebar.dataset.open = String(open);
  elements["open-sidebar"].setAttribute("aria-expanded", String(open));
  elements.backdrop.hidden = !open;
  elements.main.inert = open;
  if (open) elements["close-sidebar"].focus();
  if (restoreFocus) elements["open-sidebar"].focus();
}

function storeSummary({ id, title }) {
  state.sessions = [{ id, title }, ...state.sessions.filter((session) => session.id !== id)];
}

function renderHistory() {
  const empty = elements["empty-history"];
  empty.hidden = state.sessions.length > 0;
  empty.textContent = state.historyError || "暂无会话";
  const items = state.sessions.map(({ id, title }) => {
    const item = node("li");
    const button = node("button", "session-button");
    const icon = node("span", "bubble-icon");
    icon.setAttribute("aria-hidden", "true");
    button.type = "button";
    button.title = activeStreams.has(id) ? `${title}（正在回答…）` : title;
    if (id === state.active?.id) button.setAttribute("aria-current", "true");
    button.append(icon, node("span", "session-title", title));
    if (activeStreams.has(id)) {
      const dot = node("span", "session-streaming-dot");
      dot.setAttribute("aria-label", "正在生成回复");
      button.append(dot);
    }
    button.addEventListener("click", () => selectSession(id));
    item.append(button);
    return item;
  });
  elements.sessions.replaceChildren(...items);
}

async function loadHistory() {
  if (authState.required && !authState.token) {
    state.historyError = "";
    renderHistory();
    return;
  }
  try {
    const sessions = await request("/api/sessions");
    const known = new Set(state.sessions.map(({ id }) => id));
    state.sessions.push(...sessions.filter(({ id }) => !known.has(id)));
    state.historyError = "";
  } catch (error) {
    state.historyError = error.status === 401 ? "请登录后查看会话。" : "无法加载会话，刷新后重试。";
  }
  renderHistory();
}

async function loadStatus() {
  try {
    const data = await request("/api/status");
    authState.enabled = Boolean(data.auth_enabled);
    authState.required = Boolean(data.auth_required);
    authState.inviteCodeRequired = Boolean(data.invite_code_required);
    authState.user = data.current_user || null;
    authState.isAdmin = typeof data.is_admin === "boolean"
      ? data.is_admin
      : (!authState.required || Boolean(data.current_user?.is_admin));
    syncInviteCodeUi();
    if (data.shell_capabilities) {
      executionState.capabilities = data.shell_capabilities;
      renderExecutionTrigger();
      if (state.openPanel === "execution") renderExecutionPanel();
    }
    renderAuthButton();
    modelState.offline = data.models.some((item) => item.provider === "offline");
    setCatalog(data.models);
    if (authState.required && !authState.user) {
      openAuthDialog("login");
    }
  } catch {
    modelState.ready = true;
    modelState.error = "模型列表加载失败";
    renderModelPicker();
  }
}

// ── 主对话消息渲染与输入控制 ───────────────────────────────────────────────

function assistantMessage(
  content,
  pending = false,
  modelName = "",
  attachments = [],
  reasoning = "",
  reasoningOptions = null,
) {
  const message = node("article", "message assistant");
  const mark = node("span", "agent-mark");
  mark.setAttribute("aria-hidden", "true");
  message.setAttribute("aria-label", "MyAgent");
  const hasReasoning = Boolean(String(reasoning || "").trim());
  const reply = pending && !hasReasoning ? node("div", "pending", content) : renderReply(content || "");
  if (pending && !hasReasoning) reply.setAttribute("role", "status");
  if (hasReasoning) {
    reply.prepend(buildReasoningBox(reasoning, reasoningOptions || { streaming: false, open: false }));
  }
  if (!pending && Array.isArray(attachments) && attachments.length) {
    reply.append(renderAttachmentsList(attachments));
  }
  if (!pending && modelName) {
    reply.append(node("div", "reply-model", `模型：${modelName}`));
  }
  message.append(mark, reply);
  return message;
}

function renderConversation() {
  const messages = state.active?.messages || [];
  const conversation = elements.conversation;
  elements.welcome.hidden = messages.length > 0;
  conversation.hidden = messages.length === 0;
  elements["chat-title"].textContent = state.active?.title || "新对话";

  const rows = [];
  let tools = [];
  for (const message of messages) {
    if (message.role === "tool") {
      tools.push(message);
      continue;
    }
    if (message.intermediate) continue;
    if (tools.length) {
      rows.push(toolDetails(tools));
      tools = [];
    }
    if (message.role === "user") {
      const row = node("article", "message user");
      row.setAttribute("aria-label", "你");
      const lines = String(message.content || "").split(/\r?\n/);
      const quoteLines = [];
      let idx = 0;
      while (idx < lines.length && lines[idx].startsWith(">")) {
        quoteLines.push(lines[idx].replace(/^>\s?/, ""));
        idx += 1;
      }
      if (quoteLines.length && idx < lines.length && lines[idx].trim() === "") {
        idx += 1;
      }
      if (quoteLines.length && idx < lines.length) {
        row.append(node("blockquote", "user-quote", quoteLines.join("\n")));
        row.append(document.createTextNode(lines.slice(idx).join("\n")));
      } else {
        row.append(document.createTextNode(message.content || ""));
      }
      if (Array.isArray(message.attachments) && message.attachments.length) {
        row.append(renderAttachmentsList(message.attachments));
      }
      rows.push(row);
    } else if (
      message.role === "assistant" &&
      (message.content || message.reasoning || (message.attachments && message.attachments.length))
    ) {
      rows.push(
        assistantMessage(
          message.content || "",
          false,
          message.model_name || "",
          message.attachments || [],
          message.reasoning || "",
        ),
      );
    }
  }
  if (tools.length) rows.push(toolDetails(tools));

  const currentStream = activeStreamForCurrent();
  if (currentStream) {
    if (currentStream.streamTools?.length) rows.push(toolDetails(currentStream.streamTools));
    if (currentStream.pendingApprovals?.length) {
      for (const appr of currentStream.pendingApprovals) {
        rows.push(buildApprovalCard(appr));
      }
    }
    if (currentStream.liveCommands?.length) {
      for (const cmdItem of currentStream.liveCommands) {
        rows.push(buildLiveTerminalCard(cmdItem));
      }
    }
    if (currentStream.streamText || currentStream.streamReasoning) {
      const stillThinking = Boolean(currentStream.streamReasoning && !currentStream.streamText);
      const elapsedMs = stillThinking && currentStream.streamReasoningStartedAt
        ? Date.now() - currentStream.streamReasoningStartedAt
        : currentStream.streamReasoningElapsedMs || 0;
      const live = assistantMessage(
        currentStream.streamText || "",
        false,
        "",
        [],
        currentStream.streamReasoning || "",
        {
          streaming: stillThinking,
          elapsedMs,
          open: currentStream.streamReasoningOpen,
          onUserToggle: (nextOpen) => {
            currentStream.streamReasoningOpen = nextOpen;
            currentStream.streamReasoningUserToggled = true;
          },
        },
      );
      live.dataset.streaming = "true";
      rows.push(live);
    } else {
      rows.push(buildLiveStatusRow(currentStream));
    }
  } else if (state.active) {
    const artifactCount = Number(state.active.artifact_count || 0) || countUniqueMessageAttachments(messages);
    const changeCount = Number(state.active.change_count || 0);
    if (artifactCount > 0 || changeCount > 0) {
      rows.push(renderArtifactSummaryLinks(artifactCount, changeCount));
    }
  }
  conversation.replaceChildren(...rows);
  elements.viewport.scrollTop = elements.viewport.scrollHeight;
}

function updateComposer() {
  const currentStream = activeStreamForCurrent();
  const streaming = Boolean(currentStream);
  const loading = state.loading;
  const uploading = state.pendingFiles.some((item) => item.uploading);
  const hasReadyFiles = state.pendingFiles.some((item) => !item.uploading && item.id);
  const hasInput = Boolean(elements.prompt.value.trim() || hasReadyFiles);
  const stopCompact = elements["stop-stream"];
  const hint = elements["keyboard-hint"];

  elements.prompt.readOnly = loading;
  if (streaming) {
    if (hasInput || uploading) {
      if (stopCompact) {
        stopCompact.hidden = false;
        stopCompact.disabled = false;
      }
      elements.send.type = "submit";
      elements.send.classList.remove("stop-btn");
      elements.send.classList.add("steer-btn");
      elements.send.disabled = loading || uploading || !hasInput || Boolean(currentStream.steeringSubmitting);
      elements.send.textContent = uploading ? "上传中" : "引导发送";
      elements.send.title = "排队发送引导消息，当前步骤完成后立即注入";
      if (hint) hint.innerHTML = '<kbd>Enter</kbd> 引导发送 <span aria-hidden="true">·</span> <kbd>Shift</kbd> + <kbd>Enter</kbd> 换行';
    } else {
      if (stopCompact) stopCompact.hidden = true;
      elements.send.type = "button";
      elements.send.disabled = false;
      elements.send.classList.remove("steer-btn");
      elements.send.classList.add("stop-btn");
      elements.send.textContent = "■ 停止";
      elements.send.title = "停止当前回复生成";
      if (hint) hint.textContent = "运行中输入内容可实时插话引导 · 点击停止可中断";
    }
  } else {
    if (stopCompact) stopCompact.hidden = true;
    elements.send.type = "submit";
    elements.send.classList.remove("stop-btn", "steer-btn");
    elements.send.disabled = loading || uploading || !selectedModel() || !hasInput;
    elements.send.textContent = uploading ? "上传中" : "发送";
    elements.send.title = "";
    if (hint) hint.innerHTML = '<kbd>Enter</kbd> 发送 <span aria-hidden="true">·</span> <kbd>Shift</kbd> + <kbd>Enter</kbd> 换行';
  }
  elements["new-chat"].disabled = false;
  if (elements["attach-file"]) elements["attach-file"].disabled = loading;
  elements["open-add-model"].disabled = !modelState.ready;
  for (const button of elements["model-options"].querySelectorAll(".delete-model")) {
    button.disabled = activeStreams.size > 0;
  }
}

function newChat() {
  state.selectionSeq += 1;
  state.loading = false;
  state.active = null;
  setContextPopover(false);
  void refreshContextUsage();
  elements.prompt.value = "";
  rememberSession();
  switchRightWorkspaceSession(null);
  setSidebar(false);
  showError();
  syncExecutionFromSession(null);
  renderHistory();
  renderConversation();
  renderSteerQueue();
  updateComposer();
  elements.prompt.focus();
}

async function selectSession(id, focus = true) {
  const current = ++state.selectionSeq;
  setContextPopover(false);
  setSidebar(false);
  showError();

  const liveStream = activeStreamFor(id);
  if (liveStream) {
    state.loading = false;
    if (state.active?.id !== id) elements.prompt.value = "";
    state.active = liveStream.optimisticSession;
    syncExecutionFromSession(state.active);
    rememberSession(id);
    switchRightWorkspaceSession(id);
    renderHistory();
    renderConversation();
    renderSteerQueue();
    updateComposer();
    void refreshContextUsage();
    if (focus) elements.prompt.focus();
    return;
  }

  state.loading = true;
  renderSteerQueue();
  void refreshContextUsage();
  updateComposer();
  try {
    const session = await request(sessionPath(id));
    if (current !== state.selectionSeq) return;
    if (state.active?.id !== id) elements.prompt.value = "";
    state.active = session;
    syncExecutionFromSession(session);
    rememberSession(id);
    switchRightWorkspaceSession(id);
    renderHistory();
    renderConversation();
    renderSteerQueue();
  } catch (error) {
    if (current !== state.selectionSeq) return;
    if (!state.active && error.status === 404) rememberSession();
    showError(error.status ? error.message : "暂时无法加载会话，请重试。");
  } finally {
    if (current === state.selectionSeq) {
      state.loading = false;
      void refreshContextUsage();
      updateComposer();
      if (focus) elements.prompt.focus();
    }
  }
}

// ── 主对话 SSE 发送与事件处理 ──────────────────────────────────────────────

async function submitSteerMessage(
  stream,
  { rawPrompt, quoteText, content, fileIds, sentAttachments, activeModel },
) {
  const targetSessionId = stream.id;
  setPickerPanel();
  setContextPopover(false);
  hideSelectionToolbar();
  setMainQuote("");
  state.pendingFiles = [];
  renderPendingFiles();
  elements.prompt.value = "";
  stream.steeringSubmitting = true;
  showError();
  updateComposer();

  try {
    const res = await request(`${sessionPath(targetSessionId)}/steer`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message: content,
        file_ids: fileIds,
      }),
    });
    if (res?.queued) {
      if (res.steer_id && !stream.consumedSteerIds.has(res.steer_id)) {
        stream.queuedSteers.push({
          steer_id: res.steer_id,
          message: res.message || content,
          rawPrompt,
          quoteText,
          attachments: Array.isArray(res.attachments) && res.attachments.length ? res.attachments : sentAttachments,
          cancelling: false,
        });
      }
      if (state.active?.id === targetSessionId) renderSteerQueue();
      return;
    }

    // 竞态窗口：上一轮恰好已结束（queued: false），等待当前流彻底收尾后自动降级为普通流式消息发送
    await Promise.race([
      stream.donePromise,
      new Promise((resolve) => setTimeout(resolve, 1500)),
    ]);
    await startMainStream({
      content,
      rawPrompt,
      quoteText,
      fileIds,
      sentAttachments,
      activeModel,
      targetSessionId,
    });
  } catch (error) {
    if (error.status === 404 && !activeStreams.has(targetSessionId)) {
      await startMainStream({
        content,
        rawPrompt,
        quoteText,
        fileIds,
        sentAttachments,
        activeModel,
        targetSessionId,
      });
      return;
    }
    if (state.active?.id === targetSessionId) {
      if (!elements.prompt.value.trim()) elements.prompt.value = rawPrompt;
      if (quoteText && !state.quote) setMainQuote(quoteText);
      if (sentAttachments.length) {
        const existingIds = new Set(state.pendingFiles.map((f) => f.id).filter(Boolean));
        const toRestore = sentAttachments.filter((att) => !att.id || !existingIds.has(att.id));
        if (toRestore.length) {
          state.pendingFiles = [...toRestore, ...state.pendingFiles];
          renderPendingFiles();
        }
      }
      showError(error.message || "发送引导消息失败，请重试。");
    }
  } finally {
    stream.steeringSubmitting = false;
    if (state.active?.id === targetSessionId) renderSteerQueue();
    updateComposer();
  }
}

async function sendMessage(event) {
  event.preventDefault();
  const rawPrompt = elements.prompt.value.trim();
  const quoteText = (state.quote || "").trim();
  const activeModel = selectedModel();
  const readyAttachments = state.pendingFiles.filter((item) => !item.uploading && item.id);
  const hasUploading = state.pendingFiles.some((item) => item.uploading);

  if (/^\/btw(?:\s+|$)/i.test(rawPrompt)) {
    const btwQuestion = rawPrompt.replace(/^\/btw\s*/i, "").trim();
    elements.prompt.value = "";
    if (quoteText) {
      setSideQuote(quoteText);
      setMainQuote("");
    }
    switchRightTab("side:active");
    setSidePanel(true);
    updateComposer();
    if (btwQuestion) {
      elements["side-prompt"].value = btwQuestion;
      updateSideComposer();
      elements["side-form"].requestSubmit();
    }
    return;
  }

  const currentStream = activeStreamForCurrent();
  if (currentStream) {
    if (!rawPrompt && !readyAttachments.length) {
      cancelSessionStream();
      return;
    }
    if (hasUploading || state.loading || currentStream.steeringSubmitting) return;
    const effectivePrompt = rawPrompt || "请查看并分析我补充上传的附件。";
    const content = quoteText
      ? `${quoteText.split(/\r?\n/).map((line) => `> ${line}`).join("\n")}\n\n${effectivePrompt}`
      : effectivePrompt;
    const fileIds = readyAttachments.map((item) => item.id);
    const sentAttachments = readyAttachments.map((item) => ({ ...item }));
    await submitSteerMessage(currentStream, {
      rawPrompt,
      quoteText,
      content,
      fileIds,
      sentAttachments,
      activeModel,
    });
    return;
  }

  if ((!rawPrompt && !readyAttachments.length) || hasUploading || !activeModel || state.loading) return;

  setPickerPanel();
  setContextPopover(false);
  hideSelectionToolbar();

  const effectivePrompt = rawPrompt || "请查看并分析我上传的附件。";
  const content = quoteText
    ? `${quoteText.split(/\r?\n/).map((line) => `> ${line}`).join("\n")}\n\n${effectivePrompt}`
    : effectivePrompt;
  const fileIds = readyAttachments.map((item) => item.id);
  const sentAttachments = readyAttachments.map((item) => ({ ...item }));

  setMainQuote("");
  state.pendingFiles = [];
  renderPendingFiles();
  elements.prompt.value = "";

  await startMainStream({
    content,
    rawPrompt,
    quoteText,
    fileIds,
    sentAttachments,
    activeModel,
  });
}

async function startMainStream({
  content,
  rawPrompt,
  quoteText,
  fileIds,
  sentAttachments,
  activeModel,
  targetSessionId = "",
}) {
  if (!activeModel) return;
  const previous = state.active;
  const id = targetSessionId || previous?.id || generateClientId("sess");
  if (activeStreams.has(id)) return;
  const baseSession = previous?.id === id ? previous : null;
  const messages = baseSession?.messages || [];
  const optimisticSession = {
    id,
    title: baseSession?.title || Array.from(rawPrompt || sentAttachments[0]?.filename || "新对话").slice(0, 40).join(""),
    execution_target: executionState.target,
    command_mode: executionState.mode,
    allowed_command_prefixes: [...executionState.allowedPrefixes],
    messages: [...messages, { role: "user", content, attachments: sentAttachments }],
  };
  let doneResolve = () => {};
  const donePromise = new Promise((resolve) => {
    doneResolve = resolve;
  });
  const stream = {
    id,
    modelLabel: `${activeModel.provider}/${activeModel.model}`,
    controller: new AbortController(),
    aborted: false,
    streamText: "",
    streamTools: [],
    pendingApprovals: [],
    approvalTimer: null,
    liveCommands: [],
    commandTimer: null,
    queuedSteers: [],
    consumedSteerIds: new Set(),
    steeringSubmitting: false,
    donePromise,
    doneResolve,
    statusText: "正在连接模型…",
    statusPhase: "thinking",
    statusStartedAt: Date.now(),
    statusTimer: null,
    streamReasoning: "",
    streamReasoningStartedAt: 0,
    streamReasoningElapsedMs: 0,
    streamReasoningOpen: true,
    streamReasoningUserToggled: false,
    streamReasoningTimer: null,
    previousSession: baseSession,
    optimisticSession,
  };
  activeStreams.set(id, stream);
  startStatusTimer(stream);
  storeSummary(optimisticSession);
  const createdNewActive = !state.active || state.active.id !== id;
  if (!state.active || state.active.id === id || !targetSessionId) {
    state.active = optimisticSession;
    rememberSession(id);
    if (createdNewActive) {
      switchRightWorkspaceSession(id);
    }
  }
  showError();
  renderHistory();
  renderConversation();
  renderSteerQueue();
  updateComposer();

  let streamCycle = 0;
  let streamError = null;
  let finished = false;
  try {
    await consumeSSE(
      `${sessionPath(id)}/messages/stream`,
      {
        content,
        file_ids: fileIds,
        provider: activeModel.provider,
        model: activeModel.model,
        enable_thinking: state.thinkingEnabled,
        execution_target: executionState.target,
        command_mode: executionState.mode,
      },
      {
        status(data) {
          if (typeof data?.message === "string" && data.message.trim()) {
            stream.statusText = data.message.trim();
            stream.statusPhase = data.phase || "thinking";
            stream.statusStartedAt = Date.now();
            if (state.active?.id === id) renderConversation();
          }
        },
        steer_consumed(data) {
          const sid = data?.steer_id || "";
          if (sid) {
            stream.consumedSteerIds.add(sid);
            stream.queuedSteers = stream.queuedSteers.filter((q) => q.steer_id !== sid);
          }
          if (stream.streamTools.length) {
            stream.optimisticSession.messages.push(...stream.streamTools);
            stream.streamTools = [];
            stream.liveCommands = [];
            stream.pendingApprovals = [];
          }
          if (stream.streamText || stream.streamReasoning) {
            stream.optimisticSession.messages.push({
              role: "assistant",
              content: stream.streamText || "",
              reasoning: stream.streamReasoning || "",
              model_name: stream.modelLabel,
            });
            stream.streamText = "";
            resetStreamReasoning(stream);
          }
          stream.optimisticSession.messages.push({
            role: "user",
            content: data?.message || "",
            attachments: Array.isArray(data?.attachments) ? data.attachments : [],
          });
          stream.statusText = "已收到你的实时引导，正在调整方向继续思考…";
          stream.statusPhase = "thinking";
          stream.statusStartedAt = Date.now();
          if (state.active?.id === id) {
            renderSteerQueue();
            renderConversation();
          }
        },
        reasoning(data) {
          if (typeof data?.cycle === "number" && data.cycle !== streamCycle) {
            streamCycle = data.cycle;
            stream.streamText = "";
            resetStreamReasoning(stream);
          }
          if (typeof data?.content === "string" && data.content) {
            if (!stream.streamReasoningStartedAt) {
              stream.streamReasoningStartedAt = Date.now();
              if (!stream.streamReasoningUserToggled) stream.streamReasoningOpen = true;
              startReasoningTimer(stream, elements.conversation);
            }
            stream.streamReasoning += data.content;
            if (state.active?.id === id) renderConversation();
          }
        },
        delta(data) {
          if (typeof data?.cycle === "number" && data.cycle !== streamCycle) {
            streamCycle = data.cycle;
            stream.streamText = "";
            resetStreamReasoning(stream);
          }
          if (typeof data?.content === "string" && data.content) {
            if (stream.streamReasoning && !stream.streamText) {
              if (stream.streamReasoningStartedAt) {
                stream.streamReasoningElapsedMs = Date.now() - stream.streamReasoningStartedAt;
              }
              stopReasoningTimer(stream);
              if (!stream.streamReasoningUserToggled) stream.streamReasoningOpen = false;
            }
            stream.streamText += data.content;
            if (state.active?.id === id) renderConversation();
          }
        },
        approval_required(data) {
          if (!data?.approval_id) return;
          stream.pendingApprovals.push({
            ...data,
            resolved: false,
            submitting: false,
            resultLabel: "",
          });
          startApprovalTimer(stream);
          if (state.active?.id === id) renderConversation();
        },
        approval_resolved(data) {
          const item = stream.pendingApprovals.find((a) => a.approval_id === data?.approval_id);
          if (item) {
            item.resolved = true;
            item.submitting = false;
            item.approved = Boolean(data?.approved);
            item.action = data?.action || "";
            item.resultLabel = formatApprovalResolution(data || {});
          }
          if (data?.command_mode) {
            executionState.mode = data.command_mode;
            if (stream.optimisticSession) stream.optimisticSession.command_mode = data.command_mode;
          }
          if (Array.isArray(data?.allowed_command_prefixes)) {
            executionState.allowedPrefixes = data.allowed_command_prefixes;
            if (stream.optimisticSession) {
              stream.optimisticSession.allowed_command_prefixes = data.allowed_command_prefixes;
            }
          }
          renderExecutionTrigger();
          if (state.openPanel === "execution") renderExecutionPanel();
          if (!stream.pendingApprovals.some((a) => !a.resolved)) stopApprovalTimer(stream);
          if (state.active?.id === id) renderConversation();
        },
        tool_output(data) {
          if (!data?.request_id) return;
          const phase = data.phase || "chunk";
          let item = stream.liveCommands.find((c) => c.request_id === data.request_id);
          if (phase === "start" || !item) {
            if (!item) {
              item = {
                request_id: data.request_id,
                command: data.command || "",
                cwd: data.cwd || "",
                target: data.target || executionState.target,
                shell: data.shell || "auto",
                chunks: [],
                status: "running",
                exit_code: null,
                startedAt: Date.now(),
                duration_ms: 0,
                open: true,
                cancelling: false,
              };
              stream.liveCommands.push(item);
            }
            startCommandTimer(stream);
          }
          if (phase === "chunk" && typeof data.chunk === "string" && data.chunk) {
            item.chunks.push({ stream: data.stream || "stdout", text: data.chunk });
            if (item.chunks.length > 400) {
              const merged = item.chunks.map((c) => c.text).join("");
              item.chunks = [{ stream: "stdout", text: merged.slice(-24000) }];
            }
          } else if (phase === "end") {
            item.cancelling = false;
            item.exit_code = typeof data.exit_code === "number" ? data.exit_code : null;
            item.duration_ms = Number(data.duration_ms || Math.max(0, Date.now() - item.startedAt));
            if (data.terminated_by_user) item.status = "cancelled";
            else if (data.timed_out) item.status = "timeout";
            else if (data.error || (typeof data.exit_code === "number" && data.exit_code !== 0)) item.status = "error";
            else item.status = "done";
            if (!stream.liveCommands.some((c) => c.status === "running")) stopCommandTimer(stream);
          }
          if (state.active?.id === id) renderConversation();
        },
        tool(data) {
          stream.streamTools.push({
            role: "tool",
            tool_name: data?.tool_name || "工具",
            content: formatStreamToolContent(data || {}),
          });
          stream.streamText = "";
          resetStreamReasoning(stream);
          if (state.active?.id === id) renderConversation();
        },
        done(session) {
          stopStreamTimers(stream);
          stream.queuedSteers = [];
          activeStreams.delete(id);
          storeSummary(session);
          finished = true;
          if (state.active?.id === id) {
            state.active = session;
            syncExecutionFromSession(session);
            rightTabsState.artifactsData = null;
            rememberSession(id);
            if (sideState.open && (rightTabsState.activeTabId === "view:overview" || rightTabsState.activeTabId === "view:changes")) {
              void loadSessionArtifacts(true);
            } else {
              renderOverviewView();
              renderChangesView();
              renderRightTabs();
            }
          }
        },
        error(data) {
          const err = new Error(data?.error || "本轮处理未完成，请重试。");
          err.status = data?.status || 502;
          streamError = err;
        },
      },
      {
        signal: stream.controller.signal,
        getHeaders: authHeaders,
        onUnauthorized: handleUnauthorized,
      },
    );
    if (streamError) throw streamError;
    if (!finished) {
      const err = new Error("流式响应提前中断。");
      err.status = 0;
      throw err;
    }
  } catch (error) {
    stopStreamTimers(stream);
    activeStreams.delete(id);
    const isCurrent = state.active?.id === id;
    const isAbort = stream.aborted || error?.name === "AbortError";

    if (isAbort) {
      const hasPartial = Boolean(
        stream.streamText || stream.streamReasoning || stream.streamTools.length || stream.consumedSteerIds.size > 0,
      );
      if (hasPartial) {
        const extraMsgs = [];
        if (stream.streamTools.length) extraMsgs.push(...stream.streamTools);
        if (stream.streamText || stream.streamReasoning || stream.consumedSteerIds.size === 0) {
          extraMsgs.push({
            role: "assistant",
            content: stream.streamText ? `${stream.streamText}\n\n（已停止生成）` : "（已停止生成）",
            reasoning: stream.streamReasoning || "",
            model_name: stream.modelLabel,
          });
        }
        const partialSession = {
          ...optimisticSession,
          messages: [...optimisticSession.messages, ...extraMsgs],
        };
        storeSummary(partialSession);
        if (isCurrent) state.active = partialSession;
      } else {
        if (!baseSession) {
          state.sessions = state.sessions.filter((s) => s.id !== id);
        }
        if (isCurrent) {
          state.active = baseSession;
          rememberSession(baseSession?.id || "");
          if (!elements.prompt.value.trim()) elements.prompt.value = rawPrompt;
          if (quoteText && !state.quote) setMainQuote(quoteText);
          if (sentAttachments.length && !state.pendingFiles.length) {
            state.pendingFiles = [...sentAttachments];
            renderPendingFiles();
          }
        }
      }
      if (isCurrent) showError();
    } else {
      if (isCurrent) {
        state.active = baseSession;
        showError(error.status ? error.message : "连接中断，正在检查消息是否已保存…");
      }
      let saved = false;
      if (!error.status || error.status === 502) {
        const session = await request(sessionPath(id)).catch(() => null);
        const newMessages = session?.messages.slice(messages.length) || [];
        saved = newMessages.some((message) => message.role === "user" && message.content === content);
        if (saved) {
          storeSummary(session);
          if (state.active?.id === id || (isCurrent && state.active === baseSession)) {
            state.active = session;
            rememberSession(id);
            if (!error.status) showError("连接中断，已重新加载会话。");
          }
        }
      }
      if (!saved) {
        if (!baseSession) {
          state.sessions = state.sessions.filter((s) => s.id !== id);
        }
        if (isCurrent) {
          if (!elements.prompt.value.trim()) elements.prompt.value = rawPrompt;
          if (quoteText) setMainQuote(quoteText);
          if (sentAttachments.length) {
            state.pendingFiles = [...sentAttachments, ...state.pendingFiles];
            renderPendingFiles();
          }
          if (!error.status) showError("连接中断，请确认本地服务正在运行后重试。");
        }
      }
    }
  } finally {
    stopStreamTimers(stream);
    stream.queuedSteers = [];
    activeStreams.delete(id);
    stream.doneResolve();
    renderHistory();
    if (state.active?.id === id || !state.active) {
      void refreshContextUsage(true);
      renderConversation();
      renderSteerQueue();
      updateComposer();
      if (elements.sidebar.dataset.open !== "true") elements.prompt.focus();
    } else {
      renderSteerQueue();
      updateComposer();
    }
  }
}

// ── 跨模块动作注册与全局初始化 ─────────────────────────────────────────────

Object.assign(actions, {
  renderConversation,
  renderSteerQueue,
  renderHistory,
  updateComposer,
  refreshContextUsage,
  setContextPopover,
  loadStatus,
  loadHistory,
  abortAllMainStreams,
  clearUserFileUiState,
  renderModelPicker,
  setPickerPanel,
  renderExecutionPanel,
  refreshExecutionCapabilities,
  renderRightTabs,
  setSidePanel,
  syncSideSession,
  renderSideConversation,
  updateSideComposer,
  cancelSideStream,
  hideSelectionToolbar,
  showSelectionToolbarAt,
  updateSelectionToolbar,
});

function bindGlobalEvents() {
  elements.composer.addEventListener("submit", sendMessage);
  elements["stop-stream"]?.addEventListener("click", () => {
    cancelSessionStream();
  });
  elements.send.addEventListener("click", (event) => {
    if (isCurrentSessionStreaming() && elements.send.classList.contains("stop-btn")) {
      event.preventDefault();
      cancelSessionStream();
    }
  });
  elements.prompt.addEventListener("input", updateComposer);
  elements.prompt.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      if (isCurrentSessionStreaming()) {
        const hasInput = Boolean(
          elements.prompt.value.trim() || state.pendingFiles.some((item) => !item.uploading && item.id),
        );
        if (hasInput && !elements.send.disabled) elements.composer.requestSubmit();
      } else if (!elements.send.disabled) {
        elements.composer.requestSubmit();
      }
    }
  });

  document.addEventListener("pointerdown", (event) => {
    const inModelPicker = elements["model-picker"]?.contains(event.target);
    const inExecControl = elements["execution-control"]?.contains(event.target);
    if (state.openPanel && !inModelPicker && !inExecControl) setPickerPanel();
    if (!elements["context-usage"].contains(event.target)) setContextPopover(false);
    const inPreview = elements["preview-body"] && elements["preview-body"].contains(event.target);
    const inChanges = elements["changes-body"] && elements["changes-body"].contains(event.target);
    if (!elements["selection-toolbar"].contains(event.target) && !elements.conversation.contains(event.target) && !inPreview && !inChanges) {
      hideSelectionToolbar();
    }
  });

  elements["context-trigger"].addEventListener("click", () => {
    const open = elements["context-popover"].hidden;
    if (open) setPickerPanel();
    setContextPopover(open);
    if (open && contextUsage.failed) void refreshContextUsage(true);
  });

  elements["new-chat"].addEventListener("click", newChat);
  elements["open-sidebar"].addEventListener("click", () => setSidebar(true));
  elements["close-sidebar"].addEventListener("click", () => setSidebar(false, true));
  elements.backdrop.addEventListener("click", () => setSidebar(false, true));

  document.addEventListener("keydown", (event) => {
    const mod = event.ctrlKey || event.metaKey;
    if (mod && !event.shiftKey && !event.altKey) {
      const key = event.key.toLowerCase();
      if (key === "l") {
        const sel = state.activeSelectionText || getConversationSelection()?.text || "";
        if (sel) {
          event.preventDefault();
          triggerQuoteFromSelection(sel);
        }
        return;
      }
      if (key === "e") {
        event.preventDefault();
        triggerSideFromSelection();
        return;
      }
    }
    if (event.key !== "Escape") return;
    if (!elements["selection-toolbar"].hidden) hideSelectionToolbar();
    if (!elements["context-popover"].hidden) setContextPopover(false, true);
    if (elements.sidebar.dataset.open === "true") setSidebar(false, true);
  });
  mobile.addEventListener("change", () => setSidebar(false));
}

// ── 启动入口 ───────────────────────────────────────────────────────────────

bindGlobalEvents();
bindModelEvents();
bindCustomizationsEvents();
bindWorkspaceEvents();
bindSideChatEvents();
bindAuthEvents();
bindExecutionEvents();

let availableId = "";
try {
  availableId = decodeURIComponent(window.location.hash.slice(1));
} catch {
  rememberSession();
}
renderThinkingToggle();
renderExecutionTrigger();
renderModelPicker();
loadStatus().then(() => {
  if (!authState.required || authState.user) {
    if (availableId) selectSession(availableId, false);
    loadHistory();
  }
});
