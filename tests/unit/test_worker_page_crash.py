"""Browser runtime lifecycle, using local event emitters only (no Chromium)."""

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


class _Emitter:
    def __init__(self):
        self.listeners = {}

    def on(self, event, callback):
        self.listeners[event] = callback

    def emit(self, event):
        self.listeners[event](self)


class _Page(_Emitter):
    closed = False
    url = "about:blank"

    def is_closed(self):
        return self.closed

    async def goto(self, url, **kwargs):
        self.url = url


class _Context(_Emitter):
    def __init__(self):
        super().__init__()
        self.pages = [_Page()]
        self.close_count = 0

    async def close(self):
        await asyncio.sleep(0)
        self.close_count += 1
        self.emit("close")


@pytest.fixture
def runtime(monkeypatch, tmp_path):
    path = Path(__file__).resolve().parents[2] / "browser-worker" / "worker.py"
    spec = importlib.util.spec_from_file_location("worker_page_lifecycle", path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    module.DATA_DIR = tmp_path
    module.worker._load_fingerprint = lambda _: {}
    launch = AsyncMock(side_effect=lambda *args, **kwargs: _Context())
    module.worker._pw = SimpleNamespace(chromium=SimpleNamespace(launch_persistent_context=launch))

    async def ready(account, expected, **kwargs):
        account.identity_verified = True
        account.page_email = expected

    module.worker._verify_page_identity = AsyncMock(side_effect=ready)
    return module


@pytest.mark.parametrize("failure", ["crash", "close", "context_close", "missed_event"])
def test_warm_open_replaces_dead_runtime_once_and_ignores_late_events(runtime, failure):
    async def scenario():
        worker = runtime.worker
        options = runtime.OpenRequest(expected_email="synthetic@example.invalid")
        slot = await worker.get_or_open("a", options)
        old, page = slot.context, slot.page
        slot.conversation_urls["existing"] = "saved"
        if failure == "missed_event":
            page.closed = True
        elif failure == "context_close":
            old.emit("close")
        else:
            page.emit(failure)
        # A renderer crash doesn't necessarily set is_closed(). Two callers
        # racing to reopen must still use a single replacement.
        first, second = await asyncio.gather(*(worker.get_or_open("a", options) for _ in range(2)))
        assert first is second is slot and slot.page is not page
        assert old.close_count == 1 and worker._pw.chromium.launch_persistent_context.await_count == 2
        assert worker._verify_page_identity.await_count == 2
        page.emit("crash")
        old.emit("close")
        assert slot.identity_verified and slot.state == "ready" and not slot.page_failure
        assert slot.conversation_urls == {"existing": "saved"}

    asyncio.run(scenario())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("with_event", [False, True])
def test_generation_crash_is_not_an_identity_error_or_a_success(runtime, stream, with_event):
    async def scenario():
        worker = runtime.worker
        slot = await worker.get_or_open("a", runtime.OpenRequest(expected_email="synthetic@example.invalid"))
        other = await worker.get_or_open("b")
        context = slot.context

        async def fail(account, key):
            if with_event:
                account.page.emit("crash")
                raise RuntimeError("composer not editable")
            raise runtime.PlaywrightError("locator.count: Page crashed")

        worker._prepare_conversation = fail
        request = runtime.GenerateRequest(prompt="synthetic")
        if stream:
            response = await runtime.generate_account_stream("a", request)
            events = [json.loads(frame.removeprefix("data: ")) async for frame in response.body_iterator]
            assert events == [{"type": "start"}, {"type": "error", "error": "Page crashed"}]
        else:
            http = SimpleNamespace(receive=asyncio.Event().wait)
            with pytest.raises(runtime.HTTPException) as caught:
                await runtime.generate_account("a", request, http)
            assert (caught.value.status_code, caught.value.detail) == (502, "Page crashed")
        assert not slot.lock.locked() and context.close_count == 1
        assert slot.page is slot.context is None and not slot.identity_verified
        assert other.context.close_count == 0 and other.page is not None

    asyncio.run(scenario())


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("timeout", [False, True])
def test_only_cancelled_owner_may_reset_the_page(runtime, monkeypatch, queued, timeout):
    async def scenario():
        worker = runtime.worker
        slot = await worker.get_or_open("a", runtime.OpenRequest(expected_email="synthetic@example.invalid"))
        old = slot.context
        started = asyncio.Event()

        async def pending(*args):
            started.set()
            await asyncio.Event().wait()

        async def receive():
            await started.wait()
            return {"type": "http.disconnect"}

        async def time_out(tasks, **kwargs):
            await asyncio.sleep(0)
            await started.wait()
            return set(), set(tasks)

        if queued:
            await slot.lock.acquire()
            started.set()
        worker._prepare_conversation = pending
        if timeout:
            monkeypatch.setattr(runtime.asyncio, "wait", time_out)
        request = runtime.GenerateRequest(prompt="synthetic")
        with pytest.raises(runtime.HTTPException) as caught:
            await asyncio.wait_for(runtime.generate_account("a", request, SimpleNamespace(receive=receive)), 1)
        assert caught.value.status_code == (504 if timeout else 499)
        assert worker._accounts["a"] is slot
        if queued:
            assert slot.lock.locked() and slot.context is old and old.close_count == 0
            slot.lock.release()
        else:
            assert not slot.lock.locked() and slot.context is None and old.close_count == 1

    asyncio.run(scenario())


def test_dead_picker_is_not_polled_until_hydration_timeout(runtime):
    async def scenario():
        worker = runtime.worker
        slot = await worker.get_or_open("a")
        old = slot.context
        count = AsyncMock(side_effect=runtime.PlaywrightError("locator.count: Page crashed"))
        worker._mode_picker = lambda page: SimpleNamespace(count=count)
        with pytest.raises(RuntimeError, match="Page crashed"):
            async with worker._page_operation(slot):
                await worker._wait_mode_picker(slot.page, timeout=0.3)
        assert count.await_count == 1 and old.close_count == 1

    asyncio.run(scenario())


def test_success_keeps_healthy_slot_and_cancels_disconnect_watcher(runtime):
    async def scenario():
        worker = runtime.worker
        slot = await worker.get_or_open("a")
        listening = asyncio.Event()
        stopped = asyncio.Event()

        async def receive():
            listening.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async def generate(account, request):
            async with worker._page_operation(account):
                await listening.wait()
                return {"text": "response"}

        worker.generate = generate
        result = await runtime.generate_account(
            "a",
            runtime.GenerateRequest(prompt="synthetic"),
            SimpleNamespace(receive=receive),
        )
        assert result == {"text": "response"} and stopped.is_set()
        assert not slot.lock.locked() and slot.context.close_count == 0

    asyncio.run(scenario())


def test_stream_closed_mid_delta_releases_runtime_without_waiting_for_gc(runtime):
    async def scenario():
        worker = runtime.worker
        slot = await worker.get_or_open("a")
        old = slot.context

        async def deltas(account, request):
            async with worker._page_operation(account):
                yield {"type": "delta", "text": "partial"}

        worker.generate_events = deltas
        response = await runtime.generate_account_stream("a", runtime.GenerateRequest(prompt="synthetic"))

        async def send(message):
            if message["type"] == "http.response.body":
                assert b"partial" in message["body"] and slot.lock.locked()
                raise OSError("client disconnected mid-delta")

        with pytest.raises(OSError):
            await response.stream_response(send)
        assert not slot.lock.locked() and old.close_count == 1 and slot.page is None

    asyncio.run(scenario())


@pytest.mark.parametrize("endpoint", ["generate", "generate_stream"])
def test_asgi_disconnect_during_page_operation_releases_slot(runtime, endpoint):
    async def scenario():
        runtime.WORKER_KEY = ""
        worker = runtime.worker
        slot = await worker.get_or_open("a", runtime.OpenRequest(expected_email="synthetic@example.invalid"))
        old = slot.context
        rendering = asyncio.Event()

        async def pending(*args):
            rendering.set()
            await asyncio.Event().wait()

        worker._prepare_conversation = pending
        body = [b'{"prompt":"synthetic"}']

        async def receive():
            if body:
                return {"type": "http.request", "body": body.pop(), "more_body": False}
            await rendering.wait()
            return {"type": "http.disconnect"}

        scope = {
            "type": "http",
            "method": "POST",
            "path": f"/accounts/a/{endpoint}",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
        }
        await asyncio.wait_for(runtime.app(scope, receive, AsyncMock()), 1)
        assert rendering.is_set() and not slot.lock.locked() and old.close_count == 1

    asyncio.run(scenario())


def test_idle_crash_reaped_before_idle_deadline_but_healthy_error_keeps_runtime(runtime):
    async def scenario():
        worker = runtime.worker
        unhealthy = await worker.get_or_open("a")
        healthy = await worker.get_or_open("b")
        with pytest.raises(RuntimeError, match="bad input"):
            async with worker._page_operation(healthy):
                raise RuntimeError("bad input")
        unhealthy.page.emit("crash")
        assert await worker.reap_idle() == 1
        assert unhealthy.context is None and healthy.context.close_count == 0
        assert not healthy.lock.locked()

    asyncio.run(scenario())


@pytest.mark.parametrize("stream", [False, True])
def test_worker_generation_timeout_has_504_and_releases_runtime(runtime, stream):
    async def scenario():
        worker = runtime.worker
        slot = await worker.get_or_open("a", runtime.OpenRequest(expected_email="test@example.invalid"))
        old = slot.context
        worker._prepare_conversation = AsyncMock(side_effect=TimeoutError("internal worker timeout"))
        request = runtime.GenerateRequest(prompt="hello")
        if stream:
            response = await runtime.generate_account_stream("a", request)
            events = [json.loads(frame.removeprefix("data: ")) async for frame in response.body_iterator]
            assert [event["type"] for event in events] == ["start", "error"]
            assert events[-1] == {'type': 'error', 'status_code': 504, 'code': 'browser_not_ready'}
        else:
            with pytest.raises(runtime.HTTPException) as raised:
                await runtime.generate_account("a", request, SimpleNamespace(receive=asyncio.Event().wait))
            assert raised.value.status_code == 504
        assert not slot.lock.locked() and slot.page is None and old.close_count == 1

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "label,role,code",
    [
        ("4 Hydrogen", "menuitemradio", "model_unavailable"),
        ("Medium", "menuitemradio", "thinking_level_unavailable"),
        ("Thinking level", "menuitem", "thinking_level_unavailable"),
    ],
)
@pytest.mark.parametrize("stream", [True, False])
def test_disabled_option_is_not_clicked_or_retried(runtime, label, role, code, stream, monkeypatch):
    monkeypatch.setattr(runtime, 'PICKER_SETTLE_DELAYS', (0.01, 0.01))
    async def run():
        worker = runtime.worker
        slot = await worker.get_or_open("a", runtime.OpenRequest(expected_email="test@example.invalid"))
        item = SimpleNamespace(
            count=AsyncMock(return_value=1),
            click=AsyncMock(),
            get_attribute=AsyncMock(side_effect=lambda attr, **kw: 'true' if attr == 'aria-disabled' else 'false'),
            is_disabled=AsyncMock(return_value=True),
        )
        slot.page.locator = lambda _: SimpleNamespace(filter=lambda **kw: SimpleNamespace(last=item))
        slot.page.keyboard = SimpleNamespace(press=AsyncMock())
        slot.page.evaluate = AsyncMock(return_value='clear')

        async def select(*args):
            return await worker._click_menu_item(slot.page, label, role)

        worker._prepare_conversation = AsyncMock()
        worker._clear_restored_draft = AsyncMock()
        worker._select_thinking_level = select
        worker._select_model = AsyncMock(side_effect=AssertionError("should not reach the next step"))
        request = runtime.GenerateRequest(prompt="hello")
        if stream:
            response = await runtime.generate_account_stream("a", request)
            events = [json.loads(frame.removeprefix("data: ")) async for frame in response.body_iterator]
            assert [e["type"] for e in events] == ["start", "error"]
            assert events[-1]["status_code"] == 422 and events[-1]["code"] == code
        else:
            with pytest.raises(runtime.HTTPException) as raised:
                await runtime.generate_account("a", request, SimpleNamespace(receive=asyncio.Event().wait))
            assert raised.value.status_code == 422 and raised.value.detail["code"] == code
        item.click.assert_not_awaited()
        assert slot.identity_verified and not slot.lock.locked()

    asyncio.run(run())
