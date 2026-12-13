// background.js —— service worker：
//   1) 救火：定时轮询中转站，账号过期 / 会话失效时刷新本地浏览器并提交新 cookie；
//   2) 主动同步：浏览器自己轮换了 PSIDTS（或 gemini.google.com 的 OSID）时，把新值及时推给中转站
//      （只读 cookie，不刷新标签页）。
// 两条线推的都是完整 cookie（v1.4.0）：浏览器访问 gemini.google.com/app 时会发的全部 cookie，
// 含 gemini.google.com host-only 的 OSID——谷歌 2026-11-20 改版后只有 PSID/PSIDTS 会被打回登录页。
import {
  getConfig,
  fetchStatus,
  submitCookies,
  checkAccount,
  createAccount,
  updateAccountProxy,
} from "./api.js";
import {
  readGeminiCookies, readGeminiSession, isSameAccount, hasGeminiOsid,
  resolveGeminiContext, readGeminiPageIdentity, GEMINI_CONTEXT_ERRORS,
} from "./cookies.js";
import { t, formatLogTime, accountStatusText } from "./i18n.js";
import {
  needsRefresh,
  displayStatus,
  isAuthCookieChange,
  pickTarget,
  shouldPush,
  debounceDelay,
  cookieFingerprint,
  SYNC_DEBOUNCE_MS,
  SYNC_MAX_WAIT_MS,
  SYNC_MIN_INTERVAL_MS,
} from "./sync.js";

const ALARM_NAME = "gemini-cookie-poll";
const LOG_KEY = "actionLog";
const IMPORT_CONTEXT_KEY = "geminiImportContext";
const COOLDOWN_KEY = "cooldownMap";
const LAST_STATUS_KEY = "lastPollStatus";
// 主动同步状态 { [accountId]: { hash, pushedAt, triedAt } }：hash/pushedAt = 上次推送成功，
// triedAt = 上次尝试（含失败）。只存 cookie 指纹（SHA-256 截断），不另存 cookie 原值。
const SYNC_STATE_KEY = "syncState";
// 上一条「同步跳过 / 失败」提示：同一原因不重复写日志。推送成功、或中转站已与浏览器一致（原因已不在）
// 时清掉，清空日志时也清掉——同样的原因以后再出现能重新写进日志
const SYNC_NOTICE_KEY = "syncLastNotice";
const MAX_LOG = 200;
let _pollRunning = false;
let _pendingGeminiTab = null;

let _logChain = Promise.resolve();
async function log(msg, level = "info") {
  const ts = formatLogTime();
  const entry = { ts, level, msg };
  console.log(`[${level}] ${msg}`);
  _logChain = _logChain.then(async () => {
    const { [LOG_KEY]: logs = [] } = await chrome.storage.local.get(LOG_KEY);
    logs.unshift(entry);
    if (logs.length > MAX_LOG) logs.length = MAX_LOG;
    await chrome.storage.local.set({ [LOG_KEY]: logs });
  }).catch((e) => console.warn("[log] write failed:", e));
  return _logChain;
}

async function inCooldown(accountId, cooldownSeconds) {
  const { [COOLDOWN_KEY]: map = {} } = await chrome.storage.local.get(COOLDOWN_KEY);
  const last = map[accountId] || 0;
  return Date.now() - last < cooldownSeconds * 1000;
}
async function setCooldown(accountId) {
  const { [COOLDOWN_KEY]: map = {} } = await chrome.storage.local.get(COOLDOWN_KEY);
  map[accountId] = Date.now();
  await chrome.storage.local.set({ [COOLDOWN_KEY]: map });
}

// 轮询救火、主动同步、强制刷新共用这一把锁，串行执行：同一份 cookie 不会被两条路径同时推两遍，
// 同步状态的读改写也不会互相覆盖。不可重入——持锁的代码里不要再调 exclusive()。
let _exclusiveTail = Promise.resolve();
function exclusive(fn) {
  const run = _exclusiveTail.then(() => fn());
  _exclusiveTail = run.catch(() => {});
  return run;
}
/** 等目前已排队的轮询 / 同步全部跑完（测试与排查用） */
function whenIdle() {
  return _exclusiveTail;
}

