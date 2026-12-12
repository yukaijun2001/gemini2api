"""The panel can serve the bundled browser extension used for account import."""

import io
import json
import zipfile

from app.config import settings
from app.routers import admin


ADMIN = {"Authorization": "Bearer sk-plugin-bundle-admin"}


def _download(client):
    response = client.get("/admin/plugin/download", headers=ADMIN)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/zip"
    assert "gemini2api-plugin.zip" in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "no-store"
    return zipfile.ZipFile(io.BytesIO(response.content))


def test_plugin_bundle_requires_the_admin_key(client, monkeypatch):
    monkeypatch.setattr(settings, "admin_api_key", "sk-plugin-bundle-admin")
    assert client.get("/admin/plugin/download").status_code == 401


def test_plugin_bundle_contains_the_installable_extension(client, monkeypatch):
    monkeypatch.setattr(settings, "admin_api_key", "sk-plugin-bundle-admin")

    with _download(client) as archive:
        names = set(archive.namelist())
        assert {
            "manifest.json",
            "background.js",
            "panel-bridge.js",
            "popup.html",
            "popup.js",
            "options.html",
            "options.js",
            "api.js",
            "cookies.js",
            "i18n.js",
            "sync.js",
            "icons/icon16.png",
            "icons/icon48.png",
            "icons/icon128.png",
            "_locales/zh_CN/messages.json",
            "LICENSE",
        } <= names
        assert all(not name.startswith("/") and ".." not in name.split("/") for name in names)
        assert all("__pycache__" not in name for name in names)

        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["manifest_version"] == 3
        assert manifest["version"] == "1.4.6"
        assert "cookies" in manifest["permissions"] and "scripting" in manifest["permissions"]
        assert manifest["content_scripts"] == [{
            "matches": ["http://*/*", "https://*/*"],
            "js": ["panel-bridge.js"],
            "run_at": "document_idle",
        }]
        assert "importFromPanel" in archive.read("background.js").decode()
        assert "openPopupTab" in archive.read("background.js").decode()
        assert "importFromPanel(proxy" in archive.read("background.js").decode()
        assert 'type: "create-account"' in archive.read("panel-bridge.js").decode()
        assert "data.proxy" in archive.read("panel-bridge.js").decode()
        assert "payload.proxy" in archive.read("api.js").decode()
        assert 'id="createAccount"' in archive.read("popup.html").decode()
        assert 'type: "create-account"' in archive.read("popup.js").decode()
        cookies_js = archive.read("cookies.js").decode()
        assert "storeId: resolved.storeId" in cookies_js
        assert "getAllCookieStores" in cookies_js
        assert "readGeminiPageIdentity" in cookies_js
        assert "expected_email" in archive.read("api.js").decode()
        messages = json.loads(archive.read("_locales/zh_CN/messages.json"))
        assert "createAccountBtn" in messages
        assert "confirmCreateAnotherAccount" in messages

        # The license's Required Notice is intentionally preserved; runtime files
        # must not carry promotional or repository links.
        for name in names - {"LICENSE"}:
            if name.endswith((".js", ".json", ".html")):
                text = archive.read(name).decode("utf-8", "replace")
                assert "github.com" not in text and "githubusercontent.com" not in text


def test_missing_plugin_bundle_returns_a_clear_404(client, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "admin_api_key", "sk-plugin-bundle-admin")
    monkeypatch.setattr(admin, "PLUGIN_DIR", tmp_path / "missing")

    response = client.get("/admin/plugin/download", headers=ADMIN)

    assert response.status_code == 404
    assert response.json()["error"]["type"] == "not_found"
