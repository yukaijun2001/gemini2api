"""Browser turn readiness, tested entirely with in-process synthetic UI controls."""

import asyncio
import importlib.util
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    path = Path(__file__).resolve().parents[2] / "browser-worker" / "worker.py"
    spec = importlib.util.spec_from_file_location("worker_preparation_test", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    module.GEMINI_URL = "https://ui.invalid/app"
    module.DATA_DIR = tmp_path
    editor = SimpleNamespace(count=AsyncMock(return_value=1))
    page = SimpleNamespace(
        url=module.GEMINI_URL,
        is_closed=lambda: False,
        keyboard=SimpleNamespace(press=AsyncMock()),
        locator=lambda _: SimpleNamespace(last=editor),
    )
    module.slot = module.AccountBrowser(
        "slot",
        tmp_path,
        expected_email="PRIVATE_EMAIL",
        identity_verified=True,
        page=page,
        context=SimpleNamespace(close=AsyncMock()),
    )
    worker = module.worker
    worker._accounts["slot"] = module.slot
    worker._prepare_conversation = AsyncMock()
    worker._clear_restored_draft = AsyncMock()
    worker._dismiss_gemini_overlays = AsyncMock()
    worker._select_thinking_level = AsyncMock(return_value=True)
    worker._select_model = AsyncMock(return_value=True)
    worker._fill_composer = AsyncMock(side_effect=RuntimeError("stop before sending"))
    module.turn = module.GenerateRequest(
        prompt="PRIVATE_PROMPT", conversation_id="PRIVATE_CID", model="gemini-4-hydrogen", thinking_level="medium"
    )
    return module


def test_ready_after_selection_before_writing_and_never_under_timer(runtime, monkeypatch, caplog):
    async def run():
        caplog.set_level(logging.INFO, logger=runtime.logger.name)
        worker = runtime.worker
        # UI waits are instantaneous, not the application task that simulates backpressure.
        sleep = asyncio.sleep
        monkeypatch.setattr(runtime.asyncio, "sleep", AsyncMock())
        monkeypatch.setattr(runtime, "PREPARATION_TIMEOUT", 0.05, raising=False)
        stream = worker.generate_events(runtime.slot, runtime.turn)
        assert await anext(stream) == {"type": "start"}
        assert await anext(stream) == {"type": "ready"}
        worker._prepare_conversation.assert_awaited_once()
        worker._select_thinking_level.assert_awaited_once_with(runtime.slot.page, "medium", "gemini-4-hydrogen")
        worker._select_model.assert_awaited_once_with(runtime.slot.page, "gemini-4-hydrogen")
        worker._fill_composer.assert_not_awaited()
        await sleep(0.07)
        with pytest.raises(RuntimeError, match="stop before sending"):
            await anext(stream)
        worker._fill_composer.assert_awaited_once()
        assert not runtime.slot.lock.locked()
        assert all(
            f"stage={name}" in caplog.text for name in ("queue", "conversation", "thinking", "model", "composer")
        )
        assert "PRIVATE" not in caplog.text

    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True])
def test_preparation_stages_share_absolute_timeout_and_recycle(runtime, monkeypatch, caplog, stream):
    async def run():
        caplog.set_level(logging.INFO, logger=runtime.logger.name)
        worker, slot = runtime.worker, runtime.slot
        context = slot.context
        monkeypatch.setattr(runtime, "PREPARATION_TIMEOUT", 0.12, raising=False)

        async def wait(*args):
            await asyncio.sleep(0.08)
            return True

        worker._prepare_conversation = wait
        worker._select_thinking_level = wait
        if stream:
            response = await runtime.generate_account_stream("slot", runtime.turn)
            events = [json.loads(frame[6:]) async for frame in response.body_iterator]
            assert [e["type"] for e in events] == ["start", "error"]
            assert events[-1]["status_code"] == 504
        else:
            with pytest.raises(runtime.HTTPException) as exc:
                await runtime.generate_account("slot", runtime.turn, SimpleNamespace(receive=asyncio.Event().wait))
            assert exc.value.status_code == 504
        assert not slot.lock.locked() and slot.page is None
        context.close.assert_awaited_once()
        worker._select_model.assert_not_awaited()
        worker._fill_composer.assert_not_awaited()
        assert "stage=thinking" in caplog.text and "code=timeout" in caplog.text and "elapsed_ms=" in caplog.text
        assert "PRIVATE" not in caplog.text

    asyncio.run(run())


