/**
 * 前端全局 DOM 索引、共享状态容器与跨模块动作注册表。
 */

export const elements = Object.fromEntries(
  Array.from(document.querySelectorAll("[id]"), (element) => [element.id, element]),
);

export const mobile = window.matchMedia("(max-width: 700px)");

export const state = {
  active: null,
  sessions: [],
  loading: false,
  historyError: "",
  quote: "",
  selectionSeq: 0,
  pendingFiles: [],
  openPanel: "",
  thinkingEnabled: false,
  activeSelectionText: "",
  activeSelectionSource: null, // { filename, fileId } | null
  sideStreamSeq: 0,
  sideBranchReqSeq: 0,
  sideSelectReqSeq: 0,
};

export const activeStreams = new Map(); // sessionId -> per-session streaming job
export const contextUsage = { key: null, controller: null, failed: false };

export const modelState = {
  preferences: { provider: "", selected: "" },
  lastModelByProvider: new Map(),
  catalog: [],
  groups: new Map(),
  offline: false,
  ready: false,
  error: "",
  mutationPending: false,
  toDelete: null,
};

export const authState = {
  enabled: false,
  required: false,
  inviteCodeRequired: false,
  isAdmin: true,
  token: "",
  user: null,
  activeTab: "login",
  cooldowns: { register: 0, reset: 0 },
};

export const executionState = {
  capabilities: null,
  target: "cloud",
  mode: "request_review",
  allowedPrefixes: [],
  pairData: null,
  loadingStatus: false,
};

export const sideState = {
  open: false,
  parentId: "standalone",
  sideId: null,
  branches: [],
  quote: "",
  fileIds: [],
  messages: [],
  pending: false,
  controller: null,
  aborted: false,
  streamText: "",
  streamTools: [],
  streamReasoning: "",
  streamReasoningStartedAt: 0,
  streamReasoningElapsedMs: 0,
  streamReasoningOpen: true,
  streamReasoningUserToggled: false,
  streamReasoningTimer: null,
};

export const rightTabsState = {
  activeTabId: "side:active", // "view:overview" | "view:changes" | "side:active" | "file:<id>"
  fullscreen: false,
  currentSessionId: null,
  artifactsReqSeq: 0,
  fileTabs: [],
  previewCache: new Map(),
  blobUrls: new Map(),
  selectedRowsByFile: new Map(),
  artifactsData: null,
  overviewExpanded: false,
  expandedDiffIds: new Set(),
  sessionSnapshots: new Map(),
};

/**
 * 轻量跨模块动作钩子表（由入口模块统一注册，避免 ES 模块循环依赖）。
 */
export const actions = {
  renderConversation: () => {},
  renderSteerQueue: () => {},
  renderHistory: () => {},
  updateComposer: () => {},
  refreshContextUsage: () => Promise.resolve(),
  setContextPopover: () => {},
  loadStatus: () => Promise.resolve(),
  loadHistory: () => Promise.resolve(),
  abortAllMainStreams: () => {},
  clearUserFileUiState: () => {},
  renderModelPicker: () => {},
  setPickerPanel: () => {},
  renderExecutionPanel: () => {},
  refreshExecutionCapabilities: () => Promise.resolve(),
  renderRightTabs: () => {},
  setSidePanel: () => {},
  syncSideSession: () => {},
  renderSideConversation: () => {},
  updateSideComposer: () => {},
  cancelSideStream: () => false,
  hideSelectionToolbar: () => {},
  showSelectionToolbarAt: () => {},
  updateSelectionToolbar: () => {},
};

export function setNotice(id, message = "") {
  const box = elements[id];
  if (!box) return;
  box.textContent = message;
  box.hidden = !message;
}

export function showError(text = "") {
  elements.error.textContent = text;
  elements.error.hidden = !text;
}

export function rememberSession(id) {
  const url = new URL(window.location.href);
  url.hash = id ? encodeURIComponent(id) : "";
  history.replaceState(null, "", url);
}
