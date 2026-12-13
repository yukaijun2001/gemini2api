"""Account model probe UI: provider labels, provenance, and per-account refresh."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


_APP = Path(__file__).resolve().parents[2] / "static" / "app" / "app.js"
_NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(_NODE is None, reason="Node not available")


def _run(tmp_path, scenario):
    source = _APP.read_text(encoding="utf-8")
    names = (
        "_modelProbeCount", "_modelProbeMessage", "_accountModelProbeDetails", "_accountTierBadge",
        "_accountCookieSetTag", "_accountEmailMismatchTag", "_modelProbeButtonLabel", "_setModelProbeButton",
        "probeAccountModels", "loadAccounts",
    )
    helpers = []
    for name in names:
        match = re.search(rf"^(?:async )?function {name}\(.*?\n\}}", source, re.M | re.S)
        assert match, name
        helpers.append(match.group())
    stub = """
        import assert from 'node:assert/strict';
        const modelProbesInFlight = new Set();
        const toasts = [], elements = {};
        const t = key => key;
        const formatNumber = String;
        const formatDate = value => value || '-';
        const escapeHtml = value => String(value ?? '').replaceAll('&', '&amp;')
            .replaceAll('<', '&lt;').replaceAll('>', '&gt;');
        const escapeAttr = value => escapeHtml(value).replaceAll('"', '&quot;');
        const showToast = (...args) => toasts.push(args);
        const document = {getElementById(id) { return elements[id]; }};
        let accountsCache = [];
        const _modelBreakerBanner = () => '';
    """
    script = tmp_path / "panel-probe.mjs"
    script.write_text("\n".join([stub, *helpers, scenario]), encoding="utf-8")
    result = subprocess.run([_NODE, str(script)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_probe_renders_real_labels_separately_from_thinking_levels(tmp_path):
    _run(tmp_path, r"""
        const probe = {
            status: 'ok', models: ['gemini-4-neon', 'gemini-4-carbon', 'model-without-label'],
            model_names: {'gemini-4-neon': '4 Neon', 'gemini-4-carbon': '4 <Carbon>'},
            last_success_at: '2026-12-11T01:02:03Z',
            thinking_levels: ['low', 'medium', 'high', 'unexpected-level'], thinking_levels_source: 'gateway',
        };
        const [models, thinking] = _accountModelProbeDetails(probe)
            .split('accounts.modelProbe.thinking</span>');
        assert.match(models, /<span title="gemini-4-neon">4 Neon<\/span>/);
        assert.match(models, /4 &lt;Carbon&gt;/);
        assert.match(models, /model-without-label/);
        assert.match(models, /<time datetime="2026-12-11T01:02:03Z">/);
        assert.doesNotMatch(models, /thinkingLevel/);
        assert.match(thinking, /settings.thinkingLevel.low \/ settings.thinkingLevel.medium \/ settings.thinkingLevel.high/);
        assert.match(thinking, /accounts.modelProbe.thinkingHint/);
        assert.doesNotMatch(thinking, /unexpected-level/);
    """)


def test_card_distinguishes_last_result_from_unknown_and_supports_old_server(tmp_path):
    _run(tmp_path, """
        const stale = {status: 'stale', models: ['gemini-4-neon'], model_names: {'gemini-4-neon': '4 Neon'}};
        const unknown = {status: 'unknown', models: [], thinking_levels_source: 'disabled'};
        assert.match(_accountModelProbeDetails(stale), /4 Neon/);
        assert.match(_accountModelProbeDetails(stale), /accounts.modelProbe.stale/);
        assert.equal(_modelProbeCount(stale), '1 · accounts.modelProbe.previous');
        assert.equal(_modelProbeCount(unknown), '—');
        assert.match(_accountModelProbeDetails(unknown), /accounts.modelProbe.thinkingDisabled/);
        const card = elements.accountsList = {innerHTML: '', querySelectorAll: () => []};
        const _accountKeepaliveTag = () => '';
        const _accountHealthRow = _accountKeepaliveTag, _accountEmptyRow = _accountKeepaliveTag;
        const getStatusBadge = _accountKeepaliveTag, maskString = _accountKeepaliveTag;
        const account = {id: 'test', label: 'A', models: ['old-fallback']};
        async function apiCall() { return {accounts: [account]}; }
        await loadAccounts();
        assert.match(card.innerHTML, /old-fallback/);
        assert.match(card.innerHTML, /account-tier-badge[^>]*>accounts[.]tierUnknown/);
        assert.doesNotMatch(card.innerHTML, /accounts.tierFree/);
        assert.doesNotMatch(card.innerHTML, /cookie-set-tag/);
        account.full_cookie_set = false;
        await loadAccounts();
        assert.match(card.innerHTML, /cookie-set-tag/);
        assert.match(card.innerHTML, /accounts.cookieSetIncomplete/);
        account.full_cookie_set = true;
        await loadAccounts();
        assert.doesNotMatch(card.innerHTML, /cookie-set-tag/);
        assert.doesNotMatch(card.innerHTML, /acc-probe-models-btn/);
        account.model_probe = unknown;
        await loadAccounts();
        assert.match(card.innerHTML, /accounts.modelProbe.unknown/);
        assert.match(card.innerHTML, /acc-probe-models-btn/);
        assert.doesNotMatch(card.innerHTML, /old-fallback/);
    """)


@pytest.mark.parametrize("tier_fields, tier_key", [
    ({"tier": "ultra"}, "accounts.tierUltra"),
    ({"tier": "unknown"}, "accounts.tierUnknown"),
    ({}, "accounts.tierFree"),  # legacy server without tier in the probe response
])
def test_manual_refresh_updates_current_card_after_rerender(tmp_path, tier_fields, tier_key):
    _run(tmp_path, f"const tierFields = {json.dumps(tier_fields)}, tierKey = {json.dumps(tier_key)};\n" + """
        const id = 'A?#', calls = [], details = {};
        const createButton = () => {
            const label = {}, badge = {outerHTML: _accountTierBadge('free')};
            const targets = {'.account-probe-details': details, '.account-tier-badge': badge};
            return {
                dataset: {accountId: id, accountLabel: 'Main'}, label, badge, attrs: {},
                querySelector: () => label,
                setAttribute(name, value) { this.attrs[name] = value; },
                closest: () => ({querySelector: selector => targets[selector]}),
            };
        };
        let current = createButton();
        elements.accountsList = {querySelectorAll: () => [current]};
        elements['pg-model'] = {dataset: {}};
        let complete;
        function apiCall(...args) {
            calls.push(args);
            return new Promise(resolve => { complete = resolve; });
        }
        const original = current;
        const request = probeAccountModels(current);
        assert.equal(original.attrs['aria-disabled'], 'true');
        current = createButton();
        await probeAccountModels(current);
        assert.deepEqual(calls, [['POST', '/admin/accounts/A%3F%23/probe-models']]);
        complete({...tierFields, model_probe: {status: 'ok', models: ['gemini-4-neon'], model_names: {'gemini-4-neon': '4 Neon'}}});
        await request;
        assert.match(details.innerHTML, /4 Neon/);
        assert.match(original.badge.outerHTML, /accounts.tierFree/);
        assert.ok(current.badge.outerHTML.includes(`>${tierKey}</span>`), current.badge.outerHTML);
        assert.equal(current.attrs['aria-disabled'], 'false');
        assert.equal(current.label.textContent, 'accounts.modelProbe.refresh');
        assert.equal(elements['pg-model'].dataset.refreshModels, 'true');
        assert.deepEqual(toasts, [['Main: accounts.modelProbe.confirmed', 'success']]);
    """)
