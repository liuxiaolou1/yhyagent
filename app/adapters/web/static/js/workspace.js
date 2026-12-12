/**
 * 文件上传、待发送附件管理、JWT 下载、WorkBuddy 产物卡片、
 * 以及右侧统一多标签工作区（概览 / 变更 Diff / 文件与表格预览 / 全屏）。
 */

import { authHeaders, handleUnauthorized, request } from "./auth.js";
import { actions, elements, rightTabsState, showError, sideState, state } from "./state.js";
import {
  downloadIconSvg,
  excelColumnLetter,
  fileBadgeMeta,
  fileKindIcon,
  formatFileSize,
  generateClientId,
  icon as uiIcon,
  node,
  sessionPath,
} from "./utils.js";

export function renderPendingFiles() {
  const bar = elements["pending-files"];
  if (!bar) return;
  bar.hidden = state.pendingFiles.length === 0;
  const chips = state.pendingFiles.map((item) => {
    const chip = node("div", `pending-file-chip${item.uploading ? " uploading" : ""}`);
    const mainBtn = node("button", "pending-file-main");
    mainBtn.type = "button";
    mainBtn.disabled = Boolean(item.uploading);
    mainBtn.title = item.uploading ? "正在上传…" : `点击预览 ${item.filename}`;
    mainBtn.append(
      node("span", "", fileKindIcon(item.kind, item.filename)),
      node("span", "pending-file-name", item.filename),
      node("span", "pending-file-size", item.uploading ? "上传中…" : formatFileSize(item.size)),
    );
    mainBtn.addEventListener("click", () => {
      if (!item.uploading && item.id) void openFilePreviewTab(item);
    });

    const removeBtn = node("button", "pending-file-remove", "×");
    removeBtn.type = "button";
    removeBtn.setAttribute("aria-label", `移除 ${item.filename}`);
    removeBtn.addEventListener("click", () => {
      const targetId = item.id;
      state.pendingFiles = state.pendingFiles.filter((f) => f !== item);
      renderPendingFiles();
      actions.updateComposer();
      if (targetId && !item.uploading) {
        void request(`/api/files/${encodeURIComponent(targetId)}`, { method: "DELETE" }).catch(() => null);
      }
    });
    chip.append(mainBtn, removeBtn);
    return chip;
  });
  bar.replaceChildren(...chips);
}

async function uploadSingleFile(file) {
  const placeholder = {
    tempId: generateClientId("tmp"),
    id: "",
    filename: file.name || `粘贴截图_${Date.now()}.png`,
    size: file.size || 0,
    kind: file.type?.startsWith("image/") ? "image" : "document",
    uploading: true,
  };
  state.pendingFiles.push(placeholder);
  renderPendingFiles();
  actions.updateComposer();

  const formData = new FormData();
  formData.append("file", file, placeholder.filename);
  try {
    const response = await fetch("/api/files", {
      method: "POST",
      headers: authHeaders(),
      body: formData,
    });
    const data = await response.json().catch(() => null);
    if (!response.ok) {
      if (response.status === 401) {
        handleUnauthorized(data?.error || "请先登录后再上传文件。");
      }
      throw new Error(data?.error || "文件上传失败。");
    }
    const idx = state.pendingFiles.indexOf(placeholder);
    if (idx !== -1) {
      state.pendingFiles[idx] = { ...data, uploading: false };
    }
    showError();
  } catch (error) {
    state.pendingFiles = state.pendingFiles.filter((item) => item !== placeholder);
    showError(error.message || "文件上传失败，请重试。");
  } finally {
    renderPendingFiles();
    actions.updateComposer();
  }
}

export async function uploadFiles(fileList) {
  const files = Array.from(fileList || []).filter(Boolean);
  if (!files.length) return;
  for (const file of files) {
    if (file.size <= 0) {
      showError(`文件「${file.name || "未命名"}」为空文件，无法上传。`);
      continue;
    }
    if (file.size > 20 * 1024 * 1024) {
      showError(`文件「${file.name}」超过 20 MB 上传上限。`);
      continue;
    }
    await uploadSingleFile(file);
  }
}

