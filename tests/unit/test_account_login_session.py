"""Interactive browser-login import flow (admin session + worker hand-off)."""
import json
import time
from pathlib import Path

import pytest
from starlette.websockets import WebSocketDisconnect

from app.core import account_pool as ap
from app.core.account_pool import AccountPool, AccountStatus
from app.core.login_sessions import login_sessions

AUTH = {"Authorization": "Bearer sk-test-key"}


class _CookieJar:
    def get_all(self):
        return {"__Secure-1PSID": "NEWPSID", "__Secure-1PSIDTS": "NEWTS"}


class _Client:
    def __init__(self, email="new@example.test"):
        self.email = email
        self.account_tier = "ultra"
        self.is_healthy = True
        self._psid = "NEWPSID"
        self._psidts = "NEWTS"
        self._auth_user = 2
        self._cookie_jar = _CookieJar()
        self.keepalive_mode = ""

    async def shutdown(self):
        return None

    def set_keepalive_mode(self, mode):
        self.keepalive_mode = mode
        return True

    def sync_persisted_config(self, psid, psidts):
        return None


class _Worker:
    def __init__(self):
        self.created = None
        self.cancelled = None
        self.discarded = []
        self.cookies = [
            {"name": "__Secure-1PSID", "value": "NEWPSID", "domain": ".google.com",
             "hostOnly": False, "path": "/", "secure": True, "httpOnly": True},
            {"name": "__Secure-1PSIDTS", "value": "NEWTS", "domain": ".google.com",
             "hostOnly": False, "path": "/", "secure": True, "httpOnly": True},
            {"name": "OSID", "value": "OSIDVALUE", "domain": "gemini.google.com",
             "hostOnly": True, "path": "/", "secure": True, "httpOnly": True},
        ]

    async def create_login_session(self, account_id, *, proxy="", locale="en-US", timezone_id="UTC"):
        self.created = (account_id, proxy)
        return {
            "session_id": "sess-1",
            "account_id": account_id,
            "expires_at": time.time() + 900,
        }

    async def get_login_session(self, session_id):
        return {
            "session_id": session_id,
            "state": "logged_in",
            "email": "new@example.test",
            "auth_user": 2,
            "expires_at": time.time() + 900,
        }

    async def complete_login_session(self, session_id):
        return {
            "email": "new@example.test",
            "auth_user": 2,
            "cookies": self.cookies,
            "proxy": "http://127.0.0.1:8080",
        }

    async def cancel_login_session(self, session_id):
        self.cancelled = session_id
        return True

    async def discard_account(self, account_id):
        self.discarded.append(account_id)

    async def open_account(self, account_id, **kwargs):
        return {
            "identity_verified": True,
            "page_email": "new@example.test",
            "state": "ready",
        }

    async def close_account(self, account_id):
        return None


@pytest.fixture
def login_pool(monkeypatch, tmp_path):
    pool = ap.account_pool
    monkeypatch.setattr(ap.settings, "accounts_file", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(pool, "_accounts", [])
    monkeypatch.setattr(pool, "_next_id_seq", 0)
    monkeypatch.setattr(pool, "_adding", {})
    worker = _Worker()
    monkeypatch.setattr(pool, "_browser_worker", worker)

    async def init_account(self, account, cookies=None):
        account.client = _Client()
        account.client._expected_email = account.label
        account.client._strict_auth_user = bool(account.auth_user_confirmed)
        account.status = AccountStatus.ACTIVE

    monkeypatch.setattr(AccountPool, "_init_account_client", init_account)
    for session in list(login_sessions.all()):
        login_sessions.pop(session.session_id)
    return pool, worker


def test_create_status_and_complete_imports_the_logged_in_account(gem_client, login_pool):
    pool, worker = login_pool

    created = gem_client.post(
        "/admin/accounts/login-session",
        json={"proxy": "127.0.0.1:8080"}, headers=AUTH,
    )
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["session_id"] == "sess-1"
    assert body["account_id"] == "account-0"
    assert body["viewer_url"] == (
        "/admin/accounts/login-session/sess-1/vnc/vnc.html"
        "?autoconnect=true&resize=scale"
        "&path=/admin/accounts/login-session/sess-1/vnc/ws"
    )
    assert worker.created == ("account-0", "http://127.0.0.1:8080")

    status = gem_client.get("/admin/accounts/login-session/sess-1", headers=AUTH)
    assert status.status_code == 200, status.text
    assert status.json()["state"] == "logged_in"
    assert status.json()["email"] == "new@example.test"

    completed = gem_client.post("/admin/accounts/login-session/sess-1/complete", headers=AUTH)
    assert completed.status_code == 200, completed.text
    account = completed.json()["account"]
    assert account["id"] == "account-0"
    assert account["email"] == "new@example.test"
    assert account["tier"] == "ultra"
    assert pool.accounts[0].id == "account-0"
    assert pool.accounts[0].label == "new@example.test"
    assert login_sessions.get("sess-1") is None
    persisted = json.loads(Path(ap.settings.accounts_file).read_text(encoding="utf-8"))
    assert persisted["accounts"][0]["id"] == "account-0"


def test_cancel_removes_the_session_and_calls_the_worker(gem_client, login_pool):
    _, worker = login_pool
    created = gem_client.post("/admin/accounts/login-session", json={}, headers=AUTH)
    assert created.status_code == 200, created.text

    cancelled = gem_client.delete("/admin/accounts/login-session/sess-1", headers=AUTH)
    assert cancelled.status_code == 200, cancelled.text
    assert worker.cancelled == "sess-1"
    assert login_sessions.get("sess-1") is None


def test_vnc_proxy_is_gated_by_the_session_token_not_the_admin_key(gem_client):
    response = gem_client.get("/admin/accounts/login-session/missing/vnc/vnc.html")
    assert response.status_code == 404


def test_vnc_websocket_is_not_blocked_by_the_admin_dependency(gem_client):
    with pytest.raises(WebSocketDisconnect):
        with gem_client.websocket_connect("/admin/accounts/login-session/missing/vnc/ws") as ws:
            ws.receive_text()