async function getSyncState() {
  const { [SYNC_STATE_KEY]: map = {} } = await chrome.storage.local.get(SYNC_STATE_KEY);
  return map;
}
/** 记一次推送尝试；成功时（hash 非空）同时记指纹与成功时间 */
async function recordPush(accountId, at, hash) {
  const map = await getSyncState();
  const prev = map[accountId] || {};
  map[accountId] = hash ? { ...prev, hash, pushedAt: at, triedAt: at } : { ...prev, triedAt: at };
  await chrome.storage.local.set({ [SYNC_STATE_KEY]: map });
}

/** 「跳过 / 失败」类日志：与上一条相同就不再写（同一原因不刷屏） */
async function logNotice(msg, level) {
  const { [SYNC_NOTICE_KEY]: lastNotice } = await chrome.storage.local.get(SYNC_NOTICE_KEY);
  if (lastNotice === msg) return;
  await chrome.storage.local.set({ [SYNC_NOTICE_KEY]: msg });
  await log(msg, level);
}
async function clearNotice() {
  const { [SYNC_NOTICE_KEY]: lastNotice } = await chrome.storage.local.get(SYNC_NOTICE_KEY);
  if (lastNotice !== undefined) await chrome.storage.local.remove(SYNC_NOTICE_KEY);
}

function waitTabComplete(tabId, timeoutMs = 60000) {
  return new Promise(async (resolve, reject) => {
    try {
      const tab = await chrome.tabs.get(tabId);
      if (tab.status === "complete") {
        resolve();
        return;
      }
    } catch (e) {
      reject(e);
      return;
    }
    const timer = setTimeout(() => {
      chrome.tabs.onUpdated.removeListener(onUpdated);
      reject(new Error(t("errTabTimeout")));
    }, timeoutMs);
    function onUpdated(id, info) {
      if (id === tabId && info.status === "complete") {
        clearTimeout(timer);
        chrome.tabs.onUpdated.removeListener(onUpdated);
        resolve();
      }
    }
    chrome.tabs.onUpdated.addListener(onUpdated);
  });
}

async function rememberGeminiTab(tabId) {
  if (!Number.isInteger(tabId)) return null;
  try {
    const tab = await chrome.tabs.get(tabId);
    if (!isGeminiTab(tab)) return null;
    _pendingGeminiTab = { id: tab.id, windowId: tab.windowId };
    if (chrome.storage.session?.set) {
      await chrome.storage.session.set({ [IMPORT_CONTEXT_KEY]: _pendingGeminiTab });
    }
    return _pendingGeminiTab;
  } catch {
    return null;
  }
}

async function getImportSourceTab(sender, explicit = null) {
  if (explicit && Number.isInteger(explicit.id)) return explicit;
  if (sender?.tab && isGeminiTab(sender.tab)) {
    return { id: sender.tab.id, windowId: sender.tab.windowId };
  }
  try {
    const saved = chrome.storage.session?.get
      ? (await chrome.storage.session.get(IMPORT_CONTEXT_KEY))[IMPORT_CONTEXT_KEY]
      : _pendingGeminiTab;
    const id = saved?.id ?? _pendingGeminiTab?.id;
    if (Number.isInteger(id)) {
      const tab = await chrome.tabs.get(id);
      if (isGeminiTab(tab)) return { id: tab.id, windowId: tab.windowId };
    }
  } catch { /* tab may have been closed; context resolver handles ambiguity */ }
  return null;
}

async function refreshGeminiTab(context = null) {
  let resolved;
  try {
    resolved = context?.storeId ? context : await resolveGeminiContext(context || {});
  } catch (error) {
    return { ok: false, error: geminiContextError(error) };
  }
  await chrome.tabs.reload(resolved.tabId, { bypassCache: false });
  try {
    await waitTabComplete(resolved.tabId);
  } catch {
    await log(t("logTabSlow"), "warn");
  }
  await new Promise((r) => setTimeout(r, 5000));
  try {
    resolved = await resolveGeminiContext({ tabId: resolved.tabId, windowId: resolved.windowId });
  } catch (error) {
    return { ok: false, error: geminiContextError(error) };
  }
  return { ok: true, tabId: resolved.tabId, context: resolved };
}