export async function downloadFileWithAuth(fileId, filename = "download") {
  try {
    const response = await fetch(`/api/files/${encodeURIComponent(fileId)}`, {
      method: "GET",
      headers: authHeaders(),
    });
    if (!response.ok) {
      const data = await response.json().catch(() => null);
      if (response.status === 401) {
        handleUnauthorized(data?.error || "登录态已失效，请重新登录。");
      }
      throw new Error(data?.error || "下载文件失败。");
    }
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename || "download";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    showError(error.message || "下载文件失败。");
  }
}

export function countUniqueMessageAttachments(messages) {
  const ids = new Set();
  for (const m of messages || []) {
    for (const att of m.attachments || []) {
      if (att?.id) ids.add(att.id);
    }
  }
  return ids.size;
}

export function buildWorkBuddyArtifactCard(att) {
  const card = node("div", "wb-artifact-card");
  const mainBtn = node("button", "wb-artifact-main");
  mainBtn.type = "button";
  mainBtn.title = `在右侧预览 ${att.filename}`;

  const badgeMeta = fileBadgeMeta(att.kind, att.filename);
  const badge = node("span", `wb-file-badge ${badgeMeta.cls}`, badgeMeta.label);
  const info = node("span", "wb-artifact-info");
  info.append(node("span", "wb-artifact-name", att.filename));
  const metaParts = [formatFileSize(att.size)];
  if (Number(att.version) > 1) metaParts.push(`v${att.version}`);
  if (att.row_count > 0) metaParts.push(`${att.row_count} 行`);
  else if (att.char_count > 0) metaParts.push(`${att.char_count.toLocaleString()} 字`);
  if (att.kind === "generated") metaParts.push("AI 产物");
  info.append(node("span", "wb-artifact-meta", metaParts.join(" · ")));
  mainBtn.append(badge, info);
  mainBtn.addEventListener("click", () => void openFilePreviewTab(att));

  const dlBtn = node("button", "wb-artifact-dl");
  dlBtn.type = "button";
  dlBtn.title = `下载 ${att.filename}`;
  dlBtn.setAttribute("aria-label", `下载 ${att.filename}`);
  dlBtn.append(downloadIconSvg());
  dlBtn.addEventListener("click", (event) => {
    event.stopPropagation();
    void downloadFileWithAuth(att.id, att.filename);
  });
  card.append(mainBtn, dlBtn);
  return card;
}

export function renderAttachmentsList(attachments) {
  const wrap = node("div", "msg-attachments");
  for (const att of attachments) {
    wrap.append(buildWorkBuddyArtifactCard(att));
  }
  return wrap;
}

export function renderArtifactSummaryLinks(artifactCount, changeCount) {
  const bar = node("div", "wb-summary-links");
  if (artifactCount > 0) {
    const btn = node("button", "wb-summary-link", `查看所有产物 (${artifactCount}) ›`);
    btn.type = "button";
    btn.addEventListener("click", () => openRightWorkspaceView("view:overview"));
    bar.append(btn);
  }
  if (changeCount > 0) {
    const btn = node("button", "wb-summary-link", `查看所有变更 (${changeCount}) ›`);
    btn.type = "button";
    btn.addEventListener("click", () => openRightWorkspaceView("view:changes"));
    bar.append(btn);
  }
  return bar;
}

export function openRightWorkspaceView(tabId) {
  rightTabsState.activeTabId = tabId;
  actions.setSidePanel(true, { keepActiveTab: true });
  switchRightTab(tabId);
}

export function activePreviewFileTab() {
  if (!rightTabsState.activeTabId.startsWith("file:")) return null;
  const fid = rightTabsState.activeTabId.slice(5);
  return rightTabsState.fileTabs.find((t) => t.id === fid) || null;
}

function makeRightPill({ tabId, icon, label, count = 0, closeable = false, onClose = null }) {
  const pill = node("div", "right-tab-pill");
  pill.setAttribute("role", "tab");
  pill.setAttribute("aria-selected", String(rightTabsState.activeTabId === tabId));
  pill.title = label;
  pill.tabIndex = 0;
  pill.append(uiIcon(icon), node("span", "right-tab-label", label));
  if (count > 0) {
    pill.append(node("span", "right-tab-count", String(count)));
  }
  if (closeable && onClose) {
    const closeBtn = node("button", "right-tab-close", "×");
    closeBtn.type = "button";
    closeBtn.setAttribute("aria-label", `关闭 ${label}`);
    closeBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      onClose();
    });
    pill.append(closeBtn);
  }
  pill.addEventListener("click", () => switchRightTab(tabId));
  pill.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      switchRightTab(tabId);
    }
  });
  return pill;
}

