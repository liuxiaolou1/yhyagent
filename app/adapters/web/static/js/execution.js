/**
 * 会话级执行环境（云端 Docker 沙箱 / 本地 Runner）、权限模式选择器、
 * 内联审批卡片、实时流式终端输出与实时阶段状态条。
 */

import { request } from "./auth.js";
import { actions, activeStreams, elements, executionState, showError, state } from "./state.js";
import { copyTextWithFallback, formatThinkingDuration, icon, node, sessionPath } from "./utils.js";

export const EXECUTION_MODE_META = {
  request_review: {
    icon: "ShieldCheck",
    shortName: "逐次确认",
    title: "Request Review",
    badge: "默认",
    desc: "每条命令执行前都需要人工审批。",
  },
  auto: {
    icon: "Zap",
    shortName: "自动",
    title: "Auto",
    badge: "",
    desc: "云端 Docker 沙箱自动执行；本地仅放行安全只读命令。",
  },
  turbo: {
    icon: "ShieldAlert",
    shortName: "免审批",
    title: "Turbo",
    badge: "",
    desc: "本会话免审批直接执行命令（保留灾难拦截与密钥脱敏）。",
  },
};

export function syncExecutionFromSession(session) {
  executionState.target = session?.execution_target === "local" ? "local" : "cloud";
  const rawMode = session?.command_mode;
  executionState.mode = ["request_review", "auto", "turbo"].includes(rawMode) ? rawMode : "request_review";
  executionState.allowedPrefixes = Array.isArray(session?.allowed_command_prefixes)
    ? [...session.allowed_command_prefixes]
    : [];
  renderExecutionTrigger();
  if (state.openPanel === "execution") renderExecutionPanel();
}

export function renderExecutionTrigger() {
  const trigger = elements["execution-trigger"];
  const iconEl = elements["execution-trigger-icon"];
  const labelEl = elements["execution-trigger-label"];
  if (!trigger || !iconEl || !labelEl) return;
  const meta = EXECUTION_MODE_META[executionState.mode] || EXECUTION_MODE_META.request_review;
  const isLocal = executionState.target === "local";
  iconEl.querySelector("use").setAttribute("href", isLocal ? "#icon-Monitor" : "#icon-Cloud");
  labelEl.textContent = meta.shortName;
  trigger.dataset.mode = executionState.mode;
  trigger.dataset.target = executionState.target;
  const targetLabel = isLocal ? "本地环境" : "云端沙箱";
  trigger.title = `当前会话：${targetLabel} · ${meta.title}`;
  trigger.setAttribute("aria-label", `本会话环境与权限，当前：${targetLabel}，${meta.title}`);
}