def test_timed_out_queue_does_not_release_lock_or_reset_active_turn(runtime, monkeypatch):
    async def run():
        slot = runtime.slot
        context = slot.context
        monkeypatch.setattr(runtime, "PREPARATION_TIMEOUT", 0.03, raising=False)
        async with slot.lock:
            stream = runtime.worker.generate_events(slot, runtime.turn)
            assert await anext(stream) == {"type": "start"}
            with pytest.raises(TimeoutError, match="preparation"):
                await asyncio.wait_for(anext(stream), timeout=0.4)
            assert slot.lock.locked() and slot.context is context
            context.close.assert_not_awaited()
        runtime.worker._prepare_conversation.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["model", "thinking"])
def test_unavailable_before_ready_has_explicit_422_and_content_free_log(runtime, caplog, stage):
    async def run():
        caplog.set_level(logging.INFO, logger=runtime.logger.name)
        worker = runtime.worker
        operation = worker._select_model if stage == "model" else worker._select_thinking_level
        operation.side_effect = runtime.PickerUnavailable("PRIVATE_MODEL" if stage == "model" else "Medium")
        code = "model_unavailable" if stage == "model" else "thinking_level_unavailable"
        response = await runtime.generate_account_stream("slot", runtime.turn)
        events = [json.loads(frame[6:]) async for frame in response.body_iterator]
        assert events == [{"type": "start"}, {"type": "error", "status_code": 422, "code": code}]
        assert f"stage={stage}" in caplog.text and f"code={code}" in caplog.text
        assert "PRIVATE" not in caplog.text and "elapsed_ms=" in caplog.text
        worker._fill_composer.assert_not_awaited()
        assert runtime.slot.page is not None and not runtime.slot.lock.locked()

    asyncio.run(run())


def _chat_page(runtime, link, count):
    slot = runtime.slot
    page = slot.page
    page.url = runtime.GEMINI_URL + "/previous12345678"
    button = SimpleNamespace(count=AsyncMock(return_value=int(link)), click=AsyncMock())
    page.locator = lambda _: SimpleNamespace(first=button)

    async def goto(url, **kwargs):
        page.url = url

    page.goto = AsyncMock(side_effect=goto)
    page.wait_for_selector = AsyncMock()
    runtime.worker._model_snapshot = AsyncMock(return_value=(count, ""))
    return page, button


@pytest.mark.parametrize("link", [False, True])
def test_new_chat_navigates_only_once_and_still_verifies_empty_page(runtime, monkeypatch, link):
    async def run():
        page, button = _chat_page(runtime, link, 0)
        if link:
            button.click.side_effect = runtime.PlaywrightTimeout("PRIVATE_CLICK")
        await runtime.worker._open_new_chat(runtime.slot)
        assert page.goto.await_count == 1 and page.goto.await_args.kwargs["timeout"] <= 7000
        assert page.wait_for_selector.await_args.kwargs["timeout"] <= 4000
        runtime.worker._model_snapshot.assert_awaited_with(page, runtime.worker._FRESH_CHAT_SELECTORS, strict=True)

    asyncio.run(run())


def test_new_chat_navigation_timeout_is_not_retried_or_misclassified(runtime):
    async def run():
        page, _ = _chat_page(runtime, False, 0)
        page.goto.side_effect = runtime.PlaywrightTimeout("PRIVATE_URL")
        with pytest.raises(TimeoutError) as caught:
            await runtime.worker._open_new_chat(runtime.slot)
        assert "PRIVATE" not in str(caught.value) and page.goto.await_count == 1
        runtime.worker._model_snapshot.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("stale", ["url", "messages", "unreadable"])
def test_fresh_chat_fails_closed_on_stale_or_unreadable_page(runtime, monkeypatch, stale):
    async def run():
        page, _ = _chat_page(runtime, False, int(stale == "messages"))
        if stale == "url":
            page.goto.side_effect = None  # SPA did not leave the old chat.
        if stale == "unreadable":
            runtime.worker._model_snapshot.side_effect = RuntimeError("cannot read DOM")
        monkeypatch.setattr(runtime, "NEW_CHAT_SETTLE_SECONDS", 0, raising=False)
        with pytest.raises((TimeoutError, RuntimeError)):
            await runtime.worker._open_new_chat(runtime.slot)
        assert page.goto.await_count == 1
        if stale != "url":
            runtime.worker._model_snapshot.assert_awaited_with(page, runtime.worker._FRESH_CHAT_SELECTORS, strict=True)

    asyncio.run(run())


@pytest.mark.parametrize("stale", ["url", "history", "ok"])
def test_picker_reload_preserves_verified_conversation_boundary(runtime, stale):
    async def run():
        page, _ = _chat_page(runtime, False, int(stale == "history"))
        page.url = runtime.GEMINI_URL

        async def reload(**kw):
            assert 0 < kw["timeout"] <= 7000
            if stale == "url":
                page.url += "/other123456789"

        page.reload = reload
        if stale == "ok":
            await runtime.worker._reload_picker(page)
            runtime.worker._model_snapshot.assert_awaited_once_with(
                page, runtime.worker._FRESH_CHAT_SELECTORS, strict=True
            )
        else:
            with pytest.raises(RuntimeError):
                await runtime.worker._reload_picker(page)

    asyncio.run(run())


