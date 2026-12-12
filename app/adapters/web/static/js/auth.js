/**
 * 用户认证（JWT 持久化、统一 fetch 封装、登录/邮箱注册/重置密码/修改密码/登出弹窗）。
 */

import { actions, authState, elements, setNotice, state } from "./state.js";

const AUTH_TOKEN_KEY = "myagent.auth.token";

export function readAuthToken() {
  try {
    return localStorage.getItem(AUTH_TOKEN_KEY) || "";
  } catch {
    return "";
  }
}

export function saveAuthToken(token = "") {
  authState.token = token;
  try {
    if (token) localStorage.setItem(AUTH_TOKEN_KEY, token);
    else localStorage.removeItem(AUTH_TOKEN_KEY);
  } catch {
    // 忽略浏览器存储限制
  }
}

// 启动时从本地恢复 JWT
authState.token = readAuthToken();

export function authHeaders(extra = {}) {
  const headers = { ...extra };
  if (authState.token) headers.Authorization = `Bearer ${authState.token}`;
  return headers;
}

export async function request(path, options = {}) {
  const headers = authHeaders(options.headers || {});
  if (
    typeof options.body === "string"
    && !Object.keys(headers).some((key) => key.toLowerCase() === "content-type")
  ) {
    headers["Content-Type"] = "application/json";
  }
  const mergedOptions = {
    ...options,
    headers,
  };
  const response = await fetch(path, mergedOptions);
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith("/api/auth/")) {
      handleUnauthorized(data?.error || "登录态已失效，请重新登录。");
    }
    const error = new Error(data?.error || "请求失败。");
    error.status = response.status;
    throw error;
  }
  if (data === null) throw new Error("服务返回了无法读取的响应。");
  return data;
}

export function renderAuthButton() {
  const btn = elements["open-auth"];
  if (!btn) return;
  btn.hidden = !authState.enabled;
  if (!authState.enabled) return;
  const username = authState.user?.username;
  elements["auth-button-label"].textContent = username || "登录 / 注册";
  elements.avatar.textContent = username ? username[0].toUpperCase() : "M";
}

export function syncInviteCodeUi() {
  const field = elements["reg-invite-field"];
  const input = elements["reg-invite-code"];
  const required = Boolean(authState.inviteCodeRequired);
  if (field) field.hidden = !required;
  if (input) input.required = required;
  const subtitle = elements["auth-subtitle"];
  subtitle.hidden = authState.activeTab !== "register" || Boolean(authState.user);
  subtitle.textContent = required ? "注册需要管理员提供的邀请码和邮箱验证码。" : "使用邮箱验证码创建新账号。";
}

const INVITE_STATUS_LABELS = {
  active: "可用",
  exhausted: "已用完",
  expired: "已过期",
  revoked: "已停用",
};

function formatInviteTime(iso) {
  if (!iso) return "永不过期";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return String(iso);
  return date.toLocaleDateString("zh-CN", { year: "numeric", month: "2-digit", day: "2-digit" });
}

async function copyText(text) {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  document.execCommand("copy");
  ta.remove();
}

