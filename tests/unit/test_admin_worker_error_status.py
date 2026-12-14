"""Exercise the panel's error envelope without any real account, browser or HTTP requests."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.browser_worker_client import BrowserWorkerError
from app.routers import admin


@pytest.mark.parametrize(
    "failure,status",
    [
        (BrowserWorkerError("payload too large", status_code=413), 413),
        (BrowserWorkerError("invalid input", status_code=422), 422),
        (BrowserWorkerError("timed out", status_code=504), 504),
        (BrowserWorkerError("renderer stopped", status_code=502), 502),
        (BrowserWorkerError("internal error", status_code=500), 502),
        (ValueError("unexpected failure"), 502),
        (asyncio.TimeoutError(), 504),
    ],
)
def test_panel_generation_error_status(monkeypatch, failure, status):
    fake = SimpleNamespace(id="test-slot", status="active", client=SimpleNamespace(is_healthy=True), psid="", psidts="")
    pool = SimpleNamespace(accounts=[fake], generate=AsyncMock(side_effect=failure))
    monkeypatch.setattr(admin, "account_pool", pool)
    response = asyncio.run(admin.test_account_connection(fake.id, admin.TestAccountRequest()))
    pool.generate.assert_awaited_once()
    assert response.status_code == status
    body = json.loads(response.body)
    assert body["ok"] is False and body["account_id"] == fake.id
    assert body["error"] and body["elapsed_ms"] >= 0