function currentSessionArtifacts() {
  const sid = state.active?.id;
  if (!sid) return null;
  const data = rightTabsState.artifactsData;
  return data && data.session_id === sid ? data : null;
}

export function renderRightTabs() {
  const strip = elements["right-tabs"];
  if (!strip) return;
  const pills = [];

  const artifactsData = currentSessionArtifacts();
  const artifactCount = state.active?.id
    ? Number(artifactsData?.artifact_count ?? state.active?.artifact_count ?? 0)
    : 0;
  const changeCount = state.active?.id
    ? Number(artifactsData?.change_count ?? state.active?.change_count ?? 0)
    : 0;

  pills.push(makeRightPill({ tabId: "view:overview", icon: "Folder", label: "文件", count: artifactCount }));
  pills.push(makeRightPill({ tabId: "view:changes", icon: "FileDiff", label: "变更", count: changeCount }));

  const activeBranch = sideState.branches.find((b) => b.id === sideState.sideId);
  const sideLabel = activeBranch?.title || (sideState.sideId ? "侧边分支" : "追问");
  pills.push(makeRightPill({ tabId: "side:active", icon: "MessagesSquare", label: sideLabel }));

  for (const fileTab of rightTabsState.fileTabs) {
    pills.push(
      makeRightPill({
        tabId: `file:${fileTab.id}`,
        icon: "File",
        label: fileTab.filename,
        closeable: true,
        onClose: () => closeFilePreviewTab(fileTab.id),
      }),
    );
  }

  strip.replaceChildren(...pills);

  const tabId = rightTabsState.activeTabId;
  for (const [id, tab] of [["show-files", "view:overview"], ["show-changes", "view:changes"], ["toggle-side", "side:active"]]) {
    elements[id].setAttribute("aria-expanded", String(sideState.open && tabId === tab));
  }
  if (sideState.open) {
    const active = strip.querySelector('[aria-selected="true"]');
    if (active) {
      const left = active.offsetLeft - strip.offsetLeft;
      if (left < strip.scrollLeft) strip.scrollLeft = left;
      else if (left + active.offsetWidth > strip.scrollLeft + strip.clientWidth) {
        strip.scrollLeft = left + active.offsetWidth - strip.clientWidth;
      }
    }
  }
  elements["artifacts-overview-view"].hidden = tabId !== "view:overview";
  elements["changes-view"].hidden = tabId !== "view:changes";
  elements["side-chat-view"].hidden = tabId !== "side:active";
  elements["file-preview-view"].hidden = !tabId.startsWith("file:");
}

export function setRightPanelFullscreen(enabled) {
  rightTabsState.fullscreen = Boolean(enabled);
  elements["side-panel"]?.classList.toggle("fullscreen", rightTabsState.fullscreen);
  if (elements["toggle-side-fullscreen"]) {
    elements["toggle-side-fullscreen"].setAttribute("aria-pressed", String(rightTabsState.fullscreen));
    elements["toggle-side-fullscreen"].replaceChildren(uiIcon(rightTabsState.fullscreen ? "Minimize2" : "Maximize2"));
  }
}

export async function loadSessionArtifacts(force = false) {
  const reqSeq = ++rightTabsState.artifactsReqSeq;
  const sid = state.active?.id;
  if (!sid) {
    rightTabsState.artifactsData = null;
    if (elements["overview-error"]) elements["overview-error"].hidden = true;
    if (elements["changes-error"]) elements["changes-error"].hidden = true;
    renderOverviewView();
    renderChangesView();
    renderRightTabs();
    return null;
  }
  if (!force && rightTabsState.artifactsData && rightTabsState.artifactsData.session_id === sid) {
    renderOverviewView();
    renderChangesView();
    renderRightTabs();
    return rightTabsState.artifactsData;
  }
  elements["overview-error"].hidden = true;
  elements["changes-error"].hidden = true;
  if (rightTabsState.activeTabId === "view:overview") {
    elements["overview-body"].replaceChildren(node("div", "preview-loading", "正在加载产物列表…"));
  }
  if (rightTabsState.activeTabId === "view:changes") {
    elements["changes-body"].replaceChildren(node("div", "preview-loading", "正在加载文件变更…"));
  }
  try {
    const data = await request(`${sessionPath(sid)}/artifacts`);
    if (reqSeq !== rightTabsState.artifactsReqSeq || state.active?.id !== sid) {
      return null;
    }
    rightTabsState.artifactsData = data;
    if (state.active && state.active.id === sid) {
      state.active.artifact_count = data.artifact_count;
      state.active.change_count = data.change_count;
    }
    renderOverviewView();
    renderChangesView();
    renderRightTabs();
    return data;
  } catch (error) {
    if (reqSeq !== rightTabsState.artifactsReqSeq || state.active?.id !== sid) {
      return null;
    }
    const msg = error.message || "无法加载会话产物与变更。";
    elements["overview-error"].textContent = msg;
    elements["overview-error"].hidden = false;
    elements["changes-error"].textContent = msg;
    elements["changes-error"].hidden = false;
    return null;
  }
}

