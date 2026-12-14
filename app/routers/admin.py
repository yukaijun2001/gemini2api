import asyncio
import logging
import os
import platform
import secrets
import sys
import time
from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.config import APP_VERSION, mask_secret
from app.core import keepalive_modes
from app.core.browser_worker_client import BrowserWorkerError
from app.core.account_pool import (
    AccountEmailError,
    AccountIdentityMismatchError,
    BrowserSessionVerificationError,
    DuplicateAccountError,
    InvalidLabelError,
    account_pool,
    clean_label,
    client_says,
)
from app.core.gemini_client import classify_error
from app.core.login_sessions import login_sessions
from app.core.fingerprint.cookie_jar import (
    GOOGLE_DOMAIN,
    CookieImportError,
    StoredCookie,
    clean_cookie_value,
    cookies_from_browser,
    cookies_from_header,
)
from app.core.model_breaker import model_breaker
from app.utils.proxy import mask_proxy, normalize_proxy

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/admin", tags=["Admin"])

_start_time = time.time()


def _masked_status() -> dict:
    """VULN-003：在响应层对 psid（Google 登录态 Cookie）脱敏，不改 account_pool 内部数据。
    get_status() 每次返回新 dict，可安全就地掩码。保留字段，仅掩码值。

    model_breakers：模型熔断各族的状态（v1.6.46 规格 C.7）。加在这里而不是只加在 admin_status 上：
    /admin/status（仪表盘）与 /admin/accounts（账号页 loadAccounts，横幅显示在那一页）共用它（I.7）。
    """
    status = account_pool.get_status()
    for acc in status.get("accounts", []):
        if acc.get("psid"):
            acc["psid"] = mask_secret(acc["psid"])
    status["model_breakers"] = model_breaker.snapshot()
    return status


def _push_source(request: Request) -> str:
    """这次推 cookie 的来源 = 这份 cookie 由谁保活（keepalive_modes.mode_from_headers）。

    浏览器保活插件推的（X-Gemini2API-Keepalive 头，或 Origin 为 chrome-extension://）→ browser，
    服务端从此不再轮换它；面板手动「更新 Cookie」、脚本 → server。在 reload **之前**就算好并传给
    client.reload_cookies(keepalive_mode=...)：reload 进行中的兜底轮换也要按它挡住（新 PSID 的
    记录要等成功后才写）。
    """
    return keepalive_modes.mode_from_headers(request.headers)


def _record_keepalive_mode(account, mode: str) -> None:
    """把这个账号记成 mode，写在 client **当前**的 PSID 名下（client 自己知道换上的是哪个 PSID，
    含引号 / 分号清洗之后的值）。同步、绝不抛：cookie 已经换上 / 账号已经加上了，记不下保活方式
    只影响「服务端要不要轮换它」，绝不能把这次成功的操作报成失败（插件会当成没推上去、反复重推）。
    """
    try:
        recorded = account.client.set_keepalive_mode(mode)
    except Exception as e:
        logger.warning(f"Account {account.id}: could not record keepalive mode {mode}: {e}")
        return
    if recorded:  # 落盘失败时 keepalive_modes 自己已经告警过
        logger.info(f"Account {account.id}: keepalive mode -> {mode}")


def _sync_persisted_config(account, psid: str, psidts: str) -> None:
    """整套 Cookie 换上并回写 accounts.json 之后，让下次启动认得这份磁盘缓存（见
    GeminiWebClient.sync_persisted_config）。同步、绝不抛：cookie 已经换上了，这一步失败只影响重启后
    要不要再推一次，绝不能把这次成功的操作报成失败。"""
    try:
        account.client.sync_persisted_config(psid, psidts)
    except Exception as e:
        logger.warning(f"Account {account.id}: could not sync the cookie cache with accounts.json: {e}")


def _sync_legacy_writeback(account, psid: str, psidts: str) -> None:
    """旧格式 PUT（只带 psid / psidts）回写 accounts.json 之后：PSID 没变就把配置快照跟上（见
    GeminiWebClient.sync_persisted_psidts），否则整套 Cookie 换上之后的一次旧格式 PUT 会让下次启动清空
    整罐。PSID 变了照 v1.6.52 什么都不做。reload_cookies 的调用方式不变。同步、绝不抛：cookie 已经换上了。"""
    sync = getattr(account.client, "sync_persisted_psidts", None)
    if sync is None:
        return
    try:
        sync(psid, psidts)
    except Exception as e:
        logger.warning(f"Account {account.id}: could not sync the cookie cache with accounts.json: {e}")


def _accounts_for_full_set(psid: str) -> list:
    """POST /admin/reload-cookies 带整套 Cookie（插件没填账号 ID 时走这条）该依次试哪些账号。

    v1.6.52 拿同一份 Cookie 在池里逐个试、第一个成功的就换上；那时被覆盖的只有 PSID / PSIDTS，重启后
    还能从 accounts.json 找回来。整套 Cookie 不在 accounts.json 里，重启时又因 PSID 对不上被清掉，覆盖
    了就找不回来。所以：
    ①当前用的就是这套 Cookie 的谷歌登录（__Secure-1PSID 一致）的账号：只换给它，失败也不往下试；
    ②没有：单账号池照旧换给那唯一的账号（浏览器重新登录、PSID 变了的常见情况）；多账号池只试还没有
      自己整套 Cookie 的账号。全都有的话返回空列表，由调用方报 409。
    """
    candidates = [a for a in account_pool.accounts if a.client]
    owners = [a for a in candidates if client_says(a.client, "owns_cookie_set", psid)]
    if owners:
        return owners
    if len(candidates) <= 1:
        return candidates
    return [a for a in candidates if not client_says(a.client, "has_full_cookie_set")]


NO_MATCHING_ACCOUNT = (
    "This cookie set's __Secure-1PSID belongs to no account, and every account already holds its own "
    "full cookie set: update the intended account explicitly (PUT /admin/accounts/{id}/cookies)"
    " / 这套 Cookie 的 __Secure-1PSID 不属于池里任何账号，而每个账号都已有自己的整套 Cookie："
    "请显式指定要更新的账号（走 PUT /admin/accounts/{id}/cookies）"
)


async def _after_cookie_reload(account, mode: str) -> None:
    """换 cookie 成功之后的收尾（PUT /accounts/{id}/cookies 与 POST /reload-cookies 共用）。

    1. 记下这个账号由谁保活（mode 见 _push_source）。只在 reload 成功之后写，写在 reload 之后的
       **新** PSID 名下。先写它：从 reload 返回到这里没有 await、写记录本身也是同步的，浏览器推来
       的新 PSID 从换上到记成 browser 之间，刷新循环 / 自愈插不进来替它轮换（reload 进行中由
       keepalive_mode 参数挡着）。
    2. 池内状态当场回到可用（ACTIVE + consecutive_failures=0），不再依赖调用方随后调 /check。
    """
    _record_keepalive_mode(account, mode)
    await account_pool.mark_cookies_reloaded(account)


