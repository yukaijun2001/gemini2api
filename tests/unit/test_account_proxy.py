"""账号级「代理出口」：添加、持久化、面板脱敏、HTTP 会话接线。

只测本地逻辑，不联网：AccountPool._init_account_client 被替换成不建 client 的桩。
"""

import asyncio
import json

import pytest

from app.core import account_pool as ap
from app.core.account_pool import AccountStatus, AccountPool

pytest.importorskip("curl_cffi.requests.cookies", reason="curl_cffi not installed (runtime dep)")

AUTH = {"Authorization": "Bearer sk-test-key"}
PANEL_ORIGIN = {"Origin": "http://testserver"}


@pytest.fixture
def pool(monkeypatch, tmp_path):
    monkeypatch.setattr(ap.settings, "accounts_file", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(ap.account_pool, "_accounts", [])
    monkeypatch.setattr(ap.account_pool, "_next_id_seq", 0)

    class _Client:
        is_healthy = True
        email = "proxy@example.com"
        keepalive_mode = "server"
        _proxy = ""

        async def check_account(self):
            return {"valid": True}

        async def set_proxy(self, proxy):
            self._proxy = proxy

    async def _init(self, account, **kwargs):
        account.client = _Client()
        account.client._proxy = account.proxy
        account.status = AccountStatus.ACTIVE

    monkeypatch.setattr(AccountPool, "_init_account_client", _init)

    class _Pool:
        accounts_file = tmp_path / "accounts.json"

        @staticmethod
        def saved() -> list[dict]:
            if not _Pool.accounts_file.exists():
                return []
            return json.loads(_Pool.accounts_file.read_text(encoding="utf-8"))["accounts"]

    return _Pool


def _post(gem_client, body):
    return gem_client.post(
        "/admin/accounts", json=body, headers={**AUTH, **PANEL_ORIGIN}
    )


def _cookie_header(psid="PSID-PROXY-1", psidts="PSIDTS-PROXY-1") -> str:
    return f"Cookie: __Secure-1PSID={psid}; __Secure-1PSIDTS={psidts}"


def test_add_account_accepts_common_proxy_formats(gem_client, pool):
    r = _post(gem_client, {
        "cookie_header": _cookie_header(),
        "proxy": "host.example.com:8080:user:pass",
    })

    assert r.status_code == 200, r.text
    assert ap.account_pool.accounts[0].proxy == "http://user:pass@host.example.com:8080"
    assert pool.saved()[0]["proxy"] == "http://user:pass@host.example.com:8080"


def test_add_account_accepts_socks5h_url_with_trailing_slash(gem_client, pool):
    r = _post(gem_client, {
        "cookie_header": _cookie_header(),
        "proxy": "socks5h://user:p%40ss@[2001:db8::1]:1080/",
    })

    assert r.status_code == 200, r.text
    assert ap.account_pool.accounts[0].proxy == \
        "socks5h://user:p%40ss@[2001:db8::1]:1080"


def test_add_account_without_proxy_keeps_it_empty(gem_client, pool):
    r = _post(gem_client, {"cookie_header": _cookie_header()})

    assert r.status_code == 200, r.text
    assert ap.account_pool.accounts[0].proxy == ""
    assert "proxy" not in pool.saved()[0]


def test_invalid_proxy_is_a_400_and_does_not_add_the_account(gem_client, pool):
    r = _post(gem_client, {
        "cookie_header": _cookie_header(),
        "proxy": "ftp://host:8080",
    })

    assert r.status_code == 400, r.text
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert "Invalid proxy" in r.json()["error"]["message"]
    assert ap.account_pool.accounts == []


def test_status_masks_the_proxy_password(gem_client, pool):
    assert _post(gem_client, {
        "cookie_header": _cookie_header(),
        "proxy": "http://user:secret@host:8080",
    }).status_code == 200

    r = gem_client.get("/admin/status", headers=AUTH)

    assert r.status_code == 200, r.text
    account = r.json()["accounts"][0]
    assert account["proxy"] == "http://user:***@host:8080"
    assert "secret" not in r.text


def test_proxy_survives_a_pool_restart(monkeypatch, tmp_path):
    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text(json.dumps({"accounts": [{
        "id": "account-0",
        "psid": "PSID-RESTART",
        "psidts": "PSIDTS-RESTART",
        "label": "restart",
        "proxy": "host:8080:user:pass",
    }]}), encoding="utf-8")

    fresh = AccountPool()
    fresh._load_from_file(accounts_file)

    assert fresh.accounts[0].proxy == "http://user:pass@host:8080"


def test_invalid_proxy_in_accounts_file_is_ignored(monkeypatch, tmp_path, caplog):
    accounts_file = tmp_path / "accounts.json"
    accounts_file.write_text(json.dumps({"accounts": [{
        "id": "account-0",
        "psid": "PSID-BAD-PROXY",
        "psidts": "",
        "proxy": "ftp://host:8080",
    }]}), encoding="utf-8")

    fresh = AccountPool()
    fresh._load_from_file(accounts_file)

    assert fresh.accounts[0].proxy == ""
    assert "invalid proxy" in caplog.text


def test_make_http_session_splits_proxy_credentials(monkeypatch):
    from app.core import gemini_client as gc

    captured = {}

    class _Session:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(gc, "AsyncSession", _Session)
    client = gc.GeminiWebClient(
        psid="p", psidts="t", proxy="http://user:p%40ss@host:8080"
    )

    client._make_http_session(impersonate="chrome120", timeout=60)

    assert captured == {
        "impersonate": "chrome120",
        "timeout": 60,
        "proxy": "http://host:8080",
        "proxy_auth": ("user", "p@ss"),
    }


def test_make_http_session_without_proxy_does_not_set_one(monkeypatch):
    from app.core import gemini_client as gc

    captured = {}

    class _Session:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(gc, "AsyncSession", _Session)
    client = gc.GeminiWebClient(psid="p", psidts="t")

    client._make_http_session(timeout=60)

    assert captured == {"timeout": 60}


def test_account_pool_passes_the_account_proxy_to_the_client(monkeypatch):
    from app.core.account_pool import Account

    captured = {}

    class _FakeClient:
        def __init__(self, psid, psidts, proxy=""):
            captured["proxy"] = proxy
            self.email = ""
            self.is_healthy = True
            self.conversation_observer = None

        async def initialize(self, **kwargs):
            return None

        async def shutdown(self):
            return None

    monkeypatch.setattr(ap, "GeminiWebClient", _FakeClient)
    account = Account(
        id="account-0", psid="P", psidts="T",
        proxy="http://user:pass@host:8080",
    )

    asyncio.run(AccountPool()._init_account_client(account))

    assert captured["proxy"] == "http://user:pass@host:8080"


def _patch_proxy(gem_client, account_id="account-0", proxy=None):
    return gem_client.patch(
        f"/admin/accounts/{account_id}/proxy",
        json={"proxy": proxy},
        headers={**AUTH, **PANEL_ORIGIN},
    )


def test_update_account_proxy_normalizes_and_persists(gem_client, pool):
    assert _post(gem_client, {"cookie_header": _cookie_header()}).status_code == 200

    r = _patch_proxy(gem_client, proxy="host:8080:user:pass")

    assert r.status_code == 200, r.text
    assert r.json()["account"]["proxy"] == "http://user:***@host:8080"
    assert ap.account_pool.accounts[0].proxy == "http://user:pass@host:8080"
    assert pool.saved()[0]["proxy"] == "http://user:pass@host:8080"


def test_update_account_proxy_can_clear_it(gem_client, pool):
    assert _post(gem_client, {
        "cookie_header": _cookie_header(),
        "proxy": "http://user:pass@host:8080",
    }).status_code == 200

    r = _patch_proxy(gem_client, proxy="")

    assert r.status_code == 200, r.text
    assert ap.account_pool.accounts[0].proxy == ""
    assert "proxy" not in pool.saved()[0]


def test_update_account_proxy_rejects_invalid_values(gem_client, pool):
    assert _post(gem_client, {"cookie_header": _cookie_header()}).status_code == 200

    r = _patch_proxy(gem_client, proxy="ftp://host:8080")

    assert r.status_code == 400, r.text
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert ap.account_pool.accounts[0].proxy == ""


def test_update_account_proxy_returns_404_for_unknown_account(gem_client, pool):
    r = _patch_proxy(gem_client, account_id="ghost", proxy="host:8080")

    assert r.status_code == 404, r.text
    assert r.json()["error"]["type"] == "not_found"


def test_set_proxy_rebuilds_the_http_session(monkeypatch):
    from app.core import gemini_client as gc

    captured = []

    class _Session:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        async def close(self):
            return None

    monkeypatch.setattr(gc, "AsyncSession", _Session)
    client = gc.GeminiWebClient(psid="p", psidts="t", proxy="http://old:8080")

    asyncio.run(client.set_proxy("http://user:pass@new:8080"))

    assert client._proxy == "http://user:pass@new:8080"
    assert captured[-1]["proxy"] == "http://new:8080"
    assert captured[-1]["proxy_auth"] == ("user", "pass")