export function renderOverviewView() {
  const body = elements["overview-body"];
  const countEl = elements["overview-count"];
  if (!body) return;
  const data = currentSessionArtifacts();
  const list = Array.isArray(data?.artifacts) ? [...data.artifacts].reverse() : [];
  if (countEl) {
    countEl.textContent = list.length ? `共 ${list.length} 个文件（上传与生成）` : "当前会话暂无文件产物";
  }
  if (!list.length) {
    body.replaceChildren(
      node("div", "side-empty", "上传文件或让 Agent 生成文档/代码/表格后，这里会汇总展示本会话全部产物。"),
    );
    return;
  }
  const DEFAULT_SHOW = 5;
  const visible = rightTabsState.overviewExpanded ? list : list.slice(0, DEFAULT_SHOW);
  const items = visible.map((att) => buildWorkBuddyArtifactCard(att));
  if (!rightTabsState.overviewExpanded && list.length > DEFAULT_SHOW) {
    const moreBtn = node("button", "wb-expand-more", `展开更多 (${list.length - DEFAULT_SHOW})`);
    moreBtn.type = "button";
    moreBtn.addEventListener("click", () => {
      rightTabsState.overviewExpanded = true;
      renderOverviewView();
    });
    items.push(moreBtn);
  }
  body.replaceChildren(...items);
}

function buildDiffViewerNode(change) {
  const viewer = node("div", "diff-viewer");
  viewer.dataset.filename = change.filename;
  viewer.dataset.fileId = change.file_id;
  const lines = String(change.diff_text || "").split(/\r?\n/);
  if (!lines.length || (lines.length === 1 && !lines[0])) {
    viewer.append(node("div", "diff-line meta", "（无文本行差异）"));
    return viewer;
  }
  for (const line of lines) {
    let cls = "ctx";
    if (line.startsWith("+++") || line.startsWith("---")) cls = "meta";
    else if (line.startsWith("@@")) cls = "hunk";
    else if (line.startsWith("+")) cls = "add";
    else if (line.startsWith("-")) cls = "del";
    viewer.append(node("div", `diff-line ${cls}`, line || " "));
  }
  return viewer;
}

export function renderChangesView() {
  const body = elements["changes-body"];
  if (!body) return;
  const data = currentSessionArtifacts();
  const changes = Array.isArray(data?.changes) ? [...data.changes].reverse() : [];
  elements["changes-total-add"].textContent = `+${Number(data?.total_added || 0)}`;
  elements["changes-total-del"].textContent = `-${Number(data?.total_removed || 0)}`;

  if (!changes.length) {
    body.replaceChildren(
      node("div", "side-empty", "当前会话暂无文件变更记录。当 Agent 创建或更新文档/代码产物时，这里会自动展示行级 Diff 对比。"),
    );
    return;
  }

  if (rightTabsState.expandedDiffIds.size === 0 && changes[0]?.id) {
    rightTabsState.expandedDiffIds.add(changes[0].id);
  }

  const cards = changes.map((chg) => {
    const card = node("div", "diff-card");
    const expanded = rightTabsState.expandedDiffIds.has(chg.id);
    const header = node("button", "diff-card-header");
    header.type = "button";
    header.setAttribute("aria-expanded", String(expanded));

    const left = node("span", "diff-card-left");
    left.append(
      node("span", "", fileKindIcon("code", chg.filename)),
      node("span", "diff-card-name", chg.filename),
      node("span", `diff-action-badge ${chg.action}`, chg.action === "updated" ? "更新" : "新建"),
    );

    const right = node("span", "diff-card-right");
    right.append(
      node("span", "diff-stat-add", `+${chg.added_lines}`),
      node("span", "diff-stat-del", `-${chg.removed_lines}`),
    );
    const previewBtn = node("span", "diff-preview-jump", "预览");
    previewBtn.title = `在右侧打开 ${chg.filename} 完整预览`;
    previewBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      const matched = (data?.artifacts || []).find((a) => a.id === chg.file_id) || {
        id: chg.file_id,
        filename: chg.filename,
        kind: "generated",
        size: 0,
      };
      void openFilePreviewTab(matched);
    });
    right.append(previewBtn);

    header.append(left, right);
    header.addEventListener("click", () => {
      if (rightTabsState.expandedDiffIds.has(chg.id)) {
        rightTabsState.expandedDiffIds.delete(chg.id);
      } else {
        rightTabsState.expandedDiffIds.add(chg.id);
      }
      renderChangesView();
    });

    card.append(header);
    if (expanded) {
      card.append(buildDiffViewerNode(chg));
    }
    return card;
  });
  body.replaceChildren(...cards);
}