class BrowserCookie(BaseModel):
    """浏览器插件推来的一条 Cookie，字段名照 chrome.cookies.Cookie（sameSite / storeId 等多余字段忽略）。"""
    name: str
    value: str
    domain: str
    path: Optional[str] = "/"
    expirationDate: Optional[float] = None
    secure: Optional[bool] = None
    httpOnly: Optional[bool] = None
    hostOnly: Optional[bool] = None


class ReloadCookiesRequest(BaseModel):
    psid: Optional[str] = None
    psidts: Optional[str] = None
    # 整套 Cookie（谷歌 11-20 改版后光有 PSID / PSIDTS 只能以访客身份打开 /app）：
    # cookies = 浏览器插件 ≥1.4.0 推来的 chrome.cookies.Cookie 列表；cookie_header = 面板粘贴的整段
    # `Cookie:` 请求头。二选一；都不带 = 旧插件 / 旧脚本，行为与 v1.6.52 一致。
    cookies: Optional[list[BrowserCookie]] = None
    cookie_header: Optional[str] = None


def _full_cookie_set(req) -> list[StoredCookie] | None:
    """请求里带的整套 Cookie（已转成罐里的条目、域名已定），没带返回 None。不合法抛 CookieImportError。"""
    header = (req.cookie_header or "").strip()
    if req.cookies is not None and header:
        raise CookieImportError("send either cookies or cookie_header, not both")
    if req.cookies is not None:
        items = cookies_from_browser([c.model_dump() for c in req.cookies])
    elif header:
        items = cookies_from_header(header)
    else:
        return None
    if not items:
        raise CookieImportError("the cookie set contains no usable google.com cookies")
    return items


def _session_pair_of(items: list[StoredCookie], psid: Optional[str], psidts: Optional[str]) -> tuple[str, str]:
    """整套 Cookie 里 .google.com 的 __Secure-1PSID / __Secure-1PSIDTS 必须与请求的 psid / psidts 一致。

    psid / psidts 为 None（POST /admin/reload-cookies 可以不填）时取整套里的值。返回清洗后的
    (psid, psidts)。不一致抛 CookieImportError —— 消息里不带任何值。
    """
    by_name = {c.name: c.value for c in items if c.domain == GOOGLE_DOMAIN}
    set_psid = by_name.get("__Secure-1PSID", "")
    set_psidts = by_name.get("__Secure-1PSIDTS", "")
    if not set_psid:
        raise CookieImportError("the cookie set has no __Secure-1PSID for .google.com")
    want_psid = set_psid if psid is None else clean_cookie_value(psid)
    want_psidts = set_psidts if psidts is None else clean_cookie_value(psidts)
    if want_psid != set_psid or want_psidts != set_psidts:
        raise CookieImportError(
            "psid / psidts do not match __Secure-1PSID / __Secure-1PSIDTS in the cookie set"
        )
    return want_psid, want_psidts


def _invalid_cookies(e: CookieImportError) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={"error": {"message": str(e), "type": "invalid_cookies"}},
    )


def _log_full_cookie_set(account_id: str, items: list[StoredCookie]) -> None:
    """只记条数和有没有 OSID，绝不记值。"""
    has_osid = any(c.name in ("OSID", "__Secure-OSID") for c in items)
    logger.info(
        f"Account {account_id}: full cookie set applied ({len(items)} cookies, "
        f"OSID {'present' if has_osid else 'missing'})"
    )


class AddAccountRequest(BaseModel):
    # 整套 Cookie（v1.6.55 规格 C1）：cookies / cookie_header 同 ReloadCookiesRequest，二选一。带了整套
    # psid / psidts 可以不填（取整套里 .google.com 的 __Secure-1PSID/1PSIDTS），填了必须一致；都没带时
    # psid 必填（400），其余与 v1.6.54 一致。
    psid: Optional[str] = None
    psidts: Optional[str] = None
    label: str = ""
    auth_user: int = Field(default=0, ge=0, le=100)
    expected_email: Optional[str] = Field(default=None, max_length=254)
    cookies: Optional[list[BrowserCookie]] = None
    cookie_header: Optional[str] = None
    proxy: Optional[str] = None


MISSING_PSID = (
    "psid is required unless the full cookie set is sent (cookies or cookie_header)"
    " / 不带整段 Cookie（cookies / cookie_header）时 psid 必填"
)


def _invalid_request(message: str) -> JSONResponse:
    return JSONResponse(
        status_code=400,
        content={"error": {"message": message, "type": "invalid_request_error"}},
    )


def _without_cookie_values(text: str, values) -> str:
    """异常消息原样回给面板之前，把这次请求带来的 Cookie 值抹掉（错误信息里绝不能出现 Cookie 值）。
    太短的值（< 8 个字符）不当成凭据，免得把消息里的普通字样抹花。"""
    for value in sorted({v for v in values if v and len(v) >= 8}, key=len, reverse=True):
        text = text.replace(value, "***")
    return text


@router.post("/reload-cookies")
async def reload_cookies(request: Request, req: ReloadCookiesRequest = None):
    # 修复：result 仅在 `if account.client:` 内赋值，若账号池为空或所有账号无 client，
    # 循环体不执行、result 始终未绑定，后续 result.get(...) 会抛 UnboundLocalError
    # （显式 cookie 分支直接 500，.env 分支被误判为 "Failed to read .env"），
    # 且末尾 "No accounts available" 成为死代码。初始化 result=None 并在循环后兜底返回 503。
    mode = _push_source(request)
    full = None
    psid, psidts = (req.psid, req.psidts) if req else (None, None)
    if req:
        try:
            full = _full_cookie_set(req)
            if full is not None:
                psid, psidts = _session_pair_of(full, req.psid or None, req.psidts or None)
        except CookieImportError as e:
            return _invalid_cookies(e)
    if req and (psid or psidts):
        extra = {"cookies": full} if full is not None else {}
        if full is not None:
            # 整套 Cookie 只换给它所属的账号（见 _accounts_for_full_set）
            targets = _accounts_for_full_set(psid)
            if not targets and any(a.client for a in account_pool.accounts):
                return JSONResponse(
                    status_code=409,
                    content={"error": {"message": NO_MATCHING_ACCOUNT, "type": "no_matching_account"}},
                )
        else:
            targets = [a for a in account_pool.accounts if a.client]  # 旧格式：照旧逐个试
        result = None
        for account in targets:
            result = await account.client.reload_cookies(
                psid=psid, psidts=psidts, keepalive_mode=mode, **extra,
            )
            if result.get("success"):
                if full is not None:
                    _log_full_cookie_set(account.id, full)
                await _after_cookie_reload(account, mode)
                return {"status": "ok", "message": "Cookies reloaded successfully", "healthy": True}
        if result is None:
            return JSONResponse(
                status_code=503,
                content={"error": {"message": "No accounts available", "type": "reload_error"}},
            )
        return JSONResponse(
            status_code=503,
            content={"error": {"message": result.get("error", "Cookie reload failed"), "type": "reload_error"}},
        )
    else:
        from app.config import Settings
        try:
            fresh = Settings()
            result = None
            for account in account_pool.accounts:
                if account.client:
                    result = await account.client.reload_cookies(
                        psid=fresh.gemini_psid,
                        psidts=fresh.gemini_psidts,
                        keepalive_mode=mode,
                    )
                    if result.get("success"):
                        await _after_cookie_reload(account, mode)
                        return {"status": "ok", "message": "Cookies reloaded successfully", "healthy": True}
            if result is None:
                return JSONResponse(
                    status_code=503,
                    content={"error": {"message": "No accounts available", "type": "reload_error"}},
                )
            return JSONResponse(
                status_code=503,
                content={"error": {"message": result.get("error", "Cookie reload failed"), "type": "reload_error"}},
            )
        except Exception as e:
            return JSONResponse(
                status_code=500,
                content={"error": {"message": f"Failed to read .env: {e}", "type": "config_error"}},
            )


