"""Regression tests: extension cookies must come from the selected Gemini tab/store."""
import shutil
import subprocess
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[2] / "plugin" / "gemini2api-plugin" / "cookies.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="Node not available")


def _run(tmp_path, scenario):
    source = PLUGIN.read_text(encoding="utf-8")
    names = (
        "isGeminiTab", "authUserFromTab", "resolveGeminiContext", "toSubmitCookie",
        "readAllGeminiCookies", "cookieValue", "readGeminiSession", "readGeminiPageIdentity",
    )
    import re
    functions = []
    for name in names:
        match = re.search(rf"^(?:async )?function {name}\(.*?\n\}}", source, re.M | re.S)
        assert match, name
        functions.append(match.group())

    prefix = r"""
      import assert from 'node:assert/strict';
      const GEMINI_HOST = 'gemini.google.com';
      const GEMINI_URL = 'https://gemini.google.com';
      const GEMINI_APP_URL = 'https://gemini.google.com/app';
      const COOKIE_PSID = '__Secure-1PSID';
      const COOKIE_PSIDTS = '__Secure-1PSIDTS';
      const GEMINI_OSID_COOKIES = ['OSID', '__Secure-OSID'];
      const GEMINI_CONTEXT_ERRORS = Object.freeze({NO_TAB:'no-gemini-tab', AMBIGUOUS:'ambiguous-gemini-tabs', NO_STORE:'gemini-cookie-store-unavailable', NO_IDENTITY:'gemini-page-identity-unavailable'});
      const calls = [];
      const tabs = [
        {id: 10, windowId: 1, active: false, cookieStoreId: 'store-A', url:'https://gemini.google.com/app'},
        {id: 20, windowId: 2, active: true, cookieStoreId: 'store-B', url:'https://gemini.google.com/u/2/app'},
      ];
      const chrome = {
        tabs: {
          async get(id) { const t = tabs.find(x=>x.id===id); if(!t) throw new Error(); return t; },
          async query(q) {
            calls.push(['tabs.query', q]);
            if (q.active) return [tabs[1]];
            return tabs.filter(t=>t.url.includes('gemini.google.com'));
          },
        },
        cookies: {
          async getAll(opts) { calls.push(['getAll', opts]); return [
            {name:'__Secure-1PSID', value:opts.storeId==='store-B'?'PSID-B':'PSID-A', domain:'.google.com', path:'/', hostOnly:false},
            {name:'__Secure-1PSIDTS', value:opts.storeId==='store-B'?'TS-B':'TS-A', domain:'.google.com', path:'/', hostOnly:false},
            {name:'OSID', value:'OSID-'+opts.storeId, domain:'gemini.google.com', path:'/', hostOnly:true},
          ]; },
          async get(opts) {
            calls.push(['get', opts]);
            return {name:opts.name, value:opts.storeId==='store-B'?(opts.name===COOKIE_PSID?'PSID-B':'TS-B'):(opts.name===COOKIE_PSID?'PSID-A':'TS-A'), domain:'.google.com', path:'/', hostOnly:false};
          },
          async getAllCookieStores() { return [{id:'store-A',tabIds:[10]},{id:'store-B',tabIds:[20]}]; },
        },
        scripting: { async executeScript(opts) { calls.push(['script', opts.target.tabId]); return [{result:'ultra@example.test'}]; } },
      };
      const console = {warn(){}};
    """
    script = tmp_path / "cookie-context.mjs"
    script.write_text("\n".join([prefix, *functions, scenario]), encoding="utf-8")
    result = subprocess.run([NODE, str(script)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_reads_cookie_store_and_authuser_from_selected_gemini_tab(tmp_path):
    _run(tmp_path, r"""
      const session = await readGeminiSession({tabId:20, windowId:2});
      assert.equal(session.psid, 'PSID-B');
      assert.equal(session.psidts, 'TS-B');
      assert.equal(session.authUser, 2);
      assert.equal(session.context.storeId, 'store-B');
      assert.deepEqual(calls.filter(x=>['getAll','get'].includes(x[0])).map(x=>x[1].storeId),
        ['store-B','store-B','store-B']);
      const email = await readGeminiPageIdentity(session.context);
      assert.equal(email, 'ultra@example.test');
      assert.deepEqual(calls.find(x=>x[0]==='script'), ['script',20]);
    """)


def test_ambiguous_gemini_tabs_fail_closed_instead_of_using_first_tab(tmp_path):
    _run(tmp_path, r"""
      tabs[1].active = false;
      chrome.tabs.query = async q => q.active ? [] : tabs;
      await assert.rejects(() => resolveGeminiContext(), /ambiguous-gemini-tabs/);
      assert.equal(calls.some(x=>x[0]==='getAll'), false);
    """)


def test_cookie_store_lookup_is_never_issued_without_a_store_id(tmp_path):
    _run(tmp_path, r"""
      tabs[1].cookieStoreId = '';
      chrome.cookies.getAllCookieStores = undefined;
      await assert.rejects(() => readGeminiSession({tabId:20}), /gemini-cookie-store-unavailable/);
      assert.equal(calls.some(x=>x[0]==='getAll'), false);
    """)