export function switchRightTab(tabId) {
  rightTabsState.activeTabId = tabId;
  actions.hideSelectionToolbar();
  renderRightTabs();
  if (tabId === "view:overview" || tabId === "view:changes") {
    void loadSessionArtifacts(false);
  } else if (tabId.startsWith("file:")) {
    const fileTab = activePreviewFileTab();
    if (fileTab) void renderActiveFilePreview(fileTab);
  } else {
    actions.renderSideConversation();
    actions.updateSideComposer();
    if (sideState.open) elements["side-prompt"].focus();
  }
}

export function closeFilePreviewTab(fileId) {
  const blobUrl = rightTabsState.blobUrls.get(fileId);
  if (blobUrl) {
    URL.revokeObjectURL(blobUrl);
    rightTabsState.blobUrls.delete(fileId);
  }
  rightTabsState.selectedRowsByFile.delete(fileId);
  rightTabsState.fileTabs = rightTabsState.fileTabs.filter((t) => t.id !== fileId);
  if (rightTabsState.activeTabId === `file:${fileId}`) {
    const fallback = rightTabsState.fileTabs[rightTabsState.fileTabs.length - 1];
    rightTabsState.activeTabId = fallback ? `file:${fallback.id}` : "view:overview";
  }
  switchRightTab(rightTabsState.activeTabId);
}

export async function openFilePreviewTab(att) {
  if (!att?.id) return;
  const existing = rightTabsState.fileTabs.find((t) => t.id === att.id);
  if (!existing) {
    rightTabsState.fileTabs.push({ ...att });
  }
  rightTabsState.activeTabId = `file:${att.id}`;
  actions.setSidePanel(true, { keepActiveTab: true });
  renderRightTabs();
  await renderActiveFilePreview(existing || att);
}

function formatSelectedTableRows(preview, selectedIndices) {
  const cols = preview.columns || [];
  const rows = preview.rows || [];
  const sorted = [...selectedIndices].sort((a, b) => a - b);
  const lines = [];
  if (cols.length) lines.push(cols.join(" | "));
  for (const rIdx of sorted) {
    const row = rows[rIdx];
    if (row) lines.push(`#${rIdx + 1}: ${row.join(" | ")}`);
  }
  return lines.join("\n");
}

function updateTableRowSelectionToolbar(fileTab, preview, anchorEl) {
  const selected = rightTabsState.selectedRowsByFile.get(fileTab.id);
  const clearBtn = elements["preview-clear-rows"];
  if (!selected || selected.size === 0) {
    if (clearBtn) clearBtn.hidden = true;
    actions.hideSelectionToolbar();
    return;
  }
  if (clearBtn) {
    clearBtn.hidden = false;
    clearBtn.textContent = `已选 ${selected.size} 行 · 清除`;
  }
  const text = formatSelectedTableRows(preview, selected);
  if (!text) return;
  const rect = anchorEl?.getBoundingClientRect() || elements["preview-toolbar"].getBoundingClientRect();
  actions.showSelectionToolbarAt(rect, text, { filename: fileTab.filename, fileId: fileTab.id });
}