@router.get("/status")
async def admin_status():
    return _masked_status()


@router.get("/system-info")
async def system_info():
    import psutil
    proc = psutil.Process(os.getpid())
    mem = proc.memory_info()
    total_mem = psutil.virtual_memory().total
    uptime_seconds = int(time.time() - _start_time)

    return {
        "version": APP_VERSION,
        "python_version": platform.python_version(),
        "server_time": datetime.now().strftime("%Y/%m/%d %H:%M:%S"),
        "os": f"{platform.system()} {platform.release()}",
        "memory_usage": mem.rss // (1024 * 1024),
        "memory_total": total_mem // (1024 * 1024),
        "cpu_percent": psutil.cpu_percent(interval=0.1),
        "pid": os.getpid(),
        "run_mode": "Docker" if os.path.exists("/.dockerenv") else "直接运行",
        "uptime_seconds": uptime_seconds,
    }


@router.get("/check-account")
async def check_all_accounts():
    results = await account_pool.check_all()
    return {"accounts": results}


@router.get("/health-history")
async def health_history():
    history = []
    for account in account_pool.accounts:
        if account.client:
            history.extend(
                {**r, "account_id": account.id} for r in account.client.check_history
            )
    history.sort(key=lambda x: x.get("checked_at", ""), reverse=True)
    return {"total": len(history), "records": history[:50]}


@router.get("/accounts")
async def list_accounts():
    return _masked_status()


class LoginSessionCreateRequest(BaseModel):
    proxy: Optional[str] = None


def _login_viewer_url(session_id: str) -> str:
    base = f"/admin/accounts/login-session/{session_id}/vnc"
    return (f"{base}/vnc.html?autoconnect=true&resize=scale"
            f"&path={base}/ws")


def _require_browser_worker():
    worker = getattr(account_pool, "_browser_worker", None)
    if worker is None:
        raise BrowserWorkerError(
            "browser-worker is disabled; enable BROWSER_WORKER_ENABLED for interactive login"
        )
    return worker


@router.post("/accounts/login-session")
async def create_account_login_session(req: Optional[LoginSessionCreateRequest] = None):
    try:
        proxy = normalize_proxy(req.proxy if req is not None else None)
    except ValueError as e:
        return _invalid_request(f"Invalid proxy: {e}")
    try:
        worker = _require_browser_worker()
        account_id = account_pool.reserve_account_id()
        result = await worker.create_login_session(account_id, proxy=proxy)
    except BrowserWorkerError as e:
        return JSONResponse(
            status_code=503,
            content={"error": {"message": str(e), "type": "browser_worker_unavailable"}},
        )
    except Exception as e:
        logger.warning("Could not create a login session: %s", e)
        return JSONResponse(
            status_code=503,
            content={"error": {"message": str(e), "type": "login_session_failed"}},
        )
    session_id = str(result.get("session_id") or "")
    if not session_id:
        return JSONResponse(
            status_code=502,
            content={"error": {"message": "browser worker returned no session id",
                               "type": "login_session_failed"}},
        )
    session = login_sessions.create(
        account_id=result.get("account_id") or account_id,
        proxy=proxy,
        expires_at=float(result.get("expires_at") or 0),
        session_id=session_id,
    )
    return {
        "status": "ok",
        "session_id": session.session_id,
        "account_id": session.account_id,
        "viewer_url": _login_viewer_url(session.session_id),
        "expires_at": session.expires_at,
    }


@router.get("/accounts/login-session/{session_id}")
async def get_account_login_session(session_id: str):
    session = login_sessions.get(session_id)
    if session is None:
        return {"state": "expired", "email": "", "error": "login session not found"}
    try:
        result = await _require_browser_worker().get_login_session(session_id)
    except BrowserWorkerError as e:
        login_sessions.pop(session_id)
        return {"state": "expired", "email": "", "error": str(e)}
    session.state = str(result.get("state") or session.state)
    session.email = str(result.get("email") or "")
    result["session_id"] = session.session_id
    result["account_id"] = session.account_id
    return result


async def _commit_login_session(worker, session, result) -> dict:
    """Turn a completed worker login into a pool account (shared by both
    interactive and credential imports). Raises the same exceptions as before;
    the caller maps them to HTTP responses and discards the browser profile.
    """
    try:
        items = cookies_from_browser(result.get("cookies") or [])
        psid, psidts = _session_pair_of(items, None, None)
        account = await account_pool.add_account(
            psid=psid,
            psidts=psidts,
            label="",
            cookies=items,
            proxy=session.proxy,
            auth_user=int(result.get("auth_user") or 0),
            expected_email=str(result.get("email") or ""),
            account_id=session.account_id,
        )
    except Exception:
        await worker.discard_account(session.account_id)
        raise
    _log_full_cookie_set(account.id, items)
    _sync_persisted_config(account, account.psid, account.psidts)
    _record_keepalive_mode(account, keepalive_modes.MODE_SERVER)
    try:
        probe = await account_pool.probe_account_models(account.id)
    except Exception as exc:
        logger.warning("Account %s: post-login model probe failed: %s", account.id, exc)
        probe = None
    email = str(getattr(account.client, "email", "") or result.get("email") or "")
    return {
        "id": account.id,
        "label": email,
        "email": email,
        "status": account.status.value,
        "tier": (probe or {}).get("tier") or (
            getattr(account.client, "account_tier", "") if account.client else ""
        ),
        "models": ((probe or {}).get("model_probe") or {}).get("models", []),
        "browser_session": account.browser_session_state,
        "browser_session_email": account.browser_session_email,
    }


