"""Exercise ordinary and streaming browser-worker transport without a server."""

import asyncio
import json
from functools import partial

import httpx
import pytest

from app.core.browser_worker_client import BrowserWorkerClient, BrowserWorkerError


def _client(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
    return BrowserWorkerClient("https://worker.invalid")


@pytest.mark.parametrize("method", ["_post", "_get", "_delete"])
@pytest.mark.parametrize(
    "failure,status",
    [
        (httpx.ConnectTimeout, 504),
        (httpx.ReadTimeout, 504),
        (httpx.ConnectError, 502),
    ],
)
def test_http_transport_errors_are_sanitized(monkeypatch, method, failure, status):
    def fail(request):
        raise failure(f"{request.url}: PRIVATE")

    client = _client(monkeypatch, fail)
    with pytest.raises(BrowserWorkerError) as caught:
        args = ("/test", {}) if method == "_post" else ("/test",)
        asyncio.run(getattr(client, method)(*args))
    assert caught.value.status_code == status
    assert "worker.invalid" not in str(caught.value) and "PRIVATE" not in str(caught.value)


@pytest.mark.parametrize("failure,status", [(httpx.ReadTimeout, 504), (httpx.ReadError, 502)])
def test_midstream_failure_closes_transport(monkeypatch, failure, status):
    class Stream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield b'data: {"type":"delta","text":"ok"}\n\n'
            raise failure("PRIVATE")

        async def aclose(self):
            self.closed = True

    stream = Stream()
    client = _client(monkeypatch, lambda req: httpx.Response(200, stream=stream))

    async def read():
        events = client.generate_stream("test", "hello", 1500)
        assert await anext(events) == {"type": "delta", "text": "ok"}
        with pytest.raises(BrowserWorkerError) as caught:
            await anext(events)
        assert caught.value.status_code == status
        assert "PRIVATE" not in str(caught.value)
        assert stream.closed

    asyncio.run(read())


@pytest.mark.parametrize("status", [504, "504", 422, "422"])
def test_sse_error_carries_status_not_body(monkeypatch, status):
    event = {"type": "error", "status_code": status, "error": "PRIVATE Page crashed"}
    client = _client(monkeypatch, lambda req: httpx.Response(200, text=f"data: {json.dumps(event)}\n\n"))
    with pytest.raises(BrowserWorkerError) as caught:
        asyncio.run(anext(client.generate_stream("test", "hello", 1500)))
    assert caught.value.status_code == int(status)
    assert not caught.value.is_page_failure
    assert "PRIVATE" not in str(caught.value)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("code,option", [("model_unavailable", "模型"), ("thinking_level_unavailable", "思考等级")])
def test_worker_selection_failure_reports_only_fixed_code_and_message(monkeypatch, stream, code, option):
    detail = {"code": code, "error": "PRIVATE Page crashed", "identifier": "PRIVATE-ID"}
    if stream:
        event = {"type": "error", "status_code": 422, **detail}
        response = httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")
    else:
        response = httpx.Response(422, json={"detail": detail})
    client = _client(monkeypatch, lambda req: response)
    with pytest.raises(BrowserWorkerError) as caught:
        if stream:
            asyncio.run(anext(client.generate_stream("test", "hello", 1500)))
        else:
            asyncio.run(client.generate("test", "hello", 1500))
    assert caught.value.status_code == 422 and not caught.value.is_page_failure
    assert str(caught.value) == f"browser-worker HTTP 422: {code}: 当前页面所选{option}不可用，未发送消息。"


def test_selection_code_is_not_accepted_from_another_status_or_unknown_code(monkeypatch):
    event = {"type": "error", "status_code": 409, "code": "model_unavailable"}
    client = _client(monkeypatch, lambda req: httpx.Response(200, text=f"data: {json.dumps(event)}\n\n"))
    with pytest.raises(BrowserWorkerError) as caught:
        asyncio.run(anext(client.generate_stream("test", "hello", 1500)))
    assert str(caught.value) == "browser-worker HTTP 409: worker request rejected"
    with pytest.raises(BrowserWorkerError) as caught:
        BrowserWorkerClient._raise(httpx.Response(422, json={"detail": {"code": "PRIVATE"}}))
    assert str(caught.value) == "browser-worker HTTP 422: invalid worker request; check the input parameters"


def test_worker_timeout_body_does_not_leak():
    with pytest.raises(BrowserWorkerError) as caught:
        BrowserWorkerClient._raise(httpx.Response(504, text="PRIVATE"))
    assert caught.value.status_code == 504
    assert "PRIVATE" not in str(caught.value)


def test_cancelled_generation_is_not_a_worker_failure(monkeypatch):
    async def cancel(request):
        raise asyncio.CancelledError

    client = _client(monkeypatch, cancel)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(client.generate("test", "hello", 1500))


@pytest.mark.parametrize(
    "message",
    [
        "Page.evaluate: Page crashed",
        "Browser page closed",
        "browser page is not available",
        "Gemini composer input mismatch (expected=5, got=1)",
    ],
)
def test_only_runtime_errors_identify_an_unusable_page(message):
    assert BrowserWorkerError(message).is_page_failure
    assert not BrowserWorkerError(message, status_code=422).is_page_failure
    assert not BrowserWorkerError(f"browser-worker HTTP 400: {message}").is_page_failure
    assert not BrowserWorkerError("Gemini model selection failed").is_page_failure
