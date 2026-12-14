"""Only explicit worker preparation failures may promise that no message was sent."""

import asyncio
import json
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.account_pool import Account, account_pool, _is_retryable
from app.core.browser_worker_client import BrowserWorkerClient, BrowserWorkerError
from app.core.gemini_client import classify_error, should_retry_full_history, should_retry_without_thinking
from app.core.log_store import LogStore
from app.routers import openai


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("code", ["browser_not_ready", "model_unavailable", "PRIVATE", None, ["browser_not_ready"]])
def test_worker_timeout_code_needs_a_valid_pair(monkeypatch, stream, code):
    detail = {"code": code, "error": "PRIVATE Page crashed browser_not_ready"}
    if stream:
        event = {"type": "error", "status_code": "504", **detail}
        wire = httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")
    else:
        wire = httpx.Response(504, json={"detail": detail})
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(lambda _: wire)))
    worker = BrowserWorkerClient("https://worker.invalid")
    with pytest.raises(BrowserWorkerError) as failed:
        if stream:
            asyncio.run(anext(worker.generate_stream("test", "hi", 5000)))
        else:
            asyncio.run(worker.generate("test", "hi", 5000))
    exc = failed.value
    assert "PRIVATE" not in str(exc) and not exc.is_page_failure
    assert classify_error(exc) == (504, "timeout_error", None)
    assert not _is_retryable(exc) and not should_retry_full_history(exc) and not should_retry_without_thinking(exc, 2)
    assert ("未发送" in str(exc)) == (code == "browser_not_ready")
    assert ("browser_not_ready" in str(exc)) == (code == "browser_not_ready")
    assert exc.selection_code is None


@pytest.mark.parametrize(
    "stream,tools,late", [(False, False, False), (True, False, False), (True, True, False), (True, False, True)]
)
def test_chat_readiness_has_safe_reason_but_never_falls_back(
    gem_client, app_main, monkeypatch, tmp_path, stream, tools, late
):
    slots = [Account(f"slot-{n}", "", "", client=SimpleNamespace(is_healthy=True)) for n in range(2)]
    seen = []

    async def fail(*args, **kw):
        seen.append("attempt")
        BrowserWorkerClient._raise(
            httpx.Response(504, json={"detail": {"code": "browser_not_ready", "message": "PRIVATE"}})
        )

    async def events(*args, **kw):
        yield {"type": "start"}
        if late:
            yield {"type": "ready"}
        await fail()

    async def fallback(*args, **kw):
        seen.append("fallback")

    async def stream_fallback(*args, **kw):
        seen.append("stream fallback")
        yield "unexpected"

    monkeypatch.setattr(openai, "_fallback_result", fallback)
    monkeypatch.setattr(openai, "_maybe_fallback_stream", stream_fallback)
    monkeypatch.setattr(account_pool, "_accounts", slots)
    monkeypatch.setattr(account_pool, "_browser_worker", SimpleNamespace(generate=fail, generate_stream=events))
    monkeypatch.setattr(account_pool, "_browser_worker_open", AsyncMock(return_value={}))
    store = LogStore(persist_path=str(tmp_path / "logs.json"))
    monkeypatch.setattr(app_main.app.state, "log_store", store)
    monkeypatch.setattr(app_main.settings, "log_bodies_enabled", False)
    body = {
        "model": "gemini-flash",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": stream,
        "reasoning_effort": "low",
        "store": False,
    }
    if tools:
        body["tools"] = [{"type": "function", "function": {"name": "weather", "parameters": {"type": "object"}}}]
    r = gem_client.post("/v1/chat/completions", headers={"Authorization": "Bearer sk-test-key"}, json=body)
    assert seen == ["attempt"] and all(slot.active_requests == 0 for slot in slots)
    [log] = store.query()["records"]
    assert "PRIVATE" not in r.text and "PRIVATE" not in json.dumps(log)
    assert log["ttft_ms"] is None and "browser_not_ready" in log["error"]
    if late:
        assert r.status_code == 200
        event = next(json.loads(l[5:]) for l in r.text.splitlines() if l.startswith('data: {"error":'))
        error = event["error"]
        assert error["code"] == 504 and error["reason"] == "browser_not_ready"
    else:
        assert r.status_code == 504 and r.headers["x-gateway-error"] == "browser_not_ready"
        error = r.json()["error"]
        assert error["code"] == "browser_not_ready"
    assert error["param"] is None and error["type"] == "timeout_error" and "未发送" in error["message"]


@pytest.mark.parametrize("code", ["browser_not_ready", "unrecognized"])
def test_422_does_not_inherit_readiness(code):
    with pytest.raises(BrowserWorkerError) as rejected:
        BrowserWorkerClient._raise(httpx.Response(422, json={"detail": {"code": code, "message": "PRIVATE"}}))
    assert rejected.value.status_code == 422 and "未发送" not in str(rejected.value)
    assert code not in str(rejected.value) and "PRIVATE" not in str(rejected.value)


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("code", ["browser_not_ready", "PRIVATE_CODE", {"key": "PRIVATE"}])
def test_mismatched_structured_error_is_not_forwarded(stream, code, monkeypatch):
    detail = {"code": code, "error": "PRIVATE Page crashed browser_not_ready"}
    event = {"type": "error", "status_code": 503, **detail}
    wire = (
        httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")
        if stream
        else httpx.Response(503, json={"detail": detail})
    )
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(lambda _: wire)))
    worker = BrowserWorkerClient("https://worker.invalid")
    with pytest.raises(BrowserWorkerError) as failed:
        if stream:
            asyncio.run(anext(worker.generate_stream("test", "hi", 5000)))
        else:
            asyncio.run(worker.generate("test", "hi", 5000))
    assert failed.value.admission_code is None and not failed.value.is_page_failure
    assert classify_error(failed.value) == (502, "api_error", None)
    assert "PRIVATE" not in str(failed.value) and "browser_not_ready" not in str(failed.value)
