"""账号名（label）由 Gemini 网页端登录邮箱管理。

PATCH /admin/accounts/{account_id}：重新探测该账号当前登录的 Gemini 邮箱并原子写回
accounts.json，/admin/status、/admin/accounts 立即反映。请求体可省略；带了 label 时必须
与探测结果一致，否则 400（账号名不可手填）。凭据、状态、计数、保活方式一概不碰。

POST /admin/accounts：客户端传来的 label 一律忽略，导入后强制用探测到的邮箱。
"""

import json

import pytest

from app.core import account_pool as ap
from app.core import keepalive_modes as km
from app.core.account_pool import Account, AccountPool, AccountStatus

AUTH = {"Authorization": "Bearer sk-test-key"}
EMAIL = "auto@example.com"


class _Client:
    is_healthy = True
    keepalive_mode = "browser"
    email = EMAIL

    async def check_account(self):
        return {"valid": True}


@pytest.fixture
def two_accounts(monkeypatch, tmp_path):
    path = tmp_path / "accounts.json"
    monkeypatch.setattr(ap.settings, "accounts_file", str(path))
    a1 = Account(id="account-1", psid="PSID-ONE", psidts="TS-ONE", label="old one")
    a1.client = _Client()
    a1.status = AccountStatus.EXPIRED
    a1.consecutive_failures = 2
    a1.request_count = 7
    a2 = Account(id="account-2", psid="PSID-TWO", psidts="TS-TWO", label="two")
    monkeypatch.setattr(ap.account_pool, "_accounts", [a1, a2])
    ap.account_pool._save_to_file()
    return path


NO_BODY = object()


def _patch(gem_client, account_id, body):
    return gem_client.patch(f"/admin/accounts/{account_id}", json=body, headers=AUTH)


def _saved(path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))["accounts"]


def test_patch_refreshes_the_email_label_and_touches_nothing_else(gem_client, two_accounts):
    before = _saved(two_accounts)

    r = _patch(gem_client, "account-1", {})

    assert r.status_code == 200, r.text
    assert r.json() == {"status": "ok", "account": {"id": "account-1", "label": EMAIL}}
    after = _saved(two_accounts)
    assert after[0] == {**before[0], "label": EMAIL}
    assert after[1] == before[1]
    a1 = ap.account_pool.accounts[0]
    assert (a1.psid, a1.psidts, a1.status, a1.consecutive_failures, a1.request_count) == (
        "PSID-ONE", "TS-ONE", AccountStatus.EXPIRED, 2, 7)
    assert isinstance(a1.client, _Client)


def test_status_and_accounts_reflect_the_new_label_at_once(gem_client, two_accounts):
    assert _patch(gem_client, "account-1", {}).status_code == 200

    for path in ("/admin/status", "/admin/accounts"):
        labels = {a["id"]: a["label"] for a in gem_client.get(path, headers=AUTH).json()["accounts"]}
        assert labels == {"account-1": EMAIL, "account-2": "two"}, path


def test_the_new_label_survives_a_restart(gem_client, two_accounts):
    assert _patch(gem_client, "account-1", {}).status_code == 200

    reloaded = AccountPool()
    reloaded._load_from_file(two_accounts)

    # 启动加载时非邮箱的旧标签（"two"）会被清空，等初始化后再补探测到的邮箱。
    assert [(a.id, a.label, a.psid, a.psidts) for a in reloaded.accounts] == [
        ("account-1", EMAIL, "PSID-ONE", "TS-ONE"), ("account-2", "", "PSID-TWO", "TS-TWO")]


def test_the_keepalive_mode_is_not_touched(gem_client, two_accounts):
    km.set_mode("PSID-ONE", "browser")

    assert _patch(gem_client, "account-1", {}).status_code == 200

    assert km.get_mode("PSID-ONE") == "browser"


def test_a_label_equal_to_the_detected_email_is_accepted(gem_client, two_accounts):
    r = _patch(gem_client, "account-1", {"label": "  " + EMAIL + "  "})

    assert r.status_code == 200, r.text
    assert r.json()["account"]["label"] == EMAIL


def test_a_hand_written_label_is_rejected(gem_client, two_accounts):
    before = two_accounts.read_bytes()

    r = _patch(gem_client, "account-1", {"label": "工作号 🚀"})

    assert r.status_code == 400, r.text
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert two_accounts.read_bytes() == before
    assert ap.account_pool.accounts[0].label == "old one"


@pytest.mark.parametrize("body", [
    {"label": ""},
    {"label": "   \t "},
    {"label": "x" * 65},
    {"label": "名" * 65},
    {"label": "a\x00b"},
    {"label": "a\nb"},
    {"label": "a\x1bb"},
    {"label": "a\x7fb"},
    {"label": "a\u0085b"},
    {"label": 5},
    {"label": True},
    {"label": ["x"]},
    {"label": {"x": 1}},
], ids=["empty", "blank", "65-ascii", "65-cjk", "nul", "newline", "esc", "del", "c1-nel",
        "number", "bool", "list", "object"])
