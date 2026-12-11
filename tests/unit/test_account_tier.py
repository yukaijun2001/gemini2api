"""账号订阅等级：从 otAQ7b 的 payload[16]/[17] 自动探测。"""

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
    ([], [], ("free", 1, 0)),
    ([38], [82], ("free", 1, 0)),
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


def test_short_payload_is_free_unknown():
    assert gc._parse_account_tier([1]) == ("free", 1, 0)


def test_heartbeat_adopts_the_tier_even_before_models_are_applied():
    client = gc.GeminiWebClient(psid="p", psidts="t")
    body = _payload([8], [19])
    body[15] = [["9d8ca3786ebdfbea"]]  # gemini-3-pro，保证模型解析也成功
    raw = json.dumps([["wrb.fr", "otAQ7b", json.dumps(body), None, None, None, None, None]])

    assert client._parse_models_from_status(raw) is True
    assert client.account_tier == "pro"
    assert client.account_tier_code == 2
    assert client.enterprise_tier == 0


def test_panel_renders_a_tier_badge_and_has_all_labels():
    app = APP.read_text(encoding="utf-8")
    i18n = I18N.read_text(encoding="utf-8")
    assert "_accountTierBadge" in app
    assert "accounts.tier" in app
    for key in (
        "accounts.tier",
        "accounts.tierFree",
        "accounts.tierPlus",
        "accounts.tierPro",
        "accounts.tierUltra",
        "accounts.tierUnknown",
    ):
        assert i18n.count(f"'{key}'") == 6, key


def test_catalog_header_uses_full_features_and_build_label():
    client = gc.GeminiWebClient(psid="p", psidts="t")
    client._build_label = "boq_gemini-web-uiserver_test"

    header = json.loads(client._catalog_model_header())

    assert header[6] == "en"
    assert header[8] == [4, 33, 22, 5, 6, 8, 16, 19, 20, 38]
    assert header[16] == client._session_uuid
    assert header[17] == ["boq_gemini-web-uiserver_test"]


def test_adopting_a_session_token_records_the_build_label():
    client = gc.GeminiWebClient(psid="p", psidts="t")

    client._adopt_session_token("token", '{"cfb2h":"boq_test","SNlM0e":"token"}')

    assert client._build_label == "boq_test"
