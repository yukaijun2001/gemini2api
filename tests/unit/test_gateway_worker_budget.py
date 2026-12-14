"""Route → real account pool → synthetic worker. No live sessions or network."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.core.account_pool import Account, AccountPool, AccountStatus, RotationStrategy, account_pool, _is_retryable
from app.core.browser_worker_client import BrowserWorkerError
from app.core.gemini_client import classify_error, should_retry_without_thinking
from app.core.request_timing import begin_request_timing
from app.core.tool_index import ToolIndex, IndexedToolClient


@pytest.mark.parametrize("message,status", [("Page crashed", 502), ("worker timeout", 504)])
def test_renderer_failure_is_not_a_thinking_or_failover_signal(message, status):
    exc = BrowserWorkerError(message, status_code=status)
    assert classify_error(exc) == (status, "timeout_error" if status == 504 else "api_error", None)
    assert not should_retry_without_thinking(exc, 2)
    assert not _is_retryable(exc)


@pytest.mark.parametrize("message", ["All accounts busy (waited 60s)", "No available accounts"])
def test_queue_exhaustion_does_not_start_another_wait(message):
    assert not should_retry_without_thinking(RuntimeError(message), 2)


def _pool(monkeypatch, generate, pool=None):
    pool = pool or AccountPool()
    accounts = [
        Account(
            f"fake-{n}",
            "",
            "",
            client=SimpleNamespace(is_healthy=True, _available_models=["gemini-4-hydrogen"], _real_names={}),
        )
        for n in range(3)
    ]

    async def stream(*args, **kwargs):
        yield {"type": "start"}
        yield {"type": "final", **await generate(*args, **kwargs)}

    monkeypatch.setattr(pool, "_accounts", accounts)
    monkeypatch.setattr(pool, "_browser_worker", SimpleNamespace(generate=generate, generate_stream=stream))
    monkeypatch.setattr(pool, "_browser_worker_open", AsyncMock(return_value={}))
    return pool


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses"])
@pytest.mark.parametrize("stream,tools", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("status", [502, 504])
def test_failed_worker_not_repeated_for_history_or_thinking(gem_client, monkeypatch, path, stream, tools, status):
    from app.routers import openai

    attempts = []

    async def broken(account, prompt, timeout, **opts):
        attempts.append(opts["thinking_level"])
        raise BrowserWorkerError("Page crashed" if status == 502 else "deadline", status_code=status)

    pool = _pool(monkeypatch, broken, account_pool)
    monkeypatch.setattr(openai, "_resume_target", lambda *args: ("cid", None))
    data = dict(model="gemini-4-hydrogen", reasoning_effort="medium", stream=stream, store=False)
    tool = {"name": "weather", "parameters": {"type": "object"}}
    if path.endswith("responses"):
        data["input"] = "hello"
        if tools:
            data["tools"] = [{"type": "function", **tool}]
    else:
        data["messages"] = [{"role": "user", "content": "hello"}]
        if tools:
            data["tools"] = [{"type": "function", "function": tool}]
    response = gem_client.post(path, headers={"Authorization": "Bearer sk-test-key"}, json=data)
    assert attempts == ["medium"], (response.status_code, response.text[:300])
    assert all(a.active_requests == 0 and a.status == AccountStatus.ACTIVE for a in pool._accounts)
    # Browser Chat has not committed SSE headers until the picker's ready
    # event. Responses still reports its failure after response.created.
    started = stream and path.endswith('responses')
    assert response.status_code == (200 if started else status)
    if not started:
        assert response.headers['content-type'].startswith('application/json')
        assert response.json()['error']['type'] == ('timeout_error' if status == 504 else 'api_error')
        assert '[DONE]' not in response.text
    assert ("timeout_error" if status == 504 else "Page crashed") in response.text
    if stream:
        assert ("response.failed" if path.endswith("responses") else '"error"') in response.text
        assert "response.completed" not in response.text


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stage", ["queue", "open", "generate"])
def test_shared_budget_cancels_pending_work_and_releases_slot(monkeypatch, stream, stage):
    async def run():
        monkeypatch.setattr(settings, "browser_worker_timeout", 10.0)
        entered, cancelled = [], []

        async def stall(*args, **kw):
            entered.append(stage)
            try:
                await asyncio.sleep(0.25)
                pytest.fail("operation ran past the request deadline")
            except asyncio.CancelledError:
                cancelled.append(stage)
                raise

        pool = _pool(monkeypatch, stall)
        if stage == "queue":
            monkeypatch.setattr(pool, "acquire", stall)
        elif stage == "open":
            monkeypatch.setattr(pool, "_browser_worker_open", stall)
        timing = begin_request_timing(time.perf_counter() - 9.94)
        with pytest.raises(TimeoutError, match="budget"):
            if stream:
                async for event in pool.generate_stream("hello", "gemini-flash"):
                    pytest.fail(f'unexpected event {event["type"]}')
            else:
                await pool.generate("hello", "gemini-flash")
        assert entered == cancelled == [stage]
        assert timing.worker_attempts == int(stage == "generate")
        assert all(not a.active_requests and not a.consecutive_failures for a in pool._accounts)

    asyncio.run(run())


def test_indexed_passes_and_later_calls_share_one_deadline(monkeypatch):
    async def run():
        monkeypatch.setattr(settings, "browser_worker_timeout", 12.0)
        timing = begin_request_timing(time.perf_counter() - 4)
        observed = []
        serving = []

        async def generate(account, prompt, timeout_ms, **opts):
            serving.append(account)
            observed.append(timeout_ms)
            if len(observed) == 1:
                await asyncio.sleep(0.025)
            return {
                "text": '{"status":"tool_use","tool_calls":[{"name":"weather","arguments":{}}]}',
                "model_selected": True,
            }

        pool = _pool(monkeypatch, generate)
        index = ToolIndex.create([{"name": "weather"}, {"name": "other"}], "hi", "auto", 40000)
        client = IndexedToolClient(pool, index)
        result = await client.generate(index.prefix + "hi", "gemini-flash")
        assert "weather" in result["text"]
        assert 1000 <= observed[1] < observed[0] <= 8000
        assert timing.worker_attempts == 2 and serving[0] == serving[1]
        timing.worker_deadline = time.perf_counter() - 1
        with pytest.raises(TimeoutError, match="budget"):
            await pool.generate("late", "gemini-flash")
        assert len(observed) == 2

    asyncio.run(run())


def test_breaker_first_fallback_respects_same_request_clock(gem_client, monkeypatch):
    from app.core.request_timing import current_request_timing
    from app.routers import openai

    pool = _pool(monkeypatch, AsyncMock(), account_pool)
    seen = []

    async def fallback(*args, **kwargs):
        timing = current_request_timing()
        assert timing.worker_deadline is not None
        seen.append(timing.worker_attempts)
        timing.worker_deadline = time.perf_counter() - 1
        return None

    monkeypatch.setattr(openai._BreakerGate, "check", lambda _: True)
    monkeypatch.setattr(openai, "_fallback_result", fallback)
    response = gem_client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer sk-test-key"},
        json={"model": "gemini-4-hydrogen", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 504 and response.json()["error"]["type"] == "timeout_error"
    assert seen == [0]
    pool._browser_worker_open.assert_not_awaited()


def test_stream_progress_does_not_reset_deadline_and_never_replays_partial(monkeypatch):
    async def run():
        timing = begin_request_timing()
        timing.worker_deadline = time.perf_counter() + 0.1
        closed = asyncio.Event()

        async def progress(*args, **kwargs):
            try:
                yield {"type": "delta", "text": "partial"}
                for _ in range(30):
                    await asyncio.sleep(0.01)
                    yield {"type": "ping"}
                pytest.fail("heartbeats kept a timed-out stream alive")
            finally:
                closed.set()

        pool = _pool(monkeypatch, AsyncMock())
        pool._browser_worker.generate_stream = progress
        stream = pool.generate_stream("hello", "gemini-flash")
        assert await anext(stream) == {"type": "delta", "text": "partial"}
        with pytest.raises(TimeoutError, match="budget"):
            await anext(stream)
        assert closed.is_set() and timing.worker_attempts == 1
        assert all(not a.active_requests and not a.consecutive_failures for a in pool._accounts)

    asyncio.run(run())


def test_harness_large_indexed_stream_records_real_answer(gem_client, app_main, tmp_path, monkeypatch):
    from app.core.log_store import LogStore

    store = LogStore(persist_path=str(tmp_path / "requests.json"))
    monkeypatch.setattr(app_main.app.state, "log_store", store)
    monkeypatch.setattr(settings, "agent_compact_threshold", 32000)
    tools = [
        {
            "type": "function",
            "function": {
                "name": f"lookup_{n}",
                "description": "Find an item " * 10,
                "parameters": {"type": "object", "properties": {"item": {"const": str(n) + "x" * 3500}}},
            },
        }
        for n in range(265)
    ]
    question = "你的模型 id"
    calls = []

    async def answer(account, prompt, timeout_ms, **kw):
        calls.append((len(prompt), kw["model"], kw["thinking_level"]))
        assert prompt.endswith(question) and all(f'"lookup_{n}"' in prompt for n in range(265))
        return {"text": '{"status":"text","content":"SYNTHETIC_ANSWER"}', "model_selected": True}

    pool = _pool(monkeypatch, answer, account_pool)
    response = gem_client.post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer sk-test-key"},
        json={
            "model": "gemini-4-hydrogen",
            "stream": True,
            "store": False,
            "tools": tools,
            "stream_options": {"include_usage": True},
            "reasoning_effort": "medium",
            "messages": [
                {"role": "system", "content": "Keep all tool names."},
                {"role": "user", "content": "previous request"},
                {"role": "assistant", "content": ("workspace line\n" * 9600)[:142646]},
                {"role": "user", "content": question},
            ],
        },
    )
    assert response.status_code == 200 and response.headers["x-context-tool-mode"] == "indexed"
    assert len(calls) == 1 and 0 < calls[0][0] <= 32000
    assert int(response.headers["x-context-folded-items"]) >= 2
    assert calls[0][1:] == ("gemini-4-hydrogen", "medium")
    assert "SYNTHETIC_ANSWER" in response.text and '"finish_reason": "stop"' in response.text
    assert '"usage"' in response.text and response.text.endswith("data: [DONE]\n\n")
    [record] = store.query()["records"]
    assert record["ttft_ms"] is not None and not record["error"]
    assert {"worker_attempts:1", "stream_completed"} <= set(record["tags"])
    assert all(not a.active_requests for a in pool._accounts)


@pytest.mark.parametrize("stream,tools", [(False, False), (True, False), (True, True)])
@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses"])
def test_scoped_followups_keep_serving_slot_without_reusing_a_page(gem_client, monkeypatch, path, stream, tools):
    calls = []

    async def answer(account, prompt, timeout_ms, **opts):
        calls.append((account, prompt, opts["conversation_id"]))
        return {
            "text": '{"status":"text","content":"turn_one"}' if tools else "turn_one",
            "model_selected": True,
            "conversation_id": "",
        }

    pool = _pool(monkeypatch, answer, account_pool)
    monkeypatch.setattr(pool, "_robin_index", 0)
    monkeypatch.setattr(pool, "_strategy", RotationStrategy.ROUND_ROBIN)

    def send(text, user, previous=None, store=True):
        data = {"model": "gemini-4-hydrogen", "user": user, "store": store, "stream": stream}
        tool = {"name": "example", "parameters": {"type": "object"}}
        if path.endswith("responses"):
            data["input"] = text
            if previous:
                data["previous_response_id"] = previous
            if tools:
                data["tools"] = [{"type": "function", **tool}]
        else:
            data["messages"] = [{"role": "user", "content": text}]
            data["conversation_id"] = "same-test-key"
            if tools:
                data["tools"] = [{"type": "function", "function": tool}]
        resp = gem_client.post(path, headers={"Authorization": "Bearer sk-test-key"}, json=data)
        assert resp.status_code == 200 and "turn_one" in resp.text and "fake-" not in resp.text
        if path.endswith("responses"):
            if stream:
                return next(
                    json.loads(s[5:])["response"]["id"]
                    for s in resp.text.splitlines()
                    if s.startswith("data:") and "response.completed" in s
                )
            return resp.json()["id"]

    first = send("original question", "one")
    send("followup", "one", first)
    assert len(calls) == 2 and calls[0][0] == calls[1][0]
    assert "original question" in calls[1][1] and "followup" in calls[1][1]
    assert calls[0][2] == calls[1][2] == ""
    send("other question", "two")
    assert calls[2][0] != calls[1][0] and "original question" not in calls[2][1]
    if not path.endswith("responses"):
        send("no-store", "one", store=False)
        assert "original question" not in calls[3][1]


@pytest.mark.parametrize("path", ["/v1/chat/completions", "/v1/responses", "/v1/messages"])
@pytest.mark.parametrize("pinned", ["user", "system"])
def test_oversized_pinned_text_is_rejected_before_sse_or_slot_acquisition(gem_client, monkeypatch, path, pinned):
    pool = _pool(monkeypatch, AsyncMock(side_effect=AssertionError("should not reach a browser")), account_pool)
    no_slot = AsyncMock(side_effect=AssertionError("should reject before queueing"))
    monkeypatch.setattr(pool, "acquire", no_slot)
    big = "SYNTHETIC_PRIVATE_TEXT" * 8050
    question = big if pinned == "user" else "What is my model?"
    body = {"model": "gemini-4-hydrogen", "stream": True, "store": False}
    if path == "/v1/responses":
        body["input"] = question
        if pinned == "system":
            body["instructions"] = big
    else:
        body["messages"] = [{"role": "user", "content": question}]
        if pinned == "system":
            if path == "/v1/messages":
                body["system"] = big
            else:
                body["messages"].insert(0, {"role": "system", "content": big})
    response = gem_client.post(path, headers={"Authorization": "Bearer sk-test-key"}, json=body)
    assert response.status_code == 422 and "text/event-stream" not in response.headers["content-type"]
    assert "32000" in response.json()["error"]["message"] and "SYNTHETIC_PRIVATE_TEXT" not in response.text
    no_slot.assert_not_awaited()


@pytest.mark.parametrize("operation", ["generateContent", "streamGenerateContent"])
def test_native_browser_rejects_oversize_input_without_attempt(gem_client, monkeypatch, operation):
    pool = _pool(monkeypatch, AsyncMock(), account_pool)
    payload = {"contents": [{"role": "user", "parts": [{"text": "x" * 32001}]}]}
    result = gem_client.post(
        "/v1beta/models/gemini-4-hydrogen:" + operation, json=payload, headers={"Authorization": "Bearer sk-test-key"}
    )
    assert result.status_code == 422
    assert "32000" in result.json()["error"]["message"] and "x" * 100 not in result.text
    pool._browser_worker_open.assert_not_awaited()


def test_browser_limit_is_not_imposed_on_http_or_media(monkeypatch):
    pool = _pool(monkeypatch, AsyncMock())
    assert pool.agent_prompt_limit([], None) == 32000
    for files, gem in [([{"filename": "test.png"}], None), ([], "test")]:
        assert pool.agent_prompt_limit(files, gem) == 200000
        assert pool.browser_prompt_error("a" * 32001, files, gem) is None
    pool._browser_worker = None
    assert pool.agent_prompt_limit([], None) == 200000
    assert pool.browser_prompt_error("a" * 32001, [], None) is None
