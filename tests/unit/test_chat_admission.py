"""Chat must not advertise a successful empty stream when the picker rejects the turn."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core import stream
from app.core.account_pool import Account, AccountStatus, account_pool
from app.core.browser_worker_client import BrowserWorkerClient, BrowserWorkerError
from app.core.log_store import LogStore

HEADERS = {"Authorization": "Bearer sk-test-key"}
CHAT = "/v1/chat/completions"
MODEL = "gemini-4-hydrogen"
BODY = {"model": MODEL, "stream": True, "store": False, "messages": [{"role": "user", "content": "你的模型id"}]}
TOOLS = [{"type": "function", "function": {"name": "get_weather", "parameters": {"type": "object"}}}]


@pytest.fixture
def browser(gem_client, app_main, tmp_path, monkeypatch):
    slot = Account(
        "synthetic", "", "", client=SimpleNamespace(is_healthy=True, _real_names={}, _available_models=[MODEL])
    )
    worker = SimpleNamespace()
    store = LogStore(persist_path=str(tmp_path / "test_logs.json"))
    monkeypatch.setattr(app_main.app.state, "log_store", store)
    monkeypatch.setattr(app_main.settings, "log_bodies_enabled", False)
    monkeypatch.setattr(account_pool, "_accounts", [slot])
    monkeypatch.setattr(account_pool, "_browser_worker", worker)
    monkeypatch.setattr(account_pool, "_browser_worker_open", AsyncMock(return_value={}))
    monkeypatch.setattr(stream, "SSE_KEEPALIVE_INTERVAL", 0.003)
    return worker, slot, store


@pytest.mark.parametrize(
    "code,param", [("model_unavailable", "model"), ("thinking_level_unavailable", "reasoning_effort")]
)
@pytest.mark.parametrize("tools", [True, False])
def test_picker_rejection_is_http_error_not_a_successful_empty_chat(browser, gem_client, tools, code, param):
    worker, slot, store = browser
    attempts = []

    async def reject(*args, **kwargs):
        attempts.append(1)
        # Scale the 73s incident down to several heartbeats before the 422.
        await asyncio.sleep(0.024)
        BrowserWorkerClient._raise(httpx.Response(422, json={"detail": {"code": code, "text": "PRIVATE"}}))

    async def events(*args, **kwargs):
        yield {"type": "start"}
        await reject(*args, **kwargs)

    worker.generate = reject
    worker.generate_stream = events
    response = gem_client.post(CHAT, json={**BODY, "tools": TOOLS if tools else []}, headers=HEADERS)
    assert attempts == [1] and not slot.active_requests and slot.status == AccountStatus.ACTIVE
    assert response.status_code == 422, response.text[:380]
    assert response.headers["content-type"].startswith("application/json")
    assert "PRIVATE" not in response.text and "[DONE]" not in response.text
    error = response.json()["error"]
    assert error["type"] == "invalid_request_error" and error["code"] == code and error["param"] == param
    [record] = store.query()["records"]
    assert record["status"] == 422 and code in record["error"] and record["ttft_ms"] is None
    assert "stream_completed" not in record["tags"] and "worker_attempts:1" in record["tags"]


def _data(response):
    return [json.loads(l[5:]) for l in response.text.splitlines() if l.startswith("data: {")]


def test_ready_then_silence_keeps_heartbeats_and_delivers_only_one_answer(browser, gem_client):
    worker, slot, store = browser

    async def events(*args, **kwargs):
        yield {"type": "start"}
        yield {"type": "ready"}
        await asyncio.sleep(0.035)
        yield {"type": "delta", "text": "Hydro"}
        yield {"type": "final", "text": "Hydrogen"}

    worker.generate_stream = events
    response = gem_client.post(CHAT, json=BODY, headers=HEADERS)
    assert response.status_code == 200 and ": ping" in response.text
    assert response.text.count("[DONE]") == 1 and "ready" not in response.text
    frames = _data(response)
    assert frames[0]["choices"][0]["delta"]["role"] == "assistant"
    assert "".join(f["choices"][0]["delta"].get("content") or "" for f in frames) == "Hydrogen"
    assert frames[-1]["choices"][0]["finish_reason"] == "stop" and not slot.active_requests
    [record] = store.query()["records"]
    assert record["ttft_ms"] is not None and not record["error"]


def test_chat_error_after_content_remains_protocol_error(browser, gem_client):
    worker, slot, store = browser

    async def events(*args, **kwargs):
        yield {"type": "ready"}
        yield {"type": "delta", "text": "partial"}
        raise BrowserWorkerError("Page crashed", status_code=502)

    worker.generate_stream = events
    response = gem_client.post(CHAT, json=BODY, headers=HEADERS)
    assert response.status_code == 200 and "partial" in response.text
    assert _data(response)[-1]["error"]["code"] == 502
    assert not slot.active_requests and store.query()["records"][0]["error"] == "stream_error:502"


@pytest.mark.parametrize(
    "raw", ["", "   ", "\u200b", '{"status":"text","content":""}', '{"status":"text","content":null}']
)
def test_no_visible_output_is_not_stop(browser, gem_client, raw):
    worker, _, store = browser

    async def generate(*args, **kwargs):
        return {"text": raw, "model_selected": True}

    worker.generate = generate
    response = gem_client.post(CHAT, json={**BODY, "tools": TOOLS}, headers=HEADERS)
    assert response.status_code == 502 and response.json()["error"]["type"] == "api_error"
    assert store.query()["records"][0]["ttft_ms"] is None


def test_whitespace_delta_cannot_erase_final_text(browser, gem_client):
    worker, _, _ = browser

    async def events(*args, **kwargs):
        yield {"type": "ready"}
        yield {"type": "delta", "text": " "}
        yield {"type": "final", "text": "Hydrogen"}

    worker.generate_stream = events
    response = gem_client.post(CHAT, json=BODY, headers=HEADERS)
    assert any((d["choices"][0]["delta"].get("content") or "").strip() == "Hydrogen" for d in _data(response))


@pytest.mark.parametrize("tools", [False, True])
@pytest.mark.parametrize("allowed", [False, True])
def test_real_worker_sse_transport_rejects_or_commits_once(browser, gem_client, monkeypatch, tools, allowed):
    """Wire-level worker errors must survive the actual httpx SSE decoder."""
    from functools import partial
    from app.core.stream import pending_chat_admission

    _, slot, store = browser
    calls = []

    class Reply(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"type":"start"}\n\n'
            await asyncio.sleep(0.014)
            if not allowed:
                yield b'data: {"type":"error","status_code":422,"code":"model_unavailable","error":"PRIVATE"}\n\n'
                return
            yield b'data: {"type":"ready"}\n\n'
            await asyncio.sleep(0.03)
            if tools:
                yield b'data: {"type":"delta","text":"DRAFT_NOT_FOR_CLIENT"}\n\n'
            text = '{"status":"text","content":"Hydrogen"}' if tools else "Hydrogen"
            yield ("data: " + json.dumps({"type": "final", "model_selected": True, "text": text}) + "\n\n").encode()

    async def serve(req):
        calls.append(req.url.path.rsplit("/", 1)[1])
        return httpx.Response(200, stream=Reply())

    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(serve)))
    monkeypatch.setattr(account_pool, "_browser_worker", BrowserWorkerClient("https://worker.invalid"))
    r = gem_client.post(CHAT, headers=HEADERS, json={**BODY, "tools": TOOLS if tools else []})
    assert calls == ["generate_stream"] and not slot.active_requests
    assert not pending_chat_admission() and "PRIVATE" not in r.text and "DRAFT_NOT_FOR_CLIENT" not in r.text
    if allowed:
        assert r.status_code == 200 and ": ping" in r.text and "Hydrogen" in r.text
        assert r.text.count("[DONE]") == 1 and "gateway-ready" not in r.text
        assert store.query()["records"][0]["ttft_ms"] is not None
    else:
        assert r.status_code == 422 and r.json()["error"]["code"] == "model_unavailable"
        assert store.query()["records"][0]["error"] == "HTTP 422: model_unavailable"


def test_disconnect_during_preparation_does_not_commit_success_or_leak_task():
    from app.core.chat_admission import BrowserChatResponse
    from app.core.stream import pending_chat_admission

    async def run():
        started, closed = asyncio.Event(), asyncio.Event()

        async def frames():
            yield 'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        async def receive():
            await started.wait()
            return {"type": "http.disconnect"}

        send = AsyncMock()
        response = BrowserChatResponse(frames(), media_type="text/event-stream")
        scope = {"type": "http", "asgi": {"spec_version": "2.3"}}
        await asyncio.wait_for(response(scope, receive, send), timeout=1)
        assert [c.args[0]["status"] for c in send.await_args_list if c.args[0]["type"] == "http.response.start"] == [
            499
        ]
        assert closed.is_set() and pending_chat_admission() is None

    asyncio.run(run())


def test_rejected_chat_nonstream_returns_same_parameter_and_error_code(browser, gem_client):
    worker, slot, store = browser

    async def reject(*args, **kwargs):
        BrowserWorkerClient._raise(httpx.Response(422, json={"detail": {"code": "model_unavailable"}}))

    worker.generate = reject
    result = gem_client.post(CHAT, headers=HEADERS, json={**BODY, "stream": False})
    assert result.status_code == 422 and result.json()["error"]["param"] == "model"
    assert result.json()["error"]["code"] == "model_unavailable"
    assert store.query()["records"][0]["error"] == "HTTP 422: model_unavailable" and not slot.active_requests


@pytest.mark.parametrize("tools", [False, True])
def test_asgi_disconnect_before_worker_ready_is_logged_without_no_response_returned(browser, app_main, tools):
    worker, slot, store = browser

    async def run():
        entered, cancelled = asyncio.Event(), asyncio.Event()

        async def wait(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def stream_response(*args, **kwargs):
            yield {"type": "start"}
            await wait()

        worker.generate, worker.generate_stream = wait, stream_response
        body = json.dumps({**BODY, "tools": TOOLS if tools else []}).encode()
        first = [body]

        async def receive():
            if first:
                return {"type": "http.request", "body": first.pop(), "more_body": False}
            await entered.wait()
            return {"type": "http.disconnect"}

        sent = []

        async def send(message):
            if message["type"] == "http.response.start":
                sent.append(message["status"])

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "method": "POST",
            "path": CHAT,
            "raw_path": CHAT.encode(),
            "root_path": "",
            "scheme": "http",
            "http_version": "1.1",
            "query_string": b"",
            "client": ("testclient", 54321),
            "server": ("testserver", 80),
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"authorization", HEADERS["Authorization"].encode()),
                (b"content-length", str(len(body)).encode()),
            ],
        }
        await asyncio.wait_for(app_main.app(scope, receive, send), timeout=1.5)
        await asyncio.wait_for(cancelled.wait(), timeout=0.5)
        assert not slot.active_requests and sent == [499]
        [log] = store.query()["records"]
        assert log["status"] == 499 and log["ttft_ms"] is None

    asyncio.run(run())
