/**
 * 模型目录、厂商/模型选择器、深度思考开关与自定义模型增删弹窗。
 */

import { request } from "./auth.js";
import { actions, authState, elements, modelState, setNotice, state } from "./state.js";
import { node } from "./utils.js";

const MODEL_STORAGE_KEY = "myagent.model-preferences";
const THINKING_STORAGE_KEY = "myagent.thinking-enabled";

const providerNames = {
  openai: "OpenAI",
  gemini: "Google Gemini",
  qwen: "通义千问",
  deepseek: "DeepSeek",
  glm: "智谱 GLM",
};

const knownProviders = {
  dashscope: { label: "阿里云百炼", icon: "qwen" },
  deepseek: { label: "DeepSeek", icon: "deepseek" },
  glm: { label: "智谱 GLM", icon: "glm" },
  gemini: { label: "Google Gemini", icon: "gemini" },
  openai: { label: "OpenAI", icon: "openai" },
  default: { label: "默认配置", icon: "local" },
  offline: { label: "离线模式", icon: "local" },
};

export function readModelPreferences() {
  try {
    const saved = JSON.parse(localStorage.getItem(MODEL_STORAGE_KEY));
    if (typeof saved?.selected === "string") {
      return { provider: saved.provider || "", selected: saved.selected };
    }
  } catch {
    // 本地存储不可用时仍可在当前页面选择模型。
  }
  return { provider: "", selected: "" };
}

export function readThinkingPreference() {
  try {
    return localStorage.getItem(THINKING_STORAGE_KEY) === "true";
  } catch {
    return false;
  }
}

// 启动时恢复本地偏好
modelState.preferences = readModelPreferences();
state.thinkingEnabled = readThinkingPreference();

export function setThinkingEnabled(enabled) {
  state.thinkingEnabled = Boolean(enabled);
  try {
    localStorage.setItem(THINKING_STORAGE_KEY, String(state.thinkingEnabled));
  } catch {
    // 浏览器可能禁用本地存储。
  }
  renderThinkingToggle();
}

export function renderThinkingToggle() {
  const btn = elements["thinking-toggle"];
  if (!btn) return;
  btn.setAttribute("aria-pressed", String(state.thinkingEnabled));
  btn.title = state.thinkingEnabled
    ? "深度思考已开启（点击关闭，支持 Qwen / DeepSeek / GLM 等模型）"
    : "深度思考已关闭（点击开启，支持 Qwen / DeepSeek / GLM 等模型）";
}

export function rememberModel(provider, id = "") {
  modelState.preferences.provider = provider;
  modelState.preferences.selected = id;
  if (id) modelState.lastModelByProvider.set(provider, id);
  try {
    localStorage.setItem(MODEL_STORAGE_KEY, JSON.stringify(modelState.preferences));
  } catch {
    // 浏览器可能禁用本地存储。
  }
}

export function selectedModel() {
  return modelState.catalog.find((model) => model.id === modelState.preferences.selected && model.available);
}

export function firstAvailable(models) {
  return models.find((model) => model.available && model.is_default) || models.find((model) => model.available);
}

export function setCatalog(models, preferredId = "") {
  if (!Array.isArray(models)) throw new Error("服务返回的模型列表格式有误。");
  modelState.ready = true;
  modelState.error = "";
  modelState.catalog = models;
  modelState.groups = new Map();
  for (const model of modelState.catalog) {
    if (!modelState.groups.has(model.provider)) {
      const meta = Object.hasOwn(knownProviders, model.provider) ? knownProviders[model.provider] : null;
      modelState.groups.set(model.provider, {
        id: model.provider,
        label: meta?.label || model.vendor_label || model.provider,
        icon: model.provider === "default" ? model.vendor : meta?.icon || model.vendor,
        models: [],
      });
    }
    modelState.groups.get(model.provider).models.push(model);
  }

  const preferred = modelState.catalog.find((model) => model.id === preferredId);
  const saved = modelState.catalog.find((model) => model.id === modelState.preferences.selected);
  const group = modelState.groups.get(preferred?.provider || saved?.provider || modelState.preferences.provider);
  const candidate = (preferred?.available && preferred)
    || (!preferred && saved?.available && saved)
    || firstAvailable(group?.models || []);
  const keepGroup = preferred || (group && !modelState.preferences.selected);
  const fallback = keepGroup ? null : firstAvailable(modelState.catalog);
  const active = candidate || fallback;
  rememberModel(active?.provider || group?.id || modelState.catalog[0]?.provider || "", active?.id);
  renderModelPicker();
}

