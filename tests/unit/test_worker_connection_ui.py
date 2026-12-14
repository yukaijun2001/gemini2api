"""Synthetic UI checks only; no browser, account data, or network needed."""

import asyncio
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    monkeypatch.setenv("BROWSER_WORKER_KEY", "")
    monkeypatch.setenv("BROWSER_WORKER_DATA", str(tmp_path))
    monkeypatch.setenv("GEMINI_URL", "https://ui.invalid/app")
    path = Path(__file__).resolve().parents[2] / "browser-worker" / "worker.py"
    spec = importlib.util.spec_from_file_location("worker_connection_test", path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.asyncio, "sleep", AsyncMock())
    return mod


def _page(state):
    return SimpleNamespace(
        url="https://ui.invalid/app",
        evaluate=AsyncMock(return_value=state),
        inner_text=AsyncMock(return_value="普通问题：重新加载是什么意思？"),
        reload=AsyncMock(),
        wait_for_selector=AsyncMock(),
        is_closed=lambda: False,
    )


def test_reload_word_in_transcript_is_not_a_connection_banner(runtime):
    page = _page("clear")
    assert not asyncio.run(runtime.worker._recover_connection(page))
    assert not asyncio.run(runtime.worker._page_has_generation_error(page))
    page.inner_text.assert_not_awaited()
    page.reload.assert_not_awaited()


@pytest.mark.parametrize("stage", ["initial_read", "reload", "after_reload", "persisted", "invalid", "no_editor"])
def test_no_read_error_or_real_outage_is_reported_as_recovered(runtime, stage):
    page = _page("connection")
    err = runtime.PlaywrightError("PRIVATE_PAGE_CONTENT")
    if stage == "initial_read":
        page.evaluate.side_effect = err
    elif stage == "reload":
        page.reload.side_effect = err
    elif stage == "after_reload":
        page.evaluate.side_effect = ["connection", "clear", err]
    elif stage == "invalid":
        page.evaluate.return_value = None
    elif stage == "no_editor":
        page.wait_for_selector.side_effect = runtime.PlaywrightTimeout("PRIVATE_PAGE_CONTENT")
    with pytest.raises(TimeoutError) as result:
        asyncio.run(runtime.worker._recover_connection(page))
    assert "PRIVATE_PAGE_CONTENT" not in str(result.value)
    assert page.reload.await_count == int(stage not in ("initial_read", "invalid"))


def test_connection_requires_stable_clear_and_composer_before_reporting_success(runtime):
    page = _page("connection")
    page.evaluate.side_effect = ["connection", "clear", "connection", "clear", "clear"]
    assert asyncio.run(runtime.worker._recover_connection(page))
    assert page.evaluate.await_count == 5
    page.wait_for_selector.assert_awaited()
    page.reload.assert_awaited_once_with(wait_until="domcontentloaded", timeout=runtime.NAVIGATION_TIMEOUT_MS)


def test_notice_filter_uses_visible_status_not_user_text(runtime):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js not available")
    page = _page("connection")
    assert asyncio.run(runtime.worker._connection_banner(page))
    probe = page.evaluate.await_args.args[0]
    # Execute the actual evaluator in Node using only synthetic status elements.
    source = r"""
      const evaluate = eval('(' + JSON.parse(require('fs').readFileSync(0, 'utf8')) + ')');
      globalThis.window = {getComputedStyle: el => el.style, innerWidth:960, innerHeight:760};
      const test = ({text, hidden=false, chat=false, nested=false, width=160, opacity='1',role='alert',top=12}) => {
        const element = {
          innerText: text, isConnected:true,
          closest: selector => (hidden && selector.includes('aria-hidden')) || (chat && selector.includes('user-query')),
          querySelector: selector => nested && selector.includes('user-query'),
          getBoundingClientRect: () => ({width, height:24, top, left:12, bottom:top+24, right:12+width}),
          style: {display:'block', visibility:'visible', opacity}
        };
        globalThis.document = {body:{}, readyState:'complete', querySelectorAll: s => s.includes(role) ? [element] : []};
        return evaluate();
      };
      const text = 'Couldn’t connect\nReload';
      console.log(JSON.stringify([
        test({text}),test({text:'连接失败',role:'status'}),test({text:'Reload'}),
        test({text,chat:true}),test({text,nested:true}),test({text,hidden:true}),test({text,width:0}),
        test({text,opacity:'0'}),test({text,role:'unrelated'}),test({text,top:800}),test({text,top:-80}),
        test({text:'Hello there'}),test({text:'I seem to be encountering an error. Can I try something else for you?'})
      ]));
    """
    output = subprocess.run(
        [node, "-e", source], input=json.dumps(probe), text=True, capture_output=True, check=True, timeout=5
    )
    assert json.loads(output.stdout) == ["connection", "connection", *(["clear"] * 10), "generation"]


def _chat(runtime, page):
    slot = runtime.AccountBrowser("test", runtime.DATA_DIR, page=page, identity_verified=True, unused_home=True)
    page.goto = AsyncMock()
    page.locator = lambda _: SimpleNamespace(first=SimpleNamespace(count=AsyncMock(return_value=0)))
    return slot


def test_direct_new_chat_skips_click_and_landing_hint_but_checks_history(runtime):
    page = _page("clear")
    slot = _chat(runtime, page)
    page.locator = lambda _: pytest.fail("should not perform SPA navigation")
    runtime.worker._model_snapshot = AsyncMock(return_value=(0, ""))
    asyncio.run(runtime.worker._open_new_chat(slot, direct=True))
    assert not slot.unused_home
    page.goto.assert_awaited_once_with(
        runtime.GEMINI_URL, wait_until="domcontentloaded", timeout=runtime.NAVIGATION_TIMEOUT_MS
    )
    selectors = runtime.worker._model_snapshot.await_args.args[1]
    assert "user-query" in selectors and "message-content" in selectors
    assert runtime.worker._model_snapshot.await_args.kwargs["strict"]


@pytest.mark.parametrize("mode", ["normal", "direct", "reload"])
def test_unanswered_user_message_alone_is_not_an_empty_chat(runtime, monkeypatch, mode):
    page = _page("clear")
    slot = _chat(runtime, page)
    slot.unused_home = False
    monkeypatch.setattr(runtime, "NEW_CHAT_SETTLE_SECONDS", 0)

    async def visible(page, selectors, **kwargs):
        return (1, "STALE") if "user-query" in selectors else (0, "")

    runtime.worker._model_snapshot = visible
    if mode == "reload":
        with pytest.raises(RuntimeError):
            asyncio.run(runtime.worker._reload_picker(page))
    elif mode == "direct":
        with pytest.raises(TimeoutError):
            asyncio.run(runtime.worker._open_new_chat(slot, direct=True))
    else:
        with pytest.raises(TimeoutError):
            asyncio.run(runtime.worker._open_new_chat(slot))


def test_direct_new_chat_rechecks_url_after_history_read(runtime, monkeypatch):
    page = _page("clear")
    slot = _chat(runtime, page)
    monkeypatch.setattr(runtime, "NEW_CHAT_SETTLE_SECONDS", 0)

    async def drift(page, *a, **kw):
        page.url += "/some_other_chat"
        return 0, ""

    runtime.worker._model_snapshot = drift
    with pytest.raises(TimeoutError):
        asyncio.run(runtime.worker._open_new_chat(slot, direct=True))
    assert page.goto.await_count == 1
