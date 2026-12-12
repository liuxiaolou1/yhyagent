/** 既有记录和当前流分开渲染，避免每个增量都重建整个历史。 */
import { activeStreams, elements, state } from "./state.js";
import { buildReasoningBox, node, renderReply, toolDetails } from "./utils.js";
import { buildApprovalCard, buildLiveStatusRow, buildLiveTerminalCard } from "./execution.js";
import { countUniqueMessageAttachments, renderArtifactSummaryLinks, renderAttachmentsList } from "./workspace.js";

function assistantMessage(
  content,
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
  const reply = renderReply(content || "");
  if (hasReasoning) {
    reply.prepend(buildReasoningBox(reasoning, reasoningOptions || { streaming: false, open: false }));
  }
  if (Array.isArray(attachments) && attachments.length) {
    reply.append(renderAttachmentsList(attachments));
  }
  if (modelName) {
    reply.append(node("div", "reply-model", `模型：${modelName}`));
  }
  message.append(mark, reply);
  return message;
}

function historyRows(messages) {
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
          message.model_name || "",
          message.attachments || [],
          message.reasoning || "",
        ),
      );
    }
  }
  if (tools.length) rows.push(toolDetails(tools));

  return rows;
}

function liveRows(currentStream, messages) {
  const rows = [];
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
  return rows;
}

const { viewport, conversation } = elements;
const jump = elements["jump-latest"];
const current = node("div", "current-turn");
let renderedMessages;
let renderedCount = 0;
let sessionId;

function nearBottom() {
  return viewport.scrollHeight - viewport.scrollTop - viewport.clientHeight < 48;
}

function refreshJump() {
  jump.hidden = conversation.hidden || nearBottom();
}

function scrollToLatest() {
  viewport.scrollTop = viewport.scrollHeight;
  refreshJump();
}

export function bindConversation() {
  viewport.addEventListener("scroll", refreshJump, { passive: true });
  jump.addEventListener("click", scrollToLatest);
  new ResizeObserver(refreshJump).observe(viewport);
}

export function renderConversation() {
  const messages = state.active?.messages || [];
  const stream = activeStreams.get(state.active?.id);
  const follow = sessionId !== state.active?.id || nearBottom();
  const previousTop = viewport.scrollTop;
  sessionId = state.active?.id;
  elements.welcome.hidden = messages.length > 0;
  conversation.hidden = !elements.welcome.hidden;
  elements["chat-title"].textContent = state.active?.title || "新对话";
  if (!stream || renderedMessages !== messages || renderedCount !== messages.length) {
    conversation.replaceChildren(...historyRows(messages), current);
    renderedMessages = messages;
    renderedCount = messages.length;
  }
  current.replaceChildren(...liveRows(stream, messages));
  viewport.scrollTop = follow ? viewport.scrollHeight : previousTop;
  refreshJump();
}