async function renderActiveFilePreview(fileTab) {
  const body = elements["preview-body"];
  const errBox = elements["preview-error"];
  const clearBtn = elements["preview-clear-rows"];
  errBox.hidden = true;
  if (clearBtn) clearBtn.hidden = true;
  elements["preview-icon"].textContent = fileKindIcon(fileTab.kind, fileTab.filename);
  elements["preview-filename"].textContent = fileTab.filename;
  elements["preview-submeta"].textContent = formatFileSize(fileTab.size);
  elements["preview-download"].onclick = () => void downloadFileWithAuth(fileTab.id, fileTab.filename);

  let preview = rightTabsState.previewCache.get(fileTab.id);
  if (!preview) {
    body.replaceChildren(node("div", "preview-loading", "正在加载文件预览…"));
    try {
      preview = await request(`/api/files/${encodeURIComponent(fileTab.id)}/preview`);
      rightTabsState.previewCache.set(fileTab.id, preview);
    } catch (error) {
      errBox.textContent = error.message || "无法加载文件预览。";
      errBox.hidden = false;
      body.replaceChildren();
      return;
    }
  }
  if (rightTabsState.activeTabId !== `file:${fileTab.id}`) return;

  const meta = preview.file || fileTab;
  const subParts = [formatFileSize(meta.size)];
  if (preview.preview_type === "table") {
    subParts.push(`${preview.total_rows || 0} 行 × ${preview.total_cols || 0} 列`);
  } else if (preview.preview_type === "text") {
    if (preview.language && preview.language !== "text") subParts.push(preview.language);
    subParts.push(`${(preview.char_count || 0).toLocaleString()} 字`);
  } else if (preview.preview_type === "image") {
    subParts.push(meta.mime_type || "image");
  }
  elements["preview-submeta"].textContent = subParts.join(" · ");

  if (preview.preview_type === "image") {
    body.replaceChildren(node("div", "preview-loading", "正在加载图片…"));
    try {
      let blobUrl = rightTabsState.blobUrls.get(fileTab.id);
      if (!blobUrl) {
        const resp = await fetch(`/api/files/${encodeURIComponent(fileTab.id)}?inline=1`, {
          headers: authHeaders(),
        });
        if (!resp.ok) throw new Error("加载图片失败。");
        const blob = await resp.blob();
        blobUrl = URL.createObjectURL(blob);
        rightTabsState.blobUrls.set(fileTab.id, blobUrl);
      }
      if (rightTabsState.activeTabId !== `file:${fileTab.id}`) return;
      const wrap = node("div", "preview-image-wrap");
      const img = document.createElement("img");
      img.className = "preview-image";
      img.src = blobUrl;
      img.alt = meta.filename;
      wrap.append(img);
      body.replaceChildren(wrap);
    } catch (error) {
      errBox.textContent = error.message || "无法显示图片。";
      errBox.hidden = false;
      body.replaceChildren();
    }
    return;
  }

  if (preview.preview_type === "table") {
    const frag = document.createDocumentFragment();
    const note = node(
      "p",
      "preview-note",
      preview.truncated
        ? `仅预览前 ${(preview.rows || []).length} / ${preview.total_rows} 行。点击左侧行号可多选行，或划选单元格触发 引用或侧边追问。`
        : "点击左侧行号可多选整行，或直接划选单元格文字触发 引用 (Ctrl+L) 或侧边追问 (Ctrl+E)。",
    );
    frag.append(note);

    const wrap = node("div", "preview-table-wrap");
    const table = node("table", "preview-sheet");
    const thead = document.createElement("thead");
    const headerRow = document.createElement("tr");
    headerRow.append(node("th", "preview-row-num", "#"));
    const cols = preview.columns || [];
    cols.forEach((colName, cIdx) => {
      const th = document.createElement("th");
      th.append(
        node("span", "preview-col-letter", excelColumnLetter(cIdx)),
        node("span", "preview-col-name", colName || `列${cIdx + 1}`),
      );
      headerRow.append(th);
    });
    thead.append(headerRow);
    table.append(thead);

    const selected = rightTabsState.selectedRowsByFile.get(fileTab.id) || new Set();
    rightTabsState.selectedRowsByFile.set(fileTab.id, selected);

    const tbody = document.createElement("tbody");
    (preview.rows || []).forEach((rowCells, rIdx) => {
      const tr = document.createElement("tr");
      if (selected.has(rIdx)) tr.classList.add("selected");
      const numCell = node("td", "preview-row-num", String(rIdx + 1));
      numCell.title = "点击选中/取消选中该行";
      numCell.addEventListener("click", () => {
        if (selected.has(rIdx)) {
          selected.delete(rIdx);
          tr.classList.remove("selected");
        } else {
          selected.add(rIdx);
          tr.classList.add("selected");
        }
        updateTableRowSelectionToolbar(fileTab, preview, tr);
      });
      tr.append(numCell);
      rowCells.forEach((cell) => {
        tr.append(node("td", "", String(cell ?? "")));
      });
      tbody.append(tr);
    });
    table.append(tbody);
    wrap.append(table);
    frag.append(wrap);
    body.replaceChildren(frag);

    if (selected.size > 0 && clearBtn) {
      clearBtn.hidden = false;
      clearBtn.textContent = `已选 ${selected.size} 行 · 清除`;
    }
    return;
  }

  const frag = document.createDocumentFragment();
  if (preview.truncated) {
    frag.append(
      node(
        "p",
        "preview-note",
        `内容较长，仅预览前 ${(preview.text || "").length.toLocaleString()} / ${(preview.char_count || 0).toLocaleString()} 字；完整内容可点击右上角下载或由 Agent 分页读取。`,
      ),
    );
  }
  const pre = node(
    "pre",
    "preview-code",
    preview.text || "（该文件没有可预览的纯文本内容，请点击右上角「下载」查看原文件。）",
  );
  frag.append(pre);
  body.replaceChildren(frag);
}

