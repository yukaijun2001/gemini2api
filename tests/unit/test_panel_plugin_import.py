"""Panel entry points for downloading and opening the account-import extension."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_panel_exposes_the_plugin_import_entry_and_bridge_marker():
    index = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    assert '<meta name="gemini2api-panel" content="1">' in index

    accounts = (ROOT / "static" / "components" / "section-accounts.html").read_text(encoding="utf-8")
    for marker in (
        'id="pluginDownloadHeaderBtn"',
        'id="pluginImportModal"',
        'id="downloadPluginBtn"',
        'id="manualImportBtn"',
        'id="pluginDirectoryInput"',
        'id="openPluginBtn"',
    ):
        assert marker in accounts
    assert 'type="file" id="pluginDirectoryInput" webkitdirectory directory multiple hidden' in accounts
    assert all(marker not in accounts for marker in (
        'id="importNowBtn"', 'id="pluginZipInput"', 'id="pluginManualPanel"',
        'id="pluginManualFile"', 'id="copyExtensionsUrlBtn"',
        'id="retryDetectPluginBtn"', 'id="plugin-import-proxy"',
        'id="pluginImportStatus"', 'id="copyPanelUrlBtn"', 'id="copyAdminKeyBtn"',
    ))
    modal = accounts.split('id="pluginImportModal"', 1)[1].split('<!-- Update Cookie Modal -->', 1)[0]
    assert modal.count('class="plugin-step-number"') == 3
    assert 'id="pluginImportTitle"' not in modal
    assert 'class="modal-header"' not in modal
    assert 'class="modal-footer"' not in modal

    app_js = (ROOT / "static" / "app" / "app.js").read_text(encoding="utf-8")
    for marker in (
        "downloadPluginBundle",
        "_extensionsUrl",
        "openPluginDirectoryPicker",
        "handlePluginDirectorySelection",
        "openPluginSidePanel",
        "pluginDownloadHeaderBtn",
        "/admin/plugin/download",
        "gemini2api:open-plugin",
        "gemini2api:plugin-ready",
        "pluginBridgeDetected",
        "getToken",
    ):
        assert marker in app_js
    for obsolete in ("function importPluginNow", "function finishPluginImport", "function retryDetectPlugin"):
        assert obsolete not in app_js

    bridge = (ROOT / "plugin" / "gemini2api-plugin" / "panel-bridge.js").read_text(encoding="utf-8")
    assert "gemini2api:ping" in bridge
    assert "open-side-panel" in bridge
    assert 'type: "create-account"' in bridge


def test_plugin_import_labels_exist_in_all_six_languages():
    i18n = (ROOT / "static" / "app" / "i18n.js").read_text(encoding="utf-8")
    keys = [
        "accounts.pluginDownloadEntry",
        "accounts.pluginWizardTitle",
        "accounts.pluginDownload",
        "accounts.pluginDownloadFailed",
        "accounts.openPlugin",
        "accounts.pluginManualImport",
        "accounts.pluginDirectoryInvalid",
    ]
    for key in keys:
        assert i18n.count(f"'{key}'") == 6, f"{key} must exist in all six language blocks"
