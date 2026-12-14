"""A Responses success needs usable output, not just a finished SSE exchange."""

import json
from unittest.mock import AsyncMock, Mock

import pytest

from app.routers import responses


AUTH = {"Authorization": "Bearer sk-test-key"}
FUNCTION = {"type": "function", "name": "lookup", "parameters": {"type": "object"}}


def _complete(gem_client, monkeypatch, events, *, stream=True, tools=()):
    async def upstream(*args, **kwargs):
        for event in events:
            yield event

    monkeypatch.setattr(responses.gemini_client, "generate_stream", upstream)
    monkeypatch.setattr(responses.gemini_client, "generate", AsyncMock(return_value=events[-1] if events else {}))
    saved = Mock(return_value=True)
    monkeypatch.setattr(responses, "save_turn", saved)
    body = {
        "model": "gemini-pro",
        "input": "hi",
        "stream": stream,
        "reasoning": {"effort": "medium"},
        "tools": list(tools),
        "store": True,
    }
    response = gem_client.post("/v1/responses", json=body, headers=AUTH)
    frames = [json.loads(s[5:]) for s in response.text.splitlines() if s.startswith("data:")]
    return response, frames, saved


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "text,tools",
    [
        ("", ()),
        (None, ()),
        (" \t\n\u200b\ufeff\u2060", ()),
        ("\u200e\x00", (FUNCTION,)),
        ('{"status":"text","content":null}', (FUNCTION,)),
        ('{"status":"text","content":""}', (FUNCTION,)),
        ('{"status":"text","content":"\\u200b"}', (FUNCTION,)),
        ('{"status":"text","content":[]}', (FUNCTION,)),
    ],
)
def test_no_visible_answer_is_not_success_or_history(gem_client, monkeypatch, stream, text, tools):
    result = {"type": "final", "text": text, "thoughts": "reasoning marker"}
    response, events, saved = _complete(gem_client, monkeypatch, [result], stream=stream, tools=tools)
    if stream:
        assert response.status_code == 200  # The SSE headers are already on the wire.
        assert events[-1]["type"] == "response.failed"
        assert events[-1]["response"]["status"] == "failed"
        assert events[-1]["response"]["error"]["message"]
        assert not any(
            e["type"] in ("response.output_text.delta", "response.completed", "response.output_item.done")
            for e in events
        )
    else:
        assert response.status_code == 502
        assert response.json()["error"]["type"] == "api_error"
    assert "reasoning marker" not in response.text
    saved.assert_not_called()


@pytest.mark.parametrize("upstream", [[], [{"type": "delta", "text": "\n\u200b"}]])
def test_no_final_and_no_visible_delta_fails(gem_client, monkeypatch, upstream):
    _, events, saved = _complete(gem_client, monkeypatch, upstream)
    assert events[-1]["type"] == "response.failed"
    assert all(e["type"] != "response.output_text.delta" for e in events)
    saved.assert_not_called()


@pytest.mark.parametrize(
    "chunks,final,expected",
    [
        ([" ", "\u200b"], "answer", "answer"),
        (["   ", "line 1", "\n", "line 2"], None, "   line 1\nline 2"),
        (["answer"], "", "answer"),
        (["answer"], "\u200b", "answer"),
        (["A"], "AB", "AB"),
        (["\n\n"], "\n\nA", "\n\nA"),
        ([], "👩\u200d💻", "👩\u200d💻"),
    ],
)
def test_deltas_and_final_output_agree(gem_client, monkeypatch, chunks, final, expected):
    upstream = [{"type": "delta", "text": chunk} for chunk in chunks] + [{"type": "final", "text": final}]
    _, events, saved = _complete(gem_client, monkeypatch, upstream)
    assert events[-1]["type"] == "response.completed"
    assert "".join(e["delta"] for e in events if e["type"] == "response.output_text.delta") == expected
    assert events[-1]["response"]["output"][0]["content"][0]["text"] == expected
    assert saved.call_args.args[3][0]["content"][0]["text"] == expected


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("tools", [(), (FUNCTION,)])
def test_image_alone_is_real_output(gem_client, monkeypatch, stream, tools):
    upstream = [{"type": "final", "text": None, "images": [{"id": "generated-123"}]}]
    response, events, saved = _complete(gem_client, monkeypatch, upstream, stream=stream, tools=tools)
    body = events[-1]["response"] if stream else response.json()
    assert body["status"] == "completed"
    message = body["output"][0]["content"][0]["text"]
    assert "/images/generated-123" in message
    if stream:
        assert "".join(e["delta"] for e in events if e["type"] == "response.output_text.delta") == message
    saved.assert_called_once()


@pytest.mark.parametrize(
    "tool,output_type,args",
    [
        (FUNCTION, "function_call", {}),
        ({"type": "custom", "name": "lookup"}, "custom_tool_call", {"input": "value"}),
    ],
)
def test_tool_only_does_not_require_text(gem_client, monkeypatch, tool, output_type, args):
    text = json.dumps({"status": "tool_use", "tool_calls": [{"name": "lookup", "arguments": args}]})
    _, events, saved = _complete(gem_client, monkeypatch, [{"type": "final", "text": text}], tools=[tool])
    assert events[-1]["type"] == "response.completed"
    assert [item["type"] for item in events[-1]["response"]["output"]] == [output_type]
    saved.assert_called_once()


def test_visibility_ignores_formatting_not_user_text():
    from app.core.visible_output import has_visible_text

    for empty in [None, False, [], {}, 1, "", "\n\t\x00\ufeff\u200b", "\u202e\u2060\u200d\ufe0f", "\u2800\u3164"]:
        assert not has_visible_text(empty)
    for visible in ["0", "\t中\n", "👩\u200d💻", "\u200b?", "e\u0301"]:
        assert has_visible_text(visible)


def test_image_markdown_is_a_delta_even_after_text(gem_client, monkeypatch):
    events = [{"type": "delta", "text": "caption"}, {"type": "final", "text": "", "images": [{"id": "generated-432"}]}]
    _, frames, _ = _complete(gem_client, monkeypatch, events)
    text = "".join(e["delta"] for e in frames if e["type"] == "response.output_text.delta")
    assert text.startswith("caption\n") and "/images/generated-432" in text
    assert frames[-1]["response"]["output"][0]["content"][0]["text"] == text


@pytest.mark.parametrize("stream", [True, False])
def test_tool_wrapped_null_caption_does_not_hide_image(gem_client, monkeypatch, stream):
    upstream = [{"text": '{"status":"text","content":null}', "images": [{"id": "generated-999"}]}]
    response, events, saved = _complete(gem_client, monkeypatch, upstream, stream=stream, tools=[FUNCTION])
    body = events[-1]["response"] if stream else response.json()
    assert body["status"] == "completed"
    assert "/images/generated-999" in body["output"][0]["content"][0]["text"]
    saved.assert_called_once()
