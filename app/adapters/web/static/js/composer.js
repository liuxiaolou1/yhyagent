/** 主输入区：发送状态、键盘入口、快捷任务与浮层定位。 */
import { selectedModel, setPickerPanel, setThinkingEnabled } from "./models.js";
import { actions, activeStreams, elements, modelState, state } from "./state.js";
import { icon, node } from "./utils.js";

const { prompt, send, commands } = elements;
const shortcuts = [
  { key: "file", name: "添加文件", symbol: "Plus", run: () => elements["attach-file"].click() },
  { key: "model", name: "切换模型", symbol: "Blocks", run: () => setPickerPanel("model") },
  { key: "think", name: "切换深度思考", symbol: "Lightbulb", run: () => setThinkingEnabled(!state.thinkingEnabled) },
  { key: "env", name: "环境与权限", symbol: "ShieldCheck", run: () => setPickerPanel("execution") },
  { key: "btw", name: "侧边追问", symbol: "PanelRight", run: () => actions.setSidePanel(true) },
];
let matches = [];
let highlighted = 0;

// 新建页的输入框居中，已有对话的输入框贴底。按可用空间选择菜单方向。
function positionMenu() {
  const name = state.openPanel;
  const panel = name ? elements[name + "-panel"] : commands;
  if (panel.hidden) return;
  const anchor = name ? elements[name + "-trigger"] : prompt;
  const rect = anchor.getBoundingClientRect();
  const margin = 12;
  const gap = 7;
  const above = rect.top - gap - margin;
  const below = innerHeight - rect.bottom - margin - gap;
  const topSide = above >= below;
  const x = name === "model" || name === "provider" ? rect.right - panel.offsetWidth : rect.left;
  panel.style.left = Math.max(margin, Math.min(x, innerWidth - panel.offsetWidth - margin)) + "px";
  panel.style.maxHeight = Math.max(above, below) + "px";
  panel.style.top = topSide ? "auto" : rect.bottom + gap + "px";
  panel.style.bottom = topSide ? innerHeight - rect.top + gap + "px" : "auto";
}

function hideCommands() {
  commands.hidden = true;
  prompt.removeAttribute("aria-activedescendant");
}

function highlight(index) {
  highlighted = (index + matches.length) % matches.length;
  for (const [i, item] of Array.from(commands.children).entries()) {
    item.setAttribute("aria-selected", String(i === highlighted));
  }
  const current = commands.children[highlighted];
  prompt.setAttribute("aria-activedescendant", current.id);
  current.scrollIntoView({ block: "nearest" });
}

function chooseCommand(index) {
  hideCommands();
  prompt.value = "";
  updateComposer();
  prompt.focus();
  matches[index].run();
}

function showCommands() {
  if (!/^\/[a-z]*$/i.test(prompt.value)) return hideCommands();
  const query = prompt.value.slice(1).toLowerCase();
  matches = shortcuts.filter(item => item.key.startsWith(query));
  if (!matches.length) return hideCommands();
  setPickerPanel();
  actions.setContextPopover(false);
  commands.replaceChildren(...matches.map(({key, name, symbol}, index) => {
    const item = node("button", "command-option");
    item.type = "button";
    item.id = "command-" + key;
    item.tabIndex = -1;
    item.setAttribute("role", "option");
    item.append(icon(symbol), node("span", "", name), node("code", "", "/" + key));
    item.addEventListener("pointermove", event => {
      if ((event.movementX || event.movementY) && highlighted !== index) highlight(index);
    });
    item.addEventListener("mousedown", event => event.preventDefault());
    item.addEventListener("click", () => chooseCommand(index));
    return item;
  }));
  commands.hidden = false;
  positionMenu();
  highlight(0);
}

export function updateComposer() {
  const stream = activeStreams.get(state.active?.id);
  const uploading = state.pendingFiles.some(item => item.uploading);
  const hasInput = Boolean(prompt.value.trim() || state.pendingFiles.some(item => !item.uploading && item.id));
  const stop = Boolean(stream && !hasInput && !uploading);
  const steer = Boolean(stream && !stop);
  prompt.readOnly = state.loading;
  if (!prompt.value || state.loading) hideCommands();
  elements["attach-file"].disabled = state.loading;
  elements["stop-stream"].hidden = !steer;
  send.type = stop ? "button" : "submit";
  send.classList.toggle("stop-btn", stop);
  send.classList.toggle("steer-btn", steer);
  send.disabled = !stop && (state.loading || uploading || !hasInput ||
    (stream ? Boolean(stream.steeringSubmitting) : !selectedModel()));
  const label = uploading ? "上传中" : stop ? "停止生成" : steer ? "发送引导消息" : "发送";
  send.title = label;
  send.setAttribute("aria-label", label);
  elements["keyboard-hint"].textContent = stream
    ? "生成中可以输入补充要求，按 Enter 发送引导消息。"
    : "Enter 发送，Shift + Enter 换行。";
  elements["open-add-model"].disabled = !modelState.ready;
  for (const button of elements["model-options"].querySelectorAll(".delete-model")) {
    button.disabled = activeStreams.size > 0;
  }
}

export function bindComposer({ sendMessage, cancelSessionStream }) {
  elements.composer.addEventListener("submit", sendMessage);
  elements["stop-stream"].addEventListener("click", () => cancelSessionStream());
  send.addEventListener("click", event => {
    if (send.classList.contains("stop-btn")) {
      event.preventDefault();
      cancelSessionStream();
    }
  });
  elements.starters.addEventListener("click", event => {
    const action = event.target.closest("button");
    if (!action || state.loading) return;
    if (action.hasAttribute("data-file")) {
      elements["attach-file"].click();
      return;
    }
    const prefix = action.dataset.starter + "\n";
    prompt.value = prefix + prompt.value;
    prompt.focus();
    prompt.setSelectionRange(prompt.value.length, prompt.value.length);
    updateComposer();
  });
  prompt.addEventListener("input", event => {
    updateComposer();
    if (!event.isComposing) showCommands();
  });
  prompt.addEventListener("keydown", event => {
    if (event.isComposing || event.keyCode === 229) return;
    if (!commands.hidden) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        highlight(highlighted + (event.key === "ArrowDown" ? 1 : -1));
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        hideCommands();
        return;
      }
      if ((event.key === "Enter" || event.key === "Tab") && !event.shiftKey) {
        event.preventDefault();
        chooseCommand(highlighted);
        return;
      }
    }
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      if (send.type === "submit" && !send.disabled) elements.composer.requestSubmit();
    }
  });
  document.addEventListener("pointerdown", event => {
    if (!commands.contains(event.target) && event.target !== prompt) hideCommands();
  });
  document.addEventListener("focusin", event => {
    if (event.target !== prompt && !commands.contains(event.target)) hideCommands();
  });
  const resize = new ResizeObserver(positionMenu);
  for (const element of [elements.main, elements.composer, ...document.querySelectorAll(".model-panel")]) {
    resize.observe(element);
  }
  window.addEventListener("resize", positionMenu);
  document.querySelector(".chat-body").addEventListener("scroll", positionMenu);
}