function renderProviderIcon(icon, provider) {
  const hasMark = Object.hasOwn(providerNames, provider);
  icon.classList.toggle("local-icon", !hasMark);
  icon.setAttribute("aria-hidden", "true");
  icon.replaceChildren();
  if (!hasMark) return;
  const namespace = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(namespace, "svg");
  const use = document.createElementNS(namespace, "use");
  use.setAttribute("href", "#provider-" + provider);
  svg.append(use);
  icon.append(svg);
}

function pickerOption({ title, subtitle, icon, pressed, disabled, choose }) {
  const button = node("button", "model-option");
  button.type = "button";
  button.disabled = Boolean(disabled);
  button.setAttribute("aria-pressed", String(pressed));
  if (icon) {
    const mark = node("span", "provider-icon");
    renderProviderIcon(mark, icon);
    button.append(mark);
  }
  const text = node("span", "model-option-text");
  text.append(node("span", "model-option-name", title));
  if (subtitle) text.append(node("span", "model-option-provider", subtitle));
  button.append(text);
  button.addEventListener("click", choose);
  return button;
}

export function renderModelPicker() {
  const group = modelState.groups.get(modelState.preferences.provider);
  const model = selectedModel();
  const models = group?.models || [];
  const vendorLabel = group?.label || "厂商";
  const modelLabel = model?.name || (modelState.ready ? "选择模型" : "正在加载");
  elements["provider-trigger-label"].textContent = vendorLabel;
  elements["provider-trigger"].setAttribute("aria-label", "选择厂商，当前：" + vendorLabel);
  elements["provider-trigger"].title = vendorLabel;
  renderProviderIcon(elements["provider-trigger-icon"], group?.icon || "local");
  elements["model-trigger-label"].textContent = modelLabel;
  elements["model-trigger"].setAttribute("aria-label", "选择模型，当前：" + modelLabel);
  elements["model-trigger"].title = modelLabel;
  elements["model-panel-note"].textContent = modelState.offline ? "离线模式" : "";

  const providers = [...modelState.groups.values()].map((item) => pickerOption({
    title: item.label,
    subtitle: item.models.some((entry) => entry.available) ? "" : "暂无可用模型",
    icon: item.icon,
    pressed: item.id === group?.id,
    choose: () => chooseProvider(item),
  }));
  const rows = models.map((item) => {
    const row = node("div", "model-option-row");
    row.append(pickerOption({
      title: item.name,
      subtitle: item.available ? "" : modelState.offline ? "离线模式下不可用" : "连接未就绪",
      icon: item.vendor,
      pressed: item.id === model?.id,
      disabled: !item.available,
      choose: () => chooseModel(item),
    }));
    if (item.custom && authState.isAdmin) {
      const action = node("button", "delete-model");
      action.type = "button";
      action.title = "删除 " + item.name;
      action.setAttribute("aria-label", action.title);
      action.setAttribute("aria-haspopup", "dialog");
      const mark = node("span", "trash-icon");
      mark.setAttribute("aria-hidden", "true");
      action.append(mark);
      action.addEventListener("click", () => confirmDeleteModel(item));
      row.append(action);
    }
    return row;
  });
  elements["provider-options"].replaceChildren(...providers);
  elements["model-options"].replaceChildren(...rows);
  if (elements["open-add-model"]) {
    elements["open-add-model"].hidden = !authState.isAdmin;
  }
  const loadingMessage = modelState.ready ? "暂无模型" : "正在加载…";
  setNotice("provider-empty", providers.length ? "" : modelState.error || loadingMessage);
  setNotice("model-empty", rows.length ? "" : modelState.error || loadingMessage);
  if (modelState.ready) {
    const status = elements["model-status"];
    const label = elements["model-label"];
    status.dataset.state = modelState.error ? "error" : modelState.offline ? "offline" : model ? "live" : "error";
    label.textContent = modelState.error || model?.name || "暂无可用模型";
    label.title = model?.id || label.textContent;
  }
  actions.updateComposer();
  void actions.refreshContextUsage();
}