function isGeminiTab(tab) {
  try { return new URL(tab?.url || "").hostname.toLowerCase() === "gemini.google.com"; }
  catch { return false; }
}

function geminiContextError(error) {
  if (error?.message === GEMINI_CONTEXT_ERRORS.AMBIGUOUS) return t("errMultipleGeminiTabs");
  if (error?.message === GEMINI_CONTEXT_ERRORS.NO_STORE) return t("errGeminiCookieStore");
  if (error?.message === GEMINI_CONTEXT_ERRORS.NO_IDENTITY) return t("errGeminiIdentity");
  return t("errNoGeminiTab");
}

/**
 * 日志里写「这次推了什么」：N 个 cookie、含不含 gemini.google.com 的 OSID；读不到完整 cookie 时
 * 注明只推了 PSID/PSIDTS。只有数量和名字，不出现任何 cookie 值。
 */
function cookieSetText(cookies) {
  if (!Array.isArray(cookies) || !cookies.length) return t("syncSetPsidOnly");
  const osid = hasGeminiOsid(cookies);
  return t(osid ? "syncSetOsid" : "syncSetNoOsid", String(cookies.length));
}

async function submitAccountCookies(cfg, accountId, localPsid, localPsidts, localCookies,
                                   authUser = null, expectedEmail = "") {
  const now = Date.now();
  const sub = await submitCookies(cfg, accountId, localPsid, localPsidts,
    localCookies, authUser, expectedEmail);
  // 救火、强制刷新都记进同步状态，兜底补推遇到相同指纹便不重复推送。
  await recordPush(accountId, now, sub.ok ? await cookieFingerprint(localPsid, localPsidts, localCookies) : null);
  if (!sub.ok) {
    await log(t("logSubmitFail", accountId, sub.error), "error");
    return sub;
  }
  await setCooldown(accountId);
  await log(t("logCookieSubmitted", accountId, sub.via, cookieSetText(localCookies)), "success");
  const chk = await checkAccount(cfg, accountId);
  if (!chk.ok) await log(t("logCheckAfterSubmitFail", accountId, chk.error), "warn");
  else await logCheckedStatus(accountId, chk.status);
  return { ok: true, status: chk.ok ? chk.status : "" };
}

async function logCheckedStatus(accountId, status) {
  if (status === "active") {
    await log(t("logCheckAfterSubmitActive", accountId), "success");
  } else {
    const label = t("statusLabel", accountStatusText(status));
    await log(t("logCheckAfterSubmitStatus", accountId, label), "warn");
  }
}

async function handleExpiredAccount(cfg, account, localPsid, localPsidts, localCookies = null,
                                    authUser = null, expectedEmail = "") {
  const accountId = account.id;
  if (await inCooldown(accountId, cfg.cooldownSeconds)) {
    await log(t("logAccountCooldown", accountId), "info");
    return;
  }
  // 中转站仍报 active 但 is_healthy=false 的账号，日志写「会话失效」而不是「已过期」。
  const sessionInvalid = displayStatus(account) === "session_invalid";
  await log(t(sessionInvalid ? "logAccountSessionInvalidSubmit" : "logAccountExpiredSubmit", accountId), "warn");
  await submitAccountCookies(cfg, accountId, localPsid, localPsidts,
    localCookies, authUser, expectedEmail);
}

function syncSkipMessage(pick, psid) {
  switch (pick.reason) {
    case "bound-missing":
      return t("logSyncBoundMissing", pick.accountId);
    case "bound-mismatch":
      return t("logSyncBoundMismatch", psid.slice(0, 10), pick.accountId);
    case "disabled":
      return t("logSyncDisabled", pick.accountId);
    case "server-keepalive":
      return t("logSyncServerKeepalive", pick.accountId);
    case "no-local-psid":
      return t("logSyncNoLocalCookie");
    case "ambiguous":
      return t("logSyncAmbiguous", psid.slice(0, 10), pick.candidates.join(", "));
    default:
      return t("logSyncNoMatch", psid.slice(0, 10));
  }
}

/**
 * 主动同步：读浏览器当前的完整 cookie（不刷新标签页）→ 选目标账号 → 指纹与上次成功推送不同、
 * 且距该账号上次推送已满 60 秒 → 推。cookie 变化（防抖后）和每次定时轮询（兜底补推）都走这里；
 * 调用方须持有 exclusive 锁。失败只记日志、不抛，下一轮照常。
 */