export async function persistExecutionSettings(patch) {
  if (patch.execution_target) executionState.target = patch.execution_target;
  if (patch.command_mode) executionState.mode = patch.command_mode;
  if (patch.clear_prefixes) executionState.allowedPrefixes = [];
  if (state.active) {
    state.active.execution_target = executionState.target;
    state.active.command_mode = executionState.mode;
    state.active.allowed_command_prefixes = [...executionState.allowedPrefixes];
  }
  renderExecutionTrigger();
  renderExecutionPanel();

  if (state.active?.id) {
    try {
      const updated = await request(`${sessionPath(state.active.id)}/execution`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      if (state.active?.id === updated.id) {
        state.active.execution_target = updated.execution_target;
        state.active.command_mode = updated.command_mode;
        state.active.allowed_command_prefixes = updated.allowed_command_prefixes || [];
        syncExecutionFromSession(state.active);
      }
    } catch (error) {
      showError(error.message || "保存会话权限设置失败。");
    }
  }
}

export async function refreshExecutionCapabilities() {
  if (executionState.loadingStatus) return;
  executionState.loadingStatus = true;
  if (elements["execution-refresh"]) elements["execution-refresh"].disabled = true;
  try {
    const res = await request("/api/runner/status");
    if (res?.shell_capabilities) {
      executionState.capabilities = res.shell_capabilities;
    }
    renderExecutionTrigger();
    if (state.openPanel === "execution") renderExecutionPanel();
  } catch {
    // 忽略瞬时刷新失败
  } finally {
    executionState.loadingStatus = false;
    if (elements["execution-refresh"]) elements["execution-refresh"].disabled = false;
  }
}

export function renderExecutionPanel() {
  const targetWrap = elements["execution-target-options"];
  const modeWrap = elements["execution-mode-options"];
  if (!targetWrap || !modeWrap) return;

  const caps = executionState.capabilities || {};
  const targets = caps.targets || {};
  const cloudInfo = targets.cloud || { available: true, sandbox_available: false, label: "云环境 (Docker 沙箱)", reason: "" };
  const localInfo = targets.local || { available: true, connected: false, label: "本地环境", reason: "" };

  const targetChoices = [
    {
      id: "cloud",
      icon: "Cloud",
      title: cloudInfo.label || "云环境 (Docker 沙箱)",
      subtitle: cloudInfo.sandbox_available
        ? "服务器隔离容器执行，默认断网，不触碰宿主机"
        : cloudInfo.reason || "等待检测云端沙箱状态…",
      disabled: caps.enabled === false || cloudInfo.available === false,
      active: executionState.target === "cloud",
    },
    {
      id: "local",
      icon: "Monitor",
      title: "本地环境",
      subtitle: localInfo.connected
        ? `已连接 · ${localInfo.hostname || "本机"}${localInfo.default_shell ? ` · ${localInfo.default_shell}` : ""} · ${localInfo.allowed_root || ""}`
        : localInfo.reason || "未连接本地 Runner，请先生成连接命令",
      disabled: caps.enabled === false || !localInfo.connected,
      active: executionState.target === "local",
    },
  ];

  targetWrap.replaceChildren(
    ...targetChoices.map((choice) => {
      const btn = node("button", `exec-option${choice.active ? " active" : ""}`);
      btn.type = "button";
      btn.disabled = Boolean(choice.disabled);
      btn.setAttribute("aria-pressed", String(choice.active));
      btn.append(icon(choice.icon));
      const body = node("span", "exec-option-body");
      body.append(
        node("span", "exec-option-title", choice.title),
        node("span", "exec-option-desc", choice.subtitle),
      );
      btn.append(body);
      if (choice.active) btn.append(node("span", "exec-check", "✓"));
      btn.addEventListener("click", () => {
        if (choice.disabled) return;
        const nextModes = (caps.modes_by_target || {})[choice.id] || {};
        let nextMode = executionState.mode;
        if (nextModes[nextMode] && nextModes[nextMode].available === false) {
          nextMode = "request_review";
        }
        void persistExecutionSettings({ execution_target: choice.id, command_mode: nextMode });
      });
      return btn;
    }),
  );

  if (elements["runner-disconnect-btn"]) {
    elements["runner-disconnect-btn"].hidden = !localInfo.connected;
  }
  if (elements["runner-pair-box"]) {
    elements["runner-pair-box"].hidden = !executionState.pairData;
    if (executionState.pairData && elements["runner-pair-code"]) {
      const isWin = /win/i.test(navigator.platform || navigator.userAgent || "");
      elements["runner-pair-code"].textContent = isWin
        ? executionState.pairData.command_windows
        : executionState.pairData.command_unix;
    }
  }

  const modesMap = (caps.modes_by_target || {})[executionState.target] || {};
  const modeIds = ["request_review", "auto", "turbo"];
  modeWrap.replaceChildren(
    ...modeIds.map((modeId) => {
      const meta = EXECUTION_MODE_META[modeId];
      const info = modesMap[modeId] || { available: true, reason: "" };
      const active = executionState.mode === modeId;
      const disabled = caps.enabled === false || info.available === false;
      const btn = node("button", `exec-option${active ? " active" : ""}${modeId === "turbo" ? " turbo-opt" : ""}`);
      btn.type = "button";
      btn.disabled = disabled;
      btn.setAttribute("aria-pressed", String(active));
      btn.append(icon(meta.icon));
      const body = node("span", "exec-option-body");
      const titleRow = node("span", "exec-option-title-row");
      titleRow.append(node("span", "exec-option-title", meta.shortName + " · " + meta.title));
      if (meta.badge) titleRow.append(node("span", "exec-default-badge", meta.badge));
      body.append(titleRow, node("span", "exec-option-desc", info.reason && !disabled ? info.reason : meta.desc));
      btn.append(body);
      if (active) btn.append(node("span", "exec-check", "✓"));
      btn.addEventListener("click", () => {
        if (disabled) return;
        void persistExecutionSettings({ command_mode: modeId });
      });
      return btn;
    }),
  );

  if (elements["execution-prefixes-row"]) {
    const prefixes = executionState.allowedPrefixes || [];
    elements["execution-prefixes-row"].hidden = prefixes.length === 0;
    if (prefixes.length && elements["execution-prefixes-label"]) {
      elements["execution-prefixes-label"].textContent = `已信任前缀：${prefixes.join(", ")}`;
    }
  }

  const noticeParts = [];
  if (executionState.target === "cloud" && modesMap.auto && modesMap.auto.available === false && modesMap.auto.reason) {
    noticeParts.push(modesMap.auto.reason);
  } else if (executionState.target === "local" && !localInfo.connected && localInfo.reason) {
    noticeParts.push(localInfo.reason);
  } else if (caps.notice) {
    noticeParts.push(caps.notice);
  }
  const noticeText = noticeParts.join(" ").trim();
  if (elements["execution-notice"] && elements["execution-notice-text"]) {
    elements["execution-notice"].hidden = !noticeText;
    elements["execution-notice-text"].textContent = noticeText;
  }
}

export function formatApprovalResolution(data) {
  if (data.action === "approve") return "已批准（本次）";
  if (data.action === "approve_prefix") return `已批准并信任前缀 ${data.granted_prefix || ""}`.trim();
  if (data.action === "approve_and_turbo") return "已批准并切至 Turbo";
  if (data.action === "timeout") return "审批超时已自动拒绝";
  return data.approved ? "已批准" : "已拒绝";
}

export function stopApprovalTimer(stream) {
  if (stream?.approvalTimer) {
    clearInterval(stream.approvalTimer);
    stream.approvalTimer = null;
  }
}

export function startApprovalTimer(stream) {
  if (stream.approvalTimer) return;
  stream.approvalTimer = setInterval(() => {
    const hasPending = stream.pendingApprovals?.some((item) => !item.resolved);
    if (!hasPending) {
      stopApprovalTimer(stream);
      return;
    }
    if (state.active?.id === stream.id) {
      for (const el of elements.conversation.querySelectorAll("[data-approval-expires]")) {
        const exp = Date.parse(el.dataset.approvalExpires || "");
        if (Number.isFinite(exp)) {
          const remain = Math.max(0, Math.ceil((exp - Date.now()) / 1000));
          el.textContent = `剩余 ${remain}s`;
        }
      }
    }
  }, 1000);
}

async function submitApprovalDecision(appr, action) {
  if (!appr?.approval_id || appr.resolved || appr.submitting) return;
  appr.submitting = true;
  actions.renderConversation();
  try {
    await request(`/api/approvals/${encodeURIComponent(appr.approval_id)}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action }),
    });
  } catch (error) {
    appr.submitting = false;
    showError(error.message || "提交审批决定失败。");
    actions.renderConversation();
  }
}

export function buildApprovalCard(appr) {
  const card = node("section", `approval-card${appr.resolved ? " resolved" : ""}`);
  card.setAttribute("aria-label", "命令执行审批");

  const header = node("div", "approval-header");
  const isLocal = appr.target === "local";
  const envBadge = node("span", `approval-env-badge ${isLocal ? "local" : "cloud"}`, isLocal ? "💻 本地电脑" : "☁️ 云端沙箱");
  const title = node("strong", "approval-title", appr.tool_name === "run_command" ? "请求执行命令" : `请求调用 ${appr.tool_name}`);
  const rightMeta = node("span", "approval-meta");
  if (appr.resolved) {
    rightMeta.append(node("span", `approval-status-badge ${appr.approved ? "approved" : "rejected"}`, appr.resultLabel || (appr.approved ? "已批准" : "已拒绝")));
  } else {
    const exp = Date.parse(appr.expires_at || "");
    const remain = Number.isFinite(exp) ? Math.max(0, Math.ceil((exp - Date.now()) / 1000)) : Number(appr.timeout_seconds || 120);
    const timer = node("span", "approval-countdown", `剩余 ${remain}s`);
    if (appr.expires_at) timer.dataset.approvalExpires = appr.expires_at;
    rightMeta.append(timer);
  }
  header.append(envBadge, title, rightMeta);
  card.append(header);

  if (appr.command) {
    const pre = node("pre", "approval-cmd");
    pre.append(node("code", "", appr.command));
    card.append(pre);
  } else if (appr.arguments && Object.keys(appr.arguments).length) {
    const pre = node("pre", "approval-cmd");
    pre.append(node("code", "", JSON.stringify(appr.arguments, null, 2)));
    card.append(pre);
  }

  const subParts = [];
  if (appr.cwd) subParts.push(`工作目录：${appr.cwd}`);
  if (appr.reason) subParts.push(appr.reason);
  if (subParts.length) {
    card.append(node("div", "approval-sub", subParts.join(" · ")));
  }

  if (!appr.resolved) {
    const actionsEl = node("div", "approval-actions");
    const makeBtn = (label, cls, action) => {
      const btn = node("button", `approval-btn ${cls}`, appr.submitting ? "处理中…" : label);
      btn.type = "button";
      btn.disabled = Boolean(appr.submitting);
      btn.addEventListener("click", () => void submitApprovalDecision(appr, action));
      return btn;
    };
    actionsEl.append(makeBtn("允许一次", "primary", "approve"));
    if (appr.suggested_prefix) {
      actionsEl.append(makeBtn(`信任此类命令 (${appr.suggested_prefix})`, "secondary", "approve_prefix"));
    }
    actionsEl.append(makeBtn("切换 Turbo", "warning", "approve_and_turbo"));
    actionsEl.append(makeBtn("拒绝", "danger", "reject"));
    card.append(actionsEl);
  }

  return card;
}

export function stopCommandTimer(stream) {
  if (stream?.commandTimer) {
    clearInterval(stream.commandTimer);
    stream.commandTimer = null;
  }
}

export function startCommandTimer(stream) {
  if (stream.commandTimer) return;
  stream.commandTimer = setInterval(() => {
    const running = stream.liveCommands?.some((item) => item.status === "running");
    if (!running) {
      stopCommandTimer(stream);
      return;
    }
    if (state.active?.id === stream.id) {
      for (const el of elements.conversation.querySelectorAll("[data-cmd-started]")) {
        const started = Number(el.dataset.cmdStarted || 0);
        if (started > 0) {
          el.textContent = formatThinkingDuration(Date.now() - started);
        }
      }
    }
  }, 300);
}

async function cancelLiveCommand(cmdItem) {
  if (!cmdItem?.request_id || cmdItem.status !== "running" || cmdItem.cancelling) return;
  cmdItem.cancelling = true;
  actions.renderConversation();
  try {
    await request(`/api/commands/${encodeURIComponent(cmdItem.request_id)}/cancel`, {
      method: "POST",
    });
  } catch (error) {
    cmdItem.cancelling = false;
    showError(error.message || "停止命令失败。");
    actions.renderConversation();
  }
}

export function buildLiveTerminalCard(cmdItem) {
  const details = node("details", `live-terminal-card status-${cmdItem.status}`);
  details.open = Boolean(cmdItem.open);
  details.addEventListener("toggle", () => {
    cmdItem.open = details.open;
  });

  const summary = node("summary", "live-terminal-header");
  const dot = node("span", `live-terminal-dot ${cmdItem.status}`);
  dot.setAttribute("aria-hidden", "true");
  const envLabel = cmdItem.target === "local" ? "💻 本地" : "☁️ 沙箱";
  const shellSuffix = cmdItem.shell && cmdItem.shell !== "auto" ? ` · ${cmdItem.shell}` : "";
  const envBadge = node("span", `live-terminal-badge ${cmdItem.target === "local" ? "local" : "cloud"}`, `${envLabel}${shellSuffix}`);
  const cmdPreview = node("code", "live-terminal-cmd", cmdItem.command || "run_command");

  const meta = node("span", "live-terminal-meta");
  const elapsedText = cmdItem.status === "running"
    ? formatThinkingDuration(Date.now() - (cmdItem.startedAt || Date.now()))
    : formatThinkingDuration(cmdItem.duration_ms || 0);
  const timerEl = node("span", "live-terminal-time", elapsedText);
  if (cmdItem.status === "running" && cmdItem.startedAt) {
    timerEl.dataset.cmdStarted = String(cmdItem.startedAt);
  }
  meta.append(timerEl);

  if (cmdItem.status === "running") {
    const stopBtn = node("button", "live-terminal-stop", cmdItem.cancelling ? "停止中…" : "■ 停止命令");
    stopBtn.type = "button";
    stopBtn.disabled = Boolean(cmdItem.cancelling);
    stopBtn.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      void cancelLiveCommand(cmdItem);
    });
    meta.append(stopBtn);
  } else {
    const statusMap = {
      done: `exit ${cmdItem.exit_code ?? 0}`,
      cancelled: "已终止",
      timeout: "已超时",
      error: `exit ${cmdItem.exit_code ?? -1}`,
    };
    meta.append(node("span", `live-terminal-state ${cmdItem.status}`, statusMap[cmdItem.status] || cmdItem.status));
  }

  summary.append(dot, envBadge, cmdPreview, meta);
  details.append(summary);

  const pre = node("pre", "live-terminal-output");
  if (!cmdItem.chunks || cmdItem.chunks.length === 0) {
    pre.append(node("span", "live-terminal-placeholder", cmdItem.status === "running" ? "正在执行，等待输出…" : "（无输出）"));
  } else {
    for (const chunk of cmdItem.chunks) {
      pre.append(node("span", chunk.stream === "stderr" ? "term-stderr" : "term-stdout", chunk.text));
    }
  }
  details.append(pre);
  queueMicrotask(() => {
    pre.scrollTop = pre.scrollHeight;
  });
  return details;
}

export function stopStatusTimer(stream) {
  if (stream?.statusTimer) {
    clearInterval(stream.statusTimer);
    stream.statusTimer = null;
  }
}

export function startStatusTimer(stream) {
  if (stream.statusTimer) return;
  stream.statusTimer = setInterval(() => {
    if (!activeStreams.has(stream.id)) {
      stopStatusTimer(stream);
      return;
    }
    if (state.active?.id === stream.id) {
      for (const el of elements.conversation.querySelectorAll("[data-status-started]")) {
        const started = Number(el.dataset.statusStarted || 0);
        if (started > 0) {
          el.textContent = formatThinkingDuration(Date.now() - started);
        }
      }
    }
  }, 300);
}

export function buildLiveStatusRow(stream) {
  const hasPendingApproval = Boolean(stream.pendingApprovals?.some((a) => !a.resolved));
  const hasRunningCmd = Boolean(stream.liveCommands?.some((c) => c.status === "running"));

  let phase = stream.statusPhase || "thinking";
  let text = stream.statusText || "正在请求模型思考…";
  if (hasPendingApproval) {
    phase = "waiting_approval";
    text = "等待你审批上方命令后继续执行…";
  } else if (hasRunningCmd) {
    phase = "running_cmd";
    text = "命令正在执行中（可随时点击上方「停止命令」）";
  }

  const row = node("article", "message assistant");
  const mark = node("span", "agent-mark");
  mark.setAttribute("aria-hidden", "true");
  row.setAttribute("aria-label", "MyAgent");

  const box = node("div", `live-status-pill phase-${phase}`);
  box.setAttribute("role", "status");
  const dot = node("span", `live-status-dot phase-${phase}`);
  dot.setAttribute("aria-hidden", "true");
  box.append(dot, node("span", "live-status-text", text));

  if (!hasPendingApproval) {
    const started = stream.statusStartedAt || Date.now();
    const timer = node("span", "live-status-elapsed", formatThinkingDuration(Date.now() - started));
    timer.dataset.statusStarted = String(started);
    box.append(timer);
  }
  row.append(mark, box);
  return row;
}

export function bindExecutionEvents() {
  elements["execution-refresh"]?.addEventListener("click", () => {
    void refreshExecutionCapabilities();
  });
  elements["runner-pair-btn"]?.addEventListener("click", async () => {
    try {
      const data = await request("/api/runner/pair", { method: "POST" });
      executionState.pairData = data;
      renderExecutionPanel();
    } catch (error) {
      showError(error.message || "生成本地连接命令失败。");
    }
  });
  elements["runner-disconnect-btn"]?.addEventListener("click", async () => {
    try {
      await request("/api/runner/disconnect", { method: "POST" });
      if (executionState.target === "local") {
        await persistExecutionSettings({ execution_target: "cloud", command_mode: "request_review" });
      }
      await refreshExecutionCapabilities();
    } catch (error) {
      showError(error.message || "断开本地连接失败。");
    }
  });
  elements["runner-copy-cmd"]?.addEventListener("click", async () => {
    const codeEl = elements["runner-pair-code"];
    const cmd = codeEl?.textContent || "";
    if (!cmd) return;
    const ok = await copyTextWithFallback(cmd, codeEl);
    if (ok) {
      showError();
      elements["runner-copy-cmd"].textContent = "已复制 ✓";
      setTimeout(() => {
        if (elements["runner-copy-cmd"]) elements["runner-copy-cmd"].textContent = "复制命令";
      }, 1500);
    } else {
      showError("已为你选中命令文本，请直接按 Ctrl+C 复制。");
    }
  });
  elements["execution-clear-prefixes"]?.addEventListener("click", () => {
    void persistExecutionSettings({ clear_prefixes: true });
  });
}