@router.post("/accounts/login-session/{session_id}/complete")
async def complete_account_login_session(session_id: str):
    session = login_sessions.get(session_id)
    if session is None:
        return JSONResponse(
            status_code=404,
            content={"error": {"message": "Login session not found", "type": "not_found"}},
        )
    try:
        worker = _require_browser_worker()
    except BrowserWorkerError as e:
        return JSONResponse(
            status_code=503,
            content={"error": {"message": str(e), "type": "browser_worker_unavailable"}},
        )
    try:
        result = await worker.complete_login_session(session_id)
    except BrowserWorkerError as e:
        return JSONResponse(
            status_code=409,
            content={"error": {"message": str(e), "type": "login_not_completed"}},
        )
    try:
        account = await _commit_login_session(worker, session, result)
    except CookieImportError as e:
        login_sessions.pop(session_id)
        return _invalid_cookies(e)
    except DuplicateAccountError as e:
        login_sessions.pop(session_id)
        content = {
            "message": str(e), "type": "duplicate_account",
            "account_id": e.account_id, "adding": e.adding,
        }
        if e.email and "@" in e.email:
            content["email"] = e.email
            content["label"] = e.email
        return JSONResponse(status_code=409, content={"error": content})
    except BrowserSessionVerificationError as e:
        login_sessions.pop(session_id)
        return JSONResponse(
            status_code=503,
            content={"error": {
                "message": str(e), "type": "browser_session_verification_failed",
                "account_id": session.account_id,
            }},
        )
    except Exception as e:
        login_sessions.pop(session_id)
        values = [str(c.get("value") or "") for c in (result.get("cookies") or [])]
        return JSONResponse(
            status_code=500,
            content={"error": {"message": _without_cookie_values(str(e), values),
                               "type": "add_account_error"}},
        )
    login_sessions.pop(session_id)
    return {"status": "ok", "account": account}


@router.delete("/accounts/login-session/{session_id}")
async def cancel_account_login_session(session_id: str):
    session = login_sessions.get(session_id)
    if session is None:
        return {"status": "ok", "cancelled": False}
    try:
        await _require_browser_worker().cancel_login_session(session_id)
    except BrowserWorkerError:
        logger.debug("worker login session already gone: %s", session_id, exc_info=True)
    login_sessions.pop(session_id)
    return {"status": "ok", "cancelled": True}


# ---------------------------------------------------------------------------
# Batch credential import
#
# Input lines are ``email----password----2fa``. The 2FA column is the
# base32 TOTP secret (the same key you paste on https://2fa.vip/). The site
# computes the six digits locally with RFC 6238; the worker uses the identical
# algorithm, so no third-party website has to be reachable during a batch.
# ---------------------------------------------------------------------------

_BATCH_LOGIN_JOBS: dict[str, dict] = {}
_BATCH_LOGIN_MAX_LINES = 50
_BATCH_LOGIN_JOB_TTL = 6 * 60 * 60