def test_invalid_labels_are_400_and_change_nothing(gem_client, two_accounts, body):
    before = two_accounts.read_bytes()

    r = _patch(gem_client, "account-1", body)

    assert r.status_code == 400, r.text
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert two_accounts.read_bytes() == before
    assert ap.account_pool.accounts[0].label == "old one"


@pytest.mark.parametrize("body", [{"label": None}, {}, NO_BODY])
def test_omitting_the_label_refreshes_from_the_detected_email(gem_client, two_accounts, body):
    if body is NO_BODY:
        r = gem_client.patch("/admin/accounts/account-1", headers=AUTH)
    else:
        r = _patch(gem_client, "account-1", body)

    assert r.status_code == 200, r.text
    assert r.json()["account"]["label"] == EMAIL


def test_a_lone_surrogate_is_400_not_a_failed_write(gem_client, two_accounts):
    """JSON 里的 "\\ud800" 解析成孤立代理码位：要在校验时就拒绝。"""
    r = gem_client.patch("/admin/accounts/account-1", content='{"label": "a\\ud800b"}',
                         headers={**AUTH, "Content-Type": "application/json"})

    assert r.status_code == 400, r.text
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert _saved(two_accounts)[0]["label"] == "old one"


def test_unknown_account_is_404(gem_client, two_accounts):
    before = two_accounts.read_bytes()

    r = _patch(gem_client, "account-9", {})

    assert r.status_code == 404
    assert r.json()["error"]["type"] == "not_found"
    assert two_accounts.read_bytes() == before


def test_a_failed_write_keeps_the_old_label(gem_client, two_accounts, monkeypatch):
    def _disk_full(*a, **kw):
        raise OSError("No space left on device")

    monkeypatch.setattr(ap, "atomic_write_text", _disk_full)

    r = _patch(gem_client, "account-1", {})

    assert r.status_code == 500
    assert ap.account_pool.accounts[0].label == "old one"
    assert _saved(two_accounts)[0]["label"] == "old one"


def test_a_write_that_cannot_encode_is_a_500_not_a_bad_label(gem_client, two_accounts):
    """写盘时的 UnicodeEncodeError 也是 ValueError：别把它当成「标签不合法」回 400。"""
    ap.account_pool.accounts[1].label = "bad\ud800"
    before = two_accounts.read_bytes()

    r = _patch(gem_client, "account-1", {})

    assert r.status_code == 500, r.text
    assert r.json()["error"]["type"] == "persist_error"
    assert ap.account_pool.accounts[0].label == "old one"
    assert two_accounts.read_bytes() == before


def test_an_account_without_a_client_cannot_refresh(gem_client, two_accounts):
    r = _patch(gem_client, "account-2", {})

    assert r.status_code == 400, r.text
    assert r.json()["error"]["type"] == "invalid_request_error"


# ---------------------------------------------------------------------------
# POST /admin/accounts：label 一律忽略，导入后强制用探测到的邮箱
# ---------------------------------------------------------------------------

@pytest.fixture
def empty_pool(monkeypatch, tmp_path):
    path = tmp_path / "accounts.json"
    monkeypatch.setattr(ap.settings, "accounts_file", str(path))
    monkeypatch.setattr(ap.account_pool, "_accounts", [])
    monkeypatch.setattr(ap.account_pool, "_next_id_seq", 0)
    inits = []

    async def _init(self, account, **kw):
        inits.append(account.id)
        account.client = _Client()
        account.status = AccountStatus.ACTIVE

    monkeypatch.setattr(AccountPool, "_init_account_client", _init)
    return inits


def _post_raw(gem_client, content):
    return gem_client.post("/admin/accounts", content=content,
                           headers={**AUTH, "Content-Type": "application/json"})


@pytest.mark.parametrize("label_json", [
    '"a\\u0000b"', '"a\\nb"', '"' + "x" * 65 + '"', '"bad\\ud800"', '"work"',
], ids=["nul", "newline", "65-ascii", "lone-surrogate", "nickname"])
def test_post_ignores_any_client_supplied_label(gem_client, empty_pool, label_json):
    r = _post_raw(gem_client, '{"psid": "PSID-NEW", "psidts": "t", "label": ' + label_json + '}')

    assert r.status_code == 200, r.text
    assert r.json()["account"]["label"] == EMAIL
    assert r.json()["account"]["email"] == EMAIL
    assert ap.account_pool.accounts[0].label == EMAIL


@pytest.mark.parametrize("label", ["", "   ", "  work  "], ids=["empty", "blank", "trimmed"])
def test_post_always_uses_the_detected_email(gem_client, empty_pool, label):
    r = gem_client.post("/admin/accounts", json={"psid": "PSID-NEW", "psidts": "t", "label": label}, headers=AUTH)

    assert r.status_code == 200, r.text
    assert r.json()["account"]["label"] == EMAIL
    assert ap.account_pool.accounts[0].label == EMAIL


def test_after_an_import_patch_still_refreshes_the_email(gem_client, empty_pool):
    assert gem_client.post("/admin/accounts", json={"psid": "PSID-OK"}, headers=AUTH).status_code == 200

    r = _patch(gem_client, "account-0", {})

    assert r.status_code == 200, r.text
    assert ap.account_pool.accounts[0].label == EMAIL
