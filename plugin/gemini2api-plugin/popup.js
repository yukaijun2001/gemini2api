// popup.js —— 状态面板：展示账号状态、本地 Cookie、动作日志，手动触发检查/刷新
import { getConfig, fetchStatus } from "./api.js";
import {
  readGeminiSession, readGeminiPageIdentity, isSameAccount, maskCookie, hasGeminiOsid, toCookieHeader,
} from "./cookies.js";
import { t, localizePage, accountStatusText, escapeHtml } from "./i18n.js";
import { displayStatus, isSyncTriggerCookie } from "./sync.js";

const $ = (id) => document.getElementById(id);
let showFullCookie = false;
let cookieRenderId = 0;
let renderedCookieSet = null;
let copyAttempt = 0;

async function copyCookieSet() {
  const text = toCookieHeader(renderedCookieSet);
  if (!text) return;
  const renderId = cookieRenderId;
  const attempt = ++copyAttempt;
  const msg = $("cookieCopyMsg");
  msg.textContent = "";
  let copied;
  try {
    await navigator.clipboard.writeText(text);
    copied = true;
  } catch {
    copied = false;
  }
  if (renderId !== cookieRenderId || attempt !== copyAttempt) return;
  msg.className = `ck-match ${copied ? "ck-ok" : "ck-miss"}`;
  msg.textContent = t(copied ? "copyCookieSetDone" : "copyCookieSetFail");
}

function statusLabel(status, coolingDown) {
  const text = accountStatusText(status, coolingDown);
  let cls = "expired";
  if (coolingDown || status === "expired" || status === "disabled") cls = "expired";
  else if (status === "active" || status === "refreshing") cls = "active";
  else if (status === "unhealthy") cls = "unhealthy";
  return { cls, text };
}

async function renderAccounts(silent = false) {
  const box = $("accounts");
  const cfg = await getConfig();
  if (!cfg.baseUrl) {
    box.innerHTML = `<div class="empty">${escapeHtml(t("noRelayConfigured"))}</div>`;
    return;
  }
  if (!silent) box.innerHTML = `<div class="empty">${escapeHtml(t("querying"))}</div>`;
  const st = await fetchStatus(cfg);
  if (!st.ok) {
    box.innerHTML = `<div class="empty" style="color:#d93025">${escapeHtml(t("queryFailed", st.error))}</div>`;
    return;
  }
  let list = st.accounts;
  if (cfg.accountId) list = list.filter((a) => a.id === cfg.accountId);
  if (!list.length) {
    const text = st.accounts.length ? t("relayNoAccount", cfg.accountId) : t("noAccounts");
    box.innerHTML = `<div class="empty">${escapeHtml(text)}</div>`;
    return;
  }
  box.innerHTML = list.map((a) => {
    // displayStatus：仍报 active 但 is_healthy === false 时，旧中转站显示「会话失效」（红色），
    // ≥ 1.6.44 显示「不健康」（橙色，中转站自身的问题，插件不救）
    const { cls, text: label } = statusLabel(displayStatus(a), a.cooling_down);
    const id = escapeHtml(a.id);
    const email = typeof a.email === "string" && a.email.includes("@")
      ? a.email
      : typeof a.label === "string" && a.label.includes("@") ? a.label : "";
    const name = escapeHtml(email || t("emailNotDetected"));
    const idLine = email ? `<div class="cookie">ID ${id}</div>` : "";
    const ck = a.psid ? `<div class="cookie">PSID ${escapeHtml(maskCookie(a.psid, t("cookieEmpty")))}</div>` : "";
    return `<div class="acct"><div><b>${name}</b>${idLine}${ck}</div><span class="badge ${cls}">${escapeHtml(label)}</span></div>`;
  }).join("");
}

async function renderLog() {
  const { actionLog = [] } = await chrome.storage.local.get("actionLog");
  const el = $("log");
  if (!actionLog.length) { el.innerHTML = `<div class="empty">${escapeHtml(t("noLogEntries"))}</div>`; return; }
  el.innerHTML = actionLog.map((e) =>
    `<div class="line ${escapeHtml(e.level)}">${escapeHtml(e.ts)} · ${escapeHtml(e.msg)}</div>`
  ).join("");
}