class BatchLoginRequest(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    proxy: Optional[str] = None


def _parse_batch_accounts(text: str) -> list[dict]:
    entries: list[dict] = []
    errors: list[str] = []
    for number, raw in enumerate(str(text or "").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("----")]
        if len(parts) < 2:
            errors.append(f"line {number}: expected email----password----2fa")
            continue
        email, password = parts[0], parts[1]
        totp_secret = "----".join(parts[2:]).strip() if len(parts) > 2 else ""
        if "@" not in email or email.startswith("@") or email.endswith("@"):
            errors.append(f"line {number}: invalid email")
            continue
        if not password:
            errors.append(f"line {number}: password is empty")
            continue
        entries.append({
            "line": number,
            "email": email,
            "password": password,
            "totp_secret": totp_secret,
        })
    if errors:
        raise ValueError("; ".join(errors[:8]))
    if not entries:
        raise ValueError("no account lines found")
    if len(entries) > _BATCH_LOGIN_MAX_LINES:
        raise ValueError(f"at most {_BATCH_LOGIN_MAX_LINES} accounts per batch")
    return entries


def _purge_batch_jobs() -> None:
    cutoff = time.time() - _BATCH_LOGIN_JOB_TTL
    for job_id, job in list(_BATCH_LOGIN_JOBS.items()):
        if job.get("created_at", 0) < cutoff:
            _BATCH_LOGIN_JOBS.pop(job_id, None)
    while len(_BATCH_LOGIN_JOBS) > 20:
        oldest = min(_BATCH_LOGIN_JOBS, key=lambda key: _BATCH_LOGIN_JOBS[key]["created_at"])
        _BATCH_LOGIN_JOBS.pop(oldest, None)


def _batch_snapshot(job: dict) -> dict:
    return {
        "job_id": job["job_id"],
        "state": job["state"],
        "total": job["total"],
        "done": job["done"],
        "error": job.get("error", ""),
        "items": [
            {
                "line": item.get("line", 0),
                "email": item.get("email", ""),
                "state": item.get("state", "queued"),
                "stage": item.get("stage", ""),
                "account_id": item.get("account_id", ""),
                "tier": item.get("tier", ""),
                "models": item.get("models", []),
                "error": item.get("error", ""),
                "viewer_url": item.get("viewer_url", ""),
            }
            for item in job["items"]
        ],
    }


async def _batch_import_one(worker, entry: dict, proxy: str, item: dict) -> None:
    """Sign in one account and import it. Mutates ``item`` with progress."""
    account_id = account_pool.reserve_account_id()
    item["account_id"] = account_id
    item["stage"] = "starting"
    created = await worker.create_login_session(
        account_id,
        proxy=proxy,
        email=entry["email"],
        password=entry["password"],
        totp_secret=entry["totp_secret"],
    )
    session_id = str(created.get("session_id") or "")
    if not session_id:
        raise RuntimeError("browser worker returned no login session id")
    session = login_sessions.create(
        account_id=str(created.get("account_id") or account_id),
        proxy=proxy,
        expires_at=float(created.get("expires_at") or 0),
        session_id=session_id,
    )
    item["viewer_url"] = _login_viewer_url(session_id)
    deadline = time.time() + 600
    try:
        while True:
            if time.time() >= deadline:
                raise RuntimeError(
                    "timed out waiting for the Google sign-in; complete the "
                    "CAPTCHA/manual login window if one was opened"
                )
            status = await worker.get_login_session(session_id)
            state = str(status.get("state") or "")
            progress = str(status.get("progress") or "")
            if progress:
                item["stage"] = progress
            if state == "logged_in":
                break
            if state in ("failed", "expired", "cancelled"):
                raise RuntimeError(
                    str(status.get("automation_error") or status.get("error")
                        or f"login {state}")
                )
            await asyncio.sleep(2.0)
        item["stage"] = "importing"
        result = await worker.complete_login_session(session_id)
        summary = await _commit_login_session(worker, session, result)
        item.update({
            "state": "done",
            "stage": "done",
            "email": summary.get("email") or entry["email"],
            "tier": summary.get("tier", ""),
            "models": summary.get("models", []),
            "account_id": summary.get("id", account_id),
        })
        item.pop("viewer_url", None)
    finally:
        login_sessions.pop(session_id)
        # Complete removes the worker session; cancel is a no-op then. On any
        # failure it also deletes the half-signed-in profile.
        try:
            await worker.cancel_login_session(session_id)
        except Exception:
            logger.debug("batch login: worker session cleanup failed", exc_info=True)


async def _run_batch_login(job: dict, entries: list[dict], proxy: str) -> None:
    try:
        worker = _require_browser_worker()
    except BrowserWorkerError as exc:
        job["state"] = "failed"
        job["error"] = str(exc)
        return
    for entry, item in zip(entries, job["items"]):
        if job.get("cancelled"):
            item["state"] = "cancelled"
            item["stage"] = "cancelled"
            continue
        item["state"] = "running"
        try:
            await _batch_import_one(worker, entry, proxy, item)
        except DuplicateAccountError as exc:
            item.update({
                "state": "duplicate",
                "stage": "duplicate",
                "email": exc.email or entry["email"],
                "error": str(exc),
            })
            item.pop("viewer_url", None)
        except Exception as exc:
            message = str(exc)
            # Never echo the password / TOTP secret back to the panel.
            for secret in (entry["password"], entry["totp_secret"]):
                if secret:
                    message = message.replace(secret, "***")
            item.update({"state": "failed", "stage": "failed", "error": message})
            item.pop("viewer_url", None)
        finally:
            job["done"] += 1
    job["state"] = "done"


@router.post("/accounts/batch-login")
async def start_batch_login(req: BatchLoginRequest):
    try:
        entries = _parse_batch_accounts(req.text)
    except ValueError as exc:
        return _invalid_request(str(exc))
    try:
        proxy = normalize_proxy(req.proxy)
    except ValueError as exc:
        return _invalid_request(f"Invalid proxy: {exc}")
    try:
        _require_browser_worker()
    except BrowserWorkerError as exc:
        return JSONResponse(
            status_code=503,
            content={"error": {"message": str(exc), "type": "browser_worker_unavailable"}},
        )
    _purge_batch_jobs()
    job = {
        "job_id": secrets.token_urlsafe(18),
        "state": "running",
        "total": len(entries),
        "done": 0,
        "error": "",
        "created_at": time.time(),
        "items": [
            {
                "line": entry["line"],
                "email": entry["email"],
                "state": "queued",
                "stage": "queued",
            }
            for entry in entries
        ],
    }
    _BATCH_LOGIN_JOBS[job["job_id"]] = job
    task = asyncio.create_task(_run_batch_login(job, entries, proxy))
    job["_task"] = task
    task.add_done_callback(lambda _: job.pop("_task", None))
    return {"status": "ok", **_batch_snapshot(job)}


@router.get("/accounts/batch-login/{job_id}")
async def get_batch_login(job_id: str):
    _purge_batch_jobs()
    job = _BATCH_LOGIN_JOBS.get(str(job_id))
    if job is None:
        return JSONResponse(
            status_code=404,
            content={"error": {"message": "batch job not found", "type": "not_found"}},
        )
    return _batch_snapshot(job)


@router.delete("/accounts/batch-login/{job_id}")
async def cancel_batch_login(job_id: str):
    job = _BATCH_LOGIN_JOBS.get(str(job_id))
    if job is None:
        return {"status": "ok", "cancelled": False}
    job["cancelled"] = True
    return {"status": "ok", "cancelled": True}


@router.post("/accounts")
async def add_account(req: AddAccountRequest, request: Request):
    try:
        proxy = normalize_proxy(req.proxy)
    except ValueError as e:
        return _invalid_request(f"Invalid proxy: {e}")
    try:
        full = _full_cookie_set(req)
        if full is not None:
            psid, psidts = _session_pair_of(
                full, clean_cookie_value(req.psid) or None, clean_cookie_value(req.psidts) or None,
            )
        else:
            psid, psidts = clean_cookie_value(req.psid), req.psidts or ""
    except CookieImportError as e:
        return _invalid_cookies(e)
    if not psid:
        return _invalid_request(MISSING_PSID)
    # Imported account labels are always the authenticated Gemini email. Ignore
    # any client-supplied label so account-N / stale labels cannot be persisted.
    label = ""
    # 整套 Cookie 由 add_account 交给新账号的第一次初始化，在第一次 GET /app 之前装罐（见
    # GeminiWebClient.initialize）；装罐用的是与 reload_cookies 同一个 replace_cookies。
    extra = {"cookies": full} if full is not None else {}
    try:
        account = await account_pool.add_account(
            psid=psid, psidts=psidts, label=label, proxy=proxy,
            auth_user=req.auth_user, expected_email=req.expected_email or "", **extra,
        )
    except DuplicateAccountError as e:
        # 重复导入永远是 409：不新建账号、不动已有 Cookie。带上探测到（或原本就有）的
        # 邮箱，插件才能把已有账号显示成邮箱名而不是 account-N。
        content = {
            "message": str(e), "type": "duplicate_account", "account_id": e.account_id,
            "adding": e.adding,
        }
        if e.email and "@" in e.email:
            content["email"] = e.email
            content["label"] = e.email
        return JSONResponse(status_code=409, content={"error": content})
    except AccountEmailError as e:
        return _invalid_request(str(e))
    except BrowserSessionVerificationError as e:
        account = next((a for a in account_pool.accounts if a.id == e.account_id), None) if e.account_id else None
        return JSONResponse(
            status_code=503,
            content={"error": {
                "message": str(e), "type": "browser_session_verification_failed",
                "account_id": e.account_id or None,
                "browser_session": account.browser_session_state if account else "verification_failed",
            }},
        )
    except AccountIdentityMismatchError as e:
        return JSONResponse(
            status_code=409,
            content={"error": {"message": str(e), "type": "account_identity_mismatch"}},
        )
    except Exception as e:
        values = [psid, psidts, req.psid, req.psidts, *(c.value for c in full or ())]
        return JSONResponse(
            status_code=500,
            content={"error": {"message": _without_cookie_values(str(e), values), "type": "add_account_error"}},
        )
    if full is not None:
        # 与 PUT /admin/accounts/{id}/cookies 同口径：add_account 已把 psid / psidts 写进 accounts.json，
        # 让罐文件名与配置快照跟上，下次启动才认得这份整套 Cookie
        _log_full_cookie_set(account.id, full)
        _sync_persisted_config(account, account.psid, account.psidts)
    # 新添加的账号同样按来源记保活方式（面板 / 脚本 → server）。记录按 PSID 存、删账号时不清：
    # 不记的话，删掉一个浏览器保活的账号、再用同一份 cookie 加回来，会直接继承旧的 browser ——
    # 服务端不轮换、插件也不再推，几小时后过期。
    _record_keepalive_mode(account, _push_source(request))
    email = str(getattr(account.client, "email", "") or "").strip()
    if not email or account.label != email:
        # Final invariant at the API boundary: never report a synthetic label as
        # the account name, even if a future pool path forgets to normalize it.
        return _invalid_request(str(AccountEmailError()))
    return {
        "status": "ok",
        "account": {
            "id": account.id,
            "label": email,
            "email": email,
            "status": account.status.value,
            "tier": getattr(account.client, "account_tier", "") if account.client else "",
            "browser_session": account.browser_session_state,
            "browser_session_email": account.browser_session_email,
        },
        "full_cookie_set": full is not None,
    }


class UpdateLabelRequest(BaseModel):
    # 缺字段 / null / 不是字符串（数字、列表……）一律按不合法处理（400，见 clean_label），不走 FastAPI 的 422
    label: Any = None


@router.patch("/accounts/{account_id}")
async def update_account_label(account_id: str, req: Optional[UpdateLabelRequest] = None):
    """Refresh the managed label from Gemini's currently authenticated email."""
    try:
        requested_label = None
        if req is not None and req.label is not None:
            requested_label = clean_label(req.label)
        account = await account_pool.refresh_account_email_label(account_id, requested_label)
    except AccountEmailError as e:
        return _invalid_request(str(e))
    except InvalidLabelError as e:
        return _invalid_request(str(e))
    except Exception as e:
        # 写盘失败（OSError；池里别的账号的标签写不进 UTF-8 时的 UnicodeEncodeError 也是 ValueError，
        # 不能当成「标签不合法」）。set_label 已把内存里的标签退回原值。accounts.json 里存着 PSID，
        # 消息回给面板、写日志之前先抹掉池里的凭据值
        values = [v for a in account_pool.accounts for v in (a.psid, a.psidts)]
        detail = _without_cookie_values(str(e), values)
        logger.error(f"Account {account_id}: could not save the new label: {detail}")
        return JSONResponse(
            status_code=500,
            content={"error": {"message": f"Could not save accounts file: {detail}", "type": "persist_error"}},
        )
    if account is None:
        return JSONResponse(
            status_code=404,
            content={"error": {"message": f"Account {account_id} not found", "type": "not_found"}},
        )
    return {"status": "ok", "account": {"id": account.id, "label": account.label}}


class UpdateProxyRequest(BaseModel):
    # 空字符串 / 缺省 = 清除代理，改回服务器默认出口
    proxy: Optional[str] = None


@router.patch("/accounts/{account_id}/proxy")
async def update_account_proxy(account_id: str, req: Optional[UpdateProxyRequest] = None):
    """在线修改某个账号的出口代理（只动 proxy，不碰 Cookie / 标签 / 保活方式）。"""
    try:
        proxy = normalize_proxy(req.proxy if req is not None else None)
    except ValueError as e:
        return _invalid_request(f"Invalid proxy: {e}")
    try:
        account = await account_pool.update_account_proxy(account_id, proxy)
    except Exception as e:
        values = [v for a in account_pool.accounts for v in (a.psid, a.psidts)]
        detail = _without_cookie_values(str(e), values)
        logger.error(f"Account {account_id}: could not save the new proxy: {detail}")
        return JSONResponse(
            status_code=500,
            content={"error": {"message": f"Could not save accounts file: {detail}", "type": "persist_error"}},
        )
    if account is None:
        return JSONResponse(
            status_code=404,
            content={"error": {"message": f"Account {account_id} not found", "type": "not_found"}},
        )
    return {
        "status": "ok",
        "account": {
            "id": account.id,
            "label": account.label,
            "proxy": mask_proxy(account.proxy),
        },
    }


@router.delete("/accounts/{account_id}")
async def remove_account(account_id: str):
    removed = await account_pool.remove_account(account_id)
    if removed:
        return {"status": "ok", "message": f"Account {account_id} removed"}
    return JSONResponse(
        status_code=404,
        content={"error": {"message": f"Account {account_id} not found", "type": "not_found"}},
    )


@router.get("/accounts/{account_id}/check")
async def check_single_account(account_id: str):
    try:
        result = await account_pool.check_account(account_id)
        return result
    except ValueError as e:
        return JSONResponse(
            status_code=404,
            content={"error": {"message": str(e), "type": "not_found"}},
        )


@router.post("/accounts/{account_id}/probe-models")
async def probe_account_models(account_id: str):
    """刷新已配置账号的模型目录，不发起生成。"""
    result = await account_pool.probe_account_models(account_id)
    if result is not None:
        return result
    return JSONResponse(
        status_code=404,
        content={"error": {"message": "Account not found", "type": "not_found"}},
    )


class TestAccountRequest(BaseModel):
    model: str = Field(default="gemini-auto", max_length=120)
    prompt: str = Field(default="hi", min_length=1, max_length=4000)
    thinking_level: str = Field(default="", max_length=16)


@router.post("/accounts/{account_id}/test")
async def test_account_connection(account_id: str, req: TestAccountRequest):
    """Run one real generation pinned to this account (browser-worker path).

    The panel's "检测" only checks cookies/tokens; this endpoint answers the
    practical question "can this account actually generate right now?" with the
    model it selected and the thinking level it applied.
    """
    account = next((a for a in account_pool.accounts if a.id == account_id), None)
    if account is None:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error": "Account not found", "type": "not_found"},
        )
    # A worker restart (deploy) can leave the pool's status momentarily at
    # "expired" while the cookies are still fine. Heal once before pinning the
    # test, otherwise the caller sees the misleading
    # "Pinned account unavailable (expired/busy/cooldown)" message.
    status_value = str(getattr(account.status, "value", account.status))
    healthy = bool(account.client is not None and account.client.is_healthy)
    if status_value != "active" or not healthy:
        try:
            await account_pool.check_account(account_id)
        except Exception as exc:
            logger.warning("Account %s: pre-test recovery failed: %s", account_id, exc)
    status_value = str(getattr(account.status, "value", account.status))
    if status_value != "active":
        return JSONResponse(
            status_code=409,
            content={
                "ok": False,
                "error": f"account is {status_value}; click 检测 or re-import it first",
                "type": "account_unavailable",
                "account_id": account_id,
            },
        )
    level = req.thinking_level.strip().lower()
    extended = level if level in ("low", "medium", "high") else False
    started = time.time()
    # The browser path can otherwise wait through several 60s render windows.
    # A diagnostic must return something within a bounded time.
    timeout_seconds = 66.0
    try:
        result = await asyncio.wait_for(
            account_pool.generate(
                req.prompt, req.model, account_id=account_id, extended_thinking=extended,
                browser_timeout_ms=55000,
            ),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        return JSONResponse(
            status_code=504,
            content={
                "ok": False,
                "error": f"test timed out after {int(timeout_seconds)}s "
                         "(browser slot did not produce an answer)",
                "elapsed_ms": int((time.time() - started) * 1000),
                "account_id": account_id,
            },
        )
    except Exception as e:
        values = [v for a in account_pool.accounts for v in (a.psid, a.psidts)]
        detail = _without_cookie_values(str(e), values)
        return JSONResponse(
            status_code=classify_error(e)[0] if isinstance(e, BrowserWorkerError) else 502,
            content={
                "ok": False,
                "error": detail,
                "elapsed_ms": int((time.time() - started) * 1000),
                "account_id": account_id,
            },
        )
    text = str(result.get("text") or "")
    return {
        "ok": bool(text),
        "text": text,
        "model": req.model,
        "model_selected": result.get("model_selected"),
        "model_active": result.get("model_active") or "",
        "thinking_level": result.get("thinking_level") or level,
        "thinking_level_selected": result.get("thinking_level_selected"),
        "elapsed_ms": int((time.time() - started) * 1000),
        "conversation_id": result.get("conversation_id") or "",
        "account_id": account_id,
    }


class UpdateCookiesRequest(BaseModel):
    psid: str
    psidts: str = ""
    auth_user: Optional[int] = Field(default=None, ge=0, le=100)
    expected_email: Optional[str] = Field(default=None, max_length=254)
    # 见 ReloadCookiesRequest：整套 Cookie，二选一；带了就整套换上，且 psid / psidts 必须与其中的
    # __Secure-1PSID / __Secure-1PSIDTS 一致（不一致 400）。完整 Cookie 只进该账号的 Cookie 罐文件
    # （data/cookies/<hash>.json），accounts.json 照旧只存 psid / psidts。
    cookies: Optional[list[BrowserCookie]] = None
    cookie_header: Optional[str] = None


@router.put("/accounts/{account_id}/cookies")
async def update_account_cookies(account_id: str, req: UpdateCookiesRequest, request: Request):
    try:
        full = _full_cookie_set(req)
        if full is not None:
            _session_pair_of(full, req.psid, req.psidts)
    except CookieImportError as e:
        return _invalid_cookies(e)
    extra = {"cookies": full} if full is not None else {}
    for account in account_pool.accounts:
        if account.id == account_id:
            if account.client:
                mode = _push_source(request)
                old_auth_user = account.auth_user
                old_auth_user_confirmed = account.auth_user_confirmed
                old_expected_email = getattr(account.client, "_expected_email", "")
                old_strict_auth_user = getattr(account.client, "_strict_auth_user", False)
                if req.auth_user is not None:
                    account.auth_user = req.auth_user
                    account.client._auth_user = req.auth_user
                if req.expected_email:
                    account.client._expected_email = req.expected_email
                    account.client._strict_auth_user = True
                result = await account.client.reload_cookies(
                    psid=req.psid, psidts=req.psidts, keepalive_mode=mode, **extra,
                )
                if result.get("identity_mismatch"):
                    account.auth_user = old_auth_user
                    account.auth_user_confirmed = old_auth_user_confirmed
                    account.client._auth_user = old_auth_user
                    account.client._expected_email = old_expected_email
                    account.client._strict_auth_user = old_strict_auth_user
                    return JSONResponse(
                        status_code=409,
                        content={"error": {"message": "The selected Gemini tab identity did not match the imported session.",
                                           "type": "account_identity_mismatch"}},
                    )
                if result.get("success"):
                    if req.expected_email:
                        actual_email = str(getattr(account.client, "email", "") or "").strip()
                        if actual_email.casefold() != req.expected_email.casefold():
                            account.auth_user = old_auth_user
                            account.auth_user_confirmed = old_auth_user_confirmed
                            account.client._auth_user = old_auth_user
                            account.client._expected_email = old_expected_email
                            account.client._strict_auth_user = old_strict_auth_user
                            return JSONResponse(
                                status_code=409,
                                content={"error": {"message": "The selected Gemini tab identity did not match the imported session.",
                                                   "type": "account_identity_mismatch"}},
                            )
                        account.label = actual_email
                        account.auth_user_confirmed = True
                        if req.auth_user is not None:
                            account.auth_user = req.auth_user
                        account.client._strict_auth_user = True
                    elif req.auth_user is not None:
                        account.auth_user = req.auth_user
                    if getattr(account_pool, "_browser_worker", None) is not None:
                        try:
                            if req.expected_email:
                                account.client._expected_email = req.expected_email
                                account.client._strict_auth_user = True
                            await account_pool._open_browser_worker_session(account, required=True)
                        except BrowserSessionVerificationError as exc:
                            account.auth_user = old_auth_user
                            account.auth_user_confirmed = old_auth_user_confirmed
                            account.client._auth_user = old_auth_user
                            account.client._expected_email = old_expected_email
                            account.client._strict_auth_user = old_strict_auth_user
                            return JSONResponse(
                                status_code=503,
                                content={"error": {"message": str(exc),
                                                   "type": "browser_session_verification_failed"}},
                            )
                    # 回写 accounts.json：否则面板刚救活的账号在下次重启时又拿着添加账号
                    # 那一刻的旧 cookie 起来（启动时的"配置值"就是 accounts.json 里这一份）。
                    persisted = account_pool.persist_account_cookies(account_id, req.psid, req.psidts)
                    if full is not None:
                        _log_full_cookie_set(account_id, full)
                        if persisted:
                            _sync_persisted_config(account, req.psid, req.psidts)
                    elif persisted:
                        # 旧格式也要让配置快照跟上，否则下次启动会清掉之前换上的整套 Cookie
                        _sync_legacy_writeback(account, req.psid, req.psidts)
                    if req.auth_user is not None or req.expected_email:
                        try:
                            account_pool._save_to_file()
                        except Exception as e:
                            logger.warning("Account %s auth-user selection could not be persisted: %s",
                                           account.id, e)
                    await _after_cookie_reload(account, mode)
                    return {"status": "ok", "message": f"Account {account_id} cookies updated"}
                account.auth_user = old_auth_user
                account.auth_user_confirmed = old_auth_user_confirmed
                account.client._auth_user = old_auth_user
                account.client._expected_email = old_expected_email
                account.client._strict_auth_user = old_strict_auth_user
                return JSONResponse(
                    status_code=503,
                    content={"error": {"message": result.get("error", "Cookie reload failed"), "type": "reload_error"}},
                )
            return JSONResponse(
                status_code=503,
                content={"error": {"message": "Account client not initialized", "type": "client_error"}},
            )
    return JSONResponse(
        status_code=404,
        content={"error": {"message": f"Account {account_id} not found", "type": "not_found"}},
    )


@router.get("/verify")
async def verify_token():
    return {"status": "ok"}


@router.post("/restart")
async def restart_server(confirm: bool = False):
    """重启服务（已受 admin 鉴权保护）。需 confirm=true 防误触，
    避免无意/单击直接触发进程级 SIGTERM 造成可用性中断（VULN-009）。"""
    if not confirm:
        return JSONResponse(
            status_code=400,
            content={"error": {"message": "重启需二次确认，请带查询参数 ?confirm=true", "type": "confirmation_required"}},
        )
    import threading
    import signal

    def _restart():
        time.sleep(0.5)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=_restart, daemon=True).start()
    return {"status": "ok", "message": "Server restarting..."}


