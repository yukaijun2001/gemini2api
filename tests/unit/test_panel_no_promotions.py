"""The management panel does not ship promotional UI or release text."""

import re
import shutil
import subprocess

import pytest


@pytest.mark.parametrize("path", [
    "/index.html", "/login.html", "/components/header.html", "/components/sidebar.html",
    "/components/section-dashboard.html", "/components/section-dashboard.css", "/app/app.js",
])
def test_management_panel_does_not_link_to_or_load_promotions(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert not re.search(
        r"(?:github(?:usercontent)?\.com|fa-github|qrCardsContainer|qr-config\.json|lightbox|sponsor-qr)",
        response.text, re.IGNORECASE,
    )


@pytest.mark.skipif(shutil.which("node") is None, reason="Node not available")
def test_update_dialog_keeps_local_deploy_command_but_ignores_release_content(client, tmp_path):
    dashboard = client.get("/components/section-dashboard.html").text
    for element in ('id="checkUpdateBtn"', 'id="uptime-display"'):
        assert element in dashboard

    app_js = client.get("/app/app.js").text
    functions = []
    for name in ("escapeHtml", "checkForUpdate", "updateCheckButton", "handleCheckUpdate"):
        match = re.search(rf"^(?:async )?function {name}\(.*?\n\}}", app_js, re.M | re.S)
        assert match, name
        functions.append(match.group())

    script = tmp_path / "update-dialog.mjs"
    script.write_text("\n".join([r"""
        import assert from 'node:assert/strict';
        let updateInfo = null;
        const requests = [], modals = [];
        const buttonText = {};
        const button = {classList: {add() {}, remove() {}}, querySelector: () => buttonText};
        const t = key => key;
        const document = {
            getElementById: () => button,
            body: {appendChild: element => modals.push(element)},
            createElement: () => ({
                style: {}, addEventListener() {}, querySelector: () => ({}),
                set textContent(text) {
                    this.innerHTML = text.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;');
                },
            }),
        };
        async function apiCall(method, path) {
            requests.push([method, path]);
            return {
                has_update: true, latest: '2.0.1<em>extra</em>',
                release_notes: 'sponsor-card-marker', update_url: 'https://github.com/example/repo',
            };
        }
    """, *functions, r"""
        await handleCheckUpdate();
        assert.deepEqual(requests, [['GET', '/admin/check-update']]);
        assert.equal(button.disabled, false);
        await handleCheckUpdate();
        assert.equal(modals.length, 1);
        assert.match(modals[0].innerHTML, /2\.0\.1&lt;em&gt;extra&lt;\/em&gt;/);
        assert.match(modals[0].innerHTML, />\.\/deploy\.sh<\/code>/);
        assert.doesNotMatch(modals[0].innerHTML, /sponsor-card-marker|github\.com/);
    """]), encoding="utf-8")
    result = subprocess.run(["node", str(script)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
