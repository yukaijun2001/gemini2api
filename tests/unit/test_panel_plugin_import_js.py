"""Exercise the three-step extension setup wizard with a tiny DOM stub."""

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
        "openPluginImportModal",
        "closePluginImportModal",
        "downloadPluginBundle",
        "openPluginSidePanel",
        "handlePluginMessage",
        "restorePluginImportAfterReload",
        "_extensionsUrl",
        "openPluginDirectoryPicker",
        "handlePluginDirectorySelection",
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
        const PLUGIN_OPEN_PENDING_KEY = 'gemini2api:plugin-open-pending';
        const messages = [], fetchCalls = [], clicks = [], opened = [];
        const elements = {};
        const t = key => key;
        const getToken = () => 'admin-token';
        const showToast = () => {};
        const makeElement = () => ({
            innerHTML: '', disabled: false, textContent: '', className: '', href: '',
            click() { clicks.push(this.id); },
            classList: { active: false, add(value) { this.active = value === 'active'; },
                         remove(value) { if (value === 'active') this.active = false; } },
            querySelectorAll() { return []; },
        });
        const window = {
            location: { origin: 'https://panel.test', reload() {} },
            sessionStorage: (() => {
                const values = new Map();
                return {
                    getItem(key) { return values.get(key) ?? null; },
                    setItem(key, value) { values.set(key, value); },
                    removeItem(key) { values.delete(key); },
                };
            })(),
            postMessage: (...args) => messages.push(args),
            open: (...args) => opened.push(args),
            addEventListener() {},
        };
        const document = {
            getElementById(id) {
                if (!elements[id]) {
                    elements[id] = makeElement();
                    elements[id].id = id;
                }
                return elements[id];
            },
            body: { appendChild() {} },
            createElement(tag) { return { tag, click() { clicks.push(tag); }, remove() {} }; },
        };
        const URL = { createObjectURL: () => 'blob:test', revokeObjectURL() {} };
        const fetch = async (...args) => {
            fetchCalls.push(args);
            return { ok: true, blob: async () => ({}) };
        };
        const setTimeout = fn => { fn(); return 1; };
        const navigator = { userAgent: 'Chrome/120' };
    """
    script = tmp_path / "plugin-wizard.mjs"
    script.write_text("\n".join([stub, *helpers, scenario]), encoding="utf-8")
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_first_step_downloads_zip_using_admin_auth(tmp_path):
    _run(tmp_path, r"""
        await downloadPluginBundle();
        assert.equal(fetchCalls[0][0], '/admin/plugin/download');
        assert.equal(fetchCalls[0][1].headers.Authorization, 'Bearer admin-token');
        assert.equal(elements.downloadPluginBtn.disabled, false);
        assert.deepEqual(clicks, ['a']);
    """)


def test_opening_wizard_does_not_download_until_step_one(tmp_path):
    _run(tmp_path, r"""
        openPluginImportModal();
        assert.equal(elements.pluginImportModal.classList.active, true);
        assert.equal(fetchCalls.length, 0);
        assert.deepEqual(messages.at(-1), [
            { source: 'gemini2api-panel', type: 'gemini2api:ping' },
            'https://panel.test',
        ]);
    """)


def test_second_step_uses_current_chromium_extension_manager(tmp_path):
    _run(tmp_path, r"""
        assert.equal(_extensionsUrl(), 'chrome://extensions/');
        openPluginDirectoryPicker();
        assert.equal(clicks.at(-1), 'pluginDirectoryInput');
    """)


def test_second_step_uses_edge_extension_manager_for_edge(tmp_path):
    _run(tmp_path, r"""
        navigator.userAgent = 'Mozilla/5.0 Edg/120.0';
        assert.equal(_extensionsUrl(), 'edge://extensions/');
        const input = document.getElementById('pluginDirectoryInput');
        input.files = [{ webkitRelativePath: 'plugin/manifest.json' }];
        assert.equal(handlePluginDirectorySelection(input), true);
        assert.equal(opened[0][0], 'edge://extensions/');
    """)


def test_cancelled_directory_picker_does_nothing(tmp_path):
    _run(tmp_path, r"""
        assert.equal(handlePluginDirectorySelection({ files: [], value: '' }), false);
        assert.equal(opened.length, 0);
        assert.equal(messages.length, 0);
    """)


def test_invalid_directory_is_rejected_without_opening_extension_manager(tmp_path):
    _run(tmp_path, r"""
        const input = { files: [{ webkitRelativePath: 'some-folder/readme.txt' }], value: 'selected' };
        assert.equal(handlePluginDirectorySelection(input), false);
        assert.equal(input.value, '');
        assert.equal(opened.length, 0);
    """)


def test_valid_plugin_directory_opens_extension_manager(tmp_path):
    _run(tmp_path, r"""
        const input = {
            files: [
                { webkitRelativePath: 'gemini2api-plugin/manifest.json' },
                { webkitRelativePath: 'gemini2api-plugin/background.js' },
            ],
            value: 'selected',
        };
        assert.equal(handlePluginDirectorySelection(input), true);
        assert.deepEqual(opened, [['chrome://extensions/', '_blank', 'noopener']]);
        assert.equal(input.value, '');
    """)


def test_third_step_opens_plugin_and_reloads_once_if_bridge_was_not_injected(tmp_path):
    _run(tmp_path, r"""
        openPluginSidePanel();
        assert.equal(window.sessionStorage.getItem(PLUGIN_OPEN_PENDING_KEY), '1');
        assert.equal(window.sessionStorage.getItem(PLUGIN_RELOAD_PENDING_KEY), '1');
        assert.equal(messages.length, 0);
    """)


def test_plugin_ready_after_reload_completes_step_three(tmp_path):
    _run(tmp_path, r"""
        let openedPlugin = false;
        window.postMessage = (...args) => {
            messages.push(args);
            if (args[0]?.type === 'gemini2api:open-plugin') openedPlugin = true;
        };
        window.sessionStorage.getItem = key => key === PLUGIN_OPEN_PENDING_KEY ? '1' : null;
        handlePluginMessage({
            source: window,
            origin: 'https://panel.test',
            data: { source: 'gemini2api-plugin', type: 'gemini2api:plugin-ready' },
        });
        assert.equal(pluginBridgeDetected, true);
        assert.equal(openedPlugin, true);
        assert.deepEqual(messages.at(-1), [
            { source: 'gemini2api-panel', type: 'gemini2api:open-plugin' },
            'https://panel.test',
        ]);
    """)
