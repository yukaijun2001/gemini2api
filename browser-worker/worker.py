"""Persistent Playwright browser worker for Gemini account sessions.

The API service talks to this process over the private compose network.  One
persistent Chromium context is kept per account, with its profile, proxy and
fingerprint isolated from every other account.  The worker captures the
browser-generated ``processSession`` requests; the request body is retained in
memory only and can be consumed by the gateway bridge.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import socket
import struct
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from anyio import CancelScope
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from playwright.async_api import (
    BrowserContext,
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeout,
    async_playwright,
)

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper())
logger = logging.getLogger("gemini2api.browser-worker")

DATA_DIR = Path(os.getenv("BROWSER_WORKER_DATA", "/app/data/browser_states"))
GEMINI_URL = os.getenv("GEMINI_URL", "https://gemini.google.com/app")
WORKER_KEY = os.getenv("BROWSER_WORKER_KEY", "")
MAX_CAPTURES = max(1, int(os.getenv("BROWSER_WORKER_MAX_CAPTURES", "16")))
# Keep only a few live Chromium processes.  Every account still has its logical
# slot (profile on disk), but idle browsers are closed and relaunched on demand.
MAX_CONTEXTS = max(1, int(os.getenv("BROWSER_WORKER_MAX_CONTEXTS", "4")))
IDLE_TIMEOUT = max(60, int(os.getenv("BROWSER_WORKER_IDLE_TIMEOUT", "900")))
LOGIN_TIMEOUT = max(120, int(os.getenv("BROWSER_WORKER_LOGIN_TIMEOUT", "900")))
NOVNC_DIR = Path(os.getenv("NOVNC_DIR", "/usr/share/novnc"))
# Per-account conversation -> page URL cache. Bounded: accounts can see hundreds
# of conversations over their lifetime and the worker must not grow forever.
MAX_CONVERSATION_CACHE = max(32, int(os.getenv("BROWSER_WORKER_MAX_CONVERSATIONS", "512")))

# This is part of, not in addition to, the generation budget. It must not
# restart when a menu takes time to hydrate or a navigation needs fallback.
PREPARATION_TIMEOUT = 20.0
NAVIGATION_TIMEOUT_MS = 5500
NEW_CHAT_SETTLE_SECONDS = 1.5
# Menu options can be disabled while the shell rebuilds its picker. Re-read
# the visible controls; never activate a disabled option or change the model.
PICKER_SETTLE_DELAYS = (0.12, 0.18, 0.30, 0.45, 0.60, 0.75)

# Selectors for a rendered assistant message, spanning current and older Gemini
# DOM revisions. They are matched inside one page.evaluate call.
MODEL_TEXT_SELECTORS = (
    "message-content",
    ".model-response-text",
    "[data-message-author-role='model']",
    "[class*='model-response']",
    "[class*='response-container']",
)

# Chromium's innerText inserts *two* line breaks between <p> elements.
# A rich editor, on the other hand, stores one paragraph per input line.
# Never read input_value() on a contenteditable or append another copy of the
# entire prompt to compensate for a layout-dependent difference.
_COMPOSER_VALUE = r"""el => {
  if (typeof el.value === 'string') return el.value;
  const lines = Array.from(el.childNodes);
  if (lines.length && lines.every(n => n.nodeName === 'P')) {
    return lines.map(n => n.childNodes.length === 1 && n.firstChild.nodeName === 'BR'
      ? '' : n.innerText).join('\n');
  }
  return el.innerText;
}"""

# Do not read a restored draft into the worker or write it to logs. A ready
# Quill paragraph can have a placeholder <br> but has no text or embeds.
_RICH_EDITOR = "rich-textarea .ql-editor[role='textbox'][contenteditable='true']:visible"
_EDITOR_STATE = """el => ({
  rich: el.isContentEditable || el.classList.contains('ql-editor'),
  editable: (el.isContentEditable || el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') &&
    !el.readOnly && !el.disabled && !el.closest('[aria-disabled=true],[aria-readonly=true],[inert]'),
  focused: document.activeElement === el,
  chars: (el.value ?? el.textContent ?? '').length,
  embedded: !!el.querySelector('img,video,[contenteditable=false]')
})"""


def _editor_text(text: str) -> str:
    # Comparison only; pass the unmodified original string to fill().
    return text.replace('\r\n', '\n').replace('\r', '\n').replace('\u00a0', ' ')


def _editor_blocks(text: str):
    """Bound a single renderer edit, not the total input or model context."""
    # Very long JSON lines and thousands of short paragraphs stress different
    # editor operations. Bound both, without splitting a CRLF pair.
    start = 0
    while start < len(text):
        end = min(len(text), start + 8192)
        if text[end - 1:end + 1] == '\r\n':
            end -= 1
        for count, newline in enumerate(re.finditer(r'\r\n?|\n', text[start:end]), 1):
            if count == 96:
                end = start + newline.end()
                break
        yield text[start:end]
        start = end


# Public gateway model id -> the label Gemini's mode picker actually renders.
MODEL_DISPLAY_NAMES = {
    "gemini-auto": "Auto",
    "gemini-4-neon": "4 Neon",
    "gemini-4-hydrogen": "4 Hydrogen",
    "gemini-4-carbon": "4 Carbon",
}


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


class BrowserNotReady(TimeoutError):
    """Only raised before any user input has been sent."""


class PickerUnavailable(RuntimeError):
    """An explicitly disabled option is not a browser crash or an expired account."""

    def __init__(self, label: str):
        thinking = label.casefold() in ('low', 'medium', 'high', 'thinking level')
        self.code = 'thinking_level_unavailable' if thinking else 'model_unavailable'
        super().__init__(self.code)


@asynccontextmanager
async def _preparation_stage(stage: str, deadline: float):
    """Time a fixed preparation stage, without logging request or page data."""
    started = asyncio.get_running_loop().time()
    code = "ok"
    try:
        if started >= deadline:
            raise TimeoutError
        async with asyncio.timeout_at(deadline):
            yield
    except PickerUnavailable as exc:
        code = exc.code
        raise
    except (TimeoutError, PlaywrightTimeout):
        code = "timeout"
        raise BrowserNotReady("browser preparation timed out") from None
    except asyncio.CancelledError:
        code = "cancelled"
        raise
    except Exception:
        code = "failed"
        raise
    finally:
        elapsed_ms = (asyncio.get_running_loop().time() - started) * 1000
        logger.info("browser preparation stage=%s elapsed_ms=%.0f code=%s", stage, elapsed_ms, code)


class GenerateRequest(BaseModel):
    # Tool-using clients (DeepSeek Harness, agent SDKs) routinely send
    # 20k-100k characters of system prompt + tool schemas. The old 20k cap
    # rejected those with HTTP 422 and made the request look like a dead
    # account. The composer accepts long text; keep a generous ceiling only
    # to stop accidental multi-megabyte payloads.
    prompt: str = Field(min_length=1, max_length=200000)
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
    page_failure: str = ""
    captures: deque[CapturedRequest] = field(default_factory=lambda: deque(maxlen=MAX_CAPTURES), repr=False)
    sequence: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    state: str = "stopped"
    last_activity: float = 0.0
    loaded_psid: str = field(default="", repr=False)
    loaded_psidts: str = field(default="", repr=False)
    loaded_cookie_fingerprint: str = field(default="", repr=False)
    # Per-conversation Gemini URLs, keyed by the actual conversation id (or
    # the client's conversation key for the first turn). This is what keeps
    # different users/conversations from sharing one Gemini chat page.
    conversation_urls: dict[str, str] = field(default_factory=dict, repr=False)
    current_conversation_key: str = ""
    unused_home: bool = False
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


@dataclass
class LoginSession:
    """One temporary, headful Chromium slot used only for interactive login.

    The profile directory is the same one the account will use later, so once
    the user signs in we can close this browser and keep the login state.
    """

    session_id: str
    account_id: str
    profile_dir: Path
    proxy: str = ""
    state: str = "starting"
    email: str = ""
    password: str = field(default="", repr=False)
    totp_secret: str = field(default="", repr=False)
    progress: str = "starting"
    automation_error: str = ""
    auth_user: int = 0
    error: str = ""
    display: str = ""
    rfb_port: int = 0
    expires_at: float = 0.0
    xvfb: Any = field(default=None, repr=False)
    x11vnc: Any = field(default=None, repr=False)
    context: BrowserContext | None = field(default=None, repr=False)
    page: Page | None = field(default=None, repr=False)
    poll_task: Any = field(default=None, repr=False)
    automation_task: Any = field(default=None, repr=False)

    def snapshot(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "account_id": self.account_id,
            "state": self.state,
            "email": self.email,
            "progress": self.progress,
            "automation_error": self.automation_error,
            "auth_user": self.auth_user,
            "error": self.error,
            "expires_at": self.expires_at,
        }


class LoginSessionRequest(BaseModel):
    account_id: str = Field(min_length=1, max_length=128)
    proxy: str = ""
    locale: str = "en-US"
    timezone_id: str = "UTC"
    # Optional credential import. When email + password are present the worker
    # signs in automatically (password + standard TOTP) instead of waiting for
    # a human in the noVNC window.
    email: str = ""
    password: str = Field(default="", repr=False)
    totp_secret: str = Field(default="", repr=False)


def totp_code(secret: str, at: float | None = None, period: int = 30,
              digits: int = 6) -> str:
    """RFC 6238 TOTP (SHA-1), identical to what 2fa.vip computes locally.

    2fa.vip advertises that the key never leaves the browser and calculates the
    code locally with the standard algorithm. Doing the same here means the
    server does not depend on a third-party website being reachable, and the
    six digits match what that page would show for the same secret.
    """
    raw = str(secret or "").strip()
    if raw.lower().startswith("otpauth://"):
        try:
            raw = (parse_qs(urlsplit(raw).query).get("secret") or [""])[0]
        except ValueError:
            raw = ""
    if re.fullmatch(r"\d{6}", raw):
        raise ValueError(
            "the 2FA column must be the base32 secret, not the 6-digit verification code"
        )
    cleaned = re.sub(r"[\s-]+", "", raw).upper().rstrip("=")
    if not cleaned:
        raise ValueError("the 2FA secret is empty")
    cleaned += "=" * ((8 - len(cleaned) % 8) % 8)
    try:
        key = base64.b32decode(cleaned, casefold=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("the 2FA secret is not valid base32") from exc
    counter = int((time.time() if at is None else at) // period)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = int.from_bytes(digest[offset:offset + 4], "big") & 0x7FFFFFFF
    return str(value % (10 ** digits)).zfill(digits)


class BrowserWorker:
    def __init__(self) -> None:
        self._pw = None
        self._accounts: dict[str, AccountBrowser] = {}
        self._login_sessions: dict[str, LoginSession] = {}
        self._lock = asyncio.Lock()
        self._login_start_lock = asyncio.Lock()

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

    @staticmethod
    def _page_error(exc: Exception) -> str:
        # Playwright may reject an operation before dispatching its event.
        # A crashed renderer need not report is_closed() at all.
        # A DOM helper may have wrapped the original Playwright error.
        source = exc.__cause__ if isinstance(exc.__cause__, PlaywrightError) else exc
        message = str(source).lower()
        if "page crashed" in message or "page has crashed" in message:
            return "Page crashed"
        if "target page, context or browser has been closed" in message:
            return "Browser page closed"
        return ""

    @staticmethod
    def _page_failure(account: AccountBrowser) -> str:
        if account.page_failure:
            return account.page_failure
        if account.context is not None and (account.page is None or account.page.is_closed()):
            return "Browser page closed"
        return ""

    def _check_page(self, account: AccountBrowser) -> None:
        if failure := self._page_failure(account):
            raise RuntimeError(failure)

    @asynccontextmanager
    async def _page_operation(self, account: AccountBrowser, *, opening: bool = False):
        # A cancelled *waiter* must never reset the active request's page.
        async with account.lock:
            if opening and self._page_failure(account):
                await self._close_context(account)
            try:
                self._check_page(account)
                yield
                self._check_page(account)
            except (asyncio.CancelledError, GeneratorExit):
                # An interrupted render must not bleed into the following turn.
                await self._close_context(account)
                raise
            except Exception as exc:
                failure = self._page_failure(account) or self._page_error(exc)
                if not failure and not isinstance(exc, TimeoutError):
                    raise
                await self._close_context(account)
                if not failure:
                    raise
                raise RuntimeError(failure) from None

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
        if account.context is None:
            await self._make_room(key)
        # Context creation and cookie rotation are serialized separately from
        # generation. AccountPool may have several slots for one account; two
        # concurrent /open calls must never race to launch Chromium or reload
        # cookies halfway through another request.
        async with self._page_operation(account, opening=True):
            if options:
                expected = options.expected_email.strip().casefold()
                if expected != account.expected_email:
                    account.expected_email = expected
                    account.identity_verified = False
            cookies = self._cookies(options) if options else []
            fingerprint = self._cookie_fingerprint(cookies) if options else ""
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
                    if cookies:
                        # Never clear the persistent profile first: doing so
                        # throws away a healthy signed-in session and leaves
                        # only the (possibly stale) imported subset.
                        await account.context.add_cookies(cookies)
                        account.loaded_psid = options.psid.strip()
                        account.loaded_psidts = options.psidts.strip()
                        account.loaded_cookie_fingerprint = fingerprint
                    if account.page is not None:
                        await account.page.goto(self._gemini_url(options.auth_user),
                                                wait_until="domcontentloaded", timeout=60000)
                        # The first generation may already be on an empty new-chat
                        # page; another navigation here can stall the renderer.
                        account.unused_home = True
                account.auth_user = options.auth_user if options else 0
            elif options and (options.psid.strip() != account.loaded_psid
                              or options.psidts.strip() != account.loaded_psidts
                              or fingerprint != account.loaded_cookie_fingerprint):
                # Cookie rotation is a normal part of account keepalive. Update
                # the existing context in place; navigating to /app here throws
                # away a healthy warm page and costs a full reload on every
                # rotation.
                if cookies:
                    await account.context.add_cookies(cookies)
                account.loaded_psid = options.psid.strip()
                account.loaded_psidts = options.psidts.strip()
                account.loaded_cookie_fingerprint = fingerprint
                account.auth_user = options.auth_user
            elif options and options.auth_user != account.auth_user:
                account.auth_user = options.auth_user
                if account.page is not None:
                    await account.page.goto(self._gemini_url(options.auth_user),
                                            wait_until="domcontentloaded", timeout=60000)
                account.page_email = ""
                account.identity_verified = False
            # Warm fast path: the page is already open, signed in as the same
            # account, and the cookie set has not changed. Skip the identity
            # probe (which waits for WIZ_global_data) entirely.
            if (options and account.context is not None and account.page is not None
                    and account.identity_verified
                    and expected == (account.page_email or "").casefold()
                    and options.auth_user == account.auth_user
                    and fingerprint == account.loaded_cookie_fingerprint):
                account.last_activity = time.monotonic()
                return account
            if options and account.context is not None:
                # Idempotent: re-apply the imported cookie set on every open so
                # a session that Google signed out is restored, without wiping
                # cookies the profile refreshed itself.
                if cookies:
                    try:
                        await account.context.add_cookies(cookies)
                    except PlaywrightError:
                        pass
            if options and account.page is not None:
                # A redirect or a transient app-load error can hide the
                # identity blob. Retry a hard reload a couple of times instead
                # of failing the account open with a hard 409 (which used to
                # break the gateway's full-history retry).
                for attempt in range(3):
                    await self._verify_page_identity(
                        account, options.expected_email, timeout_ms=8000,
                    )
                    if account.identity_verified or account.state == "identity_mismatch":
                        break
                    if attempt == 2 or account.page is None:
                        break
                    try:
                        # ``goto`` to the same URL can be a no-op in the SPA;
                        # reload forces a fresh document so WIZ_global_data is
                        # re-emitted after a failed conversation load.
                        await account.page.reload(
                            wait_until="domcontentloaded", timeout=60000,
                        )
                    except PlaywrightError:
                        break
                    await asyncio.sleep(0.8)
        return account

    @staticmethod
    def _cookie_fingerprint(cookies: list[dict[str, Any]]) -> str:
        canonical = sorted(
            (str(c.get("name", "")), str(c.get("value", "")), str(c.get("domain", "")),
             str(c.get("path", "/")))
            for c in cookies
        )
        return hashlib.sha256(json.dumps(canonical, separators=(",", ":")).encode()).hexdigest()

    async def _make_room(self, keep_account_id: str) -> None:
        """Close the least-recently-used idle contexts before opening another.

        The profile on disk is untouched: the next /open relaunches it.  This
        keeps memory proportional to concurrency instead of account count.
        """
        live = [a for a in self._accounts.values()
                if a.context is not None and a.account_id != keep_account_id]
        if len(live) < MAX_CONTEXTS:
            return
        for candidate in sorted(live, key=lambda a: a.last_activity):
            remaining = [a for a in self._accounts.values()
                         if a.context is not None and a.account_id != keep_account_id]
            if len(remaining) < MAX_CONTEXTS:
                break
            if candidate.lock.locked():
                continue
            # Do not evict a context that was just opened by a request which
            # has not acquired its lock yet.
            if time.monotonic() - candidate.last_activity < 30:
                continue
            async with candidate.lock:
                if candidate.context is not None:
                    logger.info("evicting idle browser context account=%s (max=%s)",
                                candidate.account_id, MAX_CONTEXTS)
                    await self._close_context(candidate)

    async def reap_idle(self) -> int:
        """Close contexts that have been idle for IDLE_TIMEOUT seconds."""
        closed = 0
        now = time.monotonic()
        for account in list(self._accounts.values()):
            if account.context is None or account.lock.locked():
                continue
            if not self._page_failure(account) and now - account.last_activity < IDLE_TIMEOUT:
                continue
            async with account.lock:
                if account.context is None:
                    continue
                if not self._page_failure(account) and time.monotonic() - account.last_activity < IDLE_TIMEOUT:
                    continue
                logger.info("reaping browser context account=%s idle=%ss",
                            account.account_id, int(time.monotonic() - account.last_activity))
                await self._close_context(account)
                closed += 1
        return closed

    @staticmethod
    def _pick_display() -> str:
        for number in range(100, 300):
            if not Path(f"/tmp/.X{number}-lock").exists():
                return f":{number}"
        raise RuntimeError("no free X display is available")

    @staticmethod
    def _pick_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])

    @staticmethod
    async def _wait_for_port(port: int, proc, timeout: float = 8.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc is not None and proc.returncode is not None:
                raise RuntimeError("x11vnc exited before opening its RFB port")
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
                return
            except OSError:
                await asyncio.sleep(0.15)
        raise RuntimeError("x11vnc did not open its RFB port in time")

    @staticmethod
    async def _terminate(proc) -> None:
        if proc is None:
            return
        if proc.returncode is None:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                try:
                    await proc.wait()
                except Exception:
                    pass

    async def _cleanup_login_processes(self, session: LoginSession) -> None:
        task = session.automation_task
        session.automation_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.debug("login automation cleanup failed for %s",
                             session.session_id, exc_info=True)
        context = session.context
        session.context = None
        session.page = None
        if context is not None:
            try:
                await context.close()
            except Exception:
                logger.exception("failed closing login browser %s", session.session_id)
        await self._terminate(session.x11vnc)
        session.x11vnc = None
        await self._terminate(session.xvfb)
        session.xvfb = None

    async def _cleanup_login_session(self, session: LoginSession, *, discard: bool,
                                     state: str, error: str = "") -> None:
        task = session.poll_task
        session.poll_task = None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except RuntimeError:
                # The task may belong to a loop that has already shut down
                # (worker restart / test isolation); it is already finished.
                pass
            except Exception:
                logger.debug("login watcher cleanup failed for %s", session.session_id, exc_info=True)
        await self._cleanup_login_processes(session)
        self._login_sessions.pop(session.session_id, None)
        session.state = state
        session.error = error
        if discard:
            shutil.rmtree(session.profile_dir, ignore_errors=True)

    async def _start_login_browser(self, session: LoginSession, *, locale: str,
                                   timezone_id: str) -> None:
        if self._pw is None:
            raise RuntimeError("browser worker is not ready")
        if session.profile_dir.exists():
            # A canceled/expired login can leave a profile behind.  The account
            # id is newly reserved, so anything already here is stale.
            shutil.rmtree(session.profile_dir, ignore_errors=True)
        session.profile_dir.mkdir(parents=True, exist_ok=True)
        fingerprint = self._load_fingerprint(session.profile_dir)
        display = self._pick_display()
        port = self._pick_port()
        session.display = display
        session.rfb_port = port
        env = {**os.environ, "DISPLAY": display}
        try:
            session.xvfb = await asyncio.create_subprocess_exec(
                "Xvfb", display, "-screen", "0", "1280x900x24", "-ac", "-nolisten", "tcp",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.sleep(0.5)
            if session.xvfb.returncode is not None:
                raise RuntimeError("Xvfb exited immediately; is the display server installed?")
            session.x11vnc = await asyncio.create_subprocess_exec(
                "x11vnc", "-display", display, "-rfbport", str(port), "-localhost",
                "-nopw", "-forever", "-shared", "-quiet", "-noxdamage",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.sleep(0.5)
            if session.x11vnc.returncode is not None:
                raise RuntimeError("x11vnc exited immediately; is the VNC server installed?")
            await self._wait_for_port(port, session.x11vnc)
            launch_options: dict[str, Any] = {
                "headless": False,
                "locale": locale or "en-US",
                "timezone_id": timezone_id or "UTC",
                "viewport": {"width": 1280, "height": 800},
                "device_scale_factor": 1,
                "env": env,
                "ignore_default_args": ["--enable-automation"],
                "args": [
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-blink-features=AutomationControlled",
                    "--window-size=1280,860",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--password-store=basic",
                ],
            }
            user_agent = fingerprint.get("user_agent")
            if user_agent:
                launch_options["user_agent"] = user_agent
            proxy_options = self._proxy_options(session.proxy)
            if proxy_options:
                launch_options["proxy"] = proxy_options
            session.context = await self._pw.chromium.launch_persistent_context(
                str(session.profile_dir), **launch_options
            )
            # Keep the normal interactive login page from seeing Playwright's
            # automation marker. This is best-effort; Google can still require
            # an extra verification step.
            await session.context.add_init_script(
                "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
            )
            session.page = (session.context.pages[0] if session.context.pages
                            else await session.context.new_page())
            await session.page.goto(GEMINI_URL, wait_until="domcontentloaded", timeout=60000)
            # Xvfb + XDamage sometimes reports an all-black initial framebuffer
            # until the window is raised/repainted. Raise it once; x11vnc also
            # runs with -noxdamage above so polling catches the first paint.
            await session.page.bring_to_front()
            await asyncio.sleep(0.3)
            session.state = "awaiting_login"
        except Exception:
            await self._cleanup_login_processes(session)
            raise

    @staticmethod
    async def _visible(page: Page, selectors: tuple[str, ...]):
        """First visible locator among *selectors*, or None.

        Google changes the sign-in DOM regularly (v2 / v3 / country variants),
        so every step accepts several selectors and simply polls for one that
        is visible instead of betting on a single id.
        """
        for selector in selectors:
            try:
                locator = page.locator(selector).first
                if await locator.count() and await locator.is_visible():
                    return locator
            except PlaywrightError:
                continue
        return None

    @classmethod
    async def _fill_first(cls, page: Page, selectors: tuple[str, ...],
                          value: str) -> bool:
        locator = await cls._visible(page, selectors)
        if locator is None:
            return False
        try:
            await locator.fill(value, timeout=4000)
            return True
        except PlaywrightError:
            return False

    @classmethod
    async def _click_first(cls, page: Page, selectors: tuple[str, ...]) -> bool:
        locator = await cls._visible(page, selectors)
        if locator is None:
            return False
        try:
            await locator.click(timeout=4000)
            return True
        except PlaywrightError:
            try:
                await locator.click(timeout=4000, force=True)
                return True
            except PlaywrightError:
                return False

    @staticmethod
    def _google_login_error(body: str) -> str:
        """Return a known Google sign-in error marker found in *body*."""
        text = str(body or "").replace("\u2019", "'").replace("\u2018", "'").casefold()
        for marker in (
            "Couldn't find your Google Account",
            "Couldn't find this account",
            "Enter a valid email",
            "Wrong password",
            "This browser or app may not be secure",
            "Try again later",
            "尝试次数过多",
            "找不到您的 Google 账号",
            "找不到此账号",
            "找不到这个账号",
            "密码错误",
            "输入有效的电子邮件",
        ):
            if marker.casefold() in text:
                return marker
        return ""

    @staticmethod
    def _google_captcha(body: str) -> bool:
        """Google's bot challenge is not solvable headlessly; hand it to noVNC."""
        text = str(body or "").casefold()
        return any(marker.casefold() in text for marker in (
            "Type the text you hear or see",
            "Please enter the characters you see in the image above",
            "Enter the characters you see",
            "reCAPTCHA",
            "CAPTCHA",
            "请输入图片中的字符",
            "请输入您听到或看到的文字",
            "人机验证",
        ))

    @staticmethod
    async def _page_body_text(page: Page) -> str:
        try:
            return await page.inner_text("body", timeout=1500)
        except PlaywrightError:
            return ""

    async def _automate_google_login(self, session: LoginSession) -> None:
        """Drive Google's sign-in form with email / password / TOTP.

        The browser is still a real headful Chromium behind Xvfb, so the
        attestation and cookie jar are exactly the same as an interactive
        login. Only the form filling is scripted. Any step we cannot recognise
        fails closed (the session ends with an error) instead of leaving a
        half-signed-in profile behind.
        """
        page = session.page
        deadline = time.time() + min(LOGIN_TIMEOUT, 300)
        session.progress = "opening"
        email = (session.email or "").strip()
        password = session.password or ""
        totp_secret = (session.totp_secret or "").strip()
        submitted_email = False
        email_submitted_at = 0.0
        email_attempts = 0
        submitted_password = False
        password_submitted_at = 0.0
        submitted_totp = False
        totp_attempts = 0
        totp_last_submit = 0.0
        last_body_check = 0.0
        try:
            while time.time() < deadline:
                if self._login_sessions.get(session.session_id) is not session:
                    return
                if session.state not in ("starting", "awaiting_login", "signing_in"):
                    return
                if page is None or page.is_closed():
                    raise RuntimeError("the login browser was closed")
                try:
                    identity = await self._read_page_identity(page)
                except PlaywrightError:
                    identity = ""
                if identity:
                    session.progress = "signed_in"
                    return
                url = str(page.url or "")
                if "accounts.google.com" not in url:
                    # The Gemini app redirects to Google sign-in when the
                    # profile is empty. If it is still on Gemini without an
                    # identity the cookies are stale, but a fresh profile may
                    # also show a landing page with a "Sign in" button.
                    if "gemini.google.com" in url:
                        session.progress = "waiting_gemini"
                        await self._click_first(page, (
                            'a:has-text("Sign in")',
                            'button:has-text("Sign in")',
                            'a:has-text("登录")',
                            'button:has-text("登录")',
                        ))
                    await asyncio.sleep(0.8)
                    continue
                session.state = "signing_in"

                # Google can inject an image/audio CAPTCHA before validating
                # the email. Detect it early and keep the browser open for a
                # human via noVNC instead of spinning until the timeout.
                if time.time() - last_body_check > 2.5:
                    last_body_check = time.time()
                    body = await self._page_body_text(page)
                    if self._google_captcha(body):
                        session.state = "awaiting_login"
                        session.progress = "captcha"
                        logger.info(
                            "login requires a human CAPTCHA session=%s url=%s",
                            session.session_id, url.split("?")[0],
                        )
                        return
                    marker = self._google_login_error(body)
                    if marker:
                        raise RuntimeError(f"Google sign-in rejected: {marker}")

                email_box = await self._visible(page, (
                    'input[type="email"]',
                    'input[name="identifier"]',
                    "input#identifierId",
                ))
                if email_box is not None:
                    value = ""
                    try:
                        value = await email_box.input_value()
                    except PlaywrightError:
                        pass
                    if not value.strip():
                        session.progress = "email"
                        await email_box.fill(email, timeout=8000)
                        value = email
                    if submitted_email:
                        # Google keeps the email input in the DOM after it
                        # rejects the address. Re-clicking Next forever hides
                        # the real error, so inspect the page instead.
                        waited = time.time() - email_submitted_at
                        if waited > 4:
                            body = await self._page_body_text(page)
                            marker = self._google_login_error(body)
                            if marker:
                                raise RuntimeError(f"Google sign-in rejected: {marker}")
                            if waited > 10 and email_attempts < 2:
                                # The first click may have landed before the
                                # button finished enabling. Try once more.
                                await self._click_first(page, (
                                    "#identifierNext button", "#identifierNext",
                                    'button:has-text("Next")', 'div[role="button"]:has-text("Next")',
                                    'button:has-text("下一步")', 'div[role="button"]:has-text("下一步")',
                                ))
                                email_attempts += 1
                                email_submitted_at = time.time()
                                continue
                        if time.time() - email_submitted_at > 45:
                            body = await self._page_body_text(page)
                            logger.warning(
                                "login stuck on the email step session=%s url=%s body=%r",
                                session.session_id, str(page.url).split("?")[0],
                                body[:400].replace(email, "***"),
                            )
                            raise RuntimeError(
                                "Google did not advance past the email step"
                            )
                    elif value.strip():
                        # The real control is a <button id="identifierNext">.
                        # Do NOT also press Enter: a double submit can leave
                        # Google on the identifier page forever.
                        clicked = await self._click_first(page, (
                            "#identifierNext button", "#identifierNext",
                            'button:has-text("Next")', 'div[role="button"]:has-text("Next")',
                            'button:has-text("下一步")', 'div[role="button"]:has-text("下一步")',
                        ))
                        if not clicked:
                            try:
                                await email_box.press("Enter", timeout=3000)
                            except PlaywrightError:
                                pass
                        submitted_email = True
                        email_attempts = 1
                        email_submitted_at = time.time()
                        session.progress = "email_submitted"
                        await asyncio.sleep(1.2)
                    continue

                password_box = await self._visible(page, (
                    'input[type="password"]',
                    'input[name="Passwd"]',
                ))
                if password_box is not None:
                    if not submitted_password:
                        session.progress = "password"
                        await password_box.fill(password, timeout=8000)
                        submitted_password = True
                        password_submitted_at = time.time()
                        clicked = await self._click_first(page, (
                            "#passwordNext button", "#passwordNext",
                            'button:has-text("Next")', 'div[role="button"]:has-text("Next")',
                            'button:has-text("下一步")', 'div[role="button"]:has-text("下一步")',
                        ))
                        if not clicked:
                            try:
                                await password_box.press("Enter", timeout=3000)
                            except PlaywrightError:
                                pass
                        if clicked:
                            password_submitted_at = time.time()
                            session.progress = "password_submitted"
                            await asyncio.sleep(1.5)
                    elif time.time() - password_submitted_at > 4:
                        marker = self._google_login_error(
                            await self._page_body_text(page)
                        )
                        if marker:
                            raise RuntimeError(f"Google sign-in rejected: {marker}")
                        if time.time() - password_submitted_at > 30:
                            body = await self._page_body_text(page)
                            logger.warning(
                                "login stuck on the password step session=%s url=%s body=%r",
                                session.session_id, str(page.url).split("?")[0],
                                body[:400].replace(password, "***"),
                            )
                            raise RuntimeError(
                                "Google did not advance past the password step"
                            )
                    continue

                totp_box = await self._visible(page, (
                    "input#totpPin", 'input[name="totpPin"]',
                    'input[type="tel"]', 'input[autocomplete="one-time-code"]',
                    'input[aria-label*="code" i]',
                ))
                if totp_box is not None:
                    if not totp_secret:
                        raise RuntimeError(
                            "this account requires a 2FA code but no TOTP secret was supplied"
                        )
                    stale = (submitted_totp and totp_attempts < 2
                             and time.time() - totp_last_submit > 6)
                    if not submitted_totp or stale:
                        session.progress = "totp"
                        # Generate the code immediately before typing so it
                        # does not straddle a 30-second boundary.
                        try:
                            code = totp_code(totp_secret)
                        except ValueError as exc:
                            raise RuntimeError(str(exc)) from exc
                        if stale:
                            try:
                                await totp_box.fill("", timeout=3000)
                            except PlaywrightError:
                                pass
                        await totp_box.fill(code, timeout=8000)
                        submitted_totp = True
                        totp_attempts += 1
                        totp_last_submit = time.time()
                    clicked = await self._click_first(page, (
                        "#totpNext button", "#totpNext",
                        'button:has-text("Next")', 'div[role="button"]:has-text("Next")',
                        'button:has-text("Verify")', 'div[role="button"]:has-text("Verify")',
                        'button:has-text("下一步")', 'div[role="button"]:has-text("下一步")',
                        'button:has-text("验证")', 'div[role="button"]:has-text("验证")',
                    ))
                    if clicked:
                        session.progress = "totp_submitted"
                        await asyncio.sleep(1.5)
                    continue

                # The default 2FA challenge may be "tap Yes on your phone".
                # Switch to the authenticator-code method when we can see it.
                clicked = await self._click_first(page, (
                    'div[role="link"]:has-text("Authenticator")',
                    'li:has-text("Authenticator")',
                    'div[role="button"]:has-text("Authenticator")',
                    'text=/Get a verification code from the .*Authenticator/i',
                    'text=/Use your authenticator app/i',
                    'text=/Authenticator app/i',
                    'text=/验证器|身份验证器|身份验证应用/',
                ))
                if clicked:
                    session.progress = "totp_choose"
                    await asyncio.sleep(1.0)
                    continue
                clicked = await self._click_first(page, (
                    'button:has-text("Try another way")',
                    'div[role="button"]:has-text("Try another way")',
                    'text=/Try another way|尝试其他方式|尝试其他验证方式/',
                ))
                if clicked:
                    session.progress = "totp_choose"
                    await asyncio.sleep(1.0)
                    continue

                # Post-login interstitials.
                clicked = await self._click_first(page, (
                    'button:has-text("Not now")',
                    'div[role="button"]:has-text("Not now")',
                    'button:has-text("No thanks")',
                    'button:has-text("不用了")',
                    'button:has-text("暂不")',
                    'button:has-text("I agree")',
                    'button:has-text("Accept all")',
                    'button:has-text("同意")',
                    'button:has-text("接受")',
                ))
                if clicked:
                    session.progress = "interstitial"
                    await asyncio.sleep(1.0)
                    continue

                # Surface Google's own error text instead of timing out.
                marker = self._google_login_error(await self._page_body_text(page))
                if marker:
                    raise RuntimeError(f"Google sign-in rejected: {marker}")
                await asyncio.sleep(0.8)
            raise RuntimeError("timed out while signing in to Google")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            session.automation_error = str(exc)
            session.state = "failed"
            session.error = str(exc)
            logger.warning("automated login failed for %s: %s", session.session_id, exc)

    async def _watch_login(self, session: LoginSession) -> None:
        try:
            while True:
                if self._login_sessions.get(session.session_id) is not session:
                    return
                if session.state not in ("starting", "awaiting_login", "signing_in"):
                    return
                if time.time() >= session.expires_at:
                    await self._cleanup_login_session(
                        session, discard=True, state="expired",
                        error="the login session timed out",
                    )
                    return
                page, email = await self._find_signed_in_page(session)
                if page is None and session.context is not None:
                    pages = [p for p in session.context.pages if not p.is_closed()]
                    page = pages[-1] if pages else session.page
                if page is None or page.is_closed():
                    await self._cleanup_login_session(
                        session, discard=True, state="failed",
                        error="the login browser was closed",
                    )
                    return
                if email:
                    session.page = page
                    session.email = email
                    session.auth_user = self._page_auth_user(page)
                    session.state = "logged_in"
                    logger.info("login session %s authenticated as %s",
                                session.session_id, email)
                    return
                await asyncio.sleep(1.5)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("login session %s watcher failed", session.session_id)
            await self._cleanup_login_session(
                session, discard=True, state="failed", error=str(exc),
            )

    async def _find_signed_in_page(self, session: LoginSession) -> tuple[Page | None, str]:
        context = session.context
        if context is None:
            return None, ""
        for page in context.pages:
            try:
                if page.is_closed():
                    continue
                if "gemini.google.com" not in page.url or "accounts.google.com" in page.url:
                    continue
                email = await self._read_page_identity(page)
                if email:
                    return page, email
            except PlaywrightError:
                continue
        return None, ""

    async def create_login_session(self, request: LoginSessionRequest) -> dict[str, Any]:
        if self._pw is None:
            raise RuntimeError("browser worker is not ready")
        async with self._login_start_lock:
            active = [s for s in self._login_sessions.values()
                      if s.state in ("starting", "awaiting_login", "logged_in")]
            if len(active) >= 2:
                raise RuntimeError("too many active login sessions; finish or cancel one first")
            session_id = secrets.token_urlsafe(24)
            session = LoginSession(
                session_id=session_id,
                account_id=request.account_id,
                profile_dir=self._profile_dir(request.account_id),
                proxy=request.proxy.strip(),
                email=request.email.strip(),
                password=request.password,
                totp_secret=request.totp_secret.strip(),
                expires_at=time.time() + LOGIN_TIMEOUT,
            )
            self._login_sessions[session_id] = session
            try:
                await self._start_login_browser(
                    session, locale=request.locale, timezone_id=request.timezone_id,
                )
            except Exception:
                await self._cleanup_login_session(
                    session, discard=True, state="failed",
                    error="could not start the login browser",
                )
                raise
            session.poll_task = asyncio.create_task(self._watch_login(session))
            if session.email and session.password:
                session.automation_task = asyncio.create_task(
                    self._automate_google_login(session)
                )
            return session.snapshot()

    def get_login_session(self, session_id: str) -> LoginSession | None:
        return self._login_sessions.get(str(session_id))

    async def _export_login_cookies(self, session: LoginSession) -> list[dict[str, Any]]:
        if session.context is None:
            raise RuntimeError("the login browser is no longer open")
        exported: list[dict[str, Any]] = []
        for cookie in await session.context.cookies():
            domain = str(cookie.get("domain") or "")
            if not domain:
                continue
            expiry = float(cookie.get("expires") or 0)
            item: dict[str, Any] = {
                "name": cookie.get("name", ""),
                "value": cookie.get("value", ""),
                "domain": domain,
                "hostOnly": not domain.startswith("."),
                "path": cookie.get("path", "/"),
                "secure": bool(cookie.get("secure", True)),
                "httpOnly": bool(cookie.get("httpOnly", True)),
            }
            if expiry > 0:
                item["expirationDate"] = expiry
            exported.append(item)
        return exported

    async def complete_login_session(self, session_id: str) -> dict[str, Any]:
        session = self._login_sessions.get(str(session_id))
        if session is None:
            raise KeyError(session_id)
        if session.state == "awaiting_login":
            page, email = await self._find_signed_in_page(session)
            if page is not None and email:
                session.page = page
                session.email = email
                session.auth_user = self._page_auth_user(page)
                session.state = "logged_in"
        if session.state != "logged_in" or not session.email:
            raise RuntimeError("the Gemini account has not finished logging in")
        cookies = await self._export_login_cookies(session)
        email = session.email
        auth_user = session.auth_user
        proxy = session.proxy
        await self._cleanup_login_session(session, discard=False, state="completed")
        return {
            "email": email,
            "auth_user": auth_user,
            "cookies": cookies,
            "proxy": proxy,
        }

    async def cancel_login_session(self, session_id: str) -> bool:
        session = self._login_sessions.get(str(session_id))
        if session is None:
            return False
        await self._cleanup_login_session(
            session, discard=True, state="cancelled", error="cancelled by the user",
        )
        return True

    async def discard_account(self, account_id: str) -> None:
        await self.close(account_id)
        shutil.rmtree(self._profile_dir(account_id), ignore_errors=True)

    async def _verify_page_identity(self, account: AccountBrowser, expected_email: str,
                                    timeout_ms: int = 30000) -> None:
        page = account.page
        if page is None:
            raise RuntimeError("browser page is not available")
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=timeout_ms)
            await page.wait_for_function(
                "() => !!(window.WIZ_global_data?.oPEP7c || window._initData?.oPEP7c)",
                timeout=timeout_ms,
            )
        except PlaywrightError:
            pass
        try:
            identity = await self._read_page_identity(page)
        except PlaywrightError as exc:
            account.identity_verified = False
            account.page_email = ""
            account.state = "identity_unavailable"
            raise RuntimeError("Gemini browser page identity could not be read") from exc
        if not identity:
            # A redirect / transient error page can hide WIZ_global_data for a
            # moment. Do not close the context: the caller retries a reload.
            logger.warning("identity unavailable account=%s url=%s",
                           account.account_id, page.url.split("?")[0])
            account.page_email = ""
            account.identity_verified = False
            account.state = "identity_unavailable"
            return
        if identity.casefold() != expected_email.strip().casefold():
            logger.warning("identity mismatch account=%s expected=%s got=%s url=%s",
                           account.account_id, expected_email, identity,
                           page.url.split("?")[0])
            account.page_email = str(identity or "")
            account.identity_verified = False
            account.state = "identity_mismatch"
            await self._close_context(account)
            return
        # The identity blob can be present on a page that is effectively
        # signed out (stale cookies after an egress-IP change). Gemini then
        # leaves the mode picker on Auto and ignores model clicks, which looks
        # like a selection bug and costs a full retry cycle.
        try:
            body = await page.inner_text("body", timeout=3000)
        except PlaywrightError:
            body = ""
        if "Sign in to save activity" in body or "Sign in to continue" in body:
            await asyncio.sleep(1.0)
            try:
                body = await page.inner_text("body", timeout=2000)
            except PlaywrightError:
                body = ""
            if "Sign in to save activity" in body or "Sign in to continue" in body:
                logger.warning("identity signed out account=%s url=%s",
                               account.account_id, page.url.split("?")[0])
                account.page_email = ""
                account.identity_verified = False
                account.state = "signed_out"
                return
        account.page_email = identity
        account.identity_verified = True
        account.state = "ready"

    @staticmethod
    async def _read_page_identity(page: Page) -> str:
        """Return the signed-in Gemini email exposed by the web app, or ""."""
        try:
            identity = await page.evaluate("""() => {
          const direct = window.WIZ_global_data?.oPEP7c || window._initData?.oPEP7c || '';
          if (typeof direct === 'string' && direct.includes('@')) return direct.trim();
          const text = [...document.scripts].map(s => s.textContent || '').join('\\n');
          const match = text.match(/(?:\\\\?\"oPEP7c\\\\?\"\\s*:\\s*\\\\?\")(.*?)\\\\?\"/);
          return match?.[1]?.replaceAll('\\\\u0040', '@').trim() || '';
            }""")
        except PlaywrightError:
            return ""
        return str(identity or "").strip()

    @staticmethod
    def _page_auth_user(page: Page) -> int:
        match = re.search(r"/u/(\d+)(?:/|$)", page.url)
        if not match:
            return 0
        try:
            return max(0, min(100, int(match.group(1))))
        except ValueError:
            return 0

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
            "args": [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                # Some hosts black-hole UDP/443; Chromium then sticks on QUIC
                # and Gemini shows "Couldn't connect". Force TCP.
                "--disable-quic",
            ],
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
        page = account.page

        def invalidate(reason: str) -> None:
            # A close event from a retired context can arrive after relaunch.
            if account.page is not page or account.page_failure:
                return
            account.page_failure = reason
            account.state = "crashed" if reason == "Page crashed" else "closed"
            account.identity_verified = False
            account._capture_event.set()
            logger.warning("browser runtime unavailable account=%s reason=%s", account.account_id, reason)

        page.on("crash", lambda *_: invalidate("Page crashed"))
        page.on("close", lambda *_: invalidate("Browser page closed"))
        account.context.on("close", lambda *_: invalidate("Browser page closed"))
        account.state = "ready"
        account.last_activity = time.monotonic()

    async def navigate(self, account: AccountBrowser) -> dict[str, Any]:
        async with self._page_operation(account):
            if not account.identity_verified or not account.expected_email:
                raise RuntimeError("Gemini browser account identity has not been verified")
            if account.page is None:
                raise RuntimeError("browser page is not available")
            account.state = "navigating"
            await account.page.goto(self._gemini_url(account.auth_user), wait_until="domcontentloaded", timeout=60000)
            await self._verify_page_identity(account, account.expected_email)
            account.last_activity = time.monotonic()
            return account.snapshot()

    @staticmethod
    def _conversation_cid(value: str) -> str:
        """Extract a Gemini conversation id from metadata / URL / plain id."""
        raw = str(value or "").strip()
        if not raw:
            return ""
        if raw.startswith("c_browser_"):
            raw = raw[len("c_browser_"):]
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list) and parsed:
                raw = str(parsed[0] or "").strip()
            elif isinstance(parsed, str):
                raw = parsed.strip()
        except (TypeError, ValueError):
            pass
        if raw.startswith("c_browser_"):
            raw = raw[len("c_browser_"):]
        match = re.search(r"/app/([A-Za-z0-9_-]+)", raw)
        if match:
            return match.group(1)
        # Gemini page ids are usually 16 hex chars, but some builds use a
        # ``c_`` prefixed opaque token. Accept both. Client-owned keys such as
        # ``pg-...`` (the gateway's stateless chat keys) must never be treated
        # as a conversation URL.
        if re.fullmatch(r"c_[0-9A-Za-z_-]{1,128}", raw):
            return raw
        if raw.startswith("pg-"):
            return ""
        if re.fullmatch(r"[0-9A-Za-z_-]{12,128}", raw):
            return raw
        return ""

    def _conversation_url(self, account: AccountBrowser, cid: str) -> str:
        base = self._gemini_url(account.auth_user)
        parts = urlsplit(base)
        path = parts.path.rstrip("/")
        return f"{parts.scheme}://{parts.netloc}{path}/{cid}"

    @staticmethod
    def _remember_conversation(account: AccountBrowser, key: str, cid: str, url: str) -> None:
        """Remember ``conversation id -> page URL`` for this account only.

        The map is bounded (oldest entries are evicted) so a long-lived worker
        cannot accumulate every conversation a user has ever opened. The URL is
        also derivable from ``c_browser_<cid>`` after a worker restart.
        """
        if not url:
            return
        mapping = account.conversation_urls
        for item in (cid, f"c_browser_{cid}" if cid else "", key):
            if not item:
                continue
            mapping.pop(item, None)
            mapping[item] = url
        while len(mapping) > MAX_CONVERSATION_CACHE:
            mapping.pop(next(iter(mapping)), None)

    @staticmethod
    async def _wait_composer(page: Page, timeout_ms: int = 2500) -> None:
        try:
            await page.wait_for_selector(
                "[contenteditable='true']:visible, textarea:visible",
                state="visible", timeout=timeout_ms,
            )
        except PlaywrightTimeout:
            raise TimeoutError("Gemini composer did not become visible") from None
        except PlaywrightError as exc:
            raise RuntimeError("Gemini composer did not become visible") from exc

    @staticmethod
    def _capture_matches_prompt(item: CapturedRequest, prompt: str) -> bool:
        """True when a processSession request actually carries this prompt.

        Opening an existing conversation can emit a ``processSession`` history
        request with ``req0___data__`` too. Treating that as the send makes the
        worker wait for an answer that was never requested, so decode the
        protobuf payload and require the prompt bytes to be present.
        """
        body = item.body or ""
        if "req0___data__=" not in body:
            return False
        try:
            values = parse_qs(body, keep_blank_values=True)
        except ValueError:
            return False
        encoded = (values.get("req0___data__") or [""])[0]
        if not encoded:
            return False
        try:
            raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4))
        except (binascii.Error, ValueError):
            return False
        needle = str(prompt or "").strip().encode("utf-8")
        return bool(needle) and needle in raw

    @staticmethod
    async def _ensure_persistent_chat(page: Page) -> bool:
        """Leave Gemini's Temporary chat mode, which never persists a cid.

        Temporary chats still render an ``/app/<id>`` URL, but that id cannot
        be reopened later. If the profile is left in that mode, every resumed
        conversation silently forks into a throwaway chat; turn it off before
        switching conversations.
        """
        selectors = (
            "button[aria-label*='Turn off temporary chat']",
            "button[aria-label*='temporary chat is on']",
            "button[aria-label*='Close temporary chat']",
            "button[aria-label*='关闭临时聊天']",
            "button[aria-label*='退出临时聊天']",
        )
        for selector in selectors:
            button = page.locator(selector).first
            try:
                if not await button.count():
                    continue
                await button.click(timeout=3000)
            except PlaywrightError:
                continue
            logger.info("disabled Gemini temporary chat")
            await asyncio.sleep(0.6)
            return True
        return False

    @staticmethod
    async def _ui_notice(page: Page) -> str:
        """Read only visible status widgets. Never classify chat text as UI state."""
        try:
            state = await page.evaluate(r"""() => {
              if (!document.body || document.readyState === 'loading') return 'loading';
              const notices = '[role=alert], [role=alertdialog], [role=status], [aria-live=assertive], '
                + 'mat-snack-bar-container, [class*="connection-banner" i], [class*="network-banner" i], '
                + '[class*="snackbar" i], [class*="snack-bar" i], [class*="error-banner" i], '
                + '[class*="connection-error" i], [class*="network-error" i]';
              const content = 'user-query, model-response, message-content, [data-message-author-role], '
                + '.model-response-text, .user-query-text, [role=log], '
                + 'rich-textarea, textarea, [contenteditable=true], [role=textbox], pre, code';
              let result = 'clear';
              for (const el of document.querySelectorAll(notices)) {
                if (!el.isConnected || el.closest('[hidden], [inert], [aria-hidden=true]') ||
                    el.closest(content) || el.querySelector(content)) continue;
                const style = window.getComputedStyle(el);
                const box = el.getBoundingClientRect();
                if (!box.width || !box.height || style.display === 'none' || style.visibility !== 'visible' ||
                    style.opacity === '0' || box.right <= 0 || box.bottom <= 0 || box.left >= window.innerWidth ||
                    box.top >= window.innerHeight) continue;
                const text = (el.innerText || '').replace(/\s+/g, ' ').replace(/’/g, "'");
                if (/couldn't connect|unable to connect|connection failed|you(?:'re| are) offline|无法连接|连接失败|网络连接已断开/i.test(text))
                  return 'connection';
                if (/i seem to be encountering an error|can i try something else for you|遇到错误/i.test(text))
                  result = 'generation';
              }
              return result;
            }""")
        except PlaywrightError as exc:
            if BrowserWorker._page_error(exc):
                raise
            raise TimeoutError("could not verify connection notices") from None
        if state not in ("clear", "connection", "generation"):
            raise TimeoutError("connection state is not ready")
        return state

    @staticmethod
    async def _connection_banner(page: Page) -> bool:
        return await BrowserWorker._ui_notice(page) == "connection"

    @staticmethod
    async def _recover_connection(page: Page) -> bool:
        """One ordinary reload; a failed DOM read is never evidence of recovery."""
        if not await BrowserWorker._connection_banner(page):
            return False
        try:
            await page.reload(wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
            await BrowserWorker._wait_composer(page)
        except (PlaywrightError, RuntimeError, TimeoutError) as exc:
            if BrowserWorker._page_error(exc):
                raise
            raise TimeoutError("connection recovery did not reach the editor") from None
        clear = False
        for _ in range(8):
            await asyncio.sleep(0.25)
            previous, clear = clear, await BrowserWorker._ui_notice(page) == "clear"
            if previous and clear:
                logger.info("Gemini connection banner cleared after reload")
                return True
        raise TimeoutError("connection banner did not clear")

    _FRESH_CHAT_SELECTORS = (*MODEL_TEXT_SELECTORS, 'user-query', '[data-message-author-role="user"]')

    async def _open_new_chat(self, account: AccountBrowser, *, direct: bool = False) -> None:
        """Open an empty Gemini chat, verified to carry no previous messages.

        This is the isolation boundary for requests without a conversation id:
        if the SPA refuses to leave the previous chat (or restores it after a
        reload), we fail closed instead of typing a user's prompt into another
        conversation that happens to be mounted in the page.
        """
        page = account.page
        if page is None:
            raise RuntimeError("browser page is not available")
        base = self._gemini_url(account.auth_user)
        home = urlsplit(base)
        home_paths = {home.path.rstrip("/")}
        if not account.auth_user and home_paths == {"/app"}:
            home_paths.add("/u/0/app")

        def is_home() -> bool:
            current = urlsplit(page.url)
            return (current.scheme == home.scheme and current.netloc == home.netloc
                    and current.path.rstrip("/") in home_paths)

        # Consume the one-use hint even if verification fails. A URL alone
        # must never permit a subsequent turn to use an earlier conversation.
        just_opened, account.unused_home = account.unused_home, False
        if not direct and just_opened and account.identity_verified and is_home():
            await self._wait_composer(page)
            self._check_page(account)
            count, _ = await self._model_snapshot(page, self._FRESH_CHAT_SELECTORS, strict=True)
            if count == 0 and is_home():
                logger.info("new chat: verified empty landing page")
                return

        # Try the SPA action once. A swallowed click gets exactly one direct
        # navigation; a missing link goes straight to that navigation.
        for navigate in ((True,) if direct else (False, True)):
            try:
                if navigate:
                    await page.goto(base, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
                else:
                    link = page.locator(
                        "a[aria-label='New chat'], a[aria-label='新对话'], "
                        "button[aria-label='New chat'], button[aria-label='新对话'], "
                        "button[aria-label*='New chat'], button[aria-label*='新对话']"
                    ).first
                    if not await link.count():
                        continue
                    await link.click(timeout=1500)
                await self._wait_composer(page)
            except (PlaywrightError, RuntimeError, TimeoutError) as exc:
                self._check_page(account)
                if self._page_error(exc):
                    raise
                if not navigate:
                    continue
                if isinstance(exc, (PlaywrightTimeout, TimeoutError)):
                    raise TimeoutError("fresh conversation navigation timed out") from None
                raise RuntimeError("could not open a fresh Gemini conversation") from exc

            # A stale chat can temporarily have no visible answer while the SPA
            # remounts. Require both the expected home URL and a readable, empty
            # history after every navigation. Never treat a DOM error as empty.
            deadline = time.monotonic() + NEW_CHAT_SETTLE_SECONDS
            while True:
                self._check_page(account)
                if is_home():
                    count, _ = await self._model_snapshot(page, self._FRESH_CHAT_SELECTORS, strict=True)
                    if count == 0 and is_home():
                        return
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.15)
        raise TimeoutError("fresh conversation did not become empty")

    async def _open_conversation(self, account: AccountBrowser, cid: str, target: str) -> None:
        """Navigate to exactly one conversation and prove its history rendered.

        Gemini's SPA accepts the URL before the conversation messages are
        mounted. Typing at that moment starts a *new* chat with a new id, which
        silently drops the previous context. Wait for the rendered history (and
        keep checking the URL) before letting the caller type anything.
        """
        page = account.page
        if page is None:
            raise RuntimeError("browser page is not available")
        wanted = target.split("#", 1)[0].rstrip("/")
        for attempt in range(2):
            try:
                if page.url.split("#", 1)[0].rstrip("/") != wanted:
                    await page.goto(target, wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
                await self._wait_composer(page)
            except (PlaywrightError, RuntimeError) as exc:
                self._check_page(account)
                if self._page_error(exc):
                    raise
                if isinstance(exc, PlaywrightTimeout):
                    raise TimeoutError("conversation navigation timed out") from None
                if attempt == 1:
                    raise RuntimeError("could not open Gemini conversation") from exc
                continue
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                if cid and self._conversation_cid(page.url) != cid:
                    break
                rendered, last_text = await self._model_snapshot(
                    page, MODEL_TEXT_SELECTORS, strict=True,
                )
                if rendered > 0 and last_text:
                    return
                await asyncio.sleep(0.3)
            if attempt == 1:
                raise TimeoutError("Gemini conversation did not render its history")
            # A missing conversation can redirect to /app. Retry navigation
            # once, never submit a follow-up into a different conversation.

    async def _prepare_conversation(self, account: AccountBrowser, key: str) -> None:
        """Switch the persistent page to the requested conversation or a new chat.

        - non-empty key: resume the saved URL / cid when available;
        - empty key: always open a fresh Gemini chat (stateless request).
        """
        page = account.page
        if page is None:
            raise RuntimeError("browser page is not available")
        key = str(key or "").strip()
        cid = self._conversation_cid(key)
        target = ""
        if cid:
            target = (
                account.conversation_urls.get(cid)
                or account.conversation_urls.get(f"c_browser_{cid}")
                or self._conversation_url(account, cid)
            )
        elif key:
            target = account.conversation_urls.get(key, "")
        if target:
            account.unused_home = False
            await self._recover_connection(page)
            await self._ensure_persistent_chat(page)
            await self._open_conversation(account, cid or self._conversation_cid(target), target)
        else:
            # Don't press a retry button on the previous turn or refresh it
            # and then navigate again. Only the destination is relevant.
            disconnected = await self._connection_banner(page)
            if disconnected:
                logger.info("new chat: connection notice on prior view, loading home once")
            await self._ensure_persistent_chat(page)
            await self._open_new_chat(account, direct=disconnected)
        if account.page is None:
            raise RuntimeError("Gemini browser page closed while switching conversations")
        await self._dismiss_gemini_overlays(account.page)
        if await self._connection_banner(account.page):
            raise BrowserNotReady("connection notice on destination")
        account.current_conversation_key = cid or key
        account.last_activity = time.monotonic()

    async def _dismiss_gemini_overlays(self, page: Page) -> None:
        """Dismiss first-run cards that keep a fresh profile from rendering chat.

        A newly imported account can land on "Keep in mind" / "Connect Google
        apps" onboarding. Those cards overlay the conversation area; the send
        request still goes out, but the answer DOM never appears, which looks
        like an empty generation for 45 seconds.
        """
        for _ in range(3):
            clicked = await self._click_first(page, (
                'button:has-text("Got it")',
                'button:has-text("知道了")',
                'button:has-text("No thanks")',
                'button:has-text("Not now")',
                'button:has-text("不用了")',
                'button:has-text("暂不")',
            ))
            if not clicked:
                return
            await asyncio.sleep(0.25)

    @staticmethod
    def _model_display(model: str) -> str:
        """Map a gateway model id to the mode picker's visible label.

        Gemini renders ``gemini-4-carbon`` as ``4 Carbon`` (and the Carbon /
        Neon / Hydrogen items often expose no accessible name). Matching the
        raw id against the menu therefore always failed and silently left the
        previous model selected.
        """
        raw = str(model or "").strip()
        key = raw.casefold()
        if key in MODEL_DISPLAY_NAMES:
            return MODEL_DISPLAY_NAMES[key]
        aliases = {
            "auto": "Auto", "carbon": "4 Carbon", "neon": "4 Neon",
            "hydrogen": "4 Hydrogen", "flash": "4 Hydrogen", "pro": "4 Carbon",
        }
        if key in aliases:
            return aliases[key]
        for token, display in (
            ("carbon", "4 Carbon"), ("neon", "4 Neon"),
            ("hydrogen", "4 Hydrogen"), ("auto", "Auto"),
        ):
            if token in key:
                return display
        return raw

    @staticmethod
    def _mode_picker(page: Page):
        """The composer's model/thinking picker button."""
        return page.locator(
            "button[aria-label*='mode picker' i]:visible, button[aria-label*='Model picker' i]:visible, "
            "button[aria-label*='模型选择']:visible, button[aria-label*='模式选择']:visible"
        ).first

    async def _wait_mode_picker(self, page: Page, timeout: float = 3.0):
        """Wait for the composer's mode picker after a fresh app load.

        The composer becomes visible before the picker is hydrated; selecting a
        model immediately after opening a new chat used to hit "picker not
        found" and fail the whole test.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            opener = self._mode_picker(page)
            try:
                if await opener.count() and await opener.is_enabled():
                    return opener
            except PlaywrightError as exc:
                # Waiting for picker hydration can't repair a dead renderer.
                if self._page_error(exc) or page.is_closed():
                    raise
            await asyncio.sleep(0.2)
        return None

    async def _open_mode_picker(self, page: Page):
        """Open the picker from a known-closed state.

        The opener is a toggle. If a previous attempt (or the diagnostics
        endpoint) left the menu open, clicking it again closes the menu and
        every item lookup silently fails.
        """
        try:
            await page.keyboard.press("Escape")
        except PlaywrightError:
            pass
        await asyncio.sleep(0.15)
        opener = await self._wait_mode_picker(page)
        if opener is None:
            return None
        try:
            await opener.click(timeout=3000)
            await page.wait_for_selector(self._visible_menu_selector('menuitemradio'), state="visible", timeout=3000)
            # The menu exists before Angular finishes wiring its click handlers;
            # a click in that window is silently ignored and leaves the model on
            # Auto. Let it settle before selecting.
            await asyncio.sleep(1.0)
            if await self._connection_banner(page):
                raise BrowserNotReady("connection lost during model selection")
            if await page.locator(self._visible_menu_selector('menuitemradio')).count() == 0:
                return None
        except PlaywrightError as exc:
            if self._page_error(exc):
                raise
            return None
        return opener

    @staticmethod
    def _visible_menu_selector(role: str) -> str:
        return f"[role='{role}']:visible:not([aria-hidden='true']):not([aria-hidden='true'] *):not([inert] *)"

    @staticmethod
    async def _enabled_menu_item(page: Page, text: str, role: str):
        """Read the visible option's actual state, without activating it."""
        wanted = str(text or "").strip()
        if not wanted:
            return None
        name = re.compile(r"\s+".join(map(re.escape, wanted.split())), re.I)
        selector = BrowserWorker._visible_menu_selector(role)
        for attempt, delay in enumerate((0.0, *PICKER_SETTLE_DELAYS)):
            if delay:
                await asyncio.sleep(delay)
            # The UI sometimes replaces the entire item between two reads.
            item = page.locator(selector).filter(has_text=name).last
            if not await item.count():
                item = page.get_by_role(role, name=name).last
                if not await item.count():
                    if not attempt:
                        return None
                    state = 'remounting'
                    continue
            if await item.get_attribute('aria-busy', timeout=750) == 'true':
                state = 'loading'
                continue
            if await item.get_attribute('aria-disabled', timeout=750) == 'true' or await item.is_disabled(timeout=750):
                state = 'disabled'
                continue
            if attempt:
                if await BrowserWorker._connection_banner(page):
                    raise BrowserNotReady('connection lost during picker hydration')
                logger.info('picker ready after settling samples=%d', attempt + 1)
            return item

        await page.keyboard.press('Escape')
        if state != 'disabled' or await BrowserWorker._connection_banner(page):
            raise BrowserNotReady('model picker not ready')
        raise PickerUnavailable(wanted)

    @staticmethod
    async def _click_menu_item(page: Page, text: str, role: str = "menuitemradio") -> bool:
        try:
            item = await BrowserWorker._enabled_menu_item(page, text, role)
            if item is None:
                return False
            await item.click(timeout=2500)
            return True
        except PlaywrightError as exc:
            if BrowserWorker._page_error(exc):
                raise
            return False

    @staticmethod
    async def _page_has_generation_error(page: Page) -> bool:
        return await BrowserWorker._ui_notice(page) in ("connection", "generation")

    async def _reload_picker(self, page: Page) -> None:
        """Reloading the picker must not invalidate the verified chat boundary."""
        previous = urlsplit(page.url)
        await page.reload(wait_until="domcontentloaded", timeout=NAVIGATION_TIMEOUT_MS)
        await self._wait_composer(page)
        current = urlsplit(page.url)
        if (current.scheme, current.netloc, current.path) != (previous.scheme, previous.netloc, previous.path):
            raise RuntimeError("conversation changed while preparing model picker")
        cid = self._conversation_cid(page.url)
        selectors = MODEL_TEXT_SELECTORS if cid else self._FRESH_CHAT_SELECTORS
        count, text = await self._model_snapshot(page, selectors, strict=True)
        after = urlsplit(page.url)
        if (after.scheme, after.netloc, after.path) != (previous.scheme, previous.netloc, previous.path):
            raise RuntimeError("conversation changed while checking picker history")
        if cid:
            if not count or not text:
                raise RuntimeError("conversation not restored while preparing model picker")
        elif count:
            raise RuntimeError("fresh conversation not empty after picker reload")

    async def _select_model(self, page: Page, model: str) -> bool:
        """Select the model, reloading once if the page is visibly degraded."""
        if await self._select_model_once(page, model):
            return True
        if not await self._page_has_generation_error(page):
            return False
        logger.warning(
            "model selection failed on a degraded Gemini page; reloading and retrying"
        )
        await self._reload_picker(page)
        return await self._select_model_once(page, model)

    async def _select_model_once(self, page: Page, model: str) -> bool:
        """Select the requested model, or report failure (never silently keep it)."""
        wanted = self._model_display(model)
        if not wanted:
            return False
        opener = await self._wait_mode_picker(page)
        if opener is None:
            # A new chat can paint the composer before the picker is hydrated.
            logger.warning("model picker not found; reloading once")
            await self._reload_picker(page)
            opener = await self._wait_mode_picker(page)
        if opener is None:
            raise TimeoutError("model picker did not become available")
        # The opener can retain a label from the previous chat. Inspect the
        # actual, currently enabled radio even when that label looks correct.
        short = wanted.removeprefix("4 ").strip()
        name = re.compile(r"(?<!\w)" + re.escape(short) + r"(?!\w)", re.I)
        for attempt in range(2):
            if await self._open_mode_picker(page) is None:
                continue
            item = await self._enabled_menu_item(page, wanted, "menuitemradio")
            if item is None:
                await page.keyboard.press("Escape")
                continue
            if await item.get_attribute("aria-checked", timeout=750) == "true":
                await page.keyboard.press("Escape")
                return True
            try:
                await item.click(timeout=2000)
                for _ in range(8):
                    current = await self._mode_picker(page).get_attribute("aria-label", timeout=750)
                    if name.search(current or ""):
                        await page.keyboard.press("Escape")
                        return True
                    await asyncio.sleep(0.15)
            except PlaywrightError as exc:
                if self._page_error(exc):
                    raise
            # A late menu transition can swallow a click. Reopening also
            # checks the actual radio when the opener's label did not change.
            logger.info("model picker confirmation pending attempt=%d", attempt + 1)
        return False

    async def _select_thinking_level(self, page: Page, level: str, model: str = "") -> bool:
        """Select Gemini's Thinking level, matching the visible Low/Medium/High text."""
        wanted = (level or "").strip().casefold()
        if wanted not in ("low", "medium", "high"):
            return False
        label = {"low": "Low", "medium": "Medium", "high": "High"}[wanted]
        missing_controls = 0
        for attempt in range(2):
            if await self._open_mode_picker(page) is None:
                continue
            # A menu limited to Auto can hide the thinking submenu entirely.
            # Report the primary unavailable option rather than a generic 502.
            target = self._model_display(model) if model else ""
            model_item = await self._enabled_menu_item(page, target, "menuitemradio") if target else None
            control = await self._enabled_menu_item(page, "Thinking level", "menuitem")
            if control is None:
                missing_controls += 1
                # Auto can omit the thinking submenu until the user picks a
                # named model. Select only the requested, enabled radio, then
                # reopen the menu. The final model check still runs before send.
                if (attempt == 0 and target.casefold() != 'auto' and model_item is not None
                        and await model_item.get_attribute('aria-checked', timeout=750) == 'false'):
                    await model_item.click(timeout=2000)
                    logger.info('picker: selected requested model before checking thinking controls')
                try:
                    await page.keyboard.press("Escape")
                except PlaywrightError:
                    pass
                continue
            try:
                await control.click(timeout=2500)
            except PlaywrightError as exc:
                if self._page_error(exc):
                    raise
                continue
            # The thinking submenu animates in beside the model menu.
            await asyncio.sleep(0.5)
            option = await self._enabled_menu_item(page, label, "menuitemradio")
            if option is None:
                await page.keyboard.press("Escape")
                continue
            if await option.get_attribute("aria-checked", timeout=750) == "true":
                await page.keyboard.press("Escape")
                return True
            try:
                await option.click(timeout=2000)
            except PlaywrightError as exc:
                if self._page_error(exc):
                    raise
                continue
            await page.keyboard.press("Escape")
            # Check before accepting a click: an option can disappear between
            # hydration and activation, or the UI can retain the prior level.
            confirmed = await self._checked_thinking(page)
            if confirmed.casefold().startswith(wanted):
                logger.info("thinking selection confirmed")
                return True
        if missing_controls == 2:
            raise PickerUnavailable(label)
        return False

    async def _checked_thinking(self, page: Page) -> str:
        if await self._open_mode_picker(page) is None:
            return ""
        try:
            if not await self._click_menu_item(page, "Thinking level", "menuitem"):
                return ""
            await asyncio.sleep(0.35)
            checked = page.locator(self._visible_menu_selector("menuitemradio") + "[aria-checked='true']").filter(
                has_text=re.compile(r"^\s*(Low|Medium|High)\b", re.I)
            )
            if await checked.count() != 1:
                return ""
            return (await checked.first.inner_text(timeout=750)).strip()
        except PlaywrightError:
            return ""
        finally:
            try:
                await page.keyboard.press("Escape")
            except PlaywrightError:
                pass

    @staticmethod
    async def _model_snapshot(page: Page, selectors, *, strict: bool = False) -> tuple[int, str]:
        """Return the highest visible model-message count and its latest text.

        Hidden nodes must not count: Gemini keeps the previous conversation's
        DOM mounted for a moment while switching chats, and a stale hidden
        answer would otherwise be mistaken for the current turn's response.
        One ``page.evaluate`` keeps CDP traffic flat while polling.
        """
        try:
            value = await page.evaluate("""(selectors) => {
              const visible = (node) => {
                if (!node || !node.isConnected) return false;
                const style = window.getComputedStyle(node);
                if (style.display === 'none' || style.visibility === 'hidden') return false;
                const rect = node.getBoundingClientRect();
                return rect.width > 0 || rect.height > 0;
              };
              // Use the FIRST selector that has any visible node. Selectors are
              // ordered from the precise assistant message element to broad
              // containers; taking the max count instead would let a noisy
              // container (whose last node has no text) win and hide the answer.
              for (const selector of selectors) {
                let nodes;
                try {
                  nodes = [...document.querySelectorAll(selector)].filter(visible);
                } catch {
                  continue;
                }
                if (!nodes.length) {
                  continue;
                }
                const node = nodes[nodes.length - 1];
                const text = (node.innerText || "").trim() || (node.textContent || "").trim();
                return { count: nodes.length, text };
              }
              return { count: 0, text: "" };
            }""", list(selectors))
        except PlaywrightError as exc:
            if strict:
                # Isolation checks must fail closed: a DOM we cannot read is
                # not proof that the page is a fresh/expected conversation.
                raise RuntimeError("could not read the Gemini conversation DOM") from exc
            return 0, ""
        return int(value.get("count") or 0), str(value.get("text") or "")

    async def _prepare_editor(self, composer) -> bool:
        """Focus the browser worker's editor; a rich draft must be empty before use."""
        try:
            await composer.click(timeout=3000)
        except PlaywrightError as exc:
            if self._page_error(exc):
                raise
            await composer.focus(timeout=3000)
        state = await composer.evaluate(_EDITOR_STATE, timeout=3000)
        logger.info('composer state rich=%s focused=%s editable=%s draft_chars=%d embedded=%s',
                    state['rich'], state['focused'], state['editable'], state['chars'], state['embedded'])
        if not state['editable'] or state['embedded']:
            raise RuntimeError('Gemini composer input mismatch (editor unavailable)')
        if state['rich']:
            # Avoid Playwright fill/selectText on Quill: replacing a large
            # restored draft in one input operation can stall the renderer.
            if not state['focused']:
                await composer.focus(timeout=2000)
                state = await composer.evaluate(_EDITOR_STATE, timeout=2000)
            if not (state['rich'] and state['editable'] and state['focused']) or state['embedded']:
                raise RuntimeError('Gemini composer input mismatch (editor lost focus)')
            if state['chars']:
                original_length = state['chars']
                await composer.press('ControlOrMeta+a', timeout=3000)
                await composer.press('Backspace', timeout=3000)
                state = await composer.evaluate(_EDITOR_STATE, timeout=3000)
                if (not state['rich'] or not state['editable'] or not state['focused']
                        or state['embedded'] or state['chars']):
                    raise RuntimeError('Gemini composer input mismatch (could not clear existing draft)')
                logger.info("composer cleared restored draft chars=%d", original_length)
        return state['rich']

    async def _clear_restored_draft(self, page: Page) -> None:
        # A fresh conversation may hydrate the last draft from the persistent
        # profile. Do not let it influence this user's picker or next submission.
        composer = page.locator(_RICH_EDITOR).last
        if not await composer.count():
            return
        try:
            state = await composer.evaluate(_EDITOR_STATE, timeout=3000)
            if state['chars'] or state['embedded']:
                await self._prepare_editor(composer)
        except PlaywrightTimeout:
            raise TimeoutError("Gemini composer preparation timed out") from None

    async def _fill_composer(self, page: Page, composer, prompt: str) -> None:
        started = time.monotonic()
        logger.info('composer fill start chars=%d', len(prompt))
        stage = 'focus'
        try:
            # Recheck after menu changes: the UI can remount the editor.
            if await self._prepare_editor(composer):
                stage = 'insert'
                written = 0
                # Keep ordinary editor-sized messages atomic. Quill can move
                # its caret when it reconciles a trailing paragraph break.
                atomic = len(prompt) <= 32_000 and prompt.count('\n') <= 512 and prompt.count('\r') <= 512
                blocks = (prompt,) if atomic else _editor_blocks(prompt)
                for block in blocks:
                    # Wait for the editor to process the previous edit before
                    # issuing another. The request deadline still bounds all
                    # edits together. Never replay a block on an uncertain write.
                    if written:
                        await asyncio.sleep(0.04)
                        state = await composer.evaluate(_EDITOR_STATE, timeout=3000)
                        if (not state['rich'] or not state['editable'] or not state['focused']
                                or state['embedded']):
                            raise RuntimeError('Gemini composer input mismatch (editor changed during input)')
                        await composer.press('ControlOrMeta+End', timeout=2000)
                    async with asyncio.timeout(15):
                        await page.keyboard.insert_text(block)
                    written += len(block)
                if written > 8192:
                    logger.info('composer inserted chars=%d elapsed_ms=%.0f', written,
                                (time.monotonic() - started) * 1000)
            else:
                stage = 'replace'
                await composer.fill(prompt, timeout=15000)
            stage = 'verify'
            expected = _editor_text(prompt)
            for delay in (0.2, 0.35, 0.5):
                await asyncio.sleep(delay)
                actual = _editor_text(await composer.evaluate(_COMPOSER_VALUE, timeout=3000))
                if actual == expected or actual == expected + '\n':
                    logger.info('composer verified chars=%d elapsed_ms=%.0f', len(prompt),
                                (time.monotonic() - started) * 1000)
                    return
        except (PlaywrightError, TimeoutError) as exc:
            if self._page_error(exc):
                raise
            logger.warning("composer failed stage=%s exception=%s chars=%d elapsed_ms=%.0f",
                           stage, type(exc).__name__, len(prompt), (time.monotonic() - started) * 1000)
            if isinstance(exc, (PlaywrightTimeout, TimeoutError)):
                raise TimeoutError("Gemini composer timed out") from None
            raise RuntimeError('Gemini composer is covered or not editable') from None
        offset = next((i for i, (a, b) in enumerate(zip(expected, actual)) if a != b), min(len(expected), len(actual)))
        raise RuntimeError(f'Gemini composer input mismatch (expected={len(expected)}, observed={len(actual)}, '
                           f'first_difference={offset})')

    async def generate_events(self, account: AccountBrowser,
                              request: GenerateRequest) -> AsyncIterator[dict[str, Any]]:
        """Submit through the real Gemini page and stream the rendered answer.

        ``start`` opens the transport. ``ready`` confirms preparation and
        selections before any user input. The non-stream wrapper waits for final.
        """
        yield {"type": "start"}
        deadline = asyncio.get_running_loop().time() + min(PREPARATION_TIMEOUT, request.timeout_ms / 1000)
        async with AsyncExitStack() as stack:
            # Only time acquisition, never hold a timer across a yielded event.
            # _page_operation releases/retires the page only for a lock owner.
            async with _preparation_stage("queue", deadline):
                await stack.enter_async_context(self._page_operation(account))
            async with _preparation_stage("conversation", deadline):
                t_start = time.monotonic()
                if not account.expected_email:
                    raise RuntimeError("Gemini browser account identity has not been configured")
                if account.page is None:
                    raise RuntimeError("browser page is not available")
                before = account.sequence
                account._capture_event.clear()
                page = account.page
                if not account.identity_verified:
                    await self._verify_page_identity(account, account.expected_email)
                if not account.identity_verified or account.page is None:
                    raise RuntimeError("Gemini browser account identity verification failed")
                await self._prepare_conversation(account, request.conversation_id)
                page = account.page
                if page is None or not account.identity_verified:
                    raise RuntimeError("Gemini browser page closed while switching conversations")
                await self._clear_restored_draft(page)
            t_prepare = time.monotonic()
            before = account.sequence
            account._capture_event.clear()
            async with _preparation_stage("thinking", deadline):
                thinking_selected = await self._select_thinking_level(page, request.thinking_level, request.model)
                self._check_page(account)
                if request.thinking_level and not thinking_selected:
                    raise RuntimeError("Gemini thinking-level selection failed")
            t_thinking = time.monotonic()
            # Gemini's mode picker can reset the model when the thinking
            # submenu is used. Select thinking first, then put the requested
            # model back so the send uses the model the caller asked for.
            async with _preparation_stage("model", deadline):
                model_selected = await self._select_model(page, request.model)
                self._check_page(account)
                t_model = time.monotonic()
                if request.model.strip() and not model_selected:
                    raise RuntimeError("Gemini model selection failed")
                model_active = self._model_display(request.model) if model_selected else ""
            async with _preparation_stage("composer", deadline):
                # Menus / popovers / update banners can stay on top of the composer
                # after the mode-picker interaction. Dismiss them before typing.
                for _ in range(3):
                    try:
                        await page.keyboard.press("Escape")
                    except PlaywrightError:
                        pass
                    await asyncio.sleep(0.12)
                await self._dismiss_gemini_overlays(page)
                await asyncio.sleep(0.15)
                composer = page.locator(_RICH_EDITOR).last
                if not await composer.count():
                    composer = page.get_by_role(
                        "textbox", name=re.compile(r"Enter a prompt for Gemini|Ask Gemini|输入", re.I)
                    ).last
                if not await composer.count():
                    composer = page.locator(
                        "[role='textbox'][contenteditable='true']:visible, textarea:visible"
                    ).last
                    try:
                        await composer.wait_for(state="visible", timeout=2500)
                    except PlaywrightTimeout:
                        raise TimeoutError("Gemini composer did not become visible") from None
                    except PlaywrightError as exc:
                        raise RuntimeError("Gemini composer not found") from exc
                self._check_page(account)
            yield {"type": "ready"}
            await self._fill_composer(page, composer, request.prompt)
            send = page.locator("button[aria-label*='Send'], button[aria-label*='发送']").first
            for _ in range(40):
                if await send.count():
                    break
                await asyncio.sleep(0.1)
            if await send.count() == 0:
                send = page.locator("button:has-text('Send'), button:has-text('发送')").first
                for _ in range(40):
                    if await send.count():
                        break
                    await asyncio.sleep(0.1)
            if await send.count() == 0:
                try:
                    await page.keyboard.press("Escape")
                except PlaywrightError:
                    pass
                await asyncio.sleep(0.3)
                send = page.locator(
                    "button[aria-label*='Send'], button[aria-label*='发送'], "
                    "button:has-text('Send'), button:has-text('发送')"
                ).first
                if await send.count() == 0:
                    raise RuntimeError("Gemini send button not found")
            text_selectors = MODEL_TEXT_SELECTORS
            before_count, before_text = await self._model_snapshot(page, text_selectors)
            if await send.is_enabled():
                try:
                    await send.click(timeout=3000)
                except PlaywrightError:
                    try:
                        await send.evaluate("el => el.click()")
                    except PlaywrightError:
                        await composer.press("Enter")
            else:
                await composer.press("Enter")
            # A submitted prompt clears the composer. On a freshly loaded page
            # the send click can be swallowed (disabled button / lost focus);
            # detect that immediately instead of waiting 60s for an answer.
            # Give a busy renderer time to clear the input. Do not submit the
            # same turn again while the first click may still be processing.
            for delay in (0.5, 0.5, 1.0, 1.0):
                await asyncio.sleep(delay)
                self._check_page(account)
                try:
                    pending = await composer.evaluate(
                        "el => Boolean((el.value ?? el.innerText ?? '').trim())", timeout=2000)
                except PlaywrightError as exc:
                    if self._page_error(exc):
                        raise
                    break  # editor replaced after submission
                if not pending:
                    break
            else:
                raise RuntimeError(
                    "Gemini did not submit the prompt (composer still contains it)"
                )
            submit_text = request.prompt.replace('\r\n', '\n').replace('\r', '\n')
            generation_deadline = t_start + request.timeout_ms / 1000
            deadline = min(time.monotonic() + 20.0, generation_deadline)
            capture_started = time.monotonic()
            # A page can emit several processSession requests for bootstrap,
            # polling and telemetry. The request carrying the user's message
            # is the one with req0/req1 form fields; do not return the first
            # empty poll merely because it happened after the click.
            captures: list[CapturedRequest] = []
            ignored_captures = 0
            ignored_logged = False
            while time.monotonic() < deadline:
                self._check_page(account)
                captures = [
                    item for item in account.captures
                    if item.sequence > before
                    and self._capture_matches_prompt(item, submit_text)
                ]
                if captures:
                    break
                if not ignored_logged:
                    ignored_captures = sum(
                        1 for item in account.captures
                        if item.sequence > before and "req0___data__=" in item.body
                    )
                    if ignored_captures and time.monotonic() - capture_started >= 5:
                        ignored_logged = True
                        logger.info(
                            "ignoring %s processSession request(s) without the prompt account=%s",
                            ignored_captures, account.account_id,
                        )
                account._capture_event.clear()
                remaining = max(0.05, deadline - time.monotonic())
                try:
                    await asyncio.wait_for(account._capture_event.wait(), min(remaining, 0.5))
                except asyncio.TimeoutError:
                    pass
            if not captures:
                raise TimeoutError("browser submission timed out")
            t_capture = time.monotonic()
            # Gemini renders the answer incrementally.  Read only the latest
            # model message after the network request has been observed; the
            # selector list spans current and older Gemini DOMs.
            text = ""
            sent_text = ""
            stable_since: float | None = None
            last_ping = time.monotonic()
            # Allow long answers to finish within the original budget. A partial
            # answer at the deadline must not become a successful final event.
            deadline = min(time.monotonic() + 60.0, generation_deadline)
            answer_started = time.monotonic()
            resume_cid = self._conversation_cid(str(request.conversation_id or ""))
            missing_logged = False
            empty_logged = False
            current_count = before_count
            candidate = ""
            while time.monotonic() < deadline:
                current_count, candidate = await self._model_snapshot(page, text_selectors)
                self._check_page(account)
                if (not resume_cid and not text and not candidate
                        and current_count <= before_count
                        and time.monotonic() - answer_started >= 15
                        and not self._conversation_cid(page.url)):
                    # A healthy new chat gets an /app/<cid> URL immediately
                    # after sending. Sitting on /app with no new message
                    # containers and no text means the conversation never
                    # started; fail fast so the gateway can switch accounts.
                    # When containers *do* appear, Gemini is rendering (often
                    # with placeholders) and the URL may lag behind, so keep
                    # waiting for the text instead of failing at 15s.
                    raise TimeoutError(
                        "Gemini did not start a conversation (URL still /app)"
                    )
                # Ignore the previous answer while the new response has not
                # appeared yet; otherwise a resumed conversation immediately
                # "stabilizes" on the old message and returns it again.
                changed = current_count > before_count or (
                    candidate and candidate != before_text
                )
                if not changed:
                    if not missing_logged and time.monotonic() - answer_started >= 10:
                        missing_logged = True
                        logger.warning(
                            "no new answer yet account=%s before_count=%s before_text_len=%s "
                            "current_count=%s current_text_len=%s url=%s",
                            account.account_id, before_count, len(before_text or ""),
                            current_count, len(candidate or ""), page.url.split("?")[0],
                        )
                    if time.monotonic() - last_ping >= 5:
                        last_ping = time.monotonic()
                        yield {"type": "ping"}
                    await asyncio.sleep(0.2)
                    continue
                if not candidate and not empty_logged and time.monotonic() - answer_started >= 10:
                    empty_logged = True
                    logger.warning(
                        "new turn detected but no rendered text account=%s before_count=%s "
                        "current_count=%s before_text_len=%s url=%s",
                        account.account_id, before_count, current_count,
                        len(before_text or ""), page.url.split("?")[0],
                    )
                if candidate:
                    if candidate == text:
                        if stable_since is None:
                            stable_since = time.monotonic()
                        elif time.monotonic() - stable_since >= 1.2:
                            break
                    else:
                        if candidate.startswith(sent_text):
                            delta = candidate[len(sent_text):]
                        else:
                            # Gemini occasionally re-renders a message. Keep the
                            # common prefix and only send the new suffix.
                            common = 0
                            for old, new in zip(sent_text, candidate):
                                if old != new:
                                    break
                                common += 1
                            delta = candidate[common:]
                        if delta:
                            sent_text = candidate
                            yield {"type": "delta", "text": delta}
                        text = candidate
                        stable_since = None
                        deadline = generation_deadline
                await asyncio.sleep(0.2)
            else:
                if text:
                    raise TimeoutError("browser answer did not finish within the request budget")
            if not text:
                logger.warning(
                    "empty rendered answer account=%s before_count=%s current_count=%s "
                    "before_text_len=%s candidate_len=%s url=%s",
                    account.account_id, before_count, current_count,
                    len(before_text or ""), len(candidate or ""), page.url.split("?")[0],
                )
                raise TimeoutError("Gemini returned no rendered answer before timeout")
            t_answer = time.monotonic()
            logger.info(
                "generate timing account=%s model=%s prepare=%.0fms model_pick=%.0fms "
                "thinking_pick=%.0fms send_capture=%.0fms answer=%.0fms total=%.0fms",
                account.account_id, request.model,
                (t_prepare - t_start) * 1000,
                (t_model - t_prepare) * 1000,
                (t_thinking - t_model) * 1000,
                (t_capture - t_thinking) * 1000,
                (t_answer - t_capture) * 1000,
                (t_answer - t_start) * 1000,
            )
            account.last_activity = time.monotonic()
            requested_cid = self._conversation_cid(str(request.conversation_id or ""))
            page_cid = self._conversation_cid(page.url)
            if requested_cid and page_cid != requested_cid:
                # Gemini forked the turn into another chat (usually because the
                # requested history had not rendered when we typed). Returning
                # that answer would silently drop the previous context, so fail
                # closed: the gateway resends the full history as a new chat.
                raise RuntimeError(
                    "Gemini left the requested conversation while answering "
                    f"(requested={requested_cid}, landed={page_cid or page.url})"
                )
            conversation_key = str(request.conversation_id or "").strip()
            browser_conversation_id = ""
            if page_cid:
                browser_conversation_id = f"c_browser_{page_cid}"
            self._remember_conversation(
                account, conversation_key, page_cid, page.url,
            )
            model_active_after = ""
            try:
                opener = self._mode_picker(page)
                if await opener.count():
                    model_active_after = (await opener.get_attribute("aria-label")) or ""
            except PlaywrightError:
                pass
            logger.info(
                "model after answer: requested=%s active=%r selected=%s",
                request.model, model_active_after, model_selected,
            )
            result = captures[-1].public()
            result["text"] = text
            result["model_requested"] = request.model
            result["model_selected"] = model_selected
            # `model_active_after` is the picker label after the turn; Gemini
            # resets it to Auto once the request is sent, so it is not a
            # reliable description of the model that answered. Keep the value
            # verified by `_select_model` and expose the post-turn label only
            # as a separate diagnostic field.
            result["model_active"] = model_active
            result["model_label_after"] = model_active_after
            result["thinking_level_selected"] = thinking_selected
            result["conversation_id"] = browser_conversation_id or conversation_key
            result["conversation_url"] = page.url
            result["thinking_level"] = request.thinking_level
        yield {"type": "final", **result}

    async def generate(self, account: AccountBrowser, request: GenerateRequest) -> dict[str, Any]:
        """Non-stream wrapper around :meth:`generate_events`."""
        final: dict[str, Any] | None = None
        async for event in self.generate_events(account, request):
            if event.get("type") == "final":
                final = {key: value for key, value in event.items() if key != "type"}
        if final is None:
            raise RuntimeError("Gemini generation ended without a final result")
        return final

    async def captures(self, account_id: str, after: int = 0) -> list[dict[str, Any]]:
        account = self._accounts.get(str(account_id))
        if account is None:
            raise KeyError(account_id)
        return [c.public() for c in account.captures if c.sequence > after]

    async def _close_context(self, account: AccountBrowser) -> None:
        context = account.context
        account.context = None
        account.page = None
        account.page_failure = ""
        account.identity_verified = False
        account.page_email = ""
        account.current_conversation_key = ""
        account.unused_home = False
        account.state = "stopped"
        if context is not None:
            try:
                # Starlette cancels the stream on disconnect. Shield only this
                # bounded cleanup, never the render itself or lock acquisition.
                with CancelScope(shield=True):
                    await asyncio.wait_for(context.close(), timeout=5.0)
            except Exception:
                logger.exception("failed closing browser context %s", account.account_id)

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
        for session in list(self._login_sessions.values()):
            await self._cleanup_login_session(
                session, discard=True, state="stopped", error="browser worker stopped",
            )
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
    reaper = asyncio.create_task(_reaper_loop())
    try:
        yield
    finally:
        reaper.cancel()
        try:
            await reaper
        except asyncio.CancelledError:
            pass
        await worker.stop()


async def _reaper_loop() -> None:
    while True:
        await asyncio.sleep(60)
        try:
            await worker.reap_idle()
        except Exception:
            logger.exception("idle browser reaper failed")


app = FastAPI(title="Gemini2API browser worker", version="1.0", lifespan=lifespan)


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, exc: RequestValidationError) -> JSONResponse:
    # FastAPI's default detail includes `input`, sometimes the entire request.
    # Return only the metadata needed to classify a rejected request.
    details = []
    for error in exc.errors():
        item = {"loc": error["loc"], "type": error["type"]}
        limit = (error.get("ctx") or {}).get("max_length")
        if isinstance(limit, int):
            item["ctx"] = {"max_length": limit}
        details.append(item)
    return JSONResponse(status_code=422, content={"detail": details})


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": worker._pw is not None, "accounts": len(worker._accounts)}


@app.get("/accounts", dependencies=[Depends(require_key)])
async def list_accounts() -> list[dict[str, Any]]:
    return [account.snapshot() for account in worker._accounts.values()]


@app.get("/accounts/{account_id}/snapshot", dependencies=[Depends(require_key)])
async def account_snapshot(account_id: str) -> dict[str, Any]:
    """Read-only DOM diagnostic for one open account (no prompt content)."""
    account = worker._accounts.get(str(account_id))
    if account is None or account.page is None:
        raise HTTPException(status_code=404, detail="account page is not open")
    page = account.page
    try:
        return await page.evaluate("""(selectors) => {
          const visible = (node) => {
            if (!node || !node.isConnected) return false;
            const style = window.getComputedStyle(node);
            if (style.display === 'none' || style.visibility === 'hidden') return false;
            const rect = node.getBoundingClientRect();
            return rect.width > 0 || rect.height > 0;
          };
          const selectors_info = selectors.map((selector) => {
            let nodes = [];
            try {
              nodes = [...document.querySelectorAll(selector)].filter(visible);
            } catch (e) {
              return { selector, count: -1, lastTextLength: 0 };
            }
            const node = nodes.length ? nodes[nodes.length - 1] : null;
            const text = node ? ((node.innerText || '').trim() || (node.textContent || '').trim()) : '';
            return { selector, count: nodes.length, lastTextLength: text.length };
          });
          return {
            url: location.href,
            title: document.title,
            selectors: selectors_info,
            hasComposer: !!document.querySelector("[contenteditable='true']:not([style*='display: none'])"),
            bodySample: (document.body.innerText || '').slice(0, 500),
            buttons: [...document.querySelectorAll('button')]
              .map((b) => b.getAttribute('aria-label') || (b.innerText || '').trim())
              .filter(Boolean)
              .slice(0, 80),
            temporaryNodes: [...document.querySelectorAll('*')]
              .filter((n) => {
                const label = (n.getAttribute && (n.getAttribute('aria-label') || '')) || '';
                const text = (n.childElementCount === 0 && (n.textContent || '')) || '';
                return /temporary|临时/i.test(label + ' ' + text);
              })
              .slice(0, 20)
              .map((n) => ({
                tag: n.tagName,
                aria: n.getAttribute('aria-label') || '',
                cls: (n.className && String(n.className).slice(0, 80)) || '',
                text: (n.textContent || '').trim().slice(0, 80),
              })),
            storageKeys: Object.keys(localStorage).filter((k) => /temp|ghost|incognito/i.test(k)),
            composerText: (() => {
              const el = document.querySelector("[contenteditable='true'], textarea");
              return el ? ((el.innerText || el.value || '') + '').trim().slice(0, 200) : '';
            })(),
            sendButtons: [...document.querySelectorAll('button')]
              .filter((b) => /send|发送/i.test((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')))
              .map((b) => ({
                aria: b.getAttribute('aria-label') || '',
                text: (b.innerText || '').trim().slice(0, 30),
                disabled: !!b.disabled,
                visible: !!(b.getBoundingClientRect().width || b.getBoundingClientRect().height),
              })),
          };
        }""", list(MODEL_TEXT_SELECTORS))
    except PlaywrightError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/accounts/{account_id}/mode", dependencies=[Depends(require_key)])
async def account_mode(account_id: str) -> dict[str, Any]:
    """Read the checked model / thinking entries from the mode picker."""
    account = worker._accounts.get(str(account_id))
    if account is None or account.page is None:
        raise HTTPException(status_code=404, detail="account page is not open")
    page = account.page
    async with account.lock:
        opener = worker._mode_picker(page)
        try:
            if await opener.count() == 0:
                raise HTTPException(status_code=409, detail="mode picker not found")
            label = (await opener.get_attribute("aria-label")) or ""
            if await worker._open_mode_picker(page) is None:
                raise HTTPException(status_code=409, detail="mode picker did not open")
            items = await page.evaluate("""() => [...document.querySelectorAll("[role='menuitemradio']")]
              .map((n) => ({
                text: (n.innerText || '').trim(),
                aria: n.getAttribute('aria-label') || '',
                checked: n.getAttribute('aria-checked'),
                disabled: n.getAttribute('aria-disabled'),
              }))""")
            thinking = ""
            try:
                if await worker._click_menu_item(page, "Thinking level", "menuitem"):
                    await asyncio.sleep(0.35)
                    thinking = await page.evaluate("""() => {
                      const items = [...document.querySelectorAll("[role='menuitemradio']")];
                      const checked = items.find((n) =>
                        n.getAttribute('aria-checked') === 'true' &&
                        /^(Low|Medium|High)\\b/i.test((n.innerText || '').trim()));
                      return checked ? (checked.innerText || '').trim() : '';
                    }""")
            except PlaywrightError:
                pass
            try:
                await page.keyboard.press("Escape")
            except PlaywrightError:
                pass
            return {"label": label, "items": items, "thinking": thinking}
        except PlaywrightError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc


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
async def generate_account(account_id: str, request: GenerateRequest, http_request: Request) -> dict[str, Any]:
    account = worker._accounts.get(str(account_id))
    if account is None:
        raise HTTPException(status_code=404, detail="account is not open")

    async def disconnected() -> None:
        # FastAPI has already consumed the validated body. For a non-stream
        # handler the ASGI server won't cancel generation on disconnect.
        while (await http_request.receive())["type"] != "http.disconnect":
            continue

    generation = asyncio.create_task(worker.generate(account, request))
    watcher = asyncio.create_task(disconnected())
    try:
        done, _ = await asyncio.wait(
            (generation, watcher), return_when=asyncio.FIRST_COMPLETED,
            timeout=request.timeout_ms / 1000,
        )
        if generation in done:
            return generation.result()
        if watcher in done:
            watcher.result()
            raise HTTPException(status_code=499, detail="browser generation client disconnected")
        raise asyncio.TimeoutError
    except HTTPException:
        raise
    except PickerUnavailable as exc:
        raise HTTPException(status_code=422, detail={"code": exc.code}) from None
    except BrowserNotReady:
        raise HTTPException(status_code=504, detail={"code": "browser_not_ready"}) from None
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="browser generation timed out")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    finally:
        # Only the task that owns the account lock may reset that context.
        for task in (generation, watcher):
            if not task.done():
                task.cancel()
        await asyncio.gather(generation, watcher, return_exceptions=True)


