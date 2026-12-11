"""Exercise the administrator account-catalog API without an upstream session."""

import pytest

from app.config import settings
from app.core import settings_overrides
from app.core.account_pool import Account, AccountStatus, account_pool
from app.core.gemini_client import PUBLIC_MODELS
from app.routers import settings as settings_router


ADMIN = {"Authorization": "Bearer sk-model-probe-admin"}
BUSINESS = {"Authorization": "Bearer sk-model-probe-business"}
FIRST_CHECK = "2026-12-11T18:00:00+00:00"
MANUAL_CHECK = "2026-12-11T18:05:00+00:00"
CATALOG_NAMES = {
    "gemini-auto": "Auto",
    "gemini-4-hydrogen": "4 Hydrogen",
    "gemini-4-neon": "4 Neon",
    "gemini-4-carbon": "4 Carbon",
}
CATALOG = list(CATALOG_NAMES)


class _ConnectedClient:
    def __init__(self, models=None, *, next_models=None, tier="", next_tier=None, expired=False):
        self.is_healthy = not expired
        self.auth_expired = expired
        self.account_tier = tier
        self.email = ""
        self.next_tier = next_tier
        self.probe_calls = 0
        self.next_models = next_models
        self._catalog = list(models) if models is not None else None
        self._available_models = list(models if models is not None else PUBLIC_MODELS)
        self._real_names = {name: name for name in models} if models is not None else None
        self.checked_at = FIRST_CHECK if models is not None else None
        self.last_success_at = self.checked_at

    def model_probe_status(self):
        if self._catalog is None:
            status = "failed" if self.checked_at else "unknown"
        else:
            status = "ok" if self.checked_at == self.last_success_at else "stale"
        return {
            "status": status,
            "models": list(self._catalog or ()),
            "model_names": {name: CATALOG_NAMES[name] for name in self._catalog or ()},
            "checked_at": self.checked_at,
            "last_success_at": self.last_success_at,
        }

    def has_full_cookie_set(self):
        return False

    async def probe_models(self):
        self.probe_calls += 1
        self.checked_at = MANUAL_CHECK
        if self.next_tier is not None:
            self.account_tier = self.next_tier
        if self.next_models is not None:
            self._catalog = list(self.next_models)
            self._available_models = list(self.next_models)
            self._real_names = {name: name for name in self.next_models}
            self.last_success_at = MANUAL_CHECK
        return self.model_probe_status()


@pytest.fixture
def pool(monkeypatch):
    monkeypatch.setattr(settings, "admin_api_key", "sk-model-probe-admin")
    monkeypatch.setattr(settings, "api_key", "sk-model-probe-business")
    monkeypatch.setattr(settings, "extended_thinking_enabled", True)
    accounts = []
    monkeypatch.setattr(account_pool, "_accounts", accounts)
    return accounts


def _account(id, connected_client=None, *, status=AccountStatus.ACTIVE):
    return Account(id=id, psid="fake-test-psid", psidts="fake-test-psidts", status=status, client=connected_client)


def _accounts(client, route="/admin/accounts"):
    response = client.get(route, headers=ADMIN)
    assert response.status_code == 200
    return {account["id"]: account for account in response.json()["accounts"]}


@pytest.mark.parametrize("route", ["/admin/accounts", "/admin/status"])
def test_status_separates_confirmed_models_from_legacy_fallback(client, pool, route):
    pending = _ConnectedClient()
    discovered = _ConnectedClient(CATALOG)
    pool.extend([_account("pending", pending), _account("discovered", discovered)])

    accounts = _accounts(client, route)

    assert accounts["pending"]["models"] == list(PUBLIC_MODELS)  # existing clients keep their fallback
    assert accounts["pending"]["model_probe"] == {
        "status": "unknown", "models": [], "model_names": {}, "checked_at": None, "last_success_at": None,
        "thinking_levels": [], "thinking_levels_source": "unknown",
    }
    assert accounts["discovered"]["model_probe"] == {
        "status": "ok", "models": CATALOG, "model_names": CATALOG_NAMES,
        "checked_at": FIRST_CHECK, "last_success_at": FIRST_CHECK,
        "thinking_levels": ["low", "medium", "high"], "thinking_levels_source": "gateway",
    }
    assert pending.probe_calls == discovered.probe_calls == 0