export function switchRightWorkspaceSession(nextSessionId) {
  const normalizedNext = nextSessionId || null;
  const prevSessionId = rightTabsState.currentSessionId || null;
  const switching = prevSessionId !== normalizedNext;

  if (prevSessionId && switching) {
    rightTabsState.sessionSnapshots.set(prevSessionId, {
      activeTabId: rightTabsState.activeTabId,
      fileTabs: rightTabsState.fileTabs.map((t) => ({ ...t })),
      overviewExpanded: rightTabsState.overviewExpanded,
      expandedDiffIds: new Set(rightTabsState.expandedDiffIds),
      side: {
        sideId: sideState.parentId === prevSessionId ? sideState.sideId : null,
        quote: sideState.parentId === prevSessionId ? sideState.quote : "",
        fileIds: sideState.parentId === prevSessionId ? [...(sideState.fileIds || [])] : [],
        promptDraft: elements["side-prompt"]?.value || "",
      },
    });
  }

  rightTabsState.currentSessionId = normalizedNext;
  rightTabsState.artifactsReqSeq += 1;
  rightTabsState.artifactsData = null;
  if (elements["overview-error"]) elements["overview-error"].hidden = true;
  if (elements["changes-error"]) elements["changes-error"].hidden = true;
  actions.hideSelectionToolbar();

  const restored = normalizedNext ? rightTabsState.sessionSnapshots.get(normalizedNext) || null : null;
  rightTabsState.fileTabs = restored ? restored.fileTabs.map((t) => ({ ...t })) : [];
  rightTabsState.overviewExpanded = restored ? Boolean(restored.overviewExpanded) : false;
  rightTabsState.expandedDiffIds = restored ? new Set(restored.expandedDiffIds) : new Set();

  if (restored?.activeTabId) {
    const tabExists = !restored.activeTabId.startsWith("file:")
      || rightTabsState.fileTabs.some((t) => `file:${t.id}` === restored.activeTabId);
    rightTabsState.activeTabId = tabExists ? restored.activeTabId : "side:active";
  } else if (rightTabsState.activeTabId.startsWith("file:")) {
    rightTabsState.activeTabId = "view:overview";
  }

  actions.syncSideSession(normalizedNext, restored?.side || null);
  renderOverviewView();
  renderChangesView();
  renderRightTabs();

  if (sideState.open && normalizedNext) {
    if (rightTabsState.activeTabId === "view:overview" || rightTabsState.activeTabId === "view:changes") {
      void loadSessionArtifacts(true);
    } else if (rightTabsState.activeTabId.startsWith("file:")) {
      const activeFile = activePreviewFileTab();
      if (activeFile) void renderActiveFilePreview(activeFile);
    }
  }
}

