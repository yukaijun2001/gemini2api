"""HTTP 200 仅代表响应头已发送；日志另记模型流是否正常收尾。"""

import asyncio
import json

import pytest

from app.core import request_timing as rt
from app.core.browser_worker_client import BrowserWorkerError
from app.core.log_store import LogStore


_HEADERS = {"Authorization": "Bearer sk-test-key"}
_CHAT = {"model": "gemini-flash", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
_PATHS = [
    ("/v1/chat/completions", _CHAT),
    ("/v1/responses", {"model": "gemini-flash", "stream": True, "input": "hi"}),
    ("/v1/messages", {**_CHAT, "max_tokens": 64}),
    ("/v1beta/models/gemini-flash:streamGenerateContent", {"contents": [{"parts": [{"text": "hi"}]}]}),
]


@pytest.fixture
def store(app_main, gem_client, monkeypatch, tmp_path):
    logs = LogStore(persist_path=str(tmp_path / "logs.json"))
    monkeypatch.setattr(app_main.app.state, "log_store", logs)
    monkeypatch.setattr(app_main.settings, "log_bodies_enabled", False)
    monkeypatch.setattr(app_main.settings, "extended_thinking_enabled", False)
    return logs


def test_buffered_chat_worker_error_and_done_are_not_success(app_main, gem_client, store, monkeypatch):
    async def fail(*args, **kwargs):
        raise BrowserWorkerError("PRIVATE_MARKER", status_code=502)

    monkeypatch.setattr(app_main.account_pool, "generate", fail)
    tools = [{"type": "function", "function": {"name": "noop", "parameters": {}}}]
    response = gem_client.post("/v1/chat/completions", json={**_CHAT, "tools": tools}, headers=_HEADERS)
    assert response.status_code == 200
    assert "PRIVATE_MARKER" in response.text and response.text.endswith("data: [DONE]\n\n")
    [log] = store.query(search="502")["records"]
    assert log["status"] == 200 and log["error"] == "stream_error:502"
    assert log["ttft_ms"] is None
    assert "PRIVATE_MARKER" not in json.dumps(log)


@pytest.mark.parametrize("path,body", _PATHS)
@pytest.mark.parametrize("failed", [False, True])
def test_terminal_frame_after_content(app_main, gem_client, store, monkeypatch, path, body, failed):
    async def answer(*args, **kwargs):
        text = 'data: [DONE] {"error": "example"} response.failed message_stop'
        yield {"type": "delta", "text": text}
        if failed:
            raise RuntimeError("PRIVATE_MARKER")
        yield {"type": "final", "text": text, "conversation_id": "", "images": [], "thoughts": ""}

    monkeypatch.setattr(app_main.account_pool, "generate_stream", answer)
    response = gem_client.post(path, json=body, headers=_HEADERS)
    [log] = store.query()["records"]
    assert response.status_code == log["status"] == 200
    assert log["ttft_ms"] is not None
    assert "PRIVATE_MARKER" not in json.dumps(log)
    if failed:
        assert log["error"].startswith("stream_error")
    else:
        assert log["error"] is None and "stream_completed" in log["tags"]


@pytest.mark.parametrize(
    "ending,expected",
    [
        ([], "stream_incomplete"),
        ([b"data: [DONE]\n\n"], "stream_completed"),  # 合法的空流
        (['data: {"error":{"type":"PRIVATE_MARKER"}}\n\n', "data: [DONE]\n\n"], "stream_error"),
        (
            ['data: {"type":"response.failed","response":{"error":{"code":"timeout_error"}}}\n\n'],
            "stream_error:timeout_error",
        ),
    ],
)
def test_heartbeat_is_not_completion_and_errors_are_sticky(ending, expected):
    chunks = [": ping\n\n", 'data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n', *ending]

    async def source():
        for chunk in chunks:
            yield chunk

    async def drain():
        timing = rt.begin_request_timing()
        assert rt.current_request_timing() is timing
        assert [chunk async for chunk in rt.track_first_content(source(), rt.openai_chat_has_content)] == chunks
        assert timing.ttft_ms() is None
        assert timing.stream_outcome == expected

    asyncio.run(drain())


def test_http_error_before_stream_still_uses_real_http_status(gem_client, store):
    response = gem_client.post("/v1/chat/completions", json={"stream": True}, headers=_HEADERS)
    [log] = store.query()["records"]
    assert response.status_code == log["status"] == 422
    assert log["error"] == "HTTP 422" and log["tags"] == []


@pytest.mark.parametrize("mode", ["heartbeat_only", "disconnect_on_done", "empty_complete"])
def test_stream_end_logs_incomplete_only_if_terminal_missing_or_interrupted(app_main, store, mode):
    from fastapi import Request
    from fastapi.responses import StreamingResponse

    async def run():
        scope = {
            "type": "http",
            "asgi": {"spec_version": "2.4"},
            "method": "POST",
            "headers": [],
            "app": app_main.app,
            "path": "/v1/chat/completions",
        }

        async def chunks():
            yield ": ping\n\n"
            if mode != "heartbeat_only":
                yield "data: [DONE]\n\n"

        async def call_next(request):
            return StreamingResponse(
                rt.track_first_content(chunks(), rt.openai_chat_has_content), media_type="text/event-stream"
            )

        async def send(message):
            if mode == "disconnect_on_done" and b"[DONE]" in message.get("body", b""):
                raise asyncio.CancelledError()

        response = await app_main.log_capture_middleware(Request(scope), call_next)
        if mode == "disconnect_on_done":
            with pytest.raises(asyncio.CancelledError):
                await response(scope, None, send)
        else:
            await response(scope, None, send)

    asyncio.run(run())
    [log] = store.query()["records"]
    assert log["status"] == 200 and log["ttft_ms"] is None
    assert log["error"] == (None if mode == "empty_complete" else "stream_incomplete")