def test_manual_probe_changes_only_selected_account_even_with_scheduler_off(client, pool, monkeypatch):
    monkeypatch.setattr(settings, "model_probe_enabled", False)
    selected = _ConnectedClient(next_models=CATALOG, tier="free", next_tier="ultra")
    other = _ConnectedClient(["gemini-4-hydrogen"], tier="pro")
    first = _account("first", selected)
    first.request_count = 8
    first.consecutive_failures = 2
    pool.extend([first, _account("other", other)])

    response = client.post("/admin/accounts/first/probe-models", headers=ADMIN)

    assert response.status_code == 200
    payload = response.json()
    assert payload["account_id"] == "first"
    assert payload["tier"] == "ultra"
    assert payload["model_probe"]["status"] == "ok"
    assert payload["model_probe"]["models"] == CATALOG
    assert payload["model_probe"]["model_names"] == CATALOG_NAMES
    assert payload["model_probe"]["last_success_at"] == MANUAL_CHECK
    accounts = _accounts(client)
    assert accounts["first"]["model_probe"] == payload["model_probe"]
    assert accounts["first"]["tier"] == "ultra"
    assert accounts["other"]["model_probe"]["models"] == ["gemini-4-hydrogen"]
    assert accounts["other"]["tier"] == "pro"
    assert selected.probe_calls == 1
    assert other.probe_calls == 0
    assert first.status is AccountStatus.ACTIVE
    assert first.request_count == 8
    assert first.consecutive_failures == 2


def test_status_exposes_email_and_cookie_set_completeness(client, pool):
    configured = _ConnectedClient(CATALOG)
    configured.email = "actual@example.com"
    configured.has_full_cookie_set = lambda: True
    account = _account("first", configured)
    account.label = "expected@example.com"
    pool.append(account)

    row = _accounts(client)["first"]

    assert row["email"] == "actual@example.com"
    assert row["full_cookie_set"] is True
    assert row["email_mismatch"] is True

    account.label = "actual@example.com"
    assert _accounts(client)["first"]["email_mismatch"] is False


@pytest.mark.parametrize("models, expected", [(None, "failed"), (CATALOG, "stale")])
def test_failed_refresh_retains_any_previously_confirmed_catalog(client, pool, models, expected):
    pool.append(_account("first", _ConnectedClient(models)))

    response = client.post("/admin/accounts/first/probe-models", headers=ADMIN)

    assert response.status_code == 200
    probe = response.json()["model_probe"]
    assert probe["status"] == expected
    assert probe["models"] == (models or [])
    assert probe["model_names"] == (CATALOG_NAMES if models else {})
    assert probe["checked_at"] == MANUAL_CHECK
    assert probe["last_success_at"] == (FIRST_CHECK if models else None)
    assert _accounts(client)["first"]["model_probe"] == probe


def test_probe_requires_admin_and_unknown_account_is_not_found(client, pool):
    configured = _ConnectedClient(next_models=CATALOG)
    pool.append(_account("first", configured))
    path = "/admin/accounts/first/probe-models"

    assert client.post(path).status_code == 401
    assert client.post(path, headers=BUSINESS).status_code == 401
    assert client.post("/admin/accounts/not-configured/probe-models", headers=ADMIN).status_code == 404
    assert configured.probe_calls == 0


def test_unavailable_accounts_are_not_probed(client, pool):
    disabled, expired, signed_out = _ConnectedClient(CATALOG), _ConnectedClient(CATALOG), _ConnectedClient(
        CATALOG, expired=True,
    )
    pool.extend([
        _account("disabled", disabled, status=AccountStatus.DISABLED),
        _account("expired", expired, status=AccountStatus.EXPIRED),
        _account("signed-out", signed_out),
        _account("no-client"),
    ])

    for account_id, account in _accounts(client).items():
        assert account["model_probe"]["status"] == "unavailable"
        assert account["model_probe"]["thinking_levels_source"] == "unknown"
        response = client.post(f"/admin/accounts/{account_id}/probe-models", headers=ADMIN)
        assert response.status_code == 200
        assert response.json()["model_probe"]["status"] == "unavailable"
    assert disabled.probe_calls == expired.probe_calls == signed_out.probe_calls == 0


def test_thinking_can_be_disabled_separately_from_the_models(client, pool, monkeypatch):
    monkeypatch.setattr(settings, "extended_thinking_enabled", False)
    pool.append(_account("first", _ConnectedClient(CATALOG)))

    probe = _accounts(client)["first"]["model_probe"]

    assert probe["status"] == "ok"
    assert probe["models"] == CATALOG
    assert probe["thinking_levels"] == []
    assert probe["thinking_levels_source"] == "disabled"


def test_probe_schedule_can_be_saved_in_panel(client, pool, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "model_probe_enabled", True)
    monkeypatch.setattr(settings, "model_probe_interval", 15)
    monkeypatch.setattr(settings_router, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(settings_overrides, "OVERRIDES_PATH", tmp_path / "settings-overrides.json")
    updated = {"model_probe_enabled": False, "model_probe_interval": 30}

    response = client.post("/admin/settings", headers=ADMIN, json={"settings": updated})

    assert response.status_code == 200
    assert response.json()["model_probe"] == updated
    assert client.get("/admin/settings", headers=ADMIN).json()["model_probe"] == updated
    assert settings_overrides.load_overrides() == updated