async function syncFromStatus(cfg, accounts, trigger, sourceContext = null) {
  let session;
  let expectedEmail;
  try {
    session = await readGeminiSession(sourceContext);
    expectedEmail = await readGeminiPageIdentity(session.context);
  } catch (error) {
    await logNotice(geminiContextError(error), "warn");
    return;
  }
  const { psid, psidts, cookies, authUser } = session;
  if (!psid || !psidts) {
    await logNotice(t("logSyncNoLocalCookie"), "info");
    return;
  }
  const pick = pickTarget(accounts, cfg, psid);
  if (!pick.account) {
    await logNotice(syncSkipMessage(pick, psid), pick.reason === "disabled" ? "info" : "warn");
    return;
  }
  const accountId = pick.account.id;
  const hash = await cookieFingerprint(psid, psidts, cookies);
  const prev = (await getSyncState())[accountId] || {};
  if (hash === prev.hash) {
    // 中转站手里已是浏览器当前这份 cookie：之前记过的跳过 / 失败原因已经不在了
    await clearNotice();
    return;
  }
  const now = Date.now();
  if (!shouldPush({ lastHash: prev.hash, newHash: hash, lastAt: prev.triedAt, now, minIntervalMs: SYNC_MIN_INTERVAL_MS })) {
    return;
  }

  const sub = await submitCookies(cfg, accountId, psid, psidts, cookies, authUser, expectedEmail);
  await recordPush(accountId, now, sub.ok ? hash : null);
  if (sub.ok) {
    await clearNotice();
    if (!pick.psidMatch) await log(t("logPsidMismatchStillSubmit", accountId), "info");
    const fromCookie = trigger === "cookie";
    const triggerText = t(fromCookie ? "syncTriggerCookie" : "syncTriggerPoll");
    await log(t("logSyncPushed", accountId, sub.via, triggerText, cookieSetText(cookies)), "success");
  } else {
    await logNotice(t("logSyncPushFail", accountId, sub.error), "error");
  }
}

async function _syncOnceInner(trigger) {
  const cfg = await getConfig();
  if (!cfg.baseUrl) return; // 未配置中转站：定时轮询那边会提示
  const st = await fetchStatus(cfg);
  if (!st.ok) {
    await logNotice(t("logSyncStatusFail", st.error), "warn");
    return;
  }
  await syncFromStatus(cfg, st.accounts, trigger);
}

/** 一次主动同步（cookie 变化防抖到点后调用） */
function syncOnce(trigger = "cookie") {
  return exclusive(() => _syncOnceInner(trigger));
}

let _syncTimer = null;
let _syncFirstAt = 0;
/**
 * 防抖：每次变化都重新等 SYNC_DEBOUNCE_MS，但从第一次变化起最多等 SYNC_MAX_WAIT_MS。
 * worker 若在等待期间被回收，计时器随之丢失——由每次定时轮询的兜底补推接上。
 */
function scheduleSync() {
  const now = Date.now();
  if (_syncTimer) clearTimeout(_syncTimer);
  else _syncFirstAt = now;
  const delay = debounceDelay({ firstAt: _syncFirstAt, now, waitMs: SYNC_DEBOUNCE_MS, maxWaitMs: SYNC_MAX_WAIT_MS });
  _syncTimer = setTimeout(() => {
    _syncTimer = null;
    syncOnce("cookie").catch((e) => console.warn("[sync]", e));
  }, delay);
}

async function pollOnce() {
  if (_pollRunning) return;
  _pollRunning = true;
  try {
    await exclusive(_pollOnceInner);
  } finally {
    _pollRunning = false;
  }
}

