// api.js —— 与中转站（gemini2api）admin API 的对接封装
import { t } from "./i18n.js";

async function getConfig() {
  const defaults = {
    baseUrl: "",
    apiKey: "",
    accountId: "",
    intervalSeconds: 60,
    cooldownSeconds: 120,
  };
  const local = await chrome.storage.local.get(defaults);
  if (local.baseUrl) return local;
  const sync = await chrome.storage.sync.get(defaults);
  if (sync.baseUrl) {
    await chrome.storage.local.set(sync);
    return sync;
  }
  return local;
}

function normalizeBase(baseUrl) {
  return (baseUrl || "").replace(/\/+$/, "");
}

function authHeaders(apiKey) {
  const h = { "Content-Type": "application/json" };
  if (apiKey) h["Authorization"] = `Bearer ${apiKey}`;
  return h;
}

// 插件身份请求头：gemini2api ≥ 1.6.44 看到它就把该账号标成「浏览器保活」、不再由服务端轮换
// （避免两边各自换 PSIDTS 互相顶掉）；旧服务端会忽略这个头。
const KEEPALIVE_HEADER = "X-Gemini2API-Keepalive";
// 首次导入 / 手动救火后交给服务端轮换：服务端看到这个值会把账号记成 server。
const KEEPALIVE_SERVER = "server";

function keepaliveHeaderValue(version = chrome.runtime.getManifest().version) {
  return `gemini2api-plugin/${version}`;
}

/** 提交 cookie 用的请求头。默认 server：插件只负责首次导入，后续轮换交给服务端。 */
function submitHeaders(apiKey, mode = KEEPALIVE_SERVER) {
  const value = mode === KEEPALIVE_SERVER ? KEEPALIVE_SERVER : keepaliveHeaderValue();
  return { ...authHeaders(apiKey), [KEEPALIVE_HEADER]: value };
}

async function httpError(resp) {
  const body = (await resp.text()).slice(0, 120);
  return t("errHttpStatus", String(resp.status), body);
}

async function fetchStatus(cfg) {
  const base = normalizeBase(cfg.baseUrl);
  if (!base) return { ok: false, error: t("errNoBaseUrl") };
  try {
    const resp = await fetch(`${base}/admin/status`, {
      method: "GET",
      headers: authHeaders(cfg.apiKey),
      cache: "no-store",
    });
    if (!resp.ok) return { ok: false, error: await httpError(resp) };
    const data = await resp.json().catch(() => null);
    const accounts = data?.accounts;
    // 只有服务端明确返回 [] 才表示无账号。登录页、代理占位响应等不能被误当成空站。
    if (!Array.isArray(accounts) || accounts.some((a) =>
      typeof a?.id !== "string" || !a.id.trim() || (a.psid != null && typeof a.psid !== "string")
    ) || new Set(accounts.map((a) => a.id)).size !== accounts.length) {
      return { ok: false, error: t("errStatusResponseInvalid") };
    }
    return { ok: true, accounts, raw: data };
  } catch (e) {
    return { ok: false, error: t("errRequestFail", e.message) };
  }
}

function cookiePayload(psid, psidts, cookies, authUser = null, expectedEmail = "") {
  const payload = { psid, psidts: psidts || "" };
  if (Array.isArray(cookies) && cookies.length) payload.cookies = cookies;
  if (Number.isInteger(authUser) && authUser >= 0 && authUser <= 100) payload.auth_user = authUser;
  if (typeof expectedEmail === "string" && expectedEmail.includes("@")) payload.expected_email = expectedEmail;
  return payload;
}

/**
 * 提交 cookie：有账号 ID 走 PUT /admin/accounts/{id}/cookies，没有走 POST /admin/reload-cookies。
 * cookies 是 readGeminiSession() 读到的完整 cookie 列表（字段名照 chrome.cookies.Cookie）：
 * 非空就在 { psid, psidts } 之外带上 cookies（gemini2api ≥ 1.6.53 用它整套换上，含 gemini.google.com
 * 的 OSID；旧中转站按 pydantic 默认忽略未知字段，无需版本协商）；为空 / null 时照 1.3.0 只发 psid/psidts。
 */
