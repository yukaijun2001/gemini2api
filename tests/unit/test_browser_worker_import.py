"""Import-time browser-worker startup and identity verification regressions."""
import asyncio
import json

import pytest

from app.core import account_pool as ap
from app.core.account_pool import Account, AccountPool, AccountStatus, BrowserSessionVerificationError


class _CookieJar:
    def get_all(self):
        return {"__Secure-1PSID": "PSID", "__Secure-1PSIDTS": "PSIDTS", "OSID": "OSID"}


class _Client:
    def __init__(self, email="browser@example.test"):
        self.email = email
        self.is_healthy = True
        self._psid = "PSID"
        self._psidts = "PSIDTS"
        self._auth_user = 2
        self._cookie_jar = _CookieJar()
        self.shutdown_called = False

    async def shutdown(self):
        self.shutdown_called = True


class _BrowserWorker:
    def __init__(self, *, response=None, error=None):
        self.calls = []
        self.closed = []
        self.response = response or {
            "identity_verified": True,
            "page_email": "browser@example.test",
            "state": "ready",
            "page_url": "https://gemini.google.com/u/2/app",
        }
        self.error = error
        self.generated = None

    async def open_account(self, account_id, **kwargs):
        self.calls.append((account_id, kwargs))
        if self.error:
            raise self.error
        return self.response

    async def close_account(self, account_id):
        self.closed.append(account_id)

    async def generate(self, account_id, prompt, timeout_ms, **kwargs):
        self.generated = (account_id, prompt, kwargs)
        return {
            "text": "我当前的模型是 Gemini 4 Neon。",
            "conversation_id": "cid-1",
            "model_selected": True,
            "thinking_level_selected": True,
        }