def _version_key(v: str) -> tuple:
    """"1.6.59" → (1, 6, 59)；每段只取开头的数字，取不到算 0。"""
    import re as _re
    return tuple(int(m.group()) if (m := _re.match(r"\d+", part)) else 0 for part in v.strip().split("."))


def _is_newer(latest: str, current: str) -> bool:
    """只有 Release 版本比正在运行的版本新才算有更新。以前用 !=：先打 tag、Release 还没发出来的
    那几分钟，或从 main 跑的新代码，面板都会反过来提示「更新到」一个更旧的版本。"""
    if not latest:
        return False
    try:
        return _version_key(latest) > _version_key(current)
    except Exception:
        return latest != current


@router.get("/check-update")
async def check_update():
    """Report version information only; do not forward links or external release content."""
    import httpx

    current = APP_VERSION
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                "https://api.github.com/repos/xwteam/gemini2api/releases/latest",
                headers={"Accept": "application/vnd.github.v3+json"}
            )
            if resp.status_code == 200:
                data = resp.json()
                latest = data.get("tag_name", "").lstrip("v")
                return {
                    "current": current,
                    "latest": latest,
                    "has_update": _is_newer(latest, current),
                }
    except Exception as e:
        logger.error(f"Failed to check update: {e}")

    return {"current": current, "latest": current, "has_update": False}