/** 救火：刷新本地 Gemini 标签页，读新 cookie，提交给要救的账号 */
async function rescueAccounts(cfg, rescue) {
  // 刷新会打断用户正在用的 Gemini 页面，刷新前先确认这一轮真有账号要提交：
  // - 未绑定账号 ID 时只提交给 PSID 对得上的账号。PSID 只在重新登录时才变，刷新改变不了它，
  //   所以本地 PSID 与要救的账号都对不上（例如那是别的浏览器负责的账号）就不刷新；
  //   读不到本地 PSID 时照旧刷新一次再读（下面会记「刷新后仍读不到」）。
  // - 冷却期内的账号本来就不会提交，全都在冷却就不刷新（部分在冷却时，由 handleExpiredAccount 逐个记）。
  let currentSession;
  try {
    currentSession = await readGeminiCookies();
  } catch (error) {
    await log(geminiContextError(error), "warn");
    return;
  }
  const { psid: currentPsid, context } = currentSession;
  let due = rescue;
  if (!cfg.accountId && currentPsid) {
    due = rescue.filter((a) => isSameAccount(currentPsid, a.psid));
    if (!due.length) {
      await log(t("logNoAccountIdNoMatch", currentPsid.slice(0, 10)), "warn");
      return;
    }
  }
  const cooling = [];
  for (const acc of due) {
    if (await inCooldown(acc.id, cfg.cooldownSeconds)) cooling.push(acc);
  }
  if (cooling.length === due.length) {
    for (const acc of cooling) await log(t("logAccountCooldown", acc.id), "info");
    return;
  }

  const r = await refreshGeminiTab(context);
  if (!r.ok) { await log(r.error, "error"); return; }

  let refreshedSession;
  let expectedEmail;
  try {
    refreshedSession = await readGeminiSession(r.context);
    expectedEmail = await readGeminiPageIdentity(r.context);
  } catch (error) {
    await log(geminiContextError(error), "error");
    return;
  }
  const { psid: localPsid, psidts: localPsidts, cookies: localCookies, authUser } = refreshedSession;
  if (!localPsid) {
    await log(t("logNoPsidAfterRefresh"), "error");
    return;
  }

  let targets;
  if (cfg.accountId) {
    targets = rescue;
    const unmatched = rescue.filter((a) => !isSameAccount(localPsid, a.psid));
    if (unmatched.length) {
      await log(t("logPsidMismatchStillSubmit", cfg.accountId), "info");
    }
  } else {
    targets = rescue.filter((a) => isSameAccount(localPsid, a.psid));
    const mismatched = rescue.filter((a) => !isSameAccount(localPsid, a.psid));
    if (!targets.length) {
      await log(t("logNoAccountIdNoMatch", localPsid.slice(0, 10)), "warn");
      return;
    }
    if (mismatched.length) {
      await log(t("logSkipMismatch", String(mismatched.length), mismatched.map((a) => a.id).join(", ")), "info");
    }
  }

  for (const acc of targets) {
    await handleExpiredAccount(cfg, acc, localPsid, localPsidts, localCookies, authUser, expectedEmail);
  }
}

async function _pollOnceInner() {
  const cfg = await getConfig();
  if (!cfg.baseUrl) {
    await log(t("logNoRelayUrl"), "warn");
    return;
  }

  const st = await fetchStatus(cfg);
  if (!st.ok) {
    await log(t("logStatusQueryFail", st.error), "error");
    await chrome.action.setBadgeText({ text: "!" });
    await chrome.action.setBadgeBackgroundColor({ color: "#d93025" });
    return;
  }

  let accounts = st.accounts;
  if (cfg.accountId) accounts = accounts.filter((a) => a.id === cfg.accountId);

  // 要救的账号：expired，或仍报 active 但 is_healthy === false（兼容 gemini2api 1.6.41～1.6.43）
  const rescue = accounts.filter(needsRefresh);
  const activeCount = accounts.filter((a) => a.status === "active").length;

  if (rescue.length) {
    await chrome.action.setBadgeText({ text: String(rescue.length) });
    await chrome.action.setBadgeBackgroundColor({ color: "#d93025" });
  } else {
    await chrome.action.setBadgeText({ text: activeCount ? String(activeCount) : "" });
    await chrome.action.setBadgeBackgroundColor({ color: "#1a73e8" });
  }

  if (rescue.length) {
    try {
      await rescueAccounts(cfg, rescue);
    } catch (e) {
      // 例如标签页在 query 与 reload 之间被关掉：只记控制台，不影响下面的兜底补推
      console.warn("[rescue]", e);
    }
  } else {
    const statusKey = accounts.map((a) => `${a.id}:${a.status}`).join("|");
    const { [LAST_STATUS_KEY]: lastKey } = await chrome.storage.local.get(LAST_STATUS_KEY);
    if (statusKey !== lastKey) {
      const ids = accounts.map((a) => a.id).join(", ");
      const idsPart = ids ? t("logCheckOkIds", ids) : "";
      await log(t("logCheckOk", String(activeCount), idsPart), "info");
      await chrome.storage.local.set({ [LAST_STATUS_KEY]: statusKey });
    }
  }

  // 兜底补推：MV3 service worker 可能在 cookie 变化的防抖期间被回收，所以每轮轮询都对一次指纹；
  // 救火刚推过的话指纹相同，这里自然跳过。
  await syncFromStatus(cfg, st.accounts, "poll");
}

