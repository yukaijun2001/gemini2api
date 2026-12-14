"""Large, distinct schemas cannot be fixed by shortening descriptions alone."""

import json

import pytest

from app.config import settings
from app.core.account_pool import account_pool
from app.core.agent_context import prepare_context
from app.utils.tools import build_tool_prompt

AUTH = {"Authorization": "Bearer sk-test-key"}
QUESTION = "你的模型 id"
CHAT = "/v1/chat/completions"
RESPONSES = "/v1/responses"
MESSAGES = "/v1/messages"


@pytest.fixture(scope="module")
def catalog():
    # Force the last-resort *inline* rendering to exactly the observed size.
    # Each tool has a unique literal; removing it would change the contract.
    functions = [
        {
            "name": f"lookup_{n}",
            "description": "Find a parcel",
            "parameters": {
                "type": "object",
                "properties": {"item": {"type": "string", "const": f"ITEM_{n}_" + "x" * 3500}},
                "required": ["item"],
                "additionalProperties": False,
            },
        }
        for n in range(265)
    ]
    size = len(build_tool_prompt(QUESTION, functions, max_chars=200000))
    assert size < 984917
    functions[-1]["parameters"]["properties"]["item"]["const"] += "y" * (984917 - size)
    assert len(build_tool_prompt(QUESTION, functions, max_chars=200000)) == 984917
    return functions


@pytest.fixture
def upstream(monkeypatch):
    prompts, replies = [], []

    async def generate(prompt, model, conversation_id="", attachments=None, **kw):
        assert len(prompt) <= 200000
        assert not conversation_id
        prompts.append(prompt)
        return {"text": replies.pop(0), "images": [], "conversation_id": ""}

    monkeypatch.setattr(settings, "agent_compact_threshold", 32000)
    monkeypatch.setattr(account_pool, "_browser_worker", object())
    monkeypatch.setattr(account_pool, "_accounts", [])
    monkeypatch.setattr(account_pool, "generate", generate)
    return prompts, replies


def _body(path, tools, stream=False):
    body = {"stream": stream, "model": "gemini-pro", "store": False}
    if path == RESPONSES:
        return {**body, "input": QUESTION, "tools": [{"type": "function", **t} for t in tools]}
    body["messages"] = [{"role": "user", "content": QUESTION}]
    if path == MESSAGES:
        body["tools"] = [
            {"name": t["name"], "description": t["description"], "input_schema": t["parameters"]} for t in tools
        ]
    else:
        body["tools"] = [{"type": "function", "function": t} for t in tools]
    return body


def _call(name, **args):
    return json.dumps({"status": "tool_use", "tool_calls": [{"name": name, "arguments": args}]})


@pytest.mark.parametrize("path", [CHAT, RESPONSES, MESSAGES])
@pytest.mark.parametrize("stream", [False, True])
def test_265_tools_short_question_needs_one_pass(gem_client, catalog, upstream, path, stream):
    prompts, replies = upstream
    replies.append('{"status":"text","content":"DIRECT_REPLY"}')
    response = gem_client.post(path, headers=AUTH, json=_body(path, catalog, stream))
    assert response.status_code == 200 and "DIRECT_REPLY" in response.text
    assert response.headers["x-context-tool-mode"] == "indexed"
    assert len(prompts) == 1 and len(prompts[0]) < 40000
    assert prompts[0].endswith(QUESTION) and "ITEM_42_" not in prompts[0]
    assert all(f'"{t["name"]}"' in prompts[0] for t in catalog)


@pytest.mark.parametrize("path", [CHAT, RESPONSES, MESSAGES])
@pytest.mark.parametrize("stream", [False, True])
def test_only_final_invocation_reaches_client(gem_client, catalog, upstream, path, stream):
    prompts, replies = upstream
    value = catalog[42]["parameters"]["properties"]["item"]["const"]
    replies.extend([_call("lookup_42", item="UNTRUSTED_GUESS"), _call("lookup_42", item=value)])
    response = gem_client.post(path, headers=AUTH, json=_body(path, catalog, stream))
    assert response.status_code == 200 and "UNTRUSTED_GUESS" not in response.text
    assert len(prompts) == 2 and prompts[1].endswith(QUESTION)
    assert "ITEM_41_" not in prompts[1] and "UNTRUSTED_GUESS" not in prompts[1]
    assert value in prompts[1] and "additionalProperties" in prompts[1]
    if path == CHAT:
        assert "tool_calls" in response.text and value in response.text
    elif path == RESPONSES:
        assert "function_call" in response.text and value in response.text
    else:
        assert "tool_use" in response.text and value in response.text


def test_forced_choice_skips_index_and_keeps_constraints(gem_client, catalog, upstream):
    prompts, replies = upstream
    body = _body(CHAT, catalog)
    body["tool_choice"] = {"type": "function", "function": {"name": "lookup_43"}}
    replies.append(_call("lookup_43", item=catalog[43]["parameters"]["properties"]["item"]["const"]))
    response = gem_client.post(CHAT, headers=AUTH, json=body)
    assert response.status_code == 200 and len(prompts) == 1
    assert "ITEM_43_" in prompts[0] and "ITEM_42_" not in prompts[0]
    assert "You MUST use the tool: lookup_43" in prompts[0]


def test_overage_still_fails_closed_and_explains_pinned_content(gem_client, upstream):
    prompts, _ = upstream
    body = _body(CHAT, [], True)
    body["messages"].insert(0, {"role": "system", "content": "PRIVATE_CONTENT" * 20000})
    response = gem_client.post(CHAT, headers=AUTH, json=body)
    assert not prompts and response.status_code == 422
    assert "system/developer~" in response.text and "reduce workspace instructions" in response.text
    assert "PRIVATE_CONTENT" not in response.text and "context_length_exceeded" in response.text


def test_never_replace_disabled_or_ambiguous_catalog_with_index(catalog):
    question = [{"role": "user", "content": QUESTION}]
    for tools, threshold in [(catalog, 0), (catalog + catalog[:1], 32000)]:
        result = prepare_context(question, threshold=threshold, tools=tools)
        assert result.tool_index is None and len(result.prompt) > 200000


@pytest.mark.parametrize("answers", [["_missing"], ["lookup_42", "lookup_43"]])
def test_unadvertised_or_unexpanded_tool_is_never_returned(gem_client, catalog, upstream, answers):
    prompts, replies = upstream
    replies.extend(_call(name) for name in answers)
    response = gem_client.post(CHAT, headers=AUTH, json={**_body(CHAT, catalog), "reasoning_effort": "none"})
    assert response.status_code == 502
    assert "tool_calls" not in response.text and "undeclared" in response.text
    assert len(prompts) == len(answers)