@pytest.fixture
def api_import(monkeypatch, tmp_path):
    pool = ap.account_pool
    monkeypatch.setattr(ap.settings, "accounts_file", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(pool, "_accounts", [])
    monkeypatch.setattr(pool, "_next_id_seq", 0)
    monkeypatch.setattr(pool, "_adding", {})
    worker = _BrowserWorker()
    monkeypatch.setattr(pool, "_browser_worker", worker)

    async def init_account(self, account, cookies=None):
        account.client = _Client(email=account.label or "browser@example.test")
        account.client._expected_email = account.label
        account.client._strict_auth_user = bool(account.auth_user_confirmed)
        account.status = AccountStatus.ACTIVE

    monkeypatch.setattr(AccountPool, "_init_account_client", init_account)
    return pool, worker


@pytest.fixture
def configured_pool(monkeypatch, tmp_path):
    pool = ap.account_pool
    monkeypatch.setattr(ap.settings, "accounts_file", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(pool, "_accounts", [])
    monkeypatch.setattr(pool, "_next_id_seq", 0)
    monkeypatch.setattr(pool, "_adding", {})
    monkeypatch.setattr(pool, "_browser_worker", _BrowserWorker())

    async def init_account(self, account, cookies=None):
        account.client = _Client(email=account.label or "browser@example.test")
        account.client._expected_email = account.label
        account.client._strict_auth_user = bool(account.auth_user_confirmed)
        account.status = AccountStatus.ACTIVE

    monkeypatch.setattr(AccountPool, "_init_account_client", init_account)
    return pool, tmp_path / "accounts.json"


def test_import_opens_and_verifies_browser_worker_before_return(configured_pool):
    pool, path = configured_pool

    account = asyncio.run(pool.add_account(
        "PSID", "PSIDTS", cookies=[], auth_user=2,
        expected_email="browser@example.test",
    ))

    worker = pool._browser_worker
    assert len(worker.calls) == 1
    account_id, options = worker.calls[0]
    assert account_id == account.id
    assert options["auth_user"] == 2
    assert options["expected_email"] == "browser@example.test"
    assert options["cookies"]["OSID"] == "OSID"
    assert account.browser_session_state == "verified"
    assert account.browser_session_email == "browser@example.test"
    persisted = json.loads(path.read_text(encoding="utf-8"))["accounts"][0]
    assert persisted["auth_user"] == 2
    assert persisted["auth_user_confirmed"] is True


def test_import_rolls_back_account_when_worker_identity_does_not_match(configured_pool):
    pool, path = configured_pool
    pool._browser_worker.response = {
        "identity_verified": False,
        "page_email": "another@example.test",
        "state": "identity_mismatch",
        "page_url": "https://gemini.google.com/app",
    }

    with pytest.raises(BrowserSessionVerificationError):
        asyncio.run(pool.add_account(
            "PSID", "PSIDTS", cookies=[], auth_user=2,
            expected_email="browser@example.test",
        ))

    assert pool.accounts == []
    assert json.loads(path.read_text(encoding="utf-8"))["accounts"] == []
    assert pool._browser_worker.closed == ["account-0"]


def test_import_rolls_back_account_when_worker_is_unavailable(configured_pool):
    pool, path = configured_pool
    pool._browser_worker.error = RuntimeError("worker unavailable")

    with pytest.raises(BrowserSessionVerificationError):
        asyncio.run(pool.add_account(
            "PSID", "PSIDTS", cookies=[], auth_user=2,
            expected_email="browser@example.test",
        ))

    assert pool.accounts == []
    assert json.loads(path.read_text(encoding="utf-8"))["accounts"] == []
    assert pool._browser_worker.closed == ["account-0"]


def test_http_only_local_mode_marks_browser_session_disabled(monkeypatch, tmp_path):
    pool = AccountPool()
    pool._browser_worker = None
    monkeypatch.setattr(ap.settings, "accounts_file", str(tmp_path / "accounts.json"))

    class Client(_Client):
        async def initialize(self, **kwargs):
            return None

    async def init_account(self, account, cookies=None):
        account.client = Client(email="legacy@example.test")
        account.status = AccountStatus.ACTIVE

    monkeypatch.setattr(AccountPool, "_init_account_client", init_account)
    account = asyncio.run(pool.add_account("PSID-LEGACY", "TS", cookies=[]))
    assert account.browser_session_state == "disabled"


def test_non_stream_generate_uses_the_browser_worker_and_maps_thinking(api_import):
    pool, worker = api_import
    account = asyncio.run(pool.add_account(
        "PSID", "PSIDTS", cookies=[], auth_user=2,
        expected_email="browser@example.test",
    ))

    result = asyncio.run(pool.generate(
        "你的模型id", "gemini-4-neon", extended_thinking=2,
    ))

    assert result["text"] == "我当前的模型是 Gemini 4 Neon。"
    assert result["account_id"] == account.id
    assert worker.generated[0] == account.id
    # THINKING_LEVEL_HIGH is 2 upstream; the old test encoded the swapped table.
    assert worker.generated[2]["thinking_level"] == "high"


def test_admin_import_returns_success_only_after_worker_page_identity_is_verified(
        gem_client, monkeypatch, tmp_path, api_import):
    pool, worker = api_import
    monkeypatch.setattr(ap.settings, "accounts_file", str(tmp_path / "accounts.json"))

    response = gem_client.post("/admin/accounts", json={
        "psid": "PSID-API", "psidts": "TS-API", "auth_user": 2,
        "expected_email": "browser@example.test",
    }, headers={"Authorization": "Bearer sk-test-key"})

    assert response.status_code == 200, response.text
    assert response.json()["account"]["email"] == "browser@example.test"
    assert pool.accounts[0].browser_session_state == "verified"
    assert worker.calls[0][1]["auth_user"] == 2
    assert worker.calls[0][1]["expected_email"] == "browser@example.test"


def test_admin_import_rolls_back_when_worker_identity_verification_fails(
        gem_client, monkeypatch, tmp_path, api_import):
    pool, worker = api_import
    monkeypatch.setattr(ap.settings, "accounts_file", str(tmp_path / "accounts.json"))
    worker.response = {
        "identity_verified": False,
        "page_email": "other@example.test",
        "state": "identity_mismatch",
    }

    response = gem_client.post("/admin/accounts", json={
        "psid": "PSID-API", "psidts": "TS-API", "auth_user": 2,
        "expected_email": "browser@example.test",
    }, headers={"Authorization": "Bearer sk-test-key"})

    assert response.status_code == 503, response.text
    assert response.json()["error"]["type"] == "browser_session_verification_failed"
    assert pool.accounts == []
    assert json.loads((tmp_path / "accounts.json").read_text(encoding="utf-8"))["accounts"] == []
    assert worker.closed == ["account-0"]