async function failForceRefresh(error) {
  await log(t("logForceRefreshFail", error), "error");
  return { ok: false, error };
}

/** Add a new account even when the relay already has other accounts. */
async function importFromPanel(proxy = "", sourceTab = null) {
  const cfg = await getConfig();
  const st = await fetchStatus(cfg);
  if (!st.ok) return failForceRefresh(st.error);
  let context;
  let expectedEmail;
  try {
    context = sourceTab?.storeId ? sourceTab : await resolveGeminiContext({
      tabId: sourceTab?.id ?? _pendingGeminiTab?.id,
      windowId: sourceTab?.windowId ?? _pendingGeminiTab?.windowId,
    });
    expectedEmail = await readGeminiPageIdentity(context);
  } catch (error) {
    return failForceRefresh(geminiContextError(error));
  }
  const { psid, psidts, cookies, authUser } = await readGeminiSession(context);
  if (!psid) return failForceRefresh(t("logNoLocalPsid"));
  if (!await sameRelayBinding(cfg)) return failForceRefresh(t("errForceConfigChanged"));

  // 同一份谷歌登录已经导入过：更新 Cookie，而不是再 POST 一次（服务端会回 409）。
  const existing = st.accounts.find((a) => isSameAccount(psid, a.psid));
  if (existing) {
    const submitted = await submitAccountCookies(cfg, existing.id, psid, psidts, cookies, authUser, expectedEmail);
    if (!submitted.ok) return submitted;
    if (proxy) {
      const applied = await updateAccountProxy(cfg, existing.id, proxy);
      if (!applied.ok) return { ok: false, accountId: existing.id, error: applied.error };
      await log(t("logPanelImportProxyOk", existing.id), "success");
    }
    const detectedEmail = typeof existing.email === "string" && existing.email.includes("@")
      ? existing.email
      : typeof existing.label === "string" && existing.label.includes("@")
        ? existing.label
        : "";
    if (!detectedEmail) return { ok: false, accountId: existing.id, error: t("errEmailNotDetected") };
    await chrome.storage.local.set({ accountId: existing.id });
    return {
      ok: true,
      accountId: existing.id,
      label: detectedEmail,
      created: false,
      status: submitted.status || "",
    };
  }

  const at = Date.now();
  const created = await createAccount(cfg, "", psid, psidts, cookies, proxy, authUser, expectedEmail);
  if (!created.ok) {
    await log(t("logCreateAccountFail", created.error), "error");
    return created;
  }
  const { accountId, status, label } = created;
  if (!label || !label.includes("@")) {
    // Do not bind/report a synthetic account id as its display name. The relay
    // rejects such imports today; this also keeps compatibility with older relays.
    return { ok: false, accountId, error: t("errEmailNotDetected") };
  }
  await log(t("logCreateAccountOk", accountId, cookieSetText(cookies)), "success");
  await chrome.storage.local.set({ accountId });
  await recordPush(accountId, at, await cookieFingerprint(psid, psidts, cookies));
  await setCooldown(accountId);
  await logCheckedStatus(accountId, status);
  return { ok: true, accountId, label: label || "", created: true, status };
}

async function sameRelayBinding(cfg) {
  const current = await getConfig();
  return current.baseUrl === cfg.baseUrl && current.apiKey === cfg.apiKey && current.accountId === cfg.accountId;
}