export function setPickerPanel(name = "", returnFocus = "") {
  if (name) actions.setContextPopover(false);
  state.openPanel = name;
  for (const panel of ["provider", "model", "execution"]) {
    const panelEl = elements[panel + "-panel"];
    const triggerEl = elements[panel + "-trigger"];
    if (panelEl) panelEl.hidden = panel !== name;
    if (triggerEl) triggerEl.setAttribute("aria-expanded", String(panel === name));
  }
  if (name === "execution") {
    actions.renderExecutionPanel();
    void actions.refreshExecutionCapabilities();
    return;
  }
  if (name) {
    const list = elements[name + "-options"];
    const focus = list?.querySelector('[aria-pressed="true"]') || list?.querySelector("button:not(:disabled)");
    const fallback = name === "model" && authState.isAdmin && !elements["open-add-model"]?.hidden
      ? elements["open-add-model"]
      : elements[name + "-trigger"];
    (focus || fallback)?.focus();
  }
  if (returnFocus) elements[returnFocus + "-trigger"]?.focus();
}

function chooseProvider(group) {
  const previous = modelState.lastModelByProvider.get(group.id);
  const model = group.models.find((item) => item.id === previous && item.available) || firstAvailable(group.models);
  rememberModel(group.id, model?.id);
  setNotice("model-feedback");
  renderModelPicker();
  setPickerPanel("model");
}

function chooseModel(model) {
  rememberModel(model.provider, model.id);
  setNotice("model-feedback");
  setPickerPanel("", "model");
  renderModelPicker();
}

function updateModelForm() {
  const custom = elements["model-provider"].value === "custom";
  elements["custom-provider-field"].hidden = !custom;
  elements["custom-provider"].required = custom;
  if (custom) elements["model-connection"].open = true;
  setNotice("model-error");
}

export function openAddModel() {
  const form = elements["model-form"];
  const providerField = elements["model-provider"];
  const group = modelState.groups.get(modelState.preferences.provider);
  form.reset();
  elements["model-connection"].open = false;
  if (group && !["default", "offline"].includes(group.id)) {
    providerField.value = Array.from(providerField.options).some((option) => option.value === group.id) ? group.id : "custom";
    if (providerField.value === "custom") elements["custom-provider"].value = group.id;
  }
  updateModelForm();
  if (group && !group.models.some((item) => item.available) && group.id !== "offline") {
    elements["model-connection"].open = true;
  }
  setPickerPanel();
  elements["model-dialog"].showModal();
}

function setModelMutation(dialog, pending) {
  modelState.mutationPending = pending;
  dialog.setAttribute("aria-busy", String(pending));
  for (const field of dialog.querySelectorAll("button, select, input")) field.disabled = pending;
}

async function refreshAfterMutation(preferredId, notice) {
  try {
    const data = await request("/api/v1/models");
    setCatalog(data.models, preferredId);
  } catch {
    notice += " 暂未同步完整列表，刷新页面可重新加载。";
  }
  setNotice("model-feedback", notice);
}

