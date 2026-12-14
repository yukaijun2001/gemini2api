"""Reproduce a Carbon follow-up after a connection warning, without a real browser."""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture
def runtime(monkeypatch):
    path = Path(__file__).resolve().parents[2] / "browser-worker" / "worker.py"
    spec = importlib.util.spec_from_file_location("worker_picker_readiness", path)
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, mod)
    spec.loader.exec_module(mod)
    return mod


class Menu:
    def __init__(self, clock, states):
        self.clock = clock
        self.states = states
        self.clicks = []
        self.keyboard = SimpleNamespace(press=AsyncMock())
        self.evaluate = AsyncMock(return_value="clear")
        self.reads = 0

    def locator(self, selector):
        self.reads += 1
        state = next(value for t, value in reversed(self.states) if self.clock[0] >= t)

        async def click(**kwargs):
            assert state == "enabled"
            self.clicks.append(self.clock[0])

        async def attr(key, **kwargs):
            if key == "aria-disabled":
                return "true" if state == "disabled" else "false"
            if key == "aria-busy":
                return "true" if state == "loading" else "false"
            if key == "aria-checked":
                return "true"

        item = SimpleNamespace(
            count=AsyncMock(return_value=int(state != "missing")),
            click=click,
            get_attribute=attr,
            is_disabled=AsyncMock(return_value=state == "disabled"),
        )
        return SimpleNamespace(filter=lambda **kw: SimpleNamespace(last=item))

    def get_by_role(self, *args, **kw):
        return SimpleNamespace(last=SimpleNamespace(count=AsyncMock(return_value=0)))


@pytest.mark.parametrize(
    "states",
    [
        [(0, "disabled"), (0.6, "enabled")],
        [(0, "disabled"), (0.2, "missing"), (0.9, "enabled")],
        [(0, "loading"), (1.4, "enabled")],
    ],
)
def test_picker_waits_for_current_visible_item_without_clicking_a_disabled_one(runtime, monkeypatch, states):
    clock = [0.0]

    async def advance(seconds):
        clock[0] += seconds

    monkeypatch.setattr(runtime.asyncio, "sleep", advance)
    page = Menu(clock, states)
    assert asyncio.run(runtime.worker._click_menu_item(page, "4 Carbon"))
    assert len(page.clicks) == 1 and states[-1][0] <= page.clicks[0] <= 3.5 and page.reads > 1


@pytest.mark.parametrize(
    "state,notice,kind",
    [("disabled", "clear", "unavailable"), ("disabled", "connection", "not_ready"), ("loading", "clear", "not_ready")],
)
def test_genuinely_disabled_option_never_activated(runtime, monkeypatch, state, notice, kind):
    clock = [0.0]

    async def advance(seconds):
        clock[0] += seconds

    monkeypatch.setattr(runtime.asyncio, "sleep", advance)
    page = Menu(clock, [(0, state)])
    page.evaluate.return_value = notice
    err = runtime.PickerUnavailable if kind == "unavailable" else TimeoutError
    with pytest.raises(err):
        asyncio.run(runtime.worker._click_menu_item(page, "4 Carbon"))
    assert not page.clicks and clock[0] <= 3.5


@pytest.mark.parametrize("degraded", [True, False])
def test_new_turn_does_not_reload_old_conversation(runtime, tmp_path, degraded):
    worker = runtime.worker
    page = SimpleNamespace()
    slot = runtime.AccountBrowser("synthetic", tmp_path, page=page, identity_verified=True)
    worker._connection_banner = AsyncMock(side_effect=[degraded, False, False])
    worker._recover_connection = AsyncMock(side_effect=AssertionError("must not operate on the old conversation"))
    worker._ensure_persistent_chat = AsyncMock()
    worker._open_new_chat = AsyncMock()
    worker._dismiss_gemini_overlays = AsyncMock()
    asyncio.run(worker._prepare_conversation(slot, ""))
    worker._open_new_chat.assert_awaited_once_with(slot, direct=degraded)
    assert worker._connection_banner.await_count >= 2


