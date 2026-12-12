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
        'id="importNowBtn"',
        'id="manualImportBtn"',
        'id="pluginZipInput"',
        'id="pluginManualPanel"',
        'id="pluginManualFile"',
        'id="copyExtensionsUrlBtn"',
        'id="retryDetectPluginBtn"',
        'id="plugin-import-proxy"',
        'id="pluginImportStatus"',
        'id="downloadPluginBtn"',
        'id="copyPanelUrlBtn"',
        'id="copyAdminKeyBtn"',
        'id="openPluginBtn"',
    ):
        assert marker in accounts

    app_js = (ROOT / "static" / "app" / "app.js").read_text(encoding="utf-8")
    for marker in (
        "downloadPluginBundle",
        "downloadPluginForManualInstall",
        "pluginDownloadHeaderBtn",
        "importPluginNow",
        "openLocalPluginPicker",
        "handleLocalPluginFile",
        "copyExtensionsUrl",
        "retryDetectPlugin",
        "finishPluginImport",
        "/admin/plugin/download",
        "gemini2api:import-now",
        "gemini2api:import-result",
        "gemini2api:open-plugin",
        "gemini2api:plugin-ready",
        "pluginBridgeDetected",
        "getToken",
    ):
        assert marker in app_js

    bridge = (ROOT / "plugin" / "gemini2api-plugin" / "panel-bridge.js").read_text(encoding="utf-8")
    assert "gemini2api:ping" in bridge
    assert "open-side-panel" in bridge
    assert 'type: "create-account"' in bridge


def test_plugin_import_labels_exist_in_all_six_languages():
    i18n = (ROOT / "static" / "app" / "i18n.js").read_text(encoding="utf-8")
    keys = [
        "accounts.pluginImport",
        "accounts.pluginImportTitle",
        "accounts.pluginImportIntro",
        "accounts.pluginProxyLabel",
        "accounts.pluginProxyHint",
        "accounts.pluginStepDownload",
        "accounts.pluginStepLogin",
        "accounts.pluginStepConfig",
        "accounts.pluginStepPush",
        "accounts.pluginDownload",
        "accounts.pluginDownloaded",
        "accounts.pluginDownloadFailed",
        "accounts.copyPanelUrl",
        "accounts.copyAdminKey",
        "accounts.openGemini",
        "accounts.openPlugin",
        "accounts.pluginOpenHint",
        "accounts.pluginDetected",
        "accounts.pluginNotDetected",
        "accounts.pluginCopyOk",
        "accounts.pluginCopyFailed",
        "accounts.pluginApiKeyMissing",
        "accounts.pluginKeyHint",
        "accounts.pluginPermissionHint",
        "accounts.pluginImportNow",
        "accounts.pluginManualImport",
        "accounts.pluginManualInstallHint",
        "accounts.copyExtensionsUrl",
        "accounts.retryDetectPlugin",
        "accounts.selectedPluginFile",
        "accounts.pluginZipRequired",
        "accounts.extensionsPageCopied",
        "accounts.pluginDetectedAfterRetry",
        "accounts.pluginStillNotDetected",
        "accounts.pluginRefreshingPanel",
        "accounts.pluginImporting",
        "accounts.pluginImportOk",
        "accounts.pluginImportFailed",
        "accounts.pluginImportNoPlugin",
    ]
    for key in keys:
        assert i18n.count(f"'{key}'") == 6, f"{key} must exist in all six language blocks"
