"""HTTP client for the optional per-account Chromium worker.

The worker is deliberately a separate process/container.  The API service
only sends account bootstrap cookies and the user prompt; Chromium performs
the actual Gemini page interaction and therefore produces the same BG3
attestation and ``processSession`` request as the web UI.
"""
from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from typing import Any
from urllib.parse import quote

import httpx

from app.core.stream import pending_chat_admission

# Browser worker is a separate Docker build. Keep this in sync with GenerateRequest.
MAX_WORKER_PROMPT_CHARS = 200_000
# The wire limit is not the editor limit. The deployed web editor retained
# only 32,000 of 176,909 characters. Budget the rendered input separately.
BROWSER_EDITOR_CHAR_BUDGET = 32_000


def editor_limit_error(prompt: str) -> str | None:
    if len(prompt) <= BROWSER_EDITOR_CHAR_BUDGET:
        return None
    return (f"prompt too long after combining messages and tools: {len(prompt)} characters "
            f"(browser editor budget {BROWSER_EDITOR_CHAR_BUDGET}; transport maximum {MAX_WORKER_PROMPT_CHARS}); "
            "compact earlier messages or reduce the current instructions and tool definitions")


def safe_admission_code(status: int, code: Any) -> str | None:
    """Only these explicit status/code pairs prove no user input was sent."""
    if status == 422 and _selection_message(code):
        return code
    if status == 504 and code == 'browser_not_ready':
        return 'browser_not_ready'
    return None


class BrowserWorkerError(RuntimeError):
    """Worker could not open an account or complete a browser generation."""

    status_code = 502

    def __init__(self, message: str, *, status_code: int | None = None, code: str | None = None):
        if status_code is None:
            # Older callers passed the HTTP status only as a fixed prefix.
            match = re.match(r"browser-worker HTTP (\d{3})\b", message)
            if match:
                status_code = int(match.group(1))
        else:
            message = f"browser-worker HTTP {status_code}: {message}"
        self.status_code = status_code or 502
        self.admission_code = safe_admission_code(self.status_code, code)
        self.selection_code = self.admission_code if self.status_code == 422 else None
        if self.status_code == 504:
            # Unlike a generic timeout, this signal comes from the preparation
            # stage itself. Never infer it from arbitrary error text.
            message = ('browser-worker HTTP 504: browser_not_ready: 网页尚未就绪，未发送消息，请稍后再试。'
                       if self.admission_code else 'browser-worker HTTP 504: worker request timed out')
        super().__init__(message)

    @property
    def is_page_failure(self) -> bool:
        # A validation response may quote the caller's prompt. Only worker
        # runtime failures can tell us that the page itself was unusable.
        if not 500 <= self.status_code < 600:
            return False
        message = str(self).casefold()
        return any(marker in message for marker in (
            "page crashed", "page has crashed", "browser page closed",
            "target page, context or browser has been closed",
            "browser page is not available", "gemini composer input mismatch",
        ))


@asynccontextmanager
async def _transport(timeout: float | httpx.Timeout) -> AsyncIterator[httpx.AsyncClient]:
    # Cover both establishing the connection and reading the streaming body.
    # Transport exceptions may include a URL or request details.
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
            yield client
    except (httpx.TimeoutException, TimeoutError):
        raise BrowserWorkerError("worker request timed out", status_code=504) from None
    except (httpx.HTTPError, httpx.InvalidURL):
        raise BrowserWorkerError("browser-worker transport error") from None


def _selection_message(code: Any) -> str | None:
    # Only report fixed worker codes, never the page label or submitted value.
    if code == "model_unavailable":
        return "model_unavailable: 当前页面所选模型不可用，未发送消息。"
    if code == "thinking_level_unavailable":
        return "thinking_level_unavailable: 当前页面所选思考等级不可用，未发送消息。"
    return None


