// cookies.js —— 读取 Gemini 的 HttpOnly 认证 Cookie
//
// chrome.cookies API（配 cookies 权限 + google.com host_permissions）可以读取
// HttpOnly cookie，这是它区别于网页 document.cookie 的关键能力，也是本插件成立的前提。

const GEMINI_URL = "https://gemini.google.com";
// 「浏览器打开 Gemini 时会发哪些 cookie」以这个 URL 为准：.google.com 域 cookie（SID、HSID、
// __Secure-3PSID、*PSIDCC……）+ gemini.google.com 自己的 host-only cookie（OSID / __Secure-OSID）
const GEMINI_APP_URL = "https://gemini.google.com/app";
const GEMINI_HOST = "gemini.google.com";

// Gemini Web 认证所需的两个核心 cookie
const COOKIE_PSID = "__Secure-1PSID";
const COOKIE_PSIDTS = "__Secure-1PSIDTS";
// gemini.google.com 的 host-only 会话 cookie。谷歌 2026-11-20 改版后只带 PSID/PSIDTS 打开 /app
// 会被 302 到登录页（中转站以为初始化成功，实际是未登录访客），必须连同它们一起给中转站。
// 别的谷歌服务（mail、myaccount……）也各有一份同名的 OSID，只认 gemini.google.com 的。
const GEMINI_OSID_COOKIES = ["OSID", "__Secure-OSID"];

const GEMINI_CONTEXT_ERRORS = Object.freeze({
  NO_TAB: "no-gemini-tab",
  AMBIGUOUS: "ambiguous-gemini-tabs",
  NO_STORE: "gemini-cookie-store-unavailable",
  NO_IDENTITY: "gemini-page-identity-unavailable",
});

function isGeminiTab(tab) {
  try {
    const url = new URL(tab?.url || "");
    return url.hostname.toLowerCase() === GEMINI_HOST;
  } catch {
    return false;
  }
}

function authUserFromTab(tab) {
  const match = String(tab?.url || "").match(/\/u\/(\d+)(?:\/|$)/);
  return match ? Number(match[1]) : 0;
}

/**
 * Resolve the exact Gemini tab and cookie jar to use. Never read from the
 * extension's default cookie store as a fallback: container/incognito browser
 * profiles can have different Gemini sessions under the same hostname.
 */
async function resolveGeminiContext({ tabId = null, windowId = null } = {}) {
  let selected = null;
  if (Number.isInteger(tabId)) {
    try {
      const preferred = await chrome.tabs.get(tabId);
      if (isGeminiTab(preferred)) selected = preferred;
      else if (windowId == null && Number.isInteger(preferred.windowId)) windowId = preferred.windowId;
    } catch {
      // The originating tab may have closed while the extension UI was open;
      // continue only within its window, never across unrelated windows.
    }
  }

  if (!selected) {
    const activeTabs = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    const active = activeTabs.find((tab) => isGeminiTab(tab));
    if (active && (windowId == null || active.windowId === windowId)) selected = active;
    if (windowId == null && activeTabs[0] && Number.isInteger(activeTabs[0].windowId)) {
      windowId = activeTabs[0].windowId;
    }
  }

  if (!selected) {
    let candidates = await chrome.tabs.query({ url: "*://gemini.google.com/*" });
    if (Number.isInteger(windowId)) candidates = candidates.filter((tab) => tab.windowId === windowId);
    const activeCandidates = candidates.filter((tab) => tab.active);
    if (activeCandidates.length === 1) selected = activeCandidates[0];
    else if (candidates.length === 1) selected = candidates[0];
    else if (candidates.length > 1) throw new Error(GEMINI_CONTEXT_ERRORS.AMBIGUOUS);
  }

  if (!selected) throw new Error(GEMINI_CONTEXT_ERRORS.NO_TAB);

  let storeId = selected.cookieStoreId;
  if (typeof storeId !== "string" || !storeId) {
    if (typeof chrome.cookies.getAllCookieStores === "function") {
      const stores = await chrome.cookies.getAllCookieStores();
      const matches = (Array.isArray(stores) ? stores : []).filter((store) =>
        Array.isArray(store.tabIds) && store.tabIds.includes(selected.id)
      );
      if (matches.length === 1) storeId = matches[0].id;
    }
  }
  if (typeof storeId !== "string" || !storeId) {
    throw new Error(GEMINI_CONTEXT_ERRORS.NO_STORE);
  }

  return {
    tab: selected,
    tabId: selected.id,
    windowId: selected.windowId,
    storeId,
    authUser: authUserFromTab(selected),
  };
}

/**
 * 读取单个 cookie 的值，读不到返回 null。
 * 优先按 https://gemini.google.com 这个 url 读，确保拿到 .google.com 域下的值。
 */
async function getCookie(name, context = null) {
  try {
    const resolved = context?.storeId ? context : await resolveGeminiContext(context || {});
    const c = await chrome.cookies.get({ url: GEMINI_URL, name, storeId: resolved.storeId });
    return c && c.value ? c.value : null;
  } catch (e) {
    console.warn(`[cookies] 读取 ${name} 失败:`, e);
    return null;
  }
}

