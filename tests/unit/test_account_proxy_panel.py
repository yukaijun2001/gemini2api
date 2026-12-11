"""Panel controls for editing an existing account's proxy."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
HTML = ROOT / "static" / "components" / "section-accounts.html"
APP = ROOT / "static" / "app" / "app.js"
I18N = ROOT / "static" / "app" / "i18n.js"


def test_account_card_and_modal_expose_proxy_editing():
    html = HTML.read_text(encoding="utf-8")
    app = APP.read_text(encoding="utf-8")

    for marker in (
        'id="editProxyModal"',
        'id="edit-proxy-input"',
        'id="edit-proxy-clear"',
        'id="confirmEditProxy"',
        'id="edit-proxy-current"',
    ):
        assert marker in html, marker

    for marker in (
        "acc-proxy-btn",
        "openEditProxyModal",
        "submitEditProxy",
        "data-account-proxy",
        "/proxy",
    ):
        assert marker in app, marker


def test_proxy_edit_labels_exist_in_all_six_languages():
    i18n = I18N.read_text(encoding="utf-8")
    keys = (
        "accounts.editProxy",
        "accounts.currentProxy",
        "accounts.noProxy",
        "accounts.editProxyHint",
        "accounts.clearProxy",
        "accounts.proxyNoChange",
        "accounts.proxyUpdated",
        "accounts.proxyUpdateFailed",
    )
    for key in keys:
        assert i18n.count(f"'{key}'") == 6, key
