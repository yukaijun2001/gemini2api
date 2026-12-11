"""账号订阅等级：从 otAQ7b 的 payload[16]/[17] 自动探测。"""

import asyncio
import json
from pathlib import Path

import pytest

from app.core import gemini_client as gc

pytest.importorskip("curl_cffi.requests.cookies", reason="curl_cffi not installed (runtime dep)")

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "static" / "app" / "app.js"
I18N = ROOT / "static" / "app" / "i18n.js"


def _payload(attrs, caps):
    payload = [None] * 18
    payload[16] = [float(v) for v in attrs]
    payload[17] = [float(v) for v in caps]
    return payload


@pytest.mark.parametrize("attrs,caps,expected", [
    ([], [], ("unknown", 0, 0)),
    ([38], [82], ("unknown", 0, 0)),
    ([38], [115], ("plus", 4, 0)),
    ([8], [19], ("pro", 2, 0)),
    ([16], [19, 106], ("ultra", 3, 0)),
    ([38], [198], ("ultra", 6, 0)),
    ([3, 38], [19], ("pro", 2, 0)),
    ([3, 21], [82], ("pro", 1, 1)),
    ([3, 22], [19], ("pro", 2, 2)),
])
def test_parse_account_tier(attrs, caps, expected):
    assert gc._parse_account_tier(_payload(attrs, caps)) == expected


@pytest.mark.parametrize("payload", [
    [1],
    [None] * 18,
    _payload([16.5], [106.5]),
])
def test_missing_or_invalid_subscription_evidence_is_unknown(payload):
    assert gc._parse_account_tier(payload) == ("unknown", 0, 0)


def test_heartbeat_with_a_valid_catalog_adopts_the_subscription():
    client = gc.GeminiWebClient(psid="p", psidts="t")
    body = _payload([8], [19])
    body[15] = [["9d8ca3786ebdfbea"]]  # gemini-3-pro，保证模型解析也成功
    raw = json.dumps([["wrb.fr", "otAQ7b", json.dumps(body), None, None, None, None, None]])

    assert client._parse_models_from_status(raw) is True
    assert client.account_tier == "pro"
    assert client.account_tier_code == 2
    assert client.enterprise_tier == 0


def test_invalid_catalog_does_not_overwrite_the_last_confirmed_tier():
    client = gc.GeminiWebClient(psid="p", psidts="t")
    valid = _payload([16], [106])
    valid[15] = [["9d8ca3786ebdfbea"]]
    assert client._parse_models_from_status(json.dumps([["wrb.fr", "otAQ7b", json.dumps(valid)]]))

    incomplete = json.dumps([["wrb.fr", "otAQ7b", "[1]"]])
    assert not client._parse_models_from_status(incomplete)
    assert (client.account_tier, client.account_tier_code) == ("ultra", 3)


def test_panel_renders_a_tier_badge_and_has_all_labels():
    app = APP.read_text(encoding="utf-8")
    i18n = I18N.read_text(encoding="utf-8")
    assert "_accountTierBadge" in app
    assert "_accountCookieSetTag" in app
    assert "_accountEmailMismatchTag" in app
    assert "accounts.tier" in app
    for key in (
        "accounts.tier",
        "accounts.tierFree",
        "accounts.tierPlus",
        "accounts.tierPro",
        "accounts.tierUltra",
        "accounts.tierUnknown",
        "accounts.cookieSetIncomplete",
        "accounts.cookieSetIncompleteHint",
        "accounts.emailMismatch",
        "accounts.emailMismatchHint",
    ):
        assert i18n.count(f"'{key}'") == 6, key


def test_catalog_header_uses_full_features_and_build_label():
    client = gc.GeminiWebClient(psid="p", psidts="t")
    client._build_label = "boq_gemini-web-uiserver_test"

    header = json.loads(client._catalog_model_header())

    assert len(header) == 29
    assert header[6] == "en"
    assert header[8] == [4, 33, 22, 5, 6, 8, 16, 19, 20, 38]
    assert header[16] == client._session_uuid
    assert header[17] == ["boq_gemini-web-uiserver_test"]
    assert header[18:27] == [None] * 9
    assert header[27] == gc._host_timezone()
    assert header[28] == [1]


def test_adopting_a_session_token_records_the_build_label():
    client = gc.GeminiWebClient(psid="p", psidts="t")

    client._adopt_session_token("token", '{"cfb2h":"boq_test","SNlM0e":"token"}')

    assert client._build_label == "boq_test"


def test_adopting_a_session_token_records_fsid():
    client = gc.GeminiWebClient(psid="p", psidts="t")

    client._adopt_session_token("token", '{"FdrFJe":"fsid-123","SNlM0e":"token"}')

    assert client._fsid == "fsid-123"


def test_catalog_request_carries_bl_and_fsid():
    body = _payload([8], [19])
    body[15] = [["9d8ca3786ebdfbea"]]
    raw = json.dumps([["wrb.fr", "otAQ7b", json.dumps(body), None, None, None, None, None]])

    class _Resp:
        status_code = 200
        text = raw
        headers = {}

    class _Jar:
        def update_from_response(self, resp):
            return None

        def request_cookies(self, url):
            return {}

    class _HTTP:
        def __init__(self):
            self.calls = []
            self.cookies = type("C", (), {"clear": lambda self: None})()

        async def post(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return _Resp()

    client = gc.GeminiWebClient(psid="p", psidts="t")
    client._session_token = "token"
    client._build_label = "boq_test"
    client._fsid = "fsid-123"
    client._current_target = gc.header_builder.get_impersonate_target()
    client._cookie_jar = _Jar()
    client._http = _HTTP()

    assert asyncio.run(client._fetch_model_catalog()) is True

    url, kwargs = client._http.calls[0]
    assert url == gc.BATCHEXECUTE_URL
    assert kwargs["params"]["rpcids"] == "otAQ7b"
    assert kwargs["params"]["source-path"] == "/app"
    assert kwargs["params"]["bl"] == "boq_test"
    assert kwargs["params"]["f.sid"] == "fsid-123"
    assert kwargs["headers"]["x-goog-ext-73010989-jspb"] == "[]"
    assert kwargs["headers"]["x-goog-ext-525001261-jspb"].startswith("[1,")


def test_usage_rpc_resolves_tier_without_the_model_catalog(monkeypatch):
    """jSf9Qc 先探出层级，下一轮 otAQ7b 目录才会带层级回到完整列表。"""
    import asyncio

    client = gc.GeminiWebClient(psid="p", psidts="t")
    client._session_token = "token"
    calls = []

    async def fake_batch(rpc_id, payload_str, source_path="/app"):
        calls.append((rpc_id, payload_str, source_path))
        return '[["wrb.fr","jSf9Qc","[3]"]]'

    monkeypatch.setattr(client, "_batchexecute", fake_batch)
    assert asyncio.run(client._fetch_usage_tier()) is True
    assert calls == [("jSf9Qc", "[]", "/usage")]
    assert (client.account_tier, client.account_tier_code) == ("ultra", 3)


def test_catalog_header_carries_the_resolved_tier():
    client = gc.GeminiWebClient(psid="p", psidts="t")
    client._account_tier_code = 3
    header = json.loads(client._catalog_model_header())
    assert header[11] == 3
    assert header[12] is None

    client._account_tier_code = 1
    client._enterprise_tier = 2
    header = json.loads(client._catalog_model_header())
    assert header[11] is None
    assert header[12] == 2