async function addModel(event) {
  event.preventDefault();
  if (modelState.mutationPending) return;
  const dialog = elements["model-dialog"];
  const picker = elements["model-provider"].value;
  const custom = picker === "custom";
  const provider = custom ? elements["custom-provider"].value.trim() : picker;
  const model = elements["model-id"].value.trim();
  if (!provider || !model) {
    setNotice("model-error", "请填写厂商和模型 ID。");
    return;
  }
  const group = modelState.groups.get(provider);
  const payload = {
    provider,
    model,
    name: elements["model-name"].value.trim(),
    vendor_label: custom ? group?.label || provider : "",
    base_url: elements["custom-base-url"].value.trim(),
    api_key: elements["custom-api-key"].value.trim(),
  };
  setNotice("model-error");
  setModelMutation(dialog, true);
  try {
    const created = await request("/api/v1/models", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    setCatalog([...modelState.catalog.filter((item) => item.id !== created.id), created], created.id);
    const notice = created.available ? "已保存模型。" : "已保存模型，当前连接未就绪。";
    await refreshAfterMutation(created.id, notice);
  } catch (error) {
    if (error.status === 422) elements["model-connection"].open = true;
    setNotice("model-error", error.status ? error.message : "保存失败，连接已中断，请重试。");
    return;
  } finally {
    setModelMutation(dialog, false);
  }
  dialog.close();
  setPickerPanel("model");
}

function confirmDeleteModel(model) {
  modelState.toDelete = model;
  elements["delete-description"].textContent = "将从当前模型列表移除「" + model.name + "」。";
  setNotice("delete-error");
  setPickerPanel();
  elements["delete-dialog"].showModal();
}

async function deleteModel(event) {
  event.preventDefault();
  if (modelState.mutationPending || !modelState.toDelete) return;
  const model = modelState.toDelete;
  const dialog = elements["delete-dialog"];
  setNotice("delete-error");
  setModelMutation(dialog, true);
  try {
    await request("/api/v1/models/" + encodeURIComponent(model.id), { method: "DELETE" }).catch((error) => {
      if (error.status !== 404) throw error;
    });
    setCatalog(modelState.catalog.filter((item) => item.id !== model.id));
    await refreshAfterMutation("", "已移除模型。");
  } catch (error) {
    setNotice("delete-error", error.status ? error.message : "删除失败，连接已中断，请重试。");
    return;
  } finally {
    setModelMutation(dialog, false);
  }
  modelState.toDelete = null;
  dialog.close();
  setPickerPanel("model");
}

export function bindModelEvents() {
  elements["thinking-toggle"]?.addEventListener("click", () => {
    setThinkingEnabled(!state.thinkingEnabled);
  });
  for (const name of ["provider", "model", "execution"]) {
    elements[name + "-trigger"]?.addEventListener("click", () => setPickerPanel(state.openPanel === name ? "" : name));
  }
  elements["model-picker"]?.addEventListener("focusout", (event) => {
    if (event.relatedTarget && !elements["model-picker"].contains(event.relatedTarget) && state.openPanel !== "execution") {
      setPickerPanel();
    }
  });
  elements["model-picker"]?.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.openPanel) {
      event.preventDefault();
      setPickerPanel("", state.openPanel);
    }
  });
  elements["execution-control"]?.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.openPanel === "execution") {
      event.preventDefault();
      setPickerPanel("", "execution");
    }
  });
  elements["open-add-model"]?.addEventListener("click", openAddModel);
  elements["model-provider"]?.addEventListener("change", updateModelForm);
  elements["model-form"]?.addEventListener("submit", addModel);
  elements["cancel-model"]?.addEventListener("click", () => elements["model-dialog"].close());
  elements["delete-form"]?.addEventListener("submit", deleteModel);
  elements["cancel-delete"]?.addEventListener("click", () => {
    modelState.toDelete = null;
    elements["delete-dialog"].close();
  });
  for (const id of ["model-dialog", "delete-dialog"]) {
    const dialog = elements[id];
    dialog?.addEventListener("cancel", (event) => {
      if (modelState.mutationPending) event.preventDefault();
    });
    dialog?.addEventListener("close", () => {
      if (dialog.open) return;
      if (id === "model-dialog") elements["custom-api-key"].value = "";
      if (!state.openPanel && !elements["model-dialog"].open && !elements["delete-dialog"].open) {
        elements["model-trigger"].focus();
      }
    });
  }
}