function renderInviteCodes(items) {
  const listEl = elements["invite-list"];
  if (!listEl) return;
  listEl.replaceChildren();
  if (!items || items.length === 0) {
    const empty = document.createElement("p");
    empty.className = "field-note invite-empty";
    empty.textContent = "暂无邀请码，点击上方按钮生成一个新邀请码。";
    listEl.appendChild(empty);
    return;
  }

  for (const item of items) {
    const row = document.createElement("div");
    row.className = "invite-item";

    const top = document.createElement("div");
    top.className = "invite-item-top";

    const codeWrap = document.createElement("div");
    codeWrap.className = "invite-code-wrap";

    const codeEl = document.createElement("code");
    codeEl.className = "invite-code-text";
    codeEl.textContent = item.code;

    const badge = document.createElement("span");
    badge.className = `invite-status-badge status-${item.status}`;
    badge.textContent = INVITE_STATUS_LABELS[item.status] || item.status;

    codeWrap.append(codeEl, badge);

    const actionsWrap = document.createElement("div");
    actionsWrap.className = "invite-item-actions";

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "side-action-btn";
    copyBtn.textContent = "复制";
    copyBtn.addEventListener("click", async () => {
      try {
        await copyText(item.code);
        setNotice("invite-error");
        setNotice("invite-success", `已复制邀请码：${item.code}`);
      } catch {
        setNotice("invite-error", "复制失败，请手动选中复制。");
      }
    });
    actionsWrap.appendChild(copyBtn);

    if (item.status === "active") {
      const revokeBtn = document.createElement("button");
      revokeBtn.type = "button";
      revokeBtn.className = "side-action-btn invite-revoke-btn";
      revokeBtn.textContent = "停用";
      revokeBtn.addEventListener("click", async () => {
        revokeBtn.disabled = true;
        setNotice("invite-error");
        setNotice("invite-success");
        try {
          await request(`/api/auth/invite-codes/${encodeURIComponent(item.id)}/revoke`, { method: "POST" });
          setNotice("invite-success", `已停用邀请码：${item.code}`);
          await loadInviteCodes();
        } catch (error) {
          revokeBtn.disabled = false;
          setNotice("invite-error", error.message || "停用邀请码失败。");
        }
      });
      actionsWrap.appendChild(revokeBtn);
    }

    top.append(codeWrap, actionsWrap);

    const meta = document.createElement("div");
    meta.className = "invite-item-meta";
    const parts = [
      `已用 ${item.used_count}/${item.max_uses}`,
      item.expires_at ? `有效期至 ${formatInviteTime(item.expires_at)}` : "永不过期",
    ];
    if (item.note) parts.push(`备注：${item.note}`);
    if (item.last_used_by) parts.push(`最近使用：${item.last_used_by}`);
    meta.textContent = parts.join(" · ");

    row.append(top, meta);
    listEl.appendChild(row);
  }
}

export async function loadInviteCodes() {
  const section = elements["auth-invite-admin"];
  if (!section || !authState.user || !authState.isAdmin) return;
  try {
    const data = await request("/api/auth/invite-codes");
    renderInviteCodes(data.items || []);
  } catch (error) {
    setNotice("invite-error", error.message || "加载邀请码列表失败。");
  }
}

export function setAuthTab(tab) {
  authState.activeTab = tab;
  syncInviteCodeUi();
  elements["auth-tab-reset"].hidden = tab !== "reset";
  elements["auth-tab-register"].hidden = tab === "reset";
  setNotice("auth-error");
  setNotice("auth-success");
  const tabs = ["login", "register", "reset"];
  for (const name of tabs) {
    const tabBtn = elements[`auth-tab-${name}`];
    const form = elements[`auth-${name}-form`];
    if (tabBtn) tabBtn.setAttribute("aria-selected", String(name === tab));
    if (form) form.hidden = name !== tab;
  }
}

export function openAuthDialog(tab = "login", notice = "") {
  const dialog = elements["auth-dialog"];
  if (!dialog) return;
  syncInviteCodeUi();
  const loggedIn = Boolean(authState.user);
  const required = authState.required && !loggedIn;
  dialog.dataset.guest = String(!loggedIn);
  dialog.dataset.required = String(required);
  elements["auth-dialog-title"].textContent = loggedIn ? "账号与安全" : "MyAgent";
  elements["close-auth"].hidden = required;
  elements["auth-guest-view"].hidden = loggedIn;
  elements["auth-user-view"].hidden = !loggedIn;
  const showAdminInvites = loggedIn && Boolean(authState.isAdmin);
  dialog.classList.toggle("is-admin-open", showAdminInvites);
  if (elements["auth-invite-admin"]) {
    elements["auth-invite-admin"].hidden = !showAdminInvites;
  }
  if (loggedIn) {
    elements["auth-profile-username"].textContent = authState.user.username;
    elements["auth-profile-email"].textContent = authState.user.email;
    setNotice("auth-account-error");
    setNotice("auth-account-success");
    setNotice("invite-error");
    setNotice("invite-success");
    if (showAdminInvites) {
      loadInviteCodes();
    }
  } else {
    setAuthTab(tab);
    if (notice) setNotice("auth-error", notice);
  }
  if (!dialog.open) dialog.showModal();
  if (!loggedIn && !matchMedia("(pointer: coarse)").matches) {
    dialog.querySelector("form:not([hidden]) input:not([type=hidden]):not([hidden] *)")?.focus();
  }
}

