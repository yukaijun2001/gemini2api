"""Agent turns through the real HTTP routers; no upstream network or credentials."""

import json

import pytest

from app.config import settings
from app.core.agent_context import compact_threshold, context_tokens, prepare_context
from app.core.gemini_client import THINKING_LEVEL_MEDIUM

AUTH = {"Authorization": "Bearer sk-test-key"}
CHAT = "/v1/chat/completions"
RESP = "/v1/responses"
MODEL = "gemini-pro"


def _msg(role, text):
    return {"role": role, "content": text}


def _events(response):
    return [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]


def _long_history():
    items = [
        _msg("developer", "Keep the answer in Chinese."),
        _msg("user", "记住项目代号：海棠-718。"),
        _msg("assistant", "好的。"),
    ]
    for i in range(64):
        items += [_msg("user", f"查看记录-{i}"), _msg("assistant", f"记录-{i} " + "日志" * 1900)]
    return items + [_msg("user", "项目代号是什么？")]


@pytest.fixture
def model(monkeypatch):
    from app.core.account_pool import account_pool

    seen = []
    replies = []

    async def generate(prompt, model, conversation_id="", attachments=None, **kwargs):
        seen.append(dict(prompt=prompt, model=model, attachments=attachments, **kwargs))
        result = replies.pop(0) if replies else "reply"
        if isinstance(result, Exception):
            raise result
        return {"text": result, "images": [], "conversation_id": ""}

    async def generate_stream(*args, **kwargs):
        result = await generate(*args, **kwargs)
        yield {"type": "delta", "text": result["text"]}
        yield {"type": "final", **result}

    monkeypatch.setattr(account_pool, "generate", generate)
    monkeypatch.setattr(account_pool, "generate_stream", generate_stream)
    monkeypatch.setattr(account_pool, "_browser_worker", object())
    monkeypatch.setattr(account_pool, "_accounts", [])
    monkeypatch.setattr(settings, "agent_compact_threshold", 32000)
    return seen, replies


@pytest.mark.parametrize("path,field", [(CHAT, "messages"), (RESP, "input")])
@pytest.mark.parametrize("stream", [False, True])
def test_auto_compacts_before_422_preserves_brief_rules_and_tail(gem_client, model, path, field, stream):
    seen, _ = model
    body = {"model": MODEL, field: _long_history(), "stream": stream, "reasoning_effort": "medium"}
    result = gem_client.post(path, headers=AUTH, json=body)
    assert result.status_code == 200 and "reply" in result.text
    assert len(seen) == 1 and seen[0]["extended_thinking"] == THINKING_LEVEL_MEDIUM
    text = seen[0]["prompt"]
    assert result.headers["x-context-compacted"] == "true"
    assert int(result.headers["x-context-estimated-tokens"]) > 150000
    assert int(result.headers["x-context-effective-tokens"]) == context_tokens(text) < 32000
    assert 0 < int(result.headers["x-context-folded-items"]) < len(body[field])
    assert all(marker in text for marker in ("Keep the answer in Chinese.", "海棠-718", "查看记录-63"))
    assert text.endswith("项目代号是什么？")


def test_soft_trigger_config_is_not_a_hard_cutoff(gem_client, model, monkeypatch):
    seen, _ = model
    history = [_msg("user", "保留编号1"), _msg("assistant", "a" * 8000), _msg("user", "继续")]

    def send(**options):
        result = gem_client.post(RESP, json={"model": MODEL, "input": history, **options}, headers=AUTH)
        assert result.status_code == 200
        return result.headers["x-context-compacted"]

    option = [{"type": "compaction", "compact_threshold": 1024}]
    assert send() == "false"
    assert send(context_management=option) == "true"
    assert len(seen[-1]["prompt"]) < 1000
    monkeypatch.setattr(settings, "agent_compact_threshold", 1024)
    assert send() == "true"
    assert send(truncation="disabled") == "false"
    monkeypatch.setattr(settings, "agent_compact_threshold", 0)
    assert send(context_management=option) == "false"
    assert compact_threshold([{"type": "compaction"}]) == 0
    with pytest.raises(ValueError):
        compact_threshold(option + [{"type": "invalid"}])


def test_current_turn_never_cut_or_marked_as_a_success(gem_client, model):
    seen, _ = model
    current = "新" * 200001
    result = gem_client.post(RESP, json={"model": MODEL, "input": current, "stream": True}, headers=AUTH)
    assert result.status_code == 422 and not seen
    assert current[:100] not in result.text


