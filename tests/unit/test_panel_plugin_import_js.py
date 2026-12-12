"""Exercise the panel-side download/open helpers with a small DOM stub."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest


APP = Path(__file__).resolve().parents[2] / "static" / "app" / "app.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node not available")


def _run(tmp_path, scenario):
    source = APP.read_text(encoding="utf-8")
    names = (
        "pingPluginBridge",
        "updatePluginBridgeStatus",
        "openPluginImportModal",
        "closePluginImportModal",
        "downloadPluginBundle",
        "copyPanelOrigin",
        "copyAdminKey",
        "openPluginSidePanel",
        "setPluginImportStatus",
        "handlePluginMessage",
        "finishPluginImport",
        "importPluginNow",
        "openLocalPluginPicker",
        "handleLocalPluginFile",
        "retryDetectPlugin",
        "requestPluginPanelReload",
        "restorePluginImportAfterReload",
    )
    helpers = []
    for name in names:
        match = re.search(rf"^(?:async )?function {name}\(.*?\n\}}", source, re.M | re.S)
        assert match, name
        helpers.append(match.group())

    stub = r"""
        import assert from 'node:assert/strict';
        let pluginBridgeDetected = false;
        const PLUGIN_RELOAD_PENDING_KEY = 'gemini2api:plugin-reload-pending';
        const toasts = [], messages = [], fetchCalls = [], clicks = [];
        const elements = {};
        const t = key => key;
        const formatFileSize = n => n + ' B';
        const getToken = () => 'admin-token';
        const copyToClipboard = async value => { messages.push(['copy', value]); return true; };
        const showToast = (...args) => toasts.push(args);
        const loadAccounts = async () => {};
        const loadDashboard = async () => {};
        const makeElement = () => ({
            innerHTML: '', disabled: false, textContent: '', className: '',
            classList: { active: false, add(value) { this.active = value === 'active'; },
                         remove(value) { if (value === 'active') this.active = false; } },
        });
        const window = {
            location: { origin: 'https://panel.test' },
            postMessage: (...args) => messages.push(['post', ...args]),
            addEventListener() {},
        };
        const document = {
            getElementById(id) { return elements[id] ||= makeElement(); },
            body: { appendChild() {} },
            createElement(tag) { return { tag, click() { clicks.push(tag); }, remove() {} }; },
        };
        const URL = { createObjectURL: () => 'blob:test', revokeObjectURL() {} };
        const sessionStore = new Map();
        const sessionStorage = {
            getItem: key => sessionStore.get(key) ?? null,
            setItem: (key, value) => sessionStore.set(key, String(value)),
            removeItem: key => sessionStore.delete(key),
        };
        let reloads = 0;
        window.sessionStorage = sessionStorage;
        window.location.reload = () => { reloads += 1; };
        const fetch = async (...args) => {
            fetchCalls.push(args);
            return { ok: true, blob: async () => ({}) };
        };
        const setTimeout = fn => { fn(); return 1; };
    """
    script = tmp_path / "plugin-panel.mjs"
    script.write_text("\n".join([stub, *helpers, scenario]), encoding="utf-8")
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_download_uses_admin_auth_and_a_zip_filename(tmp_path):
    _run(tmp_path, r"""
        await downloadPluginBundle();
        assert.equal(fetchCalls[0][0], '/admin/plugin/download');
        assert.equal(fetchCalls[0][1].headers.Authorization, 'Bearer admin-token');
        assert.equal(elements.downloadPluginBtn.disabled, false);
        assert.deepEqual(clicks, ['a']);
        assert.deepEqual(toasts.at(-1), ['accounts.pluginDownloaded', 'success']);
    """)


def test_open_plugin_posts_the_bridge_event_and_reports_detection(tmp_path):
    _run(tmp_path, r"""
        openPluginSidePanel();
        assert.deepEqual(messages.at(-1), [
            'post', { source: 'gemini2api-panel', type: 'gemini2api:open-plugin' }, 'https://panel.test',
        ]);
        assert.deepEqual(toasts.at(-1), ['accounts.pluginNotDetected', 'warning']);

        pluginBridgeDetected = true;
        updatePluginBridgeStatus();
        assert.equal(elements.pluginBridgeStatus.textContent, 'accounts.pluginDetected');
        assert.match(elements.pluginBridgeStatus.className, /ok/);
        openPluginImportModal();
        assert.equal(elements.pluginImportModal.classList.active, true);
        openPluginSidePanel();
        assert.deepEqual(toasts.at(-1), ['accounts.pluginOpenHint', 'info']);
    """)


def test_one_click_import_round_trip_updates_status_and_reloads(tmp_path):
    _run(tmp_path, r"""
        pluginBridgeDetected = true;
        importPluginNow();
        assert.equal(elements.importNowBtn.disabled, true);
        assert.equal(elements.pluginImportStatus.textContent, 'accounts.pluginImporting');
        assert.deepEqual(messages.at(-1), [
            'post', { source: 'gemini2api-panel', type: 'gemini2api:import-now' }, 'https://panel.test',
        ]);

        finishPluginImport({ ok: true, accountId: 'account-0' });
        assert.equal(elements.importNowBtn.disabled, false);
        assert.equal(elements.pluginImportStatus.textContent, 'accounts.pluginImportOk (account-0)');
        assert.deepEqual(toasts.at(-1), ['accounts.pluginImportOk (account-0)', 'success']);

        finishPluginImport({ ok: false, error: 'bad' });
        assert.match(elements.pluginImportStatus.textContent, /accounts\.pluginImportFailed: bad/);
        assert.deepEqual(toasts.at(-1), ['accounts.pluginImportFailed: bad', 'error']);
    """)


def test_plugin_ready_message_enables_the_bridge(tmp_path):
    _run(tmp_path, r"""
        handlePluginMessage({
            source: window,
            origin: 'https://panel.test',
            data: { source: 'gemini2api-plugin', type: 'gemini2api:plugin-ready' },
        });
        assert.equal(pluginBridgeDetected, true);
        assert.equal(elements.pluginBridgeStatus.textContent, 'accounts.pluginDetected');
    """)


def test_one_click_import_passes_the_proxy_when_filled(tmp_path):
    _run(tmp_path, r"""
        pluginBridgeDetected = true;
        document.getElementById('plugin-import-proxy').value = 'host:8080:user:pass';
        importPluginNow();
        assert.deepEqual(messages.at(-1), [
            'post',
            {
                source: 'gemini2api-panel',
                type: 'gemini2api:import-now',
                proxy: 'host:8080:user:pass',
            },
            'https://panel.test',
        ]);
    """)


def test_manual_plugin_import_opens_the_local_zip_picker(tmp_path):
    _run(tmp_path, r"""
        const input = document.getElementById('pluginZipInput');
        let clicked = false;
        input.click = () => { clicked = true; };
        openLocalPluginPicker();
        assert.equal(clicked, true);
    """)


def test_manual_plugin_file_shows_the_selected_zip(tmp_path):
    _run(tmp_path, r"""
        const input = { files: [{ name: 'gemini2api-plugin.zip', size: 2048 }] };
        handleLocalPluginFile(input);
        assert.equal(document.getElementById('pluginManualPanel').hidden, false);
        assert.match(
            document.getElementById('pluginManualFile').textContent,
            /gemini2api-plugin\.zip/,
        );
    """)


def test_retry_detect_refreshes_panel_when_extension_was_loaded_after_page(tmp_path):
    _run(tmp_path, r"""
        retryDetectPlugin();
        assert.equal(reloads, 1);
        assert.equal(window.sessionStorage.getItem('gemini2api:plugin-reload-pending'), '1');
    """)


def test_pending_reload_restores_dialog_and_probes_bridge(tmp_path):
    _run(tmp_path, r"""
        window.sessionStorage.setItem('gemini2api:plugin-reload-pending', '1');
        restorePluginImportAfterReload();
        assert.equal(window.sessionStorage.getItem('gemini2api:plugin-reload-pending'), null);
        assert.equal(elements.pluginImportModal.classList.active, true);
        assert.deepEqual(messages.at(-1), [
            'post', { source: 'gemini2api-panel', type: 'gemini2api:ping' }, 'https://panel.test',
        ]);
    """)
