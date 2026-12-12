"""Per-account browser session registry.

This is the lifecycle boundary for the browser-backed Gemini transport.  The
actual browser adapter is injected later; keeping it here makes account
isolation, profile persistence and request serialization explicit today.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class BrowserAccountSession:
    account_id: str
    profile_dir: Path
    proxy: str = ""
    fingerprint: dict[str, Any] = field(default_factory=dict)
    browser: Any = field(default=None, repr=False)
    context: Any = field(default=None, repr=False)
    page: Any = field(default=None, repr=False)
    conversation_id: str | None = None
    state: str = "stopped"
    last_activity: float = 0.0
    request_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    def __post_init__(self) -> None:
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.last_activity = time.monotonic()

    async def acquire(self):
        """Serialize requests for one account and update activity timestamp."""
        return self.request_lock

    def touch(self) -> None:
        self.last_activity = time.monotonic()


class BrowserAccountSessionManager:
    """Owns one persistent profile and lock per imported account."""

    def __init__(self, root: str | Path = "data/browser-profiles") -> None:
        self.root = Path(root)
        self._sessions: dict[str, BrowserAccountSession] = {}
        self._lock = asyncio.Lock()

    def _profile(self, account_id: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in str(account_id))
        return self.root / (safe or "account")

    def _load_fingerprint(self, profile: Path) -> dict[str, Any]:
        path = profile / "fingerprint.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            data = {"seed": secrets.token_hex(16)}
            try:
                path.write_text(json.dumps(data), encoding="utf-8")
            except OSError:
                logger.warning("Unable to persist browser fingerprint at %s", path)
            return data

    async def get_or_create(self, account_id: str, proxy: str = "") -> BrowserAccountSession:
        async with self._lock:
            session = self._sessions.get(str(account_id))
            if session is None:
                profile = self._profile(str(account_id))
                session = BrowserAccountSession(
                    account_id=str(account_id), profile_dir=profile,
                    proxy=proxy, fingerprint=self._load_fingerprint(profile),
                    state="ready",
                )
                self._sessions[str(account_id)] = session
            elif proxy and session.proxy != proxy:
                session.proxy = proxy
            return session

    def get(self, account_id: str) -> BrowserAccountSession | None:
        return self._sessions.get(str(account_id))

    async def close(self, account_id: str) -> None:
        async with self._lock:
            session = self._sessions.pop(str(account_id), None)
        if not session:
            return
        session.state = "stopped"
        for obj in (session.page, session.context, session.browser):
            close = getattr(obj, "close", None)
            if close:
                result = close()
                if asyncio.iscoroutine(result):
                    await result

    async def close_all(self) -> None:
        for account_id in list(self._sessions):
            await self.close(account_id)

    def snapshot(self) -> list[dict[str, Any]]:
        return [{"account_id": s.account_id, "profile_dir": str(s.profile_dir),
                 "proxy": s.proxy, "state": s.state,
                 "last_activity": s.last_activity} for s in self._sessions.values()]