@pytest.mark.parametrize("stream", [True, False])
def test_unresolved_connection_never_reaches_picker_or_editor(runtime, tmp_path, stream):
    async def run():
        worker = runtime.worker
        page = SimpleNamespace(is_closed=lambda: False)
        slot = runtime.AccountBrowser(
            "synthetic", tmp_path, page=page, identity_verified=True, expected_email="synthetic@example.invalid"
        )
        worker._accounts["synthetic"] = slot
        worker._connection_banner = AsyncMock(return_value=True)
        worker._ensure_persistent_chat = AsyncMock()
        worker._open_new_chat = AsyncMock()
        worker._dismiss_gemini_overlays = AsyncMock()
        worker._clear_restored_draft = AsyncMock()
        worker._select_thinking_level = AsyncMock()
        worker._fill_composer = AsyncMock()
        request = runtime.GenerateRequest(prompt="你能为我做什么", model="gemini-4-carbon", thinking_level="low")
        if stream:
            response = await runtime.generate_account_stream("synthetic", request)
            frames = [json.loads(line[6:]) async for line in response.body_iterator]
            assert frames == [{"type": "start"}, {"type": "error", "status_code": 504, "code": "browser_not_ready"}]
        else:
            with pytest.raises(runtime.HTTPException) as raised:
                await runtime.generate_account("synthetic", request, SimpleNamespace(receive=asyncio.Event().wait))
            assert raised.value.status_code == 504 and raised.value.detail == {"code": "browser_not_ready"}
        worker._select_thinking_level.assert_not_awaited()
        worker._fill_composer.assert_not_awaited()
        assert not slot.lock.locked()

    asyncio.run(run())


@pytest.mark.parametrize("state", ["disabled", "enabled"])
def test_stale_opener_label_does_not_override_menu(runtime, monkeypatch, state):
    async def run():
        clock = [0.0]

        async def advance(s):
            clock[0] += s

        monkeypatch.setattr(runtime.asyncio, "sleep", advance)
        page = Menu(clock, [(0, state)])
        opener = SimpleNamespace(get_attribute=AsyncMock(return_value="Open mode picker, currently Carbon"))
        runtime.worker._wait_mode_picker = AsyncMock(return_value=opener)
        runtime.worker._open_mode_picker = AsyncMock(return_value=opener)
        if state == "disabled":
            with pytest.raises(runtime.PickerUnavailable):
                await runtime.worker._select_model_once(page, "gemini-4-carbon")
        else:
            assert await runtime.worker._select_model_once(page, "gemini-4-carbon")
        assert page.reads > 0 and not page.clicks

    asyncio.run(run())


def test_auto_picker_hides_thinking_until_requested_enabled_model_selected(runtime, monkeypatch):
    """A loaded Auto picker can enable Carbon without exposing the thinking menu yet."""

    async def run():
        worker = runtime.worker
        page = SimpleNamespace(keyboard=SimpleNamespace(press=AsyncMock()))
        active = ["Auto"]
        actions = []

        def option(label):
            async def click(**kwargs):
                actions.append(label)
                if label == "4 Carbon":
                    active[0] = label

            async def attr(key, **kwargs):
                return "true" if key == "aria-checked" and (label == active[0] or label == "Low") else "false"

            return SimpleNamespace(click=click, get_attribute=attr)

        async def read(_page, label, role):
            if label == "Thinking level" and active[0] == "Auto":
                return None
            return option(label)

        worker._open_mode_picker = AsyncMock(return_value=object())
        worker._enabled_menu_item = read
        monkeypatch.setattr(runtime.asyncio, "sleep", AsyncMock())
        assert await worker._select_thinking_level(page, "low", "gemini-4-carbon")
        assert active == ["4 Carbon"] and actions == ["4 Carbon", "Thinking level"]

    asyncio.run(run())
