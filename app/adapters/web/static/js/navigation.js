/** 会话导航。桌面收起偏好与移动端抽屉状态彼此独立。 */
import { actions, activeStreams, elements, mobile, sideState, state } from "./state.js";
import { icon, node } from "./utils.js";

const search = elements["session-search"];
const theme = elements["theme-toggle"];
const prefersDark = matchMedia("(prefers-color-scheme: dark)");

function readPreference(key) {
  try { return localStorage.getItem(key); } catch { return null; }
}

function savePreference(key, value) {
  try { localStorage.setItem(key, value); } catch { /* 当前标签页中仍可使用。 */ }
}

function applyTheme(value) {
  const dark = value ? value === "dark" : prefersDark.matches;
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  theme.setAttribute("aria-pressed", String(dark));
  theme.title = dark ? "切换到浅色模式" : "切换到深色模式";
}

function setCollapsed(collapsed) {
  elements.workspace.dataset.collapsed = String(collapsed);
  savePreference("myagent.sidebar-collapsed", String(collapsed));
}

export function closeDrawer(restoreFocus = false) {
  elements.sidebar.dataset.open = "false";
  elements["open-sidebar"].setAttribute("aria-expanded", "false");
  elements.backdrop.hidden = true;
  elements.main.inert = false;
  if (restoreFocus) elements["open-sidebar"].focus();
}

function showSidebar() {
  actions.setPickerPanel();
  actions.setContextPopover(false);
  if (mobile.matches) {
    if (sideState.open) actions.setSidePanel(false);
    elements.sidebar.dataset.open = "true";
    elements["open-sidebar"].setAttribute("aria-expanded", "true");
    elements.backdrop.hidden = false;
    elements.main.inert = true;
  } else {
    setCollapsed(false);
  }
  elements["close-sidebar"].focus();
}

export function renderHistory() {
  const query = search.value.trim().toLowerCase();
  const matches = state.sessions.filter(session => (session.title || "新对话").toLowerCase().includes(query));
  elements["history-title"].textContent = query ? "搜索结果" : "最近对话";
  elements["new-chat"].dataset.current = String(!state.active);
  const empty = elements["empty-history"];
  empty.hidden = matches.length > 0;
  empty.textContent = state.historyError || (query ? "没有匹配的对话" : "暂无对话");

  const items = matches.map(({ id, title }) => {
    const item = node("li");
    const button = node("button", "session-button");
    const name = title || "新对话";
    button.type = "button";
    button.dataset.sessionId = id;
    button.title = activeStreams.has(id) ? name + "（正在回答…）" : name;
    if (id === state.active?.id) button.setAttribute("aria-current", "true");
    button.append(icon("MessageSquare"), node("span", "session-title", name));
    if (activeStreams.has(id)) {
      const dot = node("span", "session-streaming-dot");
      dot.setAttribute("aria-label", "正在生成回复");
      button.append(dot);
    }
    item.append(button);
    return item;
  });
  elements.sessions.replaceChildren(...items);
}

export function bindNavigation({ newChat, selectSession }) {
  applyTheme(readPreference("myagent.theme"));
  prefersDark.addEventListener("change", () => applyTheme(readPreference("myagent.theme")));
  theme.addEventListener("click", () => {
    const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
    applyTheme(next);
    savePreference("myagent.theme", next);
  });

  elements.workspace.dataset.collapsed = readPreference("myagent.sidebar-collapsed") || "false";
  elements["open-sidebar"].addEventListener("click", showSidebar);
  elements["close-sidebar"].addEventListener("click", () => {
    if (!mobile.matches) setCollapsed(true);
    closeDrawer(true);
  });
  elements.backdrop.addEventListener("click", () => closeDrawer(true));
  mobile.addEventListener("change", () => closeDrawer());

  elements["new-chat"].addEventListener("click", () => {
    search.value = "";
    newChat();
  });
  elements.sessions.addEventListener("click", event => {
    const button = event.target.closest("[data-session-id]");
    if (button) selectSession(button.dataset.sessionId);
  });
  search.addEventListener("input", renderHistory);
  search.addEventListener("keydown", event => {
    if (event.isComposing) return;
    if (event.key === "Enter") {
      event.preventDefault();
      elements.sessions.querySelector("button")?.click();
    } else if (event.key === "Escape" && search.value) {
      event.preventDefault();
      event.stopPropagation();
      search.value = "";
      renderHistory();
    }
  });
  document.addEventListener("keydown", event => {
    if (event.isComposing || event.defaultPrevented || document.querySelector("dialog[open]")) return;
    const key = event.key.toLowerCase();
    if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && key === "k") {
      event.preventDefault();
      if (elements["side-panel"].classList.contains("fullscreen")) actions.setSidePanel(false);
      showSidebar();
      search.select();
      search.focus();
    } else if (event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && key === "n") {
      event.preventDefault();
      elements["new-chat"].click();
    } else if (key === "escape" && elements.sidebar.dataset.open === "true") {
      closeDrawer(true);
    }
  });
}