def test_nonstream_wrapper_ignores_control_events(runtime):
    async def run():
        async def source(*args):
            yield {"type": "start"}
            yield {"type": "ready"}
            yield {"type": "final", "text": "answer"}

        runtime.worker.generate_events = source
        assert await runtime.worker.generate(runtime.slot, runtime.turn) == {"text": "answer"}

    asyncio.run(run())


@pytest.mark.parametrize("model", ["gemini-auto", "gemini-4-hydrogen"])
def test_unconfirmed_model_never_enters_ready_state(runtime, model):
    async def run():
        runtime.turn.model = model
        runtime.worker._select_model.return_value = False
        events = runtime.worker.generate_events(runtime.slot, runtime.turn)
        assert await anext(events) == {"type": "start"}
        with pytest.raises(RuntimeError, match="model selection failed"):
            await anext(events)
        runtime.worker._fill_composer.assert_not_awaited()

    asyncio.run(run())


def test_shorter_request_deadline_wins_even_for_direct_worker_call(runtime):
    async def run():
        async def stuck(*args):
            await asyncio.Event().wait()

        runtime.worker._prepare_conversation = stuck
        runtime.turn.timeout_ms = 1000
        async with asyncio.timeout(2):
            with pytest.raises(TimeoutError, match="preparation"):
                await runtime.worker.generate(runtime.slot, runtime.turn)
        assert not runtime.slot.lock.locked() and runtime.slot.page is None

    asyncio.run(run())


@pytest.mark.parametrize("disabled,expected", [(True, "model_unavailable"), (False, "thinking_level_unavailable")])
def test_missing_thinking_menu_does_not_hide_disabled_named_model(runtime, monkeypatch, disabled, expected):
    async def run():
        worker = runtime.worker
        page = runtime.slot.page
        item = SimpleNamespace(
            count=AsyncMock(return_value=1),
            get_attribute=AsyncMock(
                side_effect=lambda attr, **kw: "true"
                if attr == ("aria-disabled" if disabled else "aria-checked")
                else "false"
            ),
            is_disabled=AsyncMock(return_value=disabled),
            click=AsyncMock(),
        )
        absent = SimpleNamespace(count=AsyncMock(return_value=0))
        page.locator = lambda pattern: SimpleNamespace(
            filter=lambda **kw: SimpleNamespace(last=item if "menuitemradio" in pattern else absent)
        )
        page.get_by_role = lambda *a, **kw: SimpleNamespace(last=absent)
        monkeypatch.setattr(runtime.asyncio, "sleep", AsyncMock())
        page.evaluate = AsyncMock(return_value="clear")
        worker._open_mode_picker = AsyncMock(return_value=object())
        del worker._select_thinking_level
        response = await runtime.generate_account_stream("slot", runtime.turn)
        frames = [json.loads(f[6:]) async for f in response.body_iterator]
        assert frames == [{"type": "start"}, {"type": "error", "status_code": 422, "code": expected}]
        item.click.assert_not_awaited()
        worker._fill_composer.assert_not_awaited()
        worker._select_model.assert_not_awaited()
        assert not runtime.slot.lock.locked() and runtime.slot.page is page

    asyncio.run(run())


@pytest.mark.parametrize("prior", ["fresh", "used", "other_url", "prior_turn", "uncertain"])
def test_only_a_newly_loaded_and_proven_empty_home_can_skip_second_navigation(runtime, prior):
    async def run():
        page, link = _chat_page(runtime, True, 0)
        page.url = runtime.GEMINI_URL if prior != "other_url" else runtime.GEMINI_URL + "/old123456789"
        runtime.slot.unused_home = prior != "used"
        link.click.side_effect = runtime.PlaywrightTimeout("new chat button disabled")
        if prior == "prior_turn":
            runtime.worker._model_snapshot.side_effect = [(1, "earlier"), (0, "")]
        if prior == "uncertain":
            runtime.worker._model_snapshot.side_effect = RuntimeError("cannot read DOM")
        if prior == "uncertain":
            with pytest.raises(RuntimeError):
                await runtime.worker._open_new_chat(runtime.slot)
        else:
            await runtime.worker._open_new_chat(runtime.slot)
            assert page.goto.await_count == int(prior != "fresh")
            if prior == "fresh":
                link.click.assert_not_awaited()
                page.wait_for_selector.assert_awaited()
                assert runtime.worker._model_snapshot.await_args.kwargs["strict"]
                # On the next turn exactly the same URL is no longer proof.
                await runtime.worker._open_new_chat(runtime.slot)
                page.goto.assert_awaited_once()
        assert not runtime.slot.unused_home

    asyncio.run(run())
