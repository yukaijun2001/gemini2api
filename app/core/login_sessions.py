"""In-memory registry for interactive Gemini login sessions.

The browser itself lives in the dedicated worker container; this module only
maps a short-lived bearer token (the session id) to the reserved account id so
the panel's iframe can reach the noVNC proxy without exposing the admin key.
"""
from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field


@dataclass
class LoginSession:
    session_id: str
    account_id: str
    proxy: str = ""
    state: str = "starting"
    email: str = ""
    expires_at: float = 0.0
    created_at: float = field(default_factory=time.time)


class LoginSessionStore:
    def __init__(self) -> None:
        self._sessions: dict[str, LoginSession] = {}

    def purge(self) -> None:
        now = time.time()
        for session_id, session in list(self._sessions.items()):
            if session.expires_at and session.expires_at <= now:
                self._sessions.pop(session_id, None)

    def create(self, *, account_id: str, proxy: str, expires_at: float,
               session_id: str | None = None) -> LoginSession:
        self.purge()
        token = session_id or secrets.token_urlsafe(24)
        session = LoginSession(
            session_id=token,
            account_id=account_id,
            proxy=proxy,
            expires_at=expires_at,
        )
        self._sessions[token] = session
        return session

    def get(self, session_id: str) -> LoginSession | None:
        self.purge()
        return self._sessions.get(str(session_id))

    def pop(self, session_id: str) -> LoginSession | None:
        self.purge()
        return self._sessions.pop(str(session_id), None)

    def all(self) -> list[LoginSession]:
        self.purge()
        return list(self._sessions.values())


login_sessions = LoginSessionStore()