/** 手动刷新在锁内执行；创建首个账号需要侧边栏另行确认，不由定时轮询触发。 */
async function forceRefresh(createIfEmpty) {
  const cfg = await getConfig();
  const st = await fetchStatus(cfg);
  if (!st.ok) return failForceRefresh(st.error);

  const empty = !st.accounts.length;
  if (empty && !createIfEmpty) {
    const error = t("logForceRefreshNoAccount");
    await log(error, "warn");
    return { ok: false, error, reason: "no-accounts" };
  }
  if (!empty && createIfEmpty) return failForceRefresh(t("errCreateRelayNotEmpty"));

  const bound = cfg.accountId && st.accounts.find((a) => a.id === cfg.accountId);
  if (!empty && cfg.accountId && !bound) return failForceRefresh(t("logRelayNoAccount", cfg.accountId));

  const source = await getImportSourceTab(null);
  const sourceContext = await resolveGeminiContext({ tabId: source?.id, windowId: source?.windowId });
  const tab = await refreshGeminiTab(sourceContext);
  if (!tab.ok) return failForceRefresh(tab.error);

  if (empty) {
    // 刷新标签页需要等待；在提交前再确认空站，避免另一浏览器已添加账号时继续创建。
    const latest = await fetchStatus(cfg);
    if (!latest.ok) return failForceRefresh(latest.error);
    if (latest.accounts.length) return failForceRefresh(t("errCreateRelayNotEmpty"));
  }

  const refreshed = await readGeminiSession(tab.context);
  const expectedEmail = await readGeminiPageIdentity(tab.context);
  const { psid, psidts, cookies, authUser } = refreshed;
  if (!psid) return failForceRefresh(t("logNoLocalPsid"));
  if (!await sameRelayBinding(cfg)) return failForceRefresh(t("errForceConfigChanged"));

  if (empty) {
    const at = Date.now();
    // 标签必须是邮箱：cfg.accountId 若本身是邮箱（老版本把邮箱当绑定值）就沿用；
    // 是 account-N 之类的服务端 ID 时传空，交给服务端用探测到的邮箱填。
    const label = /@/.test(String(cfg.accountId || "")) ? cfg.accountId : "";
    const created = await createAccount(cfg, label, psid, psidts,
      cookies, "", authUser, expectedEmail);
    if (!created.ok) {
      await log(t("logCreateAccountFail", created.error), "error");
      return created;
    }
    const { accountId, status } = created;
    await log(t("logCreateAccountOk", accountId, cookieSetText(cookies)), "success");
    if (!await sameRelayBinding(cfg)) return failForceRefresh(t("errCreatedNotBound", accountId));
    await chrome.storage.local.set({ accountId });
    await recordPush(accountId, at, await cookieFingerprint(psid, psidts, cookies));
    await setCooldown(accountId);
    await logCheckedStatus(accountId, status);
    return { ok: true, accountId, created: true, status };
  }

  let account = bound;
  if (!account) {
    const pick = pickTarget(st.accounts, cfg, psid);
    if (pick.reason === "ambiguous") return failForceRefresh(t("errForceAmbiguous"));
    if (pick.reason === "disabled") return failForceRefresh(t("errForceDisabled", pick.accountId));
    if (!pick.account) return failForceRefresh(t("errForceNoMatch"));
    account = pick.account;
  } else if (!isSameAccount(psid, account.psid)) {
    await log(t("logPsidMismatchStillSubmit", account.id), "info");
  }

  // 显式提交不受定时救火的冷却期限制，也不把正常账号写成「已过期」。
  await log(t("logForceRefreshSubmit", account.id), "info");
  const submitted = await submitAccountCookies(cfg, account.id, psid, psidts,
    cookies, authUser, expectedEmail);
  if (!submitted.ok) return submitted;
  return { ok: true, accountId: account.id, created: false, status: submitted.status };
}

async function rearmAlarm() {
  const cfg = await getConfig();
  const mins = Math.max(0.5, (cfg.intervalSeconds || 60) / 60);
  await chrome.alarms.clear(ALARM_NAME);
  await chrome.alarms.create(ALARM_NAME, { periodInMinutes: mins });
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === ALARM_NAME) pollOnce().catch((e) => console.warn("[pollOnce]", e));
});

