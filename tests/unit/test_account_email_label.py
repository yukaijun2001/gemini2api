"""添加 / 启动账号时自动把标签设成 Gemini 登录邮箱（首页 oPEP7c）。"""

import asyncio
import json
from pathlib import Path

import pytest

from app.core import account_pool as ap
from app.core import gemini_client as gc
from app.core.account_pool import Account, AccountPool, AccountStatus

pytest.importorskip("curl_cffi.requests.cookies", reason="curl_cffi not installed (runtime dep)")

STATIC = Path(__file__).resolve().parents[2] / "static"
I18N = STATIC / "app" / "i18n.js"
HTML = STATIC / "components" / "section-accounts.html"
LANGS = ("zh-CN", "en-US", "ja-JP", "ko-KR", "zh-TW", "vi-VN")


class _FakeClient:
    def __init__(self, psid, psidts, proxy=""):
        self.psid = psid
        self.psidts = psidts
        self.proxy = proxy
        self.email = "user@gmail.com"
        self.is_healthy = True
        self.conversation_observer = None

    async def initialize(self, **kwargs):
        return None

    async def check_account(self):
        return {"valid": True}

    async def shutdown(self):
        return None


@pytest.fixture
def pool(monkeypatch, tmp_path):
    monkeypatch.setattr(ap.settings, "accounts_file", str(tmp_path / "accounts.json"))
    monkeypatch.setattr(ap.account_pool, "_accounts", [])
    monkeypatch.setattr(ap.account_pool, "_next_id_seq", 0)
    monkeypatch.setattr(ap, "GeminiWebClient", _FakeClient)

    class _Pool:
        accounts_file = tmp_path / "accounts.json"

        @staticmethod
        def saved() -> list[dict]:
            if not _Pool.accounts_file.exists():
                return []
            return json.loads(_Pool.accounts_file.read_text(encoding="utf-8"))["accounts"]

    return _Pool


def test_extract_email_reads_the_homepage_key():
    body = 'window.WIZ_global_data = {"oPEP7c":"user+tag@gmail.com","SNlM0e":"token"};'
    assert gc._extract_email(body) == "user+tag@gmail.com"


def test_extract_email_reads_escaped_json():
    body = '{\\"oPEP7c\\":\\"escaped@googlemail.com\\"}'
    assert gc._extract_email(body) == "escaped@googlemail.com"


def test_extract_email_decodes_unicode_escapes():
    body = '{"oPEP7c":"user\\u0040gmail.com"}'
    assert gc._extract_email(body) == "user@gmail.com"


@pytest.mark.parametrize("body", [
    "",
    '{"SNlM0e":"token"}',
    '{"oPEP7c":""}',
    '{"oPEP7c":"not-an-email"}',
])
def test_extract_email_returns_empty_when_missing(body):
    assert gc._extract_email(body) == ""


def test_adopting_a_session_token_records_the_email():
    client = gc.GeminiWebClient(psid="p", psidts="t")
    client._adopt_session_token(
        "token", '{"oPEP7c":"user@gmail.com","SNlM0e":"token"}'
    )
    assert client.email == "user@gmail.com"


def test_init_account_client_uses_the_detected_email_for_a_default_label(pool):
    account = Account(id="account-0", psid="P", psidts="T", label="account-0")
    account_pool = AccountPool()
    account_pool._accounts = [account]

    asyncio.run(account_pool._init_account_client(account))

    assert account.label == "user@gmail.com"
    assert pool.saved()[0]["label"] == "user@gmail.com"


def test_account_pool_rejects_import_when_email_cannot_be_detected(monkeypatch, pool):
    class _NoEmailClient(_FakeClient):
        def __init__(self, psid, psidts, proxy=""):
            super().__init__(psid, psidts, proxy)
            self.email = ""

    monkeypatch.setattr(ap, "GeminiWebClient", _NoEmailClient)
    account_pool = AccountPool()

    with pytest.raises(ap.AccountEmailError):
        asyncio.run(account_pool.add_account("P", "T", cookies=[]))

    assert account_pool.accounts == []
    assert pool.saved() == []


def test_init_account_client_replaces_manual_label_with_detected_email(pool):
    pool.accounts_file.write_text(json.dumps({"accounts": [{
        "id": "account-0", "psid": "P", "psidts": "T", "label": "work",
    }]}), encoding="utf-8")
    account = Account(id="account-0", psid="P", psidts="T", label="work")
    account_pool = AccountPool()
    account_pool._accounts = [account]

    asyncio.run(account_pool._init_account_client(account))

    assert account.label == "user@gmail.com"
    assert pool.saved()[0]["label"] == "user@gmail.com"


def test_add_account_without_a_label_uses_the_detected_email(pool):
    account_pool = AccountPool()

    account = asyncio.run(account_pool.add_account("PSID-EMAIL", "TS-EMAIL"))

    assert account.label == "user@gmail.com"
    assert pool.saved()[0]["label"] == "user@gmail.com"


def test_add_account_without_a_detected_email_is_rejected(pool, monkeypatch):
    """探测不到邮箱时不能落盘 account-N 标签；本次导入直接失败，让用户重试。"""
    class _NoEmailClient(_FakeClient):
        def __init__(self, psid, psidts, proxy=""):
            super().__init__(psid, psidts, proxy)
            self.email = ""

    monkeypatch.setattr(ap, "GeminiWebClient", _NoEmailClient)
    account_pool = AccountPool()

    with pytest.raises(ap.AccountEmailError):
        asyncio.run(account_pool.add_account("PSID-NOEMAIL", "TS-NOEMAIL"))

    assert account_pool.accounts == []
    assert pool.saved() == []


def test_check_account_backfills_a_default_label(pool):
    account = Account(id="account-0", psid="P", psidts="T", label="account-0")
    account.client = _FakeClient("P", "T")
    account_pool = AccountPool()
    account_pool._accounts = [account]

    result = asyncio.run(account_pool.check_account("account-0"))

    assert result["valid"] is True
    assert account.label == "user@gmail.com"
    assert pool.saved()[0]["label"] == "user@gmail.com"


def test_label_placeholder_and_hint_exist_in_all_six_languages():
    i18n = I18N.read_text(encoding="utf-8")
    html = HTML.read_text(encoding="utf-8")
    assert 'data-i18n="accounts.labelAutoHint"' in html
    for key in ("accounts.labelPlaceholder", "accounts.labelAutoHint"):
        assert i18n.count(f"'{key}'") == 6, key