@router.post("/update")
async def perform_update():
    """Return update instructions"""
    return {
        "status": "ok",
        "message": "Run this command from the project directory on your server to update:",
        "command": "./deploy.sh",
    }


class CleanupWebChatsRequest(BaseModel):
    keep_hours: float = 24.0
    skip_pinned: bool = True
    # managed = 只删本服务自己建的会话（安全，自动清理走的也是这条）；
    # all = 删号下**所有**超期会话，含用户自己在 gemini.google.com 上建的（不可逆）。
    scope: str = "managed"
    # 出厂先出清单不删东西：确认清单后再带 dry_run=false 执行（issue #23）。
    dry_run: bool = True
    # scope=all 且真要执行时必须显式给 true —— 那条路会删到用户自己的会话。
    confirm: bool = False
    # dry-run 清单里的 cid，原样回传。scope=all 执行时**必填**：删除集合严格只在这份清单里取，
    # 所以「人确认了几条」与「实际删了几条」永远对得上（清单拉不全时这一次少删几条，再跑一遍
    # dry-run 接着清）。scope=managed 给了也照样收一层（名单 ∩ 清单）。
    cids: list[str] | None = None


@router.get("/web-chats")
async def list_web_chats(recent: int = 300):
    """列出账号在 Gemini 网页端的会话（只读，用于排查/确认清理范围）。"""
    try:
        return {"accounts": await account_pool.list_web_chats(recent=recent)}
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