/**
 * 读取 Gemini 认证 cookie 对。
 * 返回 { psid, psidts }，任一为 null 表示没读到（可能未登录或域不对）。
 */
async function readGeminiCookies(context = null) {
  const resolved = context?.storeId ? context : await resolveGeminiContext(context || {});
  const [psid, psidts] = await Promise.all([
    getCookie(COOKIE_PSID, resolved),
    getCookie(COOKIE_PSIDTS, resolved),
  ]);
  const result = { psid, psidts };
  Object.defineProperty(result, "context", { value: resolved, enumerable: false });
  return result;
}

/** cookie 是否属于 gemini.google.com 主机本身（host-only，或极少见的 .gemini.google.com 域 cookie） */
function isGeminiHostCookie(cookie) {
  const domain = String((cookie && cookie.domain) || "").toLowerCase().replace(/^\./, "");
  return domain === GEMINI_HOST;
}

/** 这批 cookie 里有没有 gemini.google.com 的 OSID / __Secure-OSID */
function hasGeminiOsid(cookies) {
  return Array.isArray(cookies) && cookies.some((c) => c && GEMINI_OSID_COOKIES.includes(c.name) && isGeminiHostCookie(c));
}

/**
 * chrome.cookies.Cookie → 推给中转站的形状，字段名照 chrome.cookies.Cookie：name / value / domain / path /
 * hostOnly / secure / httpOnly / expirationDate（gemini2api ≥ 1.6.53 按 domain / hostOnly 分域存、分域发）。
 * 丢掉 storeId / session / sameSite 等；会话 cookie 没有 expirationDate 就不带这个字段。
 */
function toSubmitCookie(c) {
  const out = {
    name: String(c.name),
    value: String(c.value ?? ""),
    domain: String(c.domain || ""),
    path: c.path || "/",
    hostOnly: !!c.hostOnly,
    secure: !!c.secure,
    httpOnly: !!c.httpOnly,
  };
  if (typeof c.expirationDate === "number" && Number.isFinite(c.expirationDate)) out.expirationDate = c.expirationDate;
  return out;
}

/**
 * 读浏览器访问 gemini.google.com/app 时会发的全部 cookie（含 HttpOnly 与 host-only 的 OSID）。
 * 没有名字的 cookie 丢掉。API 不可用 / 请求失败时抛出上下文错误；绝不回退到默认 Cookie Store。
 */
async function readAllGeminiCookies(context = null) {
  if (typeof chrome.cookies.getAll !== "function") throw new Error(GEMINI_CONTEXT_ERRORS.NO_STORE);
  try {
    const resolved = context?.storeId ? context : await resolveGeminiContext(context || {});
    const list = await chrome.cookies.getAll({ url: GEMINI_APP_URL, storeId: resolved.storeId });
    if (!Array.isArray(list)) throw new Error(GEMINI_CONTEXT_ERRORS.NO_STORE);
    return list.filter((c) => c && typeof c.name === "string" && c.name).map(toSubmitCookie);
  } catch (e) {
    if (e?.message === GEMINI_CONTEXT_ERRORS.AMBIGUOUS
        || e?.message === GEMINI_CONTEXT_ERRORS.NO_TAB
        || e?.message === GEMINI_CONTEXT_ERRORS.NO_STORE) throw e;
    console.warn("[cookies] 读取完整 Cookie 失败:", e && e.message);
    throw new Error(GEMINI_CONTEXT_ERRORS.NO_STORE);
  }
}

/**
 * 取某个名字的值。Chrome 的 getAll({ url }) 按「浏览器发送顺序」返回（path 长者在前、同长先创建的在前），
 * 取第一条正好与 chrome.cookies.get 的挑选规则一致。没有 / 空值返回 null。
 */
function cookieValue(cookies, name) {
  const c = cookies.find((x) => x.name === name);
  return c && c.value ? c.value : null;
}

/**
 * 读 Gemini 会话：{ psid, psidts, cookies }，推给中转站用（主动同步 / 救火 / 强制刷新）。
 * Cookie 与页面身份必须来自同一个 Gemini tab / Cookie Store。核心 PSID 使用浏览器按目标 URL 的
 * 规则选出的值，同时替换完整 Cookie 列表中的同名项，避免跨 path 同名值被服务端误选。
 * API、Store 或会话不完整时不回退到扩展默认 Store。
 */
