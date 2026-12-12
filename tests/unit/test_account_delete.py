"""Regression tests for deleting expired accounts with the browser worker enabled."""
import asyncio
import json

import pytest

from app.core import account_pool as ap
from app.core.account_pool import Account, AccountPool, AccountStatus

pytest.importorskip("curl_cffi.requests.cookies", reason="curl_cffi not installed (runtime dep)")

AUTH = {"Authorization": "Bearer sk-test-key"}


class _Client:
    async def shutdown(self):
        return None


class _BrowserWorker:
    def __init__(self, *, fail=False):
        self.closed = []
        self.fail = fail

    async def close_account(self, account_id):
        self.closed.append(account_id)
        if self.fail:
            raise RuntimeError("worker unavailable")


def _pool(monkeypatch, tmp_path, *, worker=None):
    pool = AccountPool.__new__(AccountPool)
    pool._accounts = [Account(
        id="account-0", psid="PSID-DELETE-SECRET", psidts="TS-DELETE-SECRET",
        label="expired@example.test", status=AccountStatus.EXPIRED, client=_Client(),
    )]
    pool._browser_worker = worker
    monkeypatch.setattr(ap.settings, "accounts_file", str(tmp_path / "accounts.json"))
    return pool


@pytest.mark.parametrize("worker", [None, _BrowserWorker(), _BrowserWorker(fail=True)])
def test_expired_account_can_be_deleted_and_persisted(gem_client, monkeypatch, tmp_path, worker):
    """Optional worker teardown must not block removal of stale credentials."""
    pool = _pool(monkeypatch, tmp_path, worker=worker)
    monkeypatch.setattr(ap, "account_pool", pool)
    from app.routers import admin
    monkeypatch.setattr(admin, "account_pool", pool)

    response = gem_client.delete("/admin/accounts/account-0", headers=AUTH)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "ok"
    assert pool.accounts == []
    saved = json.loads((tmp_path / "accounts.json").read_text(encoding="utf-8"))
    assert saved["accounts"] == []
    if worker is not None:
        assert worker.closed == ["account-0"]
    assert "PSID-DELETE-SECRET" not in response.text
    assert "TS-DELETE-SECRET" not in response.text


def test_deleting_missing_account_returns_not_found(gem_client, monkeypatch, tmp_path):
    pool = _pool(monkeypatch, tmp_path)
    monkeypatch.setattr(ap, "account_pool", pool)
    from app.routers import admin
    monkeypatch.setattr(admin, "account_pool", pool)

    response = gem_client.delete("/admin/accounts/missing", headers=AUTH)

    assert response.status_code == 404


def test_persist_failure_keeps_account_in_memory(monkeypatch, tmp_path):
    pool = _pool(monkeypatch, tmp_path)

    def fail_save():
        raise OSError("disk full")

    monkeypatch.setattr(pool, "_save_to_file", fail_save)

    with pytest.raises(OSError, match="disk full"):
        asyncio.run(pool.remove_account("account-0"))

    assert len(pool.accounts) == 1
    assert pool.accounts[0].id == "account-0"