_cleanup_bg_tasks: set = set()


@router.post("/cleanup-web-chats")
async def cleanup_web_chats(req: CleanupWebChatsRequest = None):
    """手动清理网页端会话。**出厂是 dry-run**：先出清单，确认后再执行（issue #23）。

    - ``scope="managed"``（默认）：只动本服务自己建的会话，用户手动建的从机制上不会被删。
    - ``scope="all"``：按时间列号下**所有**超期会话，**包含用户自己建的**。这是改动之前就堆在
      网页端的旧会话唯一的出口，所以留着，但要 ``dry_run=false`` + ``confirm=true`` + 把 dry-run
      清单里的 ``cids`` 原样回传才会执行 —— 删除集合严格只在那份清单里取。

    为什么执行必须带着清单：dry-run 只看得见谷歌给的那一页，而清理会一边删一边往前翻页。不把
    清单当约束的话，人确认的是 3 条、实际删掉的可能是 7 条，而清单外那几条正是用户自己的会话
    （三路审查里实测到的那条）。拉不全时响应里 ``list_complete=false`` + ``would_delete`` 标成
    下界，删完再跑一遍 dry-run 就能接着清。

    dry-run 同步返回清单（只读两个 RPC）；真执行走后台任务立即返回：重度堆积账号可能耗时数分钟
    （每删一个间隔 0.3s），同步等待会让 HTTP 请求超时。结果在服务端日志可见。
    """
    req = req or CleanupWebChatsRequest()
    if req.scope not in ("managed", "all"):
        return JSONResponse(status_code=400, content={
            "error": "scope 只能是 managed（只删本服务自建的会话）或 all（号下所有超期会话，含用户自己的）"})
    only_managed = req.scope == "managed"
    import asyncio

    if req.dry_run:
        try:
            plan = await account_pool.plan_web_chats_cleanup(
                keep_hours=req.keep_hours, skip_pinned=req.skip_pinned, only_managed=only_managed,
            )
        except Exception as e:
            return JSONResponse(status_code=500, content={"error": str(e)})
        rows = [a for a in plan if isinstance(a, dict)]
        # 清单完整性必须摆在顶层：埋在 accounts[i] 里，照着一份残缺清单按「确认」的人根本看不见
        list_ok = all(a.get("list_ok") for a in rows if "list_ok" in a)
        list_complete = all(a.get("list_complete") for a in rows if "list_complete" in a)
        cids = [c["cid"] for a in rows for c in (a.get("to_delete") or []) if c.get("cid")]
        message = "这只是清单，什么都没删。核对无误后再带 dry_run=false 执行"
        if not only_managed:
            message += ("（scope=all 还要 confirm=true，并把 cids 原样回传：只删清单里的这些）"
                        "。清单只覆盖谷歌这一次返回的那些会话（每个账号最多 listed_limit 条，"
                        "谷歌不给游标，证明不了「这就是全部」）—— 删完再跑一遍 dry-run，"
                        "直到 would_delete 为 0")
        if not list_complete:
            message += ("。注意：谷歌这次没把会话列全（list_complete=false），would_delete 只是下界 —— "
                        "删完再跑一遍 dry-run，直到清单为空")
        return {
            "status": "dry-run",
            "scope": req.scope,
            "accounts": plan,
            "would_delete": len(cids),
            "cids": cids,
            "list_ok": list_ok,
            "list_complete": list_complete,
            "would_delete_is_lower_bound": not list_complete,
            "message": message,
        }

    if not only_managed and not req.confirm:
        return JSONResponse(status_code=400, content={
            "error": "scope=all 会删掉账号下所有超期会话（包含你自己在 gemini.google.com 上建的）。"
                     "请先用 dry_run=true 看清单，确认后再带 confirm=true 执行",
        })

    confirmed = [c for c in (req.cids or []) if isinstance(c, str) and c]
    if not only_managed and not confirmed:
        return JSONResponse(status_code=400, content={
            "error": "scope=all 执行时必须把 dry_run=true 清单里的 cid 原样回传（字段 cids）："
                     "删除集合只在这份清单里取，所以确认几条就删几条。清单可能不全（list_complete=false），"
                     "删完再跑一遍 dry-run 接着清",
        })

    async def _run():
        try:
            if only_managed:
                await account_pool.cleanup_web_chats(
                    keep_hours=req.keep_hours, skip_pinned=req.skip_pinned,
                    only_cids=confirmed or None,
                )
            else:
                logger.warning(f"[cleanup-web-chats] 按人工确认执行 scope=all 清理："
                               f"删除集合 ⊆ 回传的 {len(confirmed)} 条清单（可能含用户自己建的会话）")
                await account_pool.cleanup_confirmed_web_chats(
                    confirmed, keep_hours=req.keep_hours, skip_pinned=req.skip_pinned
                )
        except Exception as e:
            logger.warning(f"[cleanup-web-chats] 后台清理异常: {e}")

    task = asyncio.create_task(_run())
    _cleanup_bg_tasks.add(task)
    task.add_done_callback(_cleanup_bg_tasks.discard)
    return {"status": "started", "scope": req.scope, "confirmed": len(confirmed),
            "message": "清理已在后台开始，删除集合只在确认的清单里取，结果见服务端日志"
                       if confirmed else "清理已在后台开始，结果见服务端日志"}