def _validation_message(detail: Any) -> str:
    # Old workers echo the entire input in a validation error. Do not put it
    # in an exception, a retry decision, a log line, or a public response.
    if isinstance(detail, dict) and (message := _selection_message(detail.get("code"))):
        return message
    for err in detail if isinstance(detail, list) else ():
        if not isinstance(err, dict) or err.get("loc") != ["body", "prompt"]:
            continue
        if err.get("type") == "string_too_long":
            ctx = err.get("ctx")
            limit = ctx.get("max_length") if isinstance(ctx, dict) else None
            size = f" (maximum {limit} characters)" if isinstance(limit, int) else ""
            return f"prompt too long{size}; reduce the message history or tool definitions"
        return "prompt must be a non-empty string"
    return "invalid worker request; check the input parameters"


class BrowserWorkerClient:
    def __init__(self, base_url: str, api_key: str = "", timeout: float = 120.0):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = float(timeout)

    def _headers(self) -> dict[str, str]:
        return {"X-Browser-Worker-Key": self.api_key} if self.api_key else {}

    @staticmethod
    def _raise(response: httpx.Response) -> None:
        if response.is_success:
            return
        try:
            data = response.json()
        except ValueError:
            data = None
        detail = data.get("detail") if isinstance(data, dict) else None
        code = detail.get('code') if isinstance(detail, dict) else None
        if response.status_code == 504:
            raise BrowserWorkerError("worker request timed out", status_code=504, code=code)
        if response.status_code == 422:
            message = _validation_message(detail)
        elif response.status_code == 413:
            message = "request body too large; reduce the message history or tool definitions"
        elif isinstance(detail, dict) and 'code' in detail:
            # Unknown structured errors aren't legacy plaintext diagnostics;
            # their fields must not trigger renderer/identity heuristics.
            message = "browser-worker request failed"
        else:
            message = str(detail if detail is not None else response.text)[:500]
        raise BrowserWorkerError(message, status_code=response.status_code, code=code)

    async def _post(self, path: str, payload: dict[str, Any], timeout: float | None = None) -> dict[str, Any]:
        async with _transport(timeout or self.timeout) as client:
            response = await client.post(self.base_url + path, json=payload, headers=self._headers())
        self._raise(response)
        result = response.json()
        return result if isinstance(result, dict) else {"value": result}

    async def _get(self, path: str, timeout: float | None = None) -> dict[str, Any]:
        async with _transport(timeout or self.timeout) as client:
            response = await client.get(self.base_url + path, headers=self._headers())
        self._raise(response)
        result = response.json()
        return result if isinstance(result, dict) else {"value": result}

    async def _delete(self, path: str, timeout: float | None = None) -> dict[str, Any]:
        async with _transport(timeout or self.timeout) as client:
            response = await client.delete(self.base_url + path, headers=self._headers())
        self._raise(response)
        result = response.json()
        return result if isinstance(result, dict) else {"value": result}

    async def open_account(self, account_id: str, *, psid: str, psidts: str,
                           proxy: str = "", cookies: dict[str, str] | None = None,
                           auth_user: int = 0, expected_email: str = "") -> dict[str, Any]:
        path = f"/accounts/{quote(str(account_id), safe='')}/open"
        # Opening is the cold path: launch Chromium, apply cookies through a
        # possibly slow proxy and wait for Gemini to expose the signed-in email.
        # Give it a floor well above the normal request budget so a first import
        # on a fresh Docker host is not reported as a 503.
        return await self._post(path, {
            "psid": psid, "psidts": psidts, "proxy": proxy,
            "cookies": cookies or {}, "auth_user": auth_user,
            "expected_email": expected_email,
        }, timeout=max(self.timeout, 180.0))

    async def navigate(self, account_id: str) -> dict[str, Any]:
        path = f"/accounts/{quote(str(account_id), safe='')}/navigate"
        return await self._post(path, {})

    async def generate(self, account_id: str, prompt: str, timeout_ms: int, *,
                       model: str = "", conversation_id: str = "",
                       thinking_level: str = "") -> dict[str, Any]:
        # Buffered Chat still needs the admission signal before its first
        # keepalive. Use ONE worker call; only the final result reaches the
        # tool parser, never the unparsed JSON deltas.
        ready = pending_chat_admission()
        if ready is not None:
            events = self.generate_stream(account_id, prompt, timeout_ms, model=model,
                                          conversation_id=conversation_id, thinking_level=thinking_level)
            async with aclosing(events):
                async for event in events:
                    if event.get('type') == 'ready':
                        ready.set()
                    elif event.get('type') == 'final':
                        return event
            raise BrowserWorkerError('browser stream ended without a final result')
        path = f"/accounts/{quote(str(account_id), safe='')}/generate"
        return await self._post(path, {
            "prompt": prompt, "timeout_ms": timeout_ms, "model": model,
            "conversation_id": conversation_id, "thinking_level": thinking_level,
        },
                                timeout=max(self.timeout, timeout_ms / 1000 + 15))

    async def generate_stream(self, account_id: str, prompt: str, timeout_ms: int, *,
                              model: str = "", conversation_id: str = "",
                              thinking_level: str = "") -> AsyncIterator[dict[str, Any]]:
        """Consume the worker's SSE stream (start / delta / ping / final)."""
        path = f"/accounts/{quote(str(account_id), safe='')}/generate_stream"
        payload = {
            "prompt": prompt, "timeout_ms": timeout_ms, "model": model,
            "conversation_id": conversation_id, "thinking_level": thinking_level,
        }
        timeout = httpx.Timeout(
            connect=30.0,
            read=max(300.0, timeout_ms / 1000 + 60.0),
            write=30.0,
            pool=30.0,
        )
        async with _transport(timeout) as client:
            async with client.stream(
                "POST", self.base_url + path, json=payload, headers=self._headers(),
            ) as response:
                if not response.is_success:
                    await response.aread()
                    self._raise(response)
                async for line in response.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw:
                        continue
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if event.get("type") == "error":
                        status = event.get("status_code")
                        if isinstance(status, str) and re.fullmatch(r"[45]\d{2}", status):
                            status = int(status)
                        if type(status) is int and status == 504:
                            raise BrowserWorkerError("worker request timed out", status_code=504, code=event.get('code'))
                        if isinstance(status, int) and 400 <= status < 500:
                            message = _selection_message(event.get("code")) if status == 422 else None
                            raise BrowserWorkerError(message or "worker request rejected", status_code=status,
                                                     code=event.get('code'))
                        if 'code' in event:
                            raise BrowserWorkerError("browser-worker request failed")
                        raise BrowserWorkerError(
                            str(event.get("error") or "browser stream error")
                        )
                    yield event

    async def close_account(self, account_id: str) -> None:
        path = f"/accounts/{quote(str(account_id), safe='')}/close"
        await self._post(path, {})

    async def discard_account(self, account_id: str) -> None:
        path = f"/accounts/{quote(str(account_id), safe='')}/discard"
        await self._post(path, {})

    async def create_login_session(self, account_id: str, *, proxy: str = "",
                                   locale: str = "en-US", timezone_id: str = "UTC",
                                   email: str = "", password: str = "",
                                   totp_secret: str = "") -> dict[str, Any]:
        return await self._post("/login-sessions", {
            "account_id": account_id,
            "proxy": proxy,
            "locale": locale,
            "timezone_id": timezone_id,
            "email": email,
            "password": password,
            "totp_secret": totp_secret,
        }, timeout=max(self.timeout, 180.0))

    async def get_login_session(self, session_id: str) -> dict[str, Any]:
        return await self._get(f"/login-sessions/{quote(str(session_id), safe='')}", timeout=15.0)

    async def complete_login_session(self, session_id: str) -> dict[str, Any]:
        return await self._post(
            f"/login-sessions/{quote(str(session_id), safe='')}/complete", {},
            timeout=max(self.timeout, 120.0),
        )

    async def cancel_login_session(self, session_id: str) -> None:
        await self._delete(f"/login-sessions/{quote(str(session_id), safe='')}", timeout=30.0)
