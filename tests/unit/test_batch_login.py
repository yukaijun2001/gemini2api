"""Batch credential import: line parser and worker hand-off."""
import asyncio

import pytest

from app.routers import admin as admin_router


def test_parse_batch_lines_accepts_the_documented_format():
    entries = admin_router._parse_batch_accounts(
        "\n"
        "# comment\n"
        "a@example.test----pass-one----JBSWY3DPEHPK3PXP\n"
        "b@example.test ---- pass-two \n"
    )
    assert [entry["email"] for entry in entries] == [
        "a@example.test", "b@example.test",
    ]
    assert entries[0]["password"] == "pass-one"
    assert entries[0]["totp_secret"] == "JBSWY3DPEHPK3PXP"
    assert entries[1]["totp_secret"] == ""


def test_parse_batch_lines_rejects_bad_rows():
    with pytest.raises(ValueError, match="invalid email"):
        admin_router._parse_batch_accounts("not-an-email----password")
    with pytest.raises(ValueError, match="password is empty"):
        admin_router._parse_batch_accounts("a@example.test----")
    with pytest.raises(ValueError, match="expected email"):
        admin_router._parse_batch_accounts("a@example.test")
    with pytest.raises(ValueError, match="no account lines"):
        admin_router._parse_batch_accounts("# only a comment")


class _BatchWorker:
    def __init__(self):
        self.created = None
        self.cancelled = []

    async def create_login_session(self, account_id, **kwargs):
        self.created = (account_id, kwargs)
        return {
            "session_id": "batch-session-1",
            "account_id": account_id,
            "expires_at": 9999999999,
        }

    async def get_login_session(self, session_id):
        return {
            "session_id": session_id, "state": "logged_in",
            "email": "a@example.test", "progress": "signed_in",
        }

    async def complete_login_session(self, session_id):
        return {"email": "a@example.test", "auth_user": 0,
                "cookies": [], "proxy": ""}

    async def cancel_login_session(self, session_id):
        self.cancelled.append(session_id)
        return True


def test_batch_import_passes_credentials_to_the_worker(monkeypatch):
    worker = _BatchWorker()
    monkeypatch.setattr(admin_router.account_pool, "reserve_account_id",
                        lambda: "account-99")

    async def fake_commit(worker_arg, session, result):
        assert worker_arg is worker
        assert session.account_id == "account-99"
        return {
            "id": "account-99", "email": "a@example.test",
            "tier": "ultra", "models": ["gemini-4-neon"],
        }

    monkeypatch.setattr(admin_router, "_commit_login_session", fake_commit)
    item = {"line": 1, "email": "a@example.test", "state": "running", "stage": ""}
    entry = {
        "line": 1, "email": "a@example.test",
        "password": "pw", "totp_secret": "JBSWY3DPEHPK3PXP",
    }
    asyncio.run(admin_router._batch_import_one(worker, entry, "", item))

    account_id, kwargs = worker.created
    assert account_id == "account-99"
    assert kwargs["email"] == "a@example.test"
    assert kwargs["password"] == "pw"
    assert kwargs["totp_secret"] == "JBSWY3DPEHPK3PXP"
    assert item["state"] == "done"
    assert item["tier"] == "ultra"
    assert item["email"] == "a@example.test"
    assert worker.cancelled == ["batch-session-1"]


def test_batch_snapshot_never_exposes_passwords_or_secrets():
    job = {
        "job_id": "j1", "state": "running", "total": 1, "done": 0,
        "error": "", "items": [{
            "line": 1, "email": "a@example.test", "state": "running",
            "stage": "password", "password": "pw",
            "totp_secret": "JBSWY3DPEHPK3PXP",
        }],
    }
    snapshot = admin_router._batch_snapshot(job)
    assert "pw" not in repr(snapshot)
    assert "JBSWY3DPEHPK3PXP" not in repr(snapshot)
