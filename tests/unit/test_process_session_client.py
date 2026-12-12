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


def test_botguard_failure_retries_instead_of_sending_a_tokenless_request(monkeypatch):
    """签名失败必须是可重试错误，不能把没有 inner[3] 的请求发出去（那会拿到固定套话）。"""
    from app.core import botguard

    client = _client(monkeypatch)
    client._http = object()
    monkeypatch.setattr(botguard, "available", lambda: True)
    calls = {"n": 0}

    async def fake_sign(http, prompt, cid=""):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return botguard.BotguardToken("!" + "a" * 20, "b" * 32)

    monkeypatch.setattr(botguard, "sign", fake_sign)
    monkeypatch.setattr(gc.settings, "gemini_botguard_enabled", True, raising=False)

    async def events(_request):
        yield ps.ProcessSessionEvent(kind="candidate", text="4")
        yield ps.ProcessSessionEvent(kind="token", token="AwAAAA")

    monkeypatch.setattr(client, "_process_session_events", events)

    async def run():
        return [e async for e in client._process_session_stream(
            "2+2", "gemini-3-pro", None, False, ""
        )]

    out = asyncio.run(run())
    assert calls["n"] >= 2          # 第一次签名失败 → 换一次重试
    assert [e["type"] for e in out] == ["delta", "final"]
    assert out[0]["text"] == "4"


def test_attestation_binds_the_token_to_the_request_client_id(monkeypatch):
    """WAA 令牌必须绑在模型头第 17 槽的 client_id 上；空 cid 会静默退化成拒答套话。"""
    from app.core import botguard

    client = _client(monkeypatch)
    client._http = object()
    seen = {}

    async def fake_sign(http, prompt, cid=""):
        seen["cid"] = cid
        return botguard.BotguardToken("!" + "a" * 20, "b" * 32)

    monkeypatch.setattr(botguard, "available", lambda: True)
    monkeypatch.setattr(botguard, "sign", fake_sign)
    monkeypatch.setattr(gc.settings, "gemini_botguard_enabled", True, raising=False)

    token = asyncio.run(client._process_session_attestation("你的模型id", 30.0))

    assert token is not None
    assert seen["cid"] == client._session_uuid == "CLIENT-UUID"


def test_process_session_headers_include_form_content_type(monkeypatch):
    """WebChannel 上行缺 content-type 时 Google 前端直接 400（2026-12-12 真机事故）。"""
    client = _client(monkeypatch)
    client._auth_user = 0
    headers = client._process_session_headers()
    assert headers.get("content-type") == "application/x-www-form-urlencoded"


def test_empty_process_session_reply_retries_instead_of_returning_nothing(monkeypatch):
    """上游 200 但零正文：必须按可重试失败处理，不能回一个空答案。"""
    client = _client(monkeypatch)
    calls = {"n": 0}

    async def events(_request):
        calls["n"] += 1
        if calls["n"] == 1:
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
    assert out[-1]["text"] == "4"


def test_http_400_is_not_downgraded_to_the_old_channel(monkeypatch):
    """400 = 我们自己的请求不合法，必须暴露；只有 404/405 才允许回退旧接口。"""
    client = _client(monkeypatch)

    async def events(_request):
        raise ps.ProcessSessionError("processSession send HTTP 400: boom", status_code=400)
        yield  # pragma: no cover - 让函数保持 async generator

    monkeypatch.setattr(client, "_process_session_events", events)

    async def run():
        return [e async for e in client._process_session_stream(
            "2+2", "gemini-3-pro", None, False, ""
        )]

    with pytest.raises(gc.HTTPStatusError) as info:
        asyncio.run(run())
    assert info.value.status_code == 400


def test_elicitations_chips_are_stripped_from_stream_and_final(monkeypatch):
    """网页端追问建议块只给 UI 用，API 输出里不能出现这些标签。"""
    client = _client(monkeypatch)
    body = (
        "晚风轻叩微凉的窗。\n\n"
        '<ElicitationsGroup message="想换风格：">\n'
        '  <Elicitation label="改成七言绝句" query="改写成七言绝句"/>\n'
        "</ElicitationsGroup>"
    )

    async def events(_request):
        # 模拟标签被拆成两帧到达：第一帧只到一半，不能流出去
        yield ps.ProcessSessionEvent(kind="candidate", text=body[:12] + "<ElicitationsGr")
        yield ps.ProcessSessionEvent(kind="candidate", text=body)
        yield ps.ProcessSessionEvent(kind="token", token="AwAAAA")

    monkeypatch.setattr(client, "_process_session_events", events)

    async def run():
        return [e async for e in client._process_session_stream(
            "写诗", "gemini-3-pro", None, False, ""
        )]

    out = asyncio.run(run())
    streamed = "".join(e["text"] for e in out if e["type"] == "delta")
    assert "<Elicitation" not in streamed
    assert out[-1]["type"] == "final"
    assert "<Elicitation" not in out[-1]["text"]
    assert out[-1]["text"].startswith("晚风轻叩微凉的窗。")


def test_followup_chip_is_stripped_from_stream_and_final(monkeypatch):
    """另一种追问建议标签 <FollowUp …/> 也不能混进正文（2026-12-12 真机样本）。"""
    client = _client(monkeypatch)
    body = (
        "风翻开黄昏的最后一页。\n\n"
        '<FollowUp label="需要我按特定主题再写一首吗？" query="按冬天主题再写一首"/>'
    )

    async def events(_request):
        yield ps.ProcessSessionEvent(kind="candidate", text=body)
        yield ps.ProcessSessionEvent(kind="token", token="AwAAAA")

    monkeypatch.setattr(client, "_process_session_events", events)

    async def run():
        return [e async for e in client._process_session_stream(
            "写诗", "gemini-3-pro", None, False, ""
        )]

    out = asyncio.run(run())
    streamed = "".join(e["text"] for e in out if e["type"] == "delta")
    assert "<FollowUp" not in streamed
    assert out[-1]["text"] == "风翻开黄昏的最后一页。"