async function renderCookie() {
  const renderId = ++cookieRenderId;
  const copy = $("copyCookieSet");
  const match = $("cookieMatch");
  renderedCookieSet = null;
  copy.disabled = true;
  $("cookieCopyMsg").textContent = "";
  match.textContent = "";

  let session;
  try {
    session = await readGeminiSession();
  } catch {
    if (renderId !== cookieRenderId) return;
    match.className = "ck-match ck-warn";
    match.textContent = t("notLoggedInGemini");
    return;
  }
  let pageEmail = "";
  try {
    pageEmail = await readGeminiPageIdentity(session.context);
  } catch {
    pageEmail = "";
  }
  const { psid, psidts, cookies } = session;
  if (renderId !== cookieRenderId) return; // 切换显示模式及 Cookie 变化都可能触发并发读取
  const empty = t("cookieEmpty");
  const fmt = (v) => v ? escapeHtml(showFullCookie ? v : maskCookie(v, empty)) : null;
  const row = (name, v) => {
    if (!v) return `<div class="ck-row"><span class="ck-name">${escapeHtml(name)}</span><span class="ck-val ck-miss">${escapeHtml(t("cookieNotRead"))}</span></div>`;
    return `<div class="ck-row"><span class="ck-name">${escapeHtml(name)} <span class="ck-ok">${escapeHtml(t("cookieChars", String(v.length)))}</span></span><span class="ck-val">${fmt(v)}</span></div>`;
  };

  $("cookieValues").innerHTML = row("__Secure-1PSID", psid) + row("__Secure-1PSIDTS", psidts);
  $("cookieSetLine").hidden = !psid;
  renderedCookieSet = psid && cookies?.length ? cookies : null;
  const count = $("cookieSetCount");
  const osid = hasGeminiOsid(renderedCookieSet);
  count.className = `ck-val ${renderedCookieSet ? (osid ? "ck-ok" : "ck-warn") : "ck-miss"}`;
  count.textContent = renderedCookieSet ? t(osid ? "cookieSetRead" : "cookieSetReadNoOsid", String(cookies.length)) : t("cookieNotRead");
  $("cookieSetHint").textContent = renderedCookieSet && !osid ? t("cookieSetNoOsidHint") : "";
  copy.disabled = !renderedCookieSet;

  // 复制内容和个数取自同一份快照；中转站的提示单独加载，不阻塞本地显示及复制。
  const setMatch = (level, text) => {
    match.className = `ck-match ck-${level}`;
    match.textContent = text;
  };
  if (!psid) {
    setMatch("miss", t("notLoggedInGemini"));
    return;
  }
  if (pageEmail) {
    setMatch("ok", pageEmail);
  } else {
    setMatch("warn", t("errGeminiIdentity"));
  }
  const cfg = await getConfig();
  if (renderId !== cookieRenderId || !cfg.baseUrl) return;
  const st = await fetchStatus(cfg);
  if (renderId !== cookieRenderId || !st.ok) return;
  if (cfg.accountId) {
    const account = st.accounts.find((a) => a.id === cfg.accountId);
    if (!account) setMatch("miss", t("relayNoAccount", cfg.accountId));
    else if (isSameAccount(psid, account.psid)) setMatch("ok", t("cookieMatchOk", cfg.accountId));
    else setMatch("warn", t("cookieMismatchWarn", cfg.accountId));
  } else {
    const matches = st.accounts.filter((a) => isSameAccount(psid, a.psid));
    if (matches.length === 1) setMatch("ok", t("autoMatchOk", matches[0].id));
    else setMatch("miss", t("noAccountIdMismatch"));
  }
}

async function loadAccountId() {
  const cfg = await getConfig();
  $("accountId").value = cfg.accountId || "";
}

function bindMsg(text, ok) {
  const el = $("bindMsg");
  el.textContent = text;
  el.className = "bind-msg " + (ok ? "ok" : "err");
}

async function saveAccountId() {
  const accountId = $("accountId").value.trim();
  await chrome.storage.local.set({ accountId });
  bindMsg(accountId ? t("boundAccount", accountId) : t("clearedBinding"), true);
  await refreshAll();
}

async function refreshAll() {
  await loadAccountId();
  await Promise.all([renderAccounts(), renderLog(), renderCookie()]);
}

function updateToggleCookieLabel() {
  $("toggleCookie").textContent = t(showFullCookie ? "toggleCookieHide" : "toggleCookieShow");
}