class _GenerationStream(StreamingResponse):
    async def stream_response(self, send) -> None:
        # A failed ASGI send interrupts Starlette *outside* the generator.
        # Close it now so its account lock doesn't linger until GC.
        async with aclosing(self.body_iterator):
            await super().stream_response(send)


@app.post("/accounts/{account_id}/generate_stream", dependencies=[Depends(require_key)])
async def generate_account_stream(account_id: str, request: GenerateRequest):
    account = worker._accounts.get(str(account_id))
    if account is None:
        raise HTTPException(status_code=404, detail="account is not open")

    async def events():
        deadline = asyncio.get_running_loop().time() + request.timeout_ms / 1000
        try:
            async with aclosing(worker.generate_events(account, request)) as stream:
                while True:
                    async with asyncio.timeout_at(deadline):
                        event = await anext(stream, None)
                    if event is None:
                        break
                    yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        except asyncio.CancelledError:
            raise
        except PickerUnavailable as exc:
            payload = {"type": "error", "status_code": 422, "code": exc.code}
            yield f"data: {json.dumps(payload)}\n\n"
        except BrowserNotReady:
            payload = {"type": "error", "status_code": 504, "code": "browser_not_ready"}
            yield f"data: {json.dumps(payload)}\n\n"
        except TimeoutError:
            payload = {"type": "error", "status_code": 504, "error": "browser generation timed out"}
            yield f"data: {json.dumps(payload)}\n\n"
        except Exception as exc:
            logger.exception("streaming generate failed for %s", account_id)
            payload = {"type": "error", "error": str(exc)}
            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return _GenerationStream(
        events(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/accounts/{account_id}/captures", dependencies=[Depends(require_key)])
async def get_captures(account_id: str, after: int = Query(default=0, ge=0)) -> list[dict[str, Any]]:
    try:
        return await worker.captures(account_id, after)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="account is not open") from exc


@app.post("/accounts/{account_id}/close", dependencies=[Depends(require_key)])
async def close_account(account_id: str) -> dict[str, bool]:
    return {"closed": await worker.close(account_id)}


@app.post("/accounts/{account_id}/discard", dependencies=[Depends(require_key)])
async def discard_account(account_id: str) -> dict[str, bool]:
    await worker.discard_account(account_id)
    return {"discarded": True}


@app.post("/login-sessions", dependencies=[Depends(require_key)])
async def create_login_session(request: LoginSessionRequest) -> dict[str, Any]:
    try:
        return await worker.create_login_session(request)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/login-sessions/{session_id}", dependencies=[Depends(require_key)])
async def get_login_session(session_id: str) -> dict[str, Any]:
    session = worker.get_login_session(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="login session not found")
    return session.snapshot()


@app.post("/login-sessions/{session_id}/complete", dependencies=[Depends(require_key)])
async def complete_login_session(session_id: str) -> dict[str, Any]:
    try:
        return await worker.complete_login_session(session_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="login session not found") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.delete("/login-sessions/{session_id}", dependencies=[Depends(require_key)])
async def cancel_login_session(session_id: str) -> dict[str, bool]:
    if not await worker.cancel_login_session(session_id):
        raise HTTPException(status_code=404, detail="login session not found")
    return {"cancelled": True}


@app.websocket("/login-sessions/{session_id}/vnc/ws")
async def login_vnc_websocket(session_id: str, websocket: WebSocket) -> None:
    """Relay noVNC's WebSocket frames to the session's local x11vnc RFB port."""
    session = worker.get_login_session(session_id)
    if session is None or not session.rfb_port:
        await websocket.close(code=4404)
        return
    requested = [p.strip() for p in
                 (websocket.headers.get("sec-websocket-protocol") or "").split(",")
                 if p.strip()]
    subprotocol = "binary" if "binary" in requested else (requested[0] if requested else None)
    await websocket.accept(subprotocol=subprotocol)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", session.rfb_port)
    except Exception as exc:
        logger.warning("login VNC upstream connection failed for %s port=%s: %s",
                       session_id, session.rfb_port, exc)
        await websocket.close(code=1011)
        return

    async def websocket_to_vnc() -> None:
        try:
            while True:
                message = await websocket.receive()
                if message["type"] == "websocket.disconnect":
                    break
                data = message.get("bytes")
                if data is None and message.get("text") is not None:
                    data = message["text"].encode("latin-1")
                if data:
                    writer.write(data)
                    await writer.drain()
        except (WebSocketDisconnect, RuntimeError):
            pass

    async def vnc_to_websocket() -> None:
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                await websocket.send_bytes(data)
        except (WebSocketDisconnect, RuntimeError):
            pass

    tasks = [asyncio.create_task(websocket_to_vnc()),
             asyncio.create_task(vnc_to_websocket())]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in (*done, *pending):
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        try:
            await websocket.close()
        except Exception:
            pass


if NOVNC_DIR.is_dir():
    app.mount("/novnc", StaticFiles(directory=str(NOVNC_DIR)), name="novnc")
else:
    logger.warning("noVNC assets not found at %s; interactive login viewer is unavailable", NOVNC_DIR)
