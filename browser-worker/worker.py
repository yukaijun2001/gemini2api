"""Persistent Playwright browser worker for Gemini account sessions.

The API service talks to this process over the private compose network.  One
persistent Chromium context is kept per account, with its profile, proxy and
fingerprint isolated from every other account.  The worker captures the
browser-generated ``processSession`` requests; the request body is retained in
memory only and can be consumed by the gateway bridge.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field
from playwright.async_api import (
    BrowserContext,
    Error as PlaywrightError,
    Page,
    async_playwright,
)

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper())
logger = logging.getLogger("gemini2api.browser-worker")

DATA_DIR = Path(os.getenv("BROWSER_WORKER_DATA", "/app/data/browser_states"))
GEMINI_URL = os.getenv("GEMINI_URL", "https://gemini.google.com/app")
WORKER_KEY = os.getenv("BROWSER_WORKER_KEY", "")
MAX_CAPTURES = max(1, int(os.getenv("BROWSER_WORKER_MAX_CAPTURES", "16")))


class OpenRequest(BaseModel):
    psid: str = ""
    psidts: str = ""
    # Optional complete Google cookie map from the account's persistent jar.
    # PSID/PSIDTS remain accepted for backwards compatibility with the plugin.
    cookies: dict[str, str] = Field(default_factory=dict)
    proxy: str = ""
    auth_user: int = Field(default=0, ge=0, le=100)
    expected_email: str = ""
    locale: str = "en-US"
    timezone_id: str = "UTC"
    headless: bool = True


def _cookie(name: str, value: str) -> dict[str, Any]:
    """Build a Chromium cookie for the Gemini web app.

    Cookie scopes from the API's Google-only jar are deliberately remapped to
    the Gemini app's origin. Host-only OSID cookies remain scoped to Gemini.
    """
    # OSID is host-only in Gemini's browser profile.  Other session cookies
    # are valid for Google's subdomains.
    domain = "gemini.google.com" if name in {"OSID", "__Secure-OSID"} else ".google.com"
    return {
        "name": name,
        "value": value,
        "domain": domain,
        "path": "/",
        "secure": True,
        "httpOnly": True,
    }


class GenerateRequest(BaseModel):
    prompt: str = Field(min_length=1, max_length=20000)
    timeout_ms: int = Field(default=60000, ge=1000, le=300000)
    model: str = ""
    conversation_id: str = ""
    thinking_level: str = ""


@dataclass
class CapturedRequest:
    sequence: int
    created_at: float
    url: str
    method: str
    headers: dict[str, str]
    body: str

    def public(self) -> dict[str, Any]:
        # The body and authorization headers are intentionally available only
        # to the authenticated private worker API. Do not log this structure.
        return {
            "sequence": self.sequence,
            "created_at": self.created_at,
            "url": self.url,
            "method": self.method,
            "headers": self.headers,
            "body": self.body,
        }


@dataclass
class AccountBrowser:
    account_id: str
    profile_dir: Path
    proxy: str = ""
    auth_user: int = 0
    expected_email: str = ""
    page_email: str = ""
    identity_verified: bool = False
    fingerprint: dict[str, Any] = field(default_factory=dict)
    context: BrowserContext | None = field(default=None, repr=False)
    page: Page | None = field(default=None, repr=False)
    captures: deque[CapturedRequest] = field(default_factory=lambda: deque(maxlen=MAX_CAPTURES), repr=False)
    sequence: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    state: str = "stopped"
    last_activity: float = 0.0
    loaded_psid: str = field(default="", repr=False)
    loaded_psidts: str = field(default="", repr=False)
    loaded_cookie_fingerprint: str = field(default="", repr=False)
    _capture_event: asyncio.Event = field(default_factory=asyncio.Event, repr=False)

    def snapshot(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "profile_dir": str(self.profile_dir),
            "proxy": self.proxy,
            "auth_user": self.auth_user,
            "expected_email": self.expected_email,
            "page_email": self.page_email,
            "identity_verified": self.identity_verified,
            "state": self.state,
            "page_url": self.page.url if self.page else "",
            "captures": len(self.captures),
            "last_activity": self.last_activity,
            "fingerprint": self.fingerprint,
        }


class BrowserWorker:
    def __init__(self) -> None:
        self._pw = None
        self._accounts: dict[str, AccountBrowser] = {}
        self._lock = asyncio.Lock()

    @staticmethod
    def _safe_id(account_id: str) -> str:
        value = "".join(c if c.isalnum() or c in "._-" else "_" for c in account_id)
        return value or "account"

    def _profile_dir(self, account_id: str) -> Path:
        return DATA_DIR / self._safe_id(account_id)

    @staticmethod
    def _load_fingerprint(profile: Path) -> dict[str, Any]:
        path = profile / "fingerprint.json"
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(value, dict) and value.get("seed"):
                return value
        except (OSError, ValueError):
            pass
        seed = secrets.token_hex(16)
        digest = hashlib.sha256(seed.encode()).digest()
        # Keep the browser identity stable for the lifetime of a profile. The
        # values are deliberately ordinary desktop values, not per-request
        # randomization, so cookies and sessions remain coherent.
        value = {
            "seed": seed,
            "viewport": {"width": 1280 + digest[0] % 161, "height": 720 + digest[1] % 181},
            "device_scale_factor": 1,
            # Stable per-profile desktop UA. It is generated once and reused
            # on every restart; changing it per request would invalidate the
            # browser session and make cookie rotation unreliable.
            "user_agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                f"(KHTML, like Gecko) Chrome/{120 + digest[2] % 9}.0.0.0 Safari/537.36"
            ),
        }
        profile.mkdir(parents=True, exist_ok=True)
        try:
            path.write_text(json.dumps(value, indent=2), encoding="utf-8")
        except OSError:
            logger.warning("could not persist fingerprint for %s", profile)
        return value

    @staticmethod
    def _proxy_options(proxy: str) -> dict[str, str] | None:
        if not proxy:
            return None
        raw = proxy.strip()
        parsed = urlsplit(raw if "://" in raw else "http://" + raw)
        if not parsed.hostname or not parsed.port:
            raise ValueError("proxy must be host:port or scheme://host:port")
        result = {"server": f"{parsed.scheme}://{parsed.hostname}:{parsed.port}"}
        if parsed.username:
            # normalize_proxy percent-encodes credentials in the URL. Playwright
            # expects the raw proxy username/password, including '@' or ':'.
            result["username"] = unquote(parsed.username)
        if parsed.password:
            result["password"] = unquote(parsed.password)
        return result

    @staticmethod
    def _cookies(options: OpenRequest) -> list[dict[str, Any]]:
        values = dict(options.cookies or {})
        if options.psid:
            values.setdefault("__Secure-1PSID", options.psid.strip())
        if options.psidts:
            values.setdefault("__Secure-1PSIDTS", options.psidts.strip())
        return [
            _cookie(name, str(value).strip())
            for name, value in values.items()
            if str(value).strip()
            and not name.startswith("__cfg-")
            # Chromium rejects __Host- cookies carrying a Domain attribute and
            # they are only valid for their own origin; the Gemini login does
            # not need accounts.google.com's __Host-GAPS to render /app.
            and not name.startswith("__Host-")
        ]

    async def _on_request(self, account: AccountBrowser, request) -> None:
        if "/v1/processSession" not in request.url:
            return
        account.sequence += 1
        headers = {str(k): str(v) for k, v in request.headers.items()}
        captured = CapturedRequest(
            sequence=account.sequence,
            created_at=time.time(),
            url=request.url,
            method=request.method,
            headers=headers,
            body=request.post_data or "",
        )
        account.captures.append(captured)
        account.last_activity = time.monotonic()
        account._capture_event.set()
        logger.info("captured processSession account=%s sequence=%s bytes=%s",
                    account.account_id, captured.sequence, len(captured.body))

    async def get_or_open(self, account_id: str, options: OpenRequest | None = None) -> AccountBrowser:
        key = str(account_id)
        async with self._lock:
            account = self._accounts.get(key)
            if account is None:
                profile = self._profile_dir(key)
                profile.mkdir(parents=True, exist_ok=True)
                account = AccountBrowser(
                    account_id=key,
                    profile_dir=profile,
                    proxy=(options.proxy.strip() if options else ""),
                    auth_user=(options.auth_user if options else 0),
                    fingerprint=self._load_fingerprint(profile),
                    last_activity=time.monotonic(),
                )
                self._accounts[key] = account
        # Context creation and cookie rotation are serialized separately from
        # generation. AccountPool may have several slots for one account; two
        # concurrent /open calls must never race to launch Chromium or reload
        # cookies halfway through another request.
        async with account.lock:
            if options:
                account.expected_email = options.expected_email.strip().casefold()
                account.identity_verified = False
            if options and options.proxy.strip() != account.proxy:
                # A proxy change requires a fresh context; profile data remains.
                account.proxy = options.proxy.strip()
                await self._close_context(account)
            opened = account.context is None
            if opened:
                await self._open_context(account, options or OpenRequest(proxy=account.proxy))
                # Cookies are applied after opening the persistent context so
                # that a newly imported account can immediately authenticate.
                if options:
                    cookies = self._cookies(options)
                    if cookies:
                        await account.context.clear_cookies()
                        await account.context.add_cookies(cookies)
                        account.loaded_psid = options.psid.strip()
                        account.loaded_psidts = options.psidts.strip()
                        account.loaded_cookie_fingerprint = self._cookie_fingerprint(cookies)
                    if account.page is not None:
                        await account.page.goto(self._gemini_url(options.auth_user),
                                                wait_until="domcontentloaded", timeout=60000)
                account.auth_user = options.auth_user if options else 0
            elif options and (options.psid.strip() != account.loaded_psid
                              or options.psidts.strip() != account.loaded_psidts
                              or self._cookie_fingerprint(self._cookies(options)) != account.loaded_cookie_fingerprint):
                # Cookie rotation is a normal part of account keepalive. Update
                # the existing context instead of creating another browser and
                # then reload the page so the new login state is observed.
                cookies = self._cookies(options)
                if cookies:
                    await account.context.clear_cookies()
                    await account.context.add_cookies(cookies)
                account.loaded_psid = options.psid.strip()
                account.loaded_psidts = options.psidts.strip()
                account.loaded_cookie_fingerprint = self._cookie_fingerprint(cookies)
                if account.page is not None:
                    await account.page.goto(self._gemini_url(options.auth_user),
                                            wait_until="domcontentloaded", timeout=60000)
                account.auth_user = options.auth_user
            elif options and options.auth_user != account.auth_user:
                account.auth_user = options.auth_user
                if account.page is not None:
                    await account.page.goto(self._gemini_url(options.auth_user),
                                            wait_until="domcontentloaded", timeout=60000)
                account.page_email = ""
                account.identity_verified = False
            if options and account.page is not None:
                await self._verify_page_identity(account, options.expected_email)
        return account

    @staticmethod
    def _cookie_fingerprint(cookies: list[dict[str, Any]]) -> str:
        canonical = sorted(
            (str(c.get("name", "")), str(c.get("value", "")), str(c.get("domain", "")),
             str(c.get("path", "/")))
            for c in cookies
        )
        return hashlib.sha256(json.dumps(canonical, separators=(",", ":")).encode()).hexdigest()

    async def _verify_page_identity(self, account: AccountBrowser, expected_email: str) -> None:
        page = account.page
        if page is None:
            raise RuntimeError("browser page is not available")
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=30000)
            await page.wait_for_function(
                "() => !!(window.WIZ_global_data?.oPEP7c || window._initData?.oPEP7c)",
                timeout=30000,
            )
        except PlaywrightError:
            pass
        try:
            identity = await page.evaluate("""() => {
          const direct = window.WIZ_global_data?.oPEP7c || window._initData?.oPEP7c || '';
          if (typeof direct === 'string' && direct.includes('@')) return direct.trim();
          const text = [...document.scripts].map(s => s.textContent || '').join('\\n');
          const match = text.match(/(?:\\\\?\"oPEP7c\\\\?\"\\s*:\\s*\\\\?\")(.*?)\\\\?\"/);
          return match?.[1]?.replaceAll('\\\\u0040', '@').trim() || '';
            }""")
        except PlaywrightError as exc:
            account.identity_verified = False
            account.page_email = ""
            account.state = "identity_unavailable"
            raise RuntimeError("Gemini browser page identity could not be read") from exc
        if not identity or identity.casefold() != expected_email.strip().casefold():
            account.page_email = str(identity or "")
            account.identity_verified = False
            account.state = "identity_mismatch"
            await self._close_context(account)
            account.page_email = str(identity or "")
            account.identity_verified = False
            account.state = "identity_mismatch"
            return
        account.page_email = identity
        account.identity_verified = True
        account.state = "ready"

    @staticmethod
    def _gemini_url(auth_user: int = 0) -> str:
        index = max(0, min(100, int(auth_user or 0)))
        if index:
            parts = urlsplit(GEMINI_URL)
            return f"{parts.scheme}://{parts.netloc}/u/{index}{parts.path or '/app'}"
        return GEMINI_URL

    async def _open_context(self, account: AccountBrowser, options: OpenRequest) -> None:
        if self._pw is None:
            raise RuntimeError("browser worker is not ready")
        account.state = "starting"
        launch_options: dict[str, Any] = {
            "headless": options.headless,
            "locale": options.locale or "en-US",
            "timezone_id": options.timezone_id or "UTC",
            "viewport": account.fingerprint.get("viewport", {"width": 1365, "height": 768}),
            "device_scale_factor": account.fingerprint.get("device_scale_factor", 1),
            "args": ["--no-sandbox", "--disable-dev-shm-usage"],
        }
        user_agent = account.fingerprint.get("user_agent")
        if user_agent:
            launch_options["user_agent"] = user_agent
        proxy_options = self._proxy_options(account.proxy)
        if proxy_options:
            launch_options["proxy"] = proxy_options
        account.context = await self._pw.chromium.launch_persistent_context(
            str(account.profile_dir), **launch_options
        )
        account.context.on("request", lambda req: asyncio.create_task(self._on_request(account, req)))
        account.page = account.context.pages[0] if account.context.pages else await account.context.new_page()
        account.state = "ready"
        account.last_activity = time.monotonic()

    async def navigate(self, account: AccountBrowser) -> dict[str, Any]:
        async with account.lock:
            if not account.identity_verified or not account.expected_email:
                raise RuntimeError("Gemini browser account identity has not been verified")
            if account.page is None:
                raise RuntimeError("browser page is not available")
            account.state = "navigating"
            await account.page.goto(self._gemini_url(account.auth_user), wait_until="domcontentloaded", timeout=60000)
            await self._verify_page_identity(account, account.expected_email)
            account.last_activity = time.monotonic()
            return account.snapshot()

    async def _select_model(self, page: Page, model: str) -> bool:
        """Best-effort model picker across Gemini UI revisions.

        The network request remains authoritative: if a release changes its
        selectors, the worker reports ``model_selected=false`` rather than
        silently claiming that the requested model was used.
        """
        wanted = (model or "").strip().casefold()
        if not wanted:
            return False
        buttons = page.locator("button")
        for index in range(await buttons.count()):
            button = buttons.nth(index)
            label = ((await button.get_attribute("aria-label")) or "") + " " + (await button.inner_text())
            if "model" not in label.casefold() and wanted not in label.casefold():
                continue
            try:
                await button.click(timeout=1500)
                option = page.get_by_text(model, exact=False).last
                if await option.count():
                    await option.click(timeout=2000)
                    return True
            except PlaywrightError:
                continue
        return False

    async def generate(self, account: AccountBrowser, request: GenerateRequest) -> dict[str, Any]:
        """Submit through the real Gemini page and return the captured request.

        DOM selectors vary with Gemini releases. This endpoint intentionally
        returns the captured network request rather than pretending to parse a
        response; the gateway bridge can consume the request and use the
        browser's actual BG3 token. A future adapter can stream the rendered
        answer from the same page.
        """
        async with account.lock:
            if not account.identity_verified or not account.expected_email:
                raise RuntimeError("Gemini browser account identity has not been verified")
            if account.page is None:
                raise RuntimeError("browser page is not available")
            before = account.sequence
            account._capture_event.clear()
            page = account.page
            await self._verify_page_identity(account, account.expected_email)
            if not account.identity_verified or page is not account.page:
                raise RuntimeError("Gemini browser account identity verification failed")
            before = account.sequence
            account._capture_event.clear()
            model_selected = await self._select_model(page, request.model)
            composer = page.locator("textarea").first
            if await composer.count() == 0:
                composer = page.locator("[contenteditable='true']").first
            if await composer.count() == 0:
                raise RuntimeError("Gemini composer not found")
            await composer.fill(request.prompt)
            send = page.locator("button[aria-label*='Send'], button[aria-label*='发送']").first
            if await send.count() == 0:
                send = page.locator("button:has-text('Send'), button:has-text('发送')").first
            if await send.count() == 0:
                raise RuntimeError("Gemini send button not found")
            await send.click()
            deadline = time.monotonic() + request.timeout_ms / 1000
            # A page can emit several processSession requests for bootstrap,
            # polling and telemetry. The request carrying the user's message
            # is the one with req0/req1 form fields; do not return the first
            # empty poll merely because it happened after the click.
            captures: list[CapturedRequest] = []
            while time.monotonic() < deadline:
                captures = [
                    item for item in account.captures
                    if item.sequence > before
                    and ("req0___data__=" in item.body or "req1___data__=" in item.body)
                ]
                if captures:
                    break
                account._capture_event.clear()
                remaining = max(0.05, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(account._capture_event.wait(), min(remaining, 0.5))
                except asyncio.TimeoutError:
                    pass
            if not captures:
                raise RuntimeError("timed out waiting for user processSession capture")
            # Gemini renders the answer incrementally.  Read only the latest
            # model message after the network request has been observed; the
            # selector list spans current and older Gemini DOMs.
            text = ""
            selectors = (
                "[data-message-author-role='model']",
                "message-content",
                ".model-response-text",
                "[class*='model-response']",
                "[class*='response-container']",
            )
            deadline = time.monotonic() + request.timeout_ms / 1000
            while time.monotonic() < deadline:
                for selector in selectors:
                    locator = page.locator(selector)
                    count = await locator.count()
                    if count:
                        candidate = (await locator.nth(count - 1).inner_text()).strip()
                        if candidate:
                            text = candidate
                            break
                if text:
                    break
                await asyncio.sleep(0.15)
            account.last_activity = time.monotonic()
            result = captures[-1].public()
            result["text"] = text
            result["model_requested"] = request.model
            result["model_selected"] = model_selected
            result["conversation_id"] = request.conversation_id
            result["thinking_level"] = request.thinking_level
            return result

    async def captures(self, account_id: str, after: int = 0) -> list[dict[str, Any]]:
        account = self._accounts.get(str(account_id))
        if account is None:
            raise KeyError(account_id)
        return [c.public() for c in account.captures if c.sequence > after]

    async def _close_context(self, account: AccountBrowser) -> None:
        context = account.context
        account.context = None
        account.page = None
        if context is not None:
            try:
                await context.close()
            except Exception:
                logger.exception("failed closing browser context %s", account.account_id)
        account.state = "stopped"

    async def close(self, account_id: str) -> bool:
        async with self._lock:
            account = self._accounts.pop(str(account_id), None)
        if account is None:
            return False
        async with account.lock:
            await self._close_context(account)
        return True

    async def start(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._pw = await async_playwright().start()

    async def stop(self) -> None:
        for key in list(self._accounts):
            await self.close(key)
        if self._pw is not None:
            await self._pw.stop()
            self._pw = None


worker = BrowserWorker()


def require_key(x_worker_key: str | None = Header(default=None)) -> None:
    if WORKER_KEY and x_worker_key != WORKER_KEY:
        raise HTTPException(status_code=401, detail="invalid browser worker key")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await worker.start()
    yield
    await worker.stop()


app = FastAPI(title="Gemini2API browser worker", version="1.0", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": worker._pw is not None, "accounts": len(worker._accounts)}


@app.get("/accounts", dependencies=[Depends(require_key)])
async def list_accounts() -> list[dict[str, Any]]:
    return [account.snapshot() for account in worker._accounts.values()]


@app.post("/accounts/{account_id}/open", dependencies=[Depends(require_key)])
async def open_account(account_id: str, request: OpenRequest) -> dict[str, Any]:
    try:
        account = await worker.get_or_open(account_id, request)
        if request.expected_email and not account.identity_verified:
            raise HTTPException(
                status_code=409,
                detail="browser page account identity did not match the requested email",
            )
        return account.snapshot()
    except HTTPException:
        raise
    except (ValueError, PlaywrightError, RuntimeError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/accounts/{account_id}/navigate", dependencies=[Depends(require_key)])
async def navigate_account(account_id: str) -> dict[str, Any]:
    account = worker._accounts.get(str(account_id))
    if account is None:
        raise HTTPException(status_code=404, detail="account is not open")
    try:
        return await worker.navigate(account)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/accounts/{account_id}/generate", dependencies=[Depends(require_key)])
async def generate_account(account_id: str, request: GenerateRequest) -> dict[str, Any]:
    account = worker._accounts.get(str(account_id))
    if account is None:
        raise HTTPException(status_code=404, detail="account is not open")
    try:
        return await worker.generate(account, request)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/accounts/{account_id}/captures", dependencies=[Depends(require_key)])
async def get_captures(account_id: str, after: int = Query(default=0, ge=0)) -> list[dict[str, Any]]:
    try:
        return await worker.captures(account_id, after)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="account is not open") from exc


@app.post("/accounts/{account_id}/close", dependencies=[Depends(require_key)])
async def close_account(account_id: str) -> dict[str, bool]:
    return {"closed": await worker.close(account_id)}