async function submitCookies(cfg, accountId, psid, psidts, cookies = null, authUser = null, expectedEmail = "") {
  const base = normalizeBase(cfg.baseUrl);
  if (!base) return { ok: false, error: t("errNoBaseUrl") };
  const body = JSON.stringify(cookiePayload(psid, psidts, cookies, authUser, expectedEmail));

  if (accountId) {
    try {
      const resp = await fetch(`${base}/admin/accounts/${encodeURIComponent(accountId)}/cookies`, {
        method: "PUT",
        headers: submitHeaders(cfg.apiKey, KEEPALIVE_SERVER),
        body,
        redirect: "error",
      });
      if (resp.ok) return { ok: true, via: `PUT accounts/${accountId}` };
      if (resp.status === 404) {
        return { ok: false, error: t("errAccountNotFound", accountId) };
      }
      if (resp.status === 409) return { ok: false, error: t("errAccountIdentityMismatch") };
      // 服务端的校验错误可能回显请求体；不要把原文带到界面或日志。
      return { ok: false, error: t("errPutFail", String(resp.status)) };
    } catch (e) {
      return { ok: false, error: t("errPutRequestFail", e.message) };
    }
  }

  try {
    const resp = await fetch(`${base}/admin/reload-cookies`, {
      method: "POST",
      headers: submitHeaders(cfg.apiKey, KEEPALIVE_SERVER),
      body,
      redirect: "error",
    });
    if (resp.ok) return { ok: true, via: "POST reload-cookies" };
    return { ok: false, error: t("errReloadFail", String(resp.status)) };
  } catch (e) {
    return { ok: false, error: t("errReloadRequestFail", e.message) };
  }
}

const ACCOUNT_STATES = new Set(["active", "expired", "disabled", "refreshing", "unhealthy"]);

function knownAccountStatus(status) {
  return ACCOUNT_STATES.has(status) ? status : "";
}

async function checkAccount(cfg, accountId) {
  const base = normalizeBase(cfg.baseUrl);
  if (!base || !accountId) return { ok: false, error: t("errMissingConfig") };
  try {
    const resp = await fetch(`${base}/admin/accounts/${encodeURIComponent(accountId)}/check`, {
      method: "GET",
      headers: authHeaders(cfg.apiKey),
    });
    if (!resp.ok) return { ok: false, error: await httpError(resp) };
    const data = await resp.json();
    const reported = knownAccountStatus(data.status);
    const status = data.valid === false && (!reported || reported === "active")
      ? "expired"
      : reported || (data.valid === true ? "active" : "");
    return { ok: true, status, valid: data.valid, raw: data };
  } catch (e) {
    return { ok: false, error: t("errRequestFail", e.message) };
  }
}

/**
 * 用户确认后，调用中转站的新增账号接口。绑定必须使用服务端返回的 ID，
 * 用户在侧栏填写的文本只作可选标签。创建成功不保证账号已激活。
 */
async function createAccount(cfg, label, psid, psidts, cookies = null, proxy = "", authUser = null,
                             expectedEmail = "") {
  const base = normalizeBase(cfg.baseUrl);
  if (!base) return { ok: false, error: t("errNoBaseUrl") };
  const payload = cookiePayload(psid, psidts, cookies, authUser, expectedEmail);
  if (typeof label === "string" && label.trim()) payload.label = label.trim();
  if (typeof proxy === "string" && proxy.trim()) payload.proxy = proxy.trim();
  try {
    const resp = await fetch(`${base}/admin/accounts`, {
      method: "POST",
      headers: submitHeaders(cfg.apiKey),
      body: JSON.stringify(payload),
      redirect: "error",
    });
    if (resp.status === 409) return { ok: false, error: t("errAccountIdentityMismatch") };
    if (resp.status === 503) return { ok: false, error: t("errBrowserSessionUnavailable") };
    if (!resp.ok) return { ok: false, error: t("errCreateFail", String(resp.status)) };
    const data = await resp.json().catch(() => null);
    const account = data?.account;
    if (data?.status !== "ok" || typeof account?.id !== "string" || !account.id.trim()) {
      return { ok: false, error: t("errCreateResponseInvalid") };
    }
    return {
      ok: true,
      accountId: account.id,
      status: knownAccountStatus(account.status),
      label: typeof account.email === "string" && account.email.includes("@")
        ? account.email
        : typeof account.label === "string" && account.label.includes("@")
          ? account.label
          : "",
    };
  } catch {
    return { ok: false, error: t("errCreateRequestFail") };
  }
}

/**
 * 面板导入时填写的代理出口：账号已存在时走 PATCH，只改 proxy，不碰 Cookie / 标签 / 保活方式。
 * 新建账号的代理已经在 POST /admin/accounts 的 payload 里，不需要再调这个。
 */
async function updateAccountProxy(cfg, accountId, proxy) {
  const base = normalizeBase(cfg.baseUrl);
  if (!base) return { ok: false, error: t("errNoBaseUrl") };
  if (!accountId) return { ok: false, error: t("errMissingConfig") };
  try {
    const resp = await fetch(`${base}/admin/accounts/${encodeURIComponent(accountId)}/proxy`, {
      method: "PATCH",
      headers: submitHeaders(cfg.apiKey),
      body: JSON.stringify({ proxy: String(proxy || "") }),
      redirect: "error",
    });
    if (!resp.ok) return { ok: false, error: await httpError(resp) };
    return { ok: true };
  } catch (e) {
    return { ok: false, error: t("errRequestFail", e.message) };
  }
}

export {
  getConfig,
  fetchStatus,
  submitCookies,
  checkAccount,
  createAccount,
  updateAccountProxy,
  normalizeBase,
  KEEPALIVE_HEADER,
  keepaliveHeaderValue,
};