def test_standalone_compaction_is_replayable_and_does_not_generate(gem_client, model):
    seen, _ = model
    initial = {"input": _long_history(), "model": MODEL, "instructions": "ONE-SHOT"}
    count = gem_client.post(RESP + "/input_tokens", headers=AUTH, json=initial)
    compact = gem_client.post("/openai" + RESP + "/compact", headers=AUTH, json=initial)
    assert not seen and count.json()["input_tokens"] == compact.json()["usage"]["input_tokens"]
    assert compact.json()["object"] == "response.compaction"
    assert "ONE-SHOT" not in compact.text
    items = compact.json()["output"]
    assert len(items) < len(initial["input"])
    result = gem_client.post(RESP, headers=AUTH, json={"input": items, "model": MODEL})
    assert result.status_code == 200
    assert "海棠-718" in seen[0]["prompt"] and "ONE-SHOT" not in seen[0]["prompt"]


def test_complete_and_incomplete_tool_groups_are_atomic():
    calls = [{"type": "function_call", "name": "lookup", "call_id": c, "arguments": "{}"} for c in ("x", "y")]
    outputs = [{"type": "function_call_output", "call_id": c, "output": "a" * 10000} for c in ("y", "x")]
    items = [_msg("user", "start"), *calls, *outputs, _msg("user", "continue")]
    folded = prepare_context(items, threshold=1024, responses=True)
    assert not any(it.get("call_id") for it in folded.items)
    assert folded.prompt.endswith("continue") and "start" in folded.prompt
    for keep in [items[:-2] + items[-1:], items[:-1]]:
        result = prepare_context(keep, threshold=1024, responses=True)
        assert all(call in result.items for call in calls)
        assert outputs[0] in result.items


def test_compaction_keeps_referenced_identifier_from_middle_of_old_history():
    items = _long_history()
    items[14]["content"] = "z" * 3000 + " app/cache.py uses lilac-373. " + "w" * 3000
    items[-1]["content"] = "What does app/cache.py use?"
    result = prepare_context(items, threshold=32000)
    assert result.folded > 14
    assert "lilac-373" in result.prompt and result.prompt.endswith(items[-1]["content"])


def test_anthropic_agent_tool_history_compacts_whole_pairs(gem_client, model):
    seen, _ = model
    messages = [_msg("user", "Check the project status")]
    for n in range(20):
        messages += [
            _msg("assistant", [{"type": "tool_use", "id": f"call-{n}", "name": "lookup", "input": {"index": n}}]),
            _msg(
                "user", [{"type": "tool_result", "tool_use_id": f"call-{n}", "content": "data" * 4500 + f"finish-{n}"}]
            ),
        ]
    body = {
        "model": MODEL,
        "system": "SYS",
        "messages": messages,
        "tools": [{"name": "lookup", "input_schema": {"type": "object"}}],
    }
    result = gem_client.post("/v1/messages", headers=AUTH, json=body)
    assert result.status_code == 200 and result.headers["x-context-compacted"] == "true"
    assert int(result.headers["x-context-folded-items"]) % 2 == 0
    assert all(s in seen[0]["prompt"] for s in ("SYS", "Check the project status", "finish-19"))
    assert len(seen[0]["prompt"]) <= 200000


def test_oversize_replacement_invalidates_old_chat_snapshot(monkeypatch):
    from app.core import agent_context as ac
    from app.core.response_history import ResponseHistory

    monkeypatch.setattr(ac, "response_history", ResponseHistory(max_items=2))
    q, a = [_msg("user", "old")], [_msg("assistant", "response")]
    assert ac.save_turn("chat", "k", q, a)
    assert not ac.save_turn("chat", "k", q + a + q, a)
    assert ac.chat_history("chat", "k", [_msg("user", "latest")]) == [_msg("user", "latest")]


def test_replayed_tool_image_survives_compaction(gem_client, model):
    seen, _ = model
    items = _long_history() + [
        {"type": "function_call", "name": "plot", "call_id": "a", "arguments": "{}"},
        {
            "type": "function_call_output",
            "call_id": "a",
            "output": [{"type": "input_image", "image_url": "data:image/png;base64,aGk="}],
        },
        _msg("user", "read plot"),
    ]
    result = gem_client.post(RESP, headers=AUTH, json={"input": items, "model": MODEL})
    assert result.headers["x-context-compacted"] == "true"
    assert len(seen[0]["attachments"]) == 1 and seen[0]["attachments"][0]["data"] == b"hi"