export function handleUnauthorized(message) {
  saveAuthToken("");
  authState.user = null;
  authState.isAdmin = !authState.required;
  actions.clearUserFileUiState();
  renderAuthButton();
  actions.renderModelPicker();
  if (authState.enabled) {
    openAuthDialog("login", message);
  }
}

function startCodeCooldown(kind, buttonId, defaultLabel) {
  const btn = elements[buttonId];
  if (!btn) return;
  let remain = 60;
  authState.cooldowns[kind] = remain;
  btn.disabled = true;
  btn.textContent = `${remain}s 后重发`;
  const timer = setInterval(() => {
    remain -= 1;
    authState.cooldowns[kind] = remain;
    if (remain <= 0) {
      clearInterval(timer);
      btn.disabled = false;
      btn.textContent = defaultLabel;
    } else {
      btn.textContent = `${remain}s 后重发`;
    }
  }, 1000);
}

async function handleSendEmailCode(kind, emailInputId, buttonId, defaultLabel) {
  setNotice("auth-error");
  setNotice("auth-success");
  const email = (elements[emailInputId]?.value || "").trim();
  if (!email) {
    setNotice("auth-error", "请先输入电子邮箱地址。");
    return;
  }
  let invite_code = "";
  if (kind === "register" && authState.inviteCodeRequired) {
    invite_code = (elements["reg-invite-code"]?.value || "").trim();
    if (!invite_code) {
      setNotice("auth-error", "请先输入管理员提供的邀请码。");
      elements["reg-invite-code"]?.focus();
      return;
    }
  }
  const btn = elements[buttonId];
  btn.disabled = true;
  try {
    const endpoint = kind === "reset" ? "/api/auth/forgot-password" : "/api/auth/send-code";
    const payload = kind === "reset" ? { email } : { email, purpose: "register", invite_code };
    const res = await request(endpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    setNotice("auth-success", res.message || "验证码已发送，请查收邮箱。");
    startCodeCooldown(kind, buttonId, defaultLabel);
  } catch (error) {
    btn.disabled = false;
    setNotice("auth-error", error.message || "发送验证码失败。");
  }
}

export function bindAuthEvents() {
  if (!elements["auth-dialog"]) return;
  elements["open-auth"]?.addEventListener("click", () => openAuthDialog("login"));
  elements["close-auth"]?.addEventListener("click", () => {
    if (authState.required && !authState.user) return;
    elements["auth-dialog"].close();
  });
  elements["auth-dialog"].addEventListener("cancel", (event) => {
    if (authState.required && !authState.user) event.preventDefault();
  });
  for (const name of ["login", "register", "reset"]) {
    elements[`auth-tab-${name}`]?.addEventListener("click", () => setAuthTab(name));
  }
  elements["goto-forgot"]?.addEventListener("click", () => setAuthTab("reset"));
  elements["back-to-login"]?.addEventListener("click", () => setAuthTab("login"));

  elements["reg-send-code"]?.addEventListener("click", () =>
    handleSendEmailCode("register", "reg-email", "reg-send-code", "发送验证码"),
  );
  elements["reset-send-code"]?.addEventListener("click", () =>
    handleSendEmailCode("reset", "reset-email", "reset-send-code", "发送重置码"),
  );

  elements["auth-login-form"]?.addEventListener("submit", async (event) => {
    event.preventDefault();
    setNotice("auth-error");
    setNotice("auth-success");
    const username = elements["login-username"].value.trim();
    const password = elements["login-password"].value;
    try {
      const data = await request("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, password }),
      });
      saveAuthToken(data.access_token);
      authState.user = data.user;
      authState.isAdmin = Boolean(data.user?.is_admin);
      renderAuthButton();
      elements["auth-login-form"].reset();
      elements["auth-dialog"].close();
      state.sessions = [];
      actions.clearUserFileUiState();
      await Promise.all([actions.loadStatus(), actions.loadHistory()]);
    } catch (error) {
      setNotice("auth-error", error.message || "登录失败。");
    }
  });

  elements["auth-register-form"]?.addEventListener("submit", async (event) => {
    event.preventDefault();
    setNotice("auth-error");
    setNotice("auth-success");
    const invite_code = (elements["reg-invite-code"]?.value || "").trim();
    const username = elements["reg-username"].value.trim();
    const email = elements["reg-email"].value.trim();
    const code = elements["reg-code"].value.trim();
    const password = elements["reg-password"].value;
    if (authState.inviteCodeRequired && !invite_code) {
      setNotice("auth-error", "请输入注册邀请码。");
      elements["reg-invite-code"]?.focus();
      return;
    }
    try {
      const data = await request("/api/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ username, email, code, password, invite_code }),
      });
      saveAuthToken(data.access_token);
      authState.user = data.user;
      authState.isAdmin = Boolean(data.user?.is_admin);
      renderAuthButton();
      elements["auth-register-form"].reset();
      elements["auth-dialog"].close();
      state.sessions = [];
      actions.clearUserFileUiState();
      await Promise.all([actions.loadStatus(), actions.loadHistory()]);
    } catch (error) {
      setNotice("auth-error", error.message || "注册失败。");
    }
  });

  elements["auth-reset-form"]?.addEventListener("submit", async (event) => {
    event.preventDefault();
    setNotice("auth-error");
    setNotice("auth-success");
    const email = elements["reset-email"].value.trim();
    const code = elements["reset-code"].value.trim();
    const new_password = elements["reset-password"].value;
    try {
      const res = await request("/api/auth/reset-password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, code, new_password }),
      });
      elements["auth-reset-form"].reset();
      setAuthTab("login");
      setNotice("auth-success", res.message || "密码已重置，请使用新密码登录。");
    } catch (error) {
      setNotice("auth-error", error.message || "重置密码失败。");
    }
  });

  elements["auth-change-pw-form"]?.addEventListener("submit", async (event) => {
    event.preventDefault();
    setNotice("auth-account-error");
    setNotice("auth-account-success");
    const old_password = elements["change-old-password"].value;
    const new_password = elements["change-new-password"].value;
    try {
      const data = await request("/api/auth/change-password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ old_password, new_password }),
      });
      saveAuthToken(data.access_token);
      authState.user = data.user;
      elements["auth-change-pw-form"].reset();
      setNotice("auth-account-success", "密码修改成功，旧令牌已失效。");
    } catch (error) {
      setNotice("auth-account-error", error.message || "修改密码失败。");
    }
  });

  elements["invite-refresh-btn"]?.addEventListener("click", () => {
    setNotice("invite-error");
    setNotice("invite-success");
    loadInviteCodes();
  });

  elements["invite-create-form"]?.addEventListener("submit", async (event) => {
    event.preventDefault();
    setNotice("invite-error");
    setNotice("invite-success");
    const maxUsesRaw = Number.parseInt(elements["invite-max-uses"]?.value || "1", 10);
    const expireRaw = (elements["invite-expire-days"]?.value || "").trim();
    const note = (elements["invite-note"]?.value || "").trim();
    const payload = {
      max_uses: Number.isFinite(maxUsesRaw) ? maxUsesRaw : 1,
      expires_in_days: expireRaw ? Number.parseInt(expireRaw, 10) : null,
      note,
    };
    const submitBtn = elements["invite-create-submit"];
    if (submitBtn) submitBtn.disabled = true;
    try {
      const created = await request("/api/auth/invite-codes", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (elements["invite-note"]) elements["invite-note"].value = "";
      let copiedHint = "";
      try {
        await copyText(created.code);
        copiedHint = "（已复制到剪贴板）";
      } catch {
        copiedHint = "";
      }
      setNotice("invite-success", `已生成邀请码：${created.code}${copiedHint}`);
      await loadInviteCodes();
    } catch (error) {
      setNotice("invite-error", error.message || "生成邀请码失败。");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  elements["auth-logout-btn"]?.addEventListener("click", async () => {
    try {
      await request("/api/auth/logout", { method: "POST" });
    } catch {
      // 忽略网络错误，直接清理本地令牌
    }
    saveAuthToken("");
    authState.user = null;
    authState.isAdmin = !authState.required;
    state.sessions = [];
    actions.clearUserFileUiState();
    renderAuthButton();
    actions.renderModelPicker();
    actions.renderHistory();
    if (authState.required) {
      openAuthDialog("login", "已退出登录，请重新登录。");
    } else {
      elements["auth-dialog"].close();
    }
  });
}