export function clearUserFileUiState() {
  actions.abortAllMainStreams();
  rightTabsState.sessionSnapshots.clear();
  rightTabsState.currentSessionId = null;
  rightTabsState.artifactsReqSeq += 1;
  state.pendingFiles = [];
  renderPendingFiles();
  for (const url of rightTabsState.blobUrls.values()) {
    URL.revokeObjectURL(url);
  }
  rightTabsState.blobUrls.clear();
  rightTabsState.previewCache.clear();
  rightTabsState.selectedRowsByFile.clear();
  rightTabsState.fileTabs = [];
  rightTabsState.artifactsData = null;
  rightTabsState.overviewExpanded = false;
  rightTabsState.expandedDiffIds.clear();
  if (elements["overview-error"]) elements["overview-error"].hidden = true;
  if (elements["changes-error"]) elements["changes-error"].hidden = true;
  setRightPanelFullscreen(false);
  rightTabsState.activeTabId = "side:active";
  actions.syncSideSession(null, null);
  renderOverviewView();
  renderChangesView();
  renderRightTabs();
}

export function bindWorkspaceEvents() {
  for (const [id, tab] of [["show-files", "view:overview"], ["show-changes", "view:changes"]]) {
    elements[id].addEventListener("click", () => {
      if (sideState.open && rightTabsState.activeTabId === tab) actions.setSidePanel(false);
      else openRightWorkspaceView(tab);
    });
  }
  elements["attach-file"]?.addEventListener("click", () => elements["file-input"]?.click());
  elements["file-input"]?.addEventListener("change", (event) => {
    const files = event.target.files;
    if (files && files.length) void uploadFiles(files);
    event.target.value = "";
  });
  elements.prompt.addEventListener("paste", (event) => {
    const items = event.clipboardData?.items;
    if (!items) return;
    const pastedFiles = [];
    for (const item of items) {
      if (item.kind === "file") {
        const f = item.getAsFile();
        if (f) pastedFiles.push(f);
      }
    }
    if (pastedFiles.length) {
      event.preventDefault();
      void uploadFiles(pastedFiles);
    }
  });

  let dragDepth = 0;
  elements.composer.addEventListener("dragenter", (event) => {
    if (!event.dataTransfer?.types?.includes("Files")) return;
    event.preventDefault();
    dragDepth += 1;
    elements.composer.classList.add("drag-over");
  });
  elements.composer.addEventListener("dragover", (event) => {
    if (!event.dataTransfer?.types?.includes("Files")) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  });
  elements.composer.addEventListener("dragleave", () => {
    dragDepth = Math.max(0, dragDepth - 1);
    if (dragDepth === 0) elements.composer.classList.remove("drag-over");
  });
  elements.composer.addEventListener("drop", (event) => {
    event.preventDefault();
    dragDepth = 0;
    elements.composer.classList.remove("drag-over");
    if (event.dataTransfer?.files?.length) {
      void uploadFiles(event.dataTransfer.files);
    }
  });

  elements["toggle-side-fullscreen"]?.addEventListener("click", () => {
    setRightPanelFullscreen(!rightTabsState.fullscreen);
  });
  elements["preview-back-overview"]?.addEventListener("click", () => {
    switchRightTab("view:overview");
  });
  elements["refresh-artifacts"]?.addEventListener("click", () => void loadSessionArtifacts(true));
  elements["refresh-changes"]?.addEventListener("click", () => void loadSessionArtifacts(true));
  elements["changes-body"]?.addEventListener("mouseup", () => queueMicrotask(actions.updateSelectionToolbar));
  elements["changes-body"]?.addEventListener("keyup", () => queueMicrotask(actions.updateSelectionToolbar));
  elements["changes-body"]?.addEventListener("scroll", actions.hideSelectionToolbar, { passive: true });
  elements["preview-clear-rows"]?.addEventListener("click", () => {
    const tab = activePreviewFileTab();
    if (!tab) return;
    const selected = rightTabsState.selectedRowsByFile.get(tab.id);
    if (selected) selected.clear();
    for (const tr of elements["preview-body"].querySelectorAll("tr.selected")) {
      tr.classList.remove("selected");
    }
    elements["preview-clear-rows"].hidden = true;
    actions.hideSelectionToolbar();
  });
  elements["preview-body"]?.addEventListener("mouseup", () => queueMicrotask(actions.updateSelectionToolbar));
  elements["preview-body"]?.addEventListener("keyup", () => queueMicrotask(actions.updateSelectionToolbar));
  elements["preview-body"]?.addEventListener("scroll", actions.hideSelectionToolbar, { passive: true });
}