@pytest.mark.parametrize("stream", [False, True])
def test_responses_previous_id_tool_turn_and_branching(gem_client, model, stream):
    seen, replies = model
    replies.append(
        json.dumps(
            {
                "status": "tool_use",
                "tool_calls": [
                    {"name": "lookup", "arguments": {"id": 2}},
                    {"name": "note", "arguments": {"input": "hello\nworld"}},
                ],
            }
        )
    )
    body = {
        "model": MODEL,
        "input": _long_history(),
        "stream": stream,
        "instructions": "FIRST-TURN",
        "tools": [{"type": "function", "name": "lookup"}, {"type": "custom", "name": "note"}],
    }
    first = gem_client.post(RESP, headers=AUTH, json=body)
    assert first.status_code == 200
    obj = _events(first)[-1]["response"] if stream else first.json()
    assert obj["store"] is True
    call, note = obj["output"]
    assert call["type"] == "function_call" and note["type"] == "custom_tool_call"
    assert note["input"] == "hello\nworld"
    if stream:
        assert "response.custom_tool_call_input.done" in first.text
    for value in ["blue", "green"]:
        next_body = {
            "model": MODEL,
            "previous_response_id": obj["id"],
            "stream": stream,
            "input": [
                {"type": "custom_tool_call_output", "call_id": note["call_id"], "output": "ok"},
                {"type": "function_call_output", "call_id": call["call_id"], "output": value},
            ],
        }
        result = gem_client.post(RESP, headers=AUTH, json=next_body)
        reply = _events(result)[-1]["response"] if stream else result.json()
        assert reply["previous_response_id"] == obj["id"]
        assert reply["output"][0]["content"][0]["text"] == "reply"
        prompt = seen[-1]["prompt"]
        assert prompt.count(note["call_id"]) == prompt.count(call["call_id"]) == 2
        assert "FIRST-TURN" not in prompt and "海棠-718" in prompt and value in prompt
    assert "blue" not in seen[-1]["prompt"]


def test_responses_history_store_false_and_key_isolation(gem_client, model, monkeypatch, tmp_path):
    import app.core.access_key_store as aks

    keys = aks.AccessKeyStore(file_path=str(tmp_path / "keys.json"))
    monkeypatch.setattr(aks, "access_key_store", keys)
    a, b = [{"Authorization": f"Bearer {keys.create(name).key}"} for name in ("a", "b")]
    seen, _ = model
    for persist in (True, False):
        first = gem_client.post(RESP, headers=a, json={"model": MODEL, "input": "PINEAPPLE", "store": persist})
        rid = first.json()["id"]
        turn = {"model": MODEL, "input": "next", "previous_response_id": rid}
        other = gem_client.post(RESP, headers=b, json=turn)
        assert other.status_code == 400 and "PINEAPPLE" not in other.text
        own = gem_client.post(RESP, headers=a, json=turn)
        assert own.status_code == (200 if persist else 400)
        if persist:
            assert "PINEAPPLE" in seen[-1]["prompt"]
    assert len(seen) == 3


@pytest.mark.parametrize("stream", [False, True])
def test_chat_incremental_turns_full_replay_and_user_isolation(gem_client, model, stream):
    seen, _ = model

    def chat(messages, user="a", thread="same"):
        result = gem_client.post(
            CHAT,
            headers=AUTH,
            json={"model": MODEL, "messages": messages, "conversation_id": thread, "user": user, "stream": stream},
        )
        assert result.status_code == 200
        return seen[-1]["prompt"]

    start = _msg("user", "memorize 9137")
    chat([start])
    assert "9137" not in chat([_msg("user", "next")], user="b")
    assert "9137" not in chat([_msg("user", "next")], thread="other")
    assert "9137" in chat([_msg("user", "next")])
    assert chat([start, _msg("assistant", "reply"), _msg("user", "again")]).count("9137") == 1


def test_harness_large_tools_parallel_calls_and_usage(gem_client, model):
    seen, replies = model
    replies.append(
        json.dumps(
            {"status": "tool_use", "tool_calls": [{"name": f"lookup_{i}", "arguments": {"n": i}} for i in range(2)]}
        )
    )
    tools = [
        {
            "type": "function",
            "function": {
                "name": f"lookup_{i}",
                "description": "description " * 500,
                "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]},
            },
        }
        for i in range(70)
    ]
    body = {
        "model": MODEL,
        "stream": True,
        "stream_options": {"include_usage": True},
        "tools": tools,
        "conversation_id": "session",
        "messages": [_msg("user", "hello")],
    }
    first = gem_client.post(CHAT, headers=AUTH, json=body)
    assert first.headers["x-context-compacted"] == "true"
    assert len(seen[0]["prompt"]) < 50000 and "lookup_69" in seen[0]["prompt"]
    frames = _events(first)
    assert frames[-1]["usage"]["prompt_tokens"] > 0 and frames[-1]["choices"] == []
    calls = [c for f in frames for choice in f["choices"] for c in (choice["delta"].get("tool_calls") or [])]
    assert [c["index"] for c in calls] == [0, 1]
    body["messages"] = [
        {"role": "tool", "tool_call_id": c["id"], "content": f'value{c["index"]}'} for c in reversed(calls)
    ]
    body["tool_choice"] = "none"
    second = gem_client.post(CHAT, headers=AUTH, json=body)
    assert second.status_code == 200 and second.text.endswith("data: [DONE]\n\n")
    assert "reply" in second.text and "lookup_69" not in seen[1]["prompt"]
    for call in calls:
        assert seen[1]["prompt"].count(call["id"]) == 2