// 主动同步：必须在顶层同步注册，MV3 service worker 被回收后才能被 cookie 变化事件唤醒。
// 触发的 cookie 见 sync.js isSyncTriggerCookie（PSID/PSIDTS + gemini.google.com 的 OSID）
chrome.cookies.onChanged.addListener((changeInfo) => {
  if (isAuthCookieChange(changeInfo)) scheduleSync();
});

function openPopupTab() {
  return new Promise((resolve, reject) => {
    chrome.tabs.create({ url: chrome.runtime.getURL("popup.html") }, (tab) => {
      const error = chrome.runtime.lastError;
      if (error) reject(new Error(error.message));
      else resolve(tab);
    });
  });
}

/** Prefer the side panel; older Chromium / fingerprint browsers may not expose it. */
async function openPluginUi(tabId) {
  if (Number.isInteger(tabId)) await rememberGeminiTab(tabId);
  if (chrome.sidePanel?.open && tabId != null) {
    try {
      await chrome.sidePanel.open({ tabId });
      return;
    } catch {
      return await openPopupTab();
    }
  }
  return await openPopupTab();
}

chrome.action.onClicked.addListener((tab) => {
  openPluginUi(tab.id).catch((e) => console.warn("[plugin ui] open failed:", e));
});

chrome.runtime.onInstalled.addListener(() => {
  rearmAlarm().catch((e) => console.warn("[alarm]", e));
  if (chrome.sidePanel?.setPanelBehavior) {
    chrome.sidePanel.setPanelBehavior({ openPanelOnActionClick: true }).catch(() => {});
  }
  log(t("logInstalled"), "info");
  pollOnce().catch((e) => console.warn("[pollOnce]", e));
});
chrome.runtime.onStartup.addListener(() => {
  rearmAlarm().catch((e) => console.warn("[alarm]", e));
  pollOnce().catch((e) => console.warn("[pollOnce]", e));
});

chrome.storage.onChanged.addListener((changes, area) => {
  if (area === "local" && changes.intervalSeconds) rearmAlarm().catch((e) => console.warn("[alarm]", e));
});

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (msg && msg.type === "open-side-panel") {
    const tabId = Number.isInteger(msg.tabId) ? msg.tabId : sender.tab?.id;
    openPluginUi(tabId).then(
      () => sendResponse({ ok: true }),
      (e) => sendResponse({ ok: false, error: e?.message || String(e) }),
    );
    return true;
  }
  if (msg && msg.type === "poll-now") {
    pollOnce().then(() => sendResponse({ ok: true })).catch((e) => sendResponse({ ok: false, error: e.message }));
    return true;
  }
  if (msg && msg.type === "clear-log") {
    // 连同步提示的去重记录一起清：仍在持续的跳过 / 失败原因要能重新出现在清空后的日志里
    chrome.storage.local.set({ [LOG_KEY]: [] })
      .then(() => chrome.storage.local.remove(SYNC_NOTICE_KEY))
      .then(() => {
        log(t("logCleared"), "info");
        sendResponse({ ok: true });
      }).catch((e) => sendResponse({ ok: false, error: e.message }));
    return true;
  }
  if (msg && msg.type === "refresh-now") {
    // 与轮询 / 主动同步共用一把锁，成功和失败都要回复侧边栏。
    exclusive(() => forceRefresh(msg.createIfEmpty === true)).then(
      sendResponse,
      async () => sendResponse(await failForceRefresh(t("errForceUnexpected"))),
    );
    return true;
  }
  if (msg && msg.type === "create-account") {
    const proxy = typeof msg.proxy === "string" ? msg.proxy.trim() : "";
    const explicit = Number.isInteger(msg.tabId)
      ? { id: msg.tabId, windowId: msg.windowId }
      : null;
    (explicit ? rememberGeminiTab(explicit.id) : getImportSourceTab(sender)).then((source) => {
      if (source?.id) _pendingGeminiTab = source;
      return exclusive(() => importFromPanel(proxy, source));
    }).then(
      sendResponse,
      async () => sendResponse(await failForceRefresh(t("errForceUnexpected"))),
    );
    return true;
  }
});

export {
  log,
  inCooldown,
  setCooldown,
  refreshGeminiTab,
  pollOnce,
  rearmAlarm,
  syncOnce,
  scheduleSync,
  whenIdle,
  ALARM_NAME,
  LOG_KEY,
  SYNC_STATE_KEY,
};
