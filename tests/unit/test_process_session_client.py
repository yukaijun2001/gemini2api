"""processSession 在 GeminiWebClient 里的流式/失败重试行为（不联网）。"""

import asyncio

import pytest

from app.core import gemini_client as gc
from app.core import process_session as ps


def _client(monkeypatch):
    client = gc.GeminiWebClient.__new__(gc.GeminiWebClient)
    client._family_model = {}
    client._discovered_models = {}
    client._language = "en"
    client._session_uuid = "CLIENT-UUID"
    client._build_label = "build"
    client._account_tier_code = 3
    client._enterprise_tier = 0

    async def _sleep(*_a, **_kw):
        return None

    monkeypatch.setattr(gc.asyncio, "sleep", _sleep)
    return client


def test_stream_emits_thoughts_before_delta_and_final(monkeypatch):
    client = _client(monkeypatch)

    async def events(_request):
        yield ps.ProcessSessionEvent(kind="candidate", thought="想", text="")
        yield ps.ProcessSessionEvent(kind="candidate", thought="想一想", text="2 + 2")
        yield ps.ProcessSessionEvent(kind="candidate", thought="", text="2 + 2 = 4")
        yield ps.ProcessSessionEvent(kind="token", token="AwAAAA")

    monkeypatch.setattr(client, "_process_session_events", events)

    async def run():
        return [e async for e in client._process_session_stream(
            "2+2", "gemini-3-pro", None, False, ""
        )]

    out = asyncio.run(run())
    kinds = [e["type"] for e in out]
    assert kinds == ["thoughts", "thoughts", "delta", "delta", "final"]
    assert out[0]["text"] == "想"
    assert out[1]["text"] == "一想"
    assert out[2]["text"] == "2 + 2"
    assert out[3]["text"] == " = 4"
    assert out[-1]["text"] == "2 + 2 = 4"
    assert out[-1]["conversation_id"] == ""


def test_stream_retries_canned_reply_without_emitting_it(monkeypatch):
    client = _client(monkeypatch)
    calls = {"n": 0}

    async def events(_request):
        calls["n"] += 1
        if calls["n"] == 1:
            yield ps.ProcessSessionEvent(
                kind="candidate", text="我只是一个语言模型，无法提供这方面的帮助。"
            )
            yield ps.ProcessSessionEvent(kind="token", token="AwAAAA")
        else:
            yield ps.ProcessSessionEvent(kind="candidate", text="4")
            yield ps.ProcessSessionEvent(kind="token", token="AwAAAA")

    monkeypatch.setattr(client, "_process_session_events", events)

    async def run():
        return [e async for e in client._process_session_stream(
            "2+2", "gemini-3-pro", None, False, ""
        )]

    out = asyncio.run(run())
    assert calls["n"] == 2
    assert [e["type"] for e in out] == ["delta", "final"]
    assert out[0]["text"] == "4"
    assert out[-1]["text"] == "4"


def test_non_streaming_collects_text_and_returns_empty_conversation(monkeypatch):
    client = _client(monkeypatch)

    async def events(_request):
        yield ps.ProcessSessionEvent(kind="candidate", text="2 + 2 = 4")
        yield ps.ProcessSessionEvent(kind="token", token="AwAAAA")

    monkeypatch.setattr(client, "_process_session_events", events)

    result = asyncio.run(client._process_session_once("2+2", "gemini-3-pro", None, False))
    assert result["text"] == "2 + 2 = 4"
    assert result["conversation_id"] == ""


def test_non_streaming_canned_reply_raises(monkeypatch):
    client = _client(monkeypatch)

    async def events(_request):
        yield ps.ProcessSessionEvent(
            kind="candidate", text="我只是一个语言模型，无法提供这方面的帮助。"
        )
        yield ps.ProcessSessionEvent(kind="token", token="AwAAAA")

    monkeypatch.setattr(client, "_process_session_events", events)

    with pytest.raises(gc.GeminiRefusalReply):
        asyncio.run(client._process_session_once("2+2", "gemini-3-pro", None, False))