$("openOptions").addEventListener("click", () => chrome.runtime.openOptionsPage());
$("saveAccountId").addEventListener("click", saveAccountId);
$("accountId").addEventListener("keydown", (e) => {
  if (e.key === "Enter") saveAccountId();
});
$("readCookie").addEventListener("click", () => renderCookie());
$("copyCookieSet").addEventListener("click", copyCookieSet);
$("toggleCookie").addEventListener("click", () => {
  showFullCookie = !showFullCookie;
  updateToggleCookieLabel();
  renderCookie();
});
$("clearLog").addEventListener("click", async () => {
  await chrome.runtime.sendMessage({ type: "clear-log" });
  await renderLog();
});
$("pollNow").addEventListener("click", async () => {
  $("pollNow").textContent = t("checking");
  await chrome.runtime.sendMessage({ type: "poll-now" });
  await refreshAll();
  $("pollNow").textContent = t("pollNow");
});
$("refreshNow").addEventListener("click", async () => {
  const btn = $("refreshNow");
  if (btn.disabled || !confirm(t("confirmRefresh"))) return;
  const msg = $("actionMsg");
  msg.textContent = "";
  msg.className = "action-msg";
  btn.textContent = t("processing");
  btn.disabled = true;
  try {
    let result = await chrome.runtime.sendMessage({ type: "refresh-now" });
    if (result?.reason === "no-accounts" && confirm(t("confirmCreateAccount"))) {
      result = await chrome.runtime.sendMessage({ type: "refresh-now", createIfEmpty: true });
    }
    if (!result?.ok) {
      msg.className = "action-msg ck-miss";
      msg.textContent = t("forceRefreshFailed", result?.error || t("statusUnknown"));
      return;
    }
    const done = t(result.created ? "forceRefreshDoneCreated" : "forceRefreshDone", result.accountId);
    const active = result.status === "active";
    msg.className = `action-msg ${active ? "ck-ok" : "ck-warn"}`;
    msg.textContent = active ? done : `${done} · ${t("forceRefreshStatus", accountStatusText(result.status))}`;
  } catch {
    msg.className = "action-msg ck-miss";
    msg.textContent = t("forceRefreshFailed", t("statusUnknown"));
  } finally {
    btn.textContent = t("refreshNow");
    btn.disabled = false;
    // 更新其他区域失败也不覆盖这次操作的结果。
    refreshAll().catch(() => {});
  }
});

$("createAccount").addEventListener("click", async () => {
  const btn = $("createAccount");
  if (btn.disabled || !confirm(t("confirmCreateAnotherAccount"))) return;
  const msg = $("actionMsg");
  msg.textContent = "";
  msg.className = "action-msg";
  btn.textContent = t("processing");
  btn.disabled = true;
  try {
    const result = await chrome.runtime.sendMessage({ type: "create-account", tabId: null });
    if (!result?.ok) {
      msg.className = "action-msg ck-miss";
      msg.textContent = t("forceRefreshFailed", result?.error || t("statusUnknown"));
      return;
    }
    const done = t("forceRefreshDoneCreated", result.accountId);
    const active = result.status === "active";
    msg.className = `action-msg ${active ? "ck-ok" : "ck-warn"}`;
    msg.textContent = active ? done : `${done} · ${t("forceRefreshStatus", accountStatusText(result.status))}`;
  } catch {
    msg.className = "action-msg ck-miss";
    msg.textContent = t("forceRefreshFailed", t("statusUnknown"));
  } finally {
    btn.textContent = t("createAccountBtn");
    btn.disabled = false;
    refreshAll().catch(() => {});
  }
});

document.addEventListener("DOMContentLoaded", () => {
  localizePage();
  updateToggleCookieLabel();
  refreshAll();
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.actionLog) renderLog();
  if (area === "local" && changes.accountId) {
    loadAccountId();
    renderAccounts(true);
    renderCookie();
  }
});

const PANEL_REFRESH_MS = 15000;
setInterval(() => {
  if (document.visibilityState === "visible") renderAccounts(true);
}, PANEL_REFRESH_MS);

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") refreshAll();
});

// 与主动同步同一口径（PSID/PSIDTS + gemini.google.com 的 OSID）；*PSIDCC 每次请求都变，不跟着重读
chrome.cookies.onChanged.addListener((info) => {
  if (isSyncTriggerCookie(info.cookie)) renderCookie();
});