async function readGeminiSession(context = null) {
  const resolved = context?.storeId ? context : await resolveGeminiContext(context || {});
  let all = null;
  try {
    all = await readAllGeminiCookies(resolved);
  } catch (error) {
    // Legacy two-cookie relay fallback is allowed only inside the exact Store
    // already resolved from the selected Gemini tab. Never omit storeId.
    if (error?.message !== GEMINI_CONTEXT_ERRORS.NO_STORE) throw error;
  }
  let psid;
  let psidts;
  if (all) {
    psid = cookieValue(all, COOKIE_PSID);
    psidts = cookieValue(all, COOKIE_PSIDTS);
  } else {
    const [psidValue, psidtsValue] = await Promise.all([
      getCookie(COOKIE_PSID, resolved), getCookie(COOKIE_PSIDTS, resolved),
    ]);
    psid = psidValue;
    psidts = psidtsValue;
  }
  const makeResult = (result) => {
    Object.defineProperties(result, {
      authUser: { value: resolved.authUser, enumerable: false },
      context: { value: resolved, enumerable: false },
    });
    return result;
  };
  if (!psid || !psidts) return makeResult({ psid: psid || null, psidts: psidts || null, cookies: null });
  if (!all) return makeResult({ psid, psidts, cookies: null });
  // Keep only the exact core cookie chosen by the browser for this URL. Some
  // profiles can contain same-name cookies at multiple paths; server-side
  // validation must not accidentally select a different duplicate.
  // Keep the first PSID/PSIDTS occurrence (the one the browser sends for
  // this URL) and drop later duplicates, preserving the original order.
  const seenCore = new Set();
  const cookies = all.filter((cookie) => {
    if (cookie.name !== COOKIE_PSID && cookie.name !== COOKIE_PSIDTS) return true;
    if (seenCore.has(cookie.name)) return false;
    seenCore.add(cookie.name);
    return true;
  });
  // Fail closed: never mix a PSID from one API lookup/store with another
  // snapshot, nor silently fall back to the extension's default store.
  return makeResult({ psid, psidts, cookies });
}

async function readGeminiPageIdentity(context) {
  if (!context?.tabId || typeof chrome.scripting?.executeScript !== "function") {
    throw new Error(GEMINI_CONTEXT_ERRORS.NO_IDENTITY);
  }
  const [result] = await chrome.scripting.executeScript({
    target: { tabId: context.tabId },
    func: () => {
      const direct = window.WIZ_global_data?.oPEP7c || window._initData?.oPEP7c || "";
      if (typeof direct === "string" && direct.includes("@")) return direct;
      for (const script of document.scripts) {
        const text = script.textContent || "";
        const match = text.match(/(?:\\?"oPEP7c\\?"\s*:\s*\\?")(.*?)\\?"/);
        if (match?.[1]?.includes("@")) return match[1].replaceAll("\\u0040", "@");
      }
      return "";
    },
  });
  const email = typeof result?.result === "string" ? result.result.trim() : "";
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    throw new Error(GEMINI_CONTEXT_ERRORS.NO_IDENTITY);
  }
  return email;
}

/**
 * 把 cookie 值打码用于展示（只留前后几位）。
 */
function maskCookie(value, emptyText = "") {
  if (!value) return emptyText;
  if (value.length <= 12) return value.slice(0, 4) + "****";
  return value.slice(0, 6) + "…" + value.slice(-4);
}

/**
 * 把本地快照转换为 Cookie 请求头的值（`a=1; b=2`），保留顺序、同名和空值。
 * 没有完整快照时返回 ""。
 */
function toCookieHeader(cookies) {
  if (!Array.isArray(cookies) || !cookies.length) return "";
  return cookies
    .filter((c) => c && c.name)
    .map((c) => `${c.name}=${c.value ?? ""}`)
    .join("; ");
}

/**
 * 判断两个 PSID 是否属于同一账号。
 *
 * PSID 形如 "g.a000-xxxxx..."，其主体在 PSIDTS 轮换过程中保持稳定（被吊销才会变），
 * 因此可用作账号身份锚点。用较长前缀比对，避免误判。
 * 用于防串号：本地浏览器登录的账号必须和要刷新的目标账号一致才提交。
 *
 * gemini2api v1.6.16+ 的 /admin/status 会对 psid 脱敏为「前4位****后4位」，
 * 此时改用首尾片段比对；完整 psid 仍走前缀比对。
 */
function isSameAccount(psidA, psidB, prefixLen = 24) {
  if (!psidA || !psidB) return false;
  if (psidA === psidB) return true;
  // 服务端脱敏格式，如 g.a0****xYz9
  if (psidB.includes("****")) {
    const head = psidB.slice(0, 4);
    const tail = psidB.slice(-4);
    return psidA.length >= 8 && psidA.startsWith(head) && psidA.endsWith(tail);
  }
  if (psidA.includes("****")) {
    const head = psidA.slice(0, 4);
    const tail = psidA.slice(-4);
    return psidB.length >= 8 && psidB.startsWith(head) && psidB.endsWith(tail);
  }
  return psidA.slice(0, prefixLen) === psidB.slice(0, prefixLen);
}

export {
  readGeminiCookies,
  readGeminiSession,
  readAllGeminiCookies,
  getCookie,
  maskCookie,
  toCookieHeader,
  isSameAccount,
  toSubmitCookie,
  hasGeminiOsid,
  isGeminiHostCookie,
  resolveGeminiContext,
  readGeminiPageIdentity,
  GEMINI_CONTEXT_ERRORS,
  GEMINI_URL,
  GEMINI_APP_URL,
  GEMINI_HOST,
  COOKIE_PSID,
  COOKIE_PSIDTS,
  GEMINI_OSID_COOKIES,
};
