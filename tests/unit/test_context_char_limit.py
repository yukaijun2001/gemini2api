"""Exercise the rendered character budget independently of the token trigger."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.agent_context import context_tokens, prepare_context
from app.core.gemini_client import HTTPStatusError
from app.utils.tools import build_tool_prompt


LIMIT = 32_000


def _history():
    messages = [{"role": "system", "content": "RETAIN_SYSTEM"}, {"role": "developer", "content": "RETAIN_DEV"}]
    for n in range(18):
        messages.extend([
            {"role": "user", "content": f"question {n}"},
            {"role": "assistant", "content": f"answer {n}: " + "x" * 2600},
        ])
    return messages + [{"role": "user", "content": "latest question"}]


def _catalog(n, width):
    return [{"name": f"lookup_{i}", "description": "Find the item. " * 8,
             "parameters": {"type": "object", "properties": {"id": {"const": f"ITEM_{i}_" + "x" * width}}}}
            for i in range(n)]


@pytest.mark.parametrize("responses", [True, False])
def test_char_limit_below_token_threshold_preserves_rules_and_recent_turns(responses):
    items = _history()
    options = dict(instructions="RETAIN_INSTRUCTIONS", responses=responses, threshold=32_000)
    full = prepare_context(items, **options)
    assert full.before < options["threshold"] and len(full.prompt) > LIMIT
    assert full.headers()["X-Context-Max-Chars"] == "200000" and not full.folded
    short = prepare_context(items, max_chars=LIMIT, **options)
    assert short.headers()["X-Context-Max-Chars"] == "32000" and 0 < short.folded < len(items)
    assert len(short.prompt) <= LIMIT and short.after == context_tokens(short.prompt)
    assert all(s in short.prompt for s in ("RETAIN_SYSTEM", "RETAIN_DEV", "RETAIN_INSTRUCTIONS"))
    assert short.items[-7:] == items[-7:] and short.prompt.endswith("latest question")
    assert items == _history()


@pytest.mark.parametrize("role", ["system", "developer", "user"])
def test_unshrinkable_input_is_preserved_for_route_rejection(role):
    text = "超" * (LIMIT + 1)
    items = _history()
    items[-1 if role == "user" else int(role == "developer")]["content"] = text
    result = prepare_context(items, threshold=32_000, max_chars=LIMIT)
    assert len(result.prompt) > LIMIT and text in result.prompt


def test_disabled_keeps_original_content_catalog_and_no_index():
    items, tools = _history(), _catalog(25, 1300)
    full = prepare_context(items, tools=tools, threshold=0)
    context = prepare_context(items, tools=tools, threshold=0, max_chars=LIMIT)
    assert context.prompt == full.prompt and len(context.prompt) > LIMIT
    assert context.items == items and not context.folded and not context.tool_index


def test_no_room_for_digest_keeps_history_for_explicit_rejection():
    items = [{"role": "user", "content": "earlier request"}, {"role": "assistant", "content": "answer" * 100},
             {"role": "user", "content": "x" * (LIMIT - 10)}]
    context = prepare_context(items, threshold=32_000, max_chars=LIMIT)
    assert context.items == items and not context.folded
    assert "earlier request" in context.prompt and len(context.prompt) > LIMIT


def test_shortens_tool_descriptions_below_token_threshold_without_dropping_names_or_constraints():
    tools = _catalog(32, 50)
    for tool in tools:
        tool["description"] *= 10
    items = [{"role": "user", "content": "latest question"}]
    ctx = prepare_context(items, tools=tools, threshold=32_000, max_chars=LIMIT)
    assert ctx.before < 32_000 and ctx.tools_shortened and not ctx.tool_index
    assert len(ctx.prompt) <= LIMIT and ctx.prompt.endswith("latest question")
    assert all(tool["name"] in ctx.prompt and tool["parameters"]["properties"]["id"]["const"] in ctx.prompt
               for tool in tools)


@pytest.mark.parametrize("responses", [True, False])
def test_265_index_compacts_catalog_and_history_and_keeps_recent_turns_in_both_passes(responses):
    items, tools = _history(), _catalog(265, 3500)
    ctx = prepare_context(items, tools=tools, threshold=32_000, max_chars=LIMIT, responses=responses)
    assert ctx.tool_index and ctx.tool_index.max_chars == LIMIT and ctx.folded
    assert len(ctx.prompt) <= LIMIT and all(f'"{tool["name"]}"' in ctx.prompt for tool in tools)
    assert ctx.items[-7:] == items[-7:] and ctx.prompt.endswith(ctx.tool_index.history)
    tool_result = {"text": json.dumps({"status": "tool_use", "tool_calls": [{"name": "lookup_7", "arguments": {}}]})}
    generate = AsyncMock(return_value=tool_result)
    asyncio.run(ctx.bind(SimpleNamespace(generate=generate)).generate(ctx.prompt, "test"))
    first, second = [call.args[0] for call in generate.await_args_list]
    assert first == ctx.prompt and len(second) <= LIMIT and second.endswith(ctx.tool_index.history)
    assert "ITEM_7_" in second and "ITEM_8_" not in second
    assert "answer 16" in second and "answer 17" in second


def test_selected_schema_too_large_is_explicit_422_without_second_generation():
    tools = _catalog(2, LIMIT + 1)
    ctx = prepare_context([{"role": "user", "content": "hi"}], tools=tools, threshold=32_000, max_chars=LIMIT)
    assert ctx.before < 32_000 and ctx.tool_index and len(ctx.prompt) < LIMIT
    assert len(build_tool_prompt("hi", tools[:1], max_chars=LIMIT)) > LIMIT
    generate = AsyncMock(return_value={"text": '{"status":"tool_use","tool_calls":[{"name":"lookup_0","arguments":{}}]}'})
    with pytest.raises(HTTPStatusError, match="32000") as exc:
        asyncio.run(ctx.bind(SimpleNamespace(generate=generate)).generate(ctx.prompt, "test"))
    assert exc.value.status_code == 422 and "ITEM_" not in str(exc.value)
    generate.assert_awaited_once()


def test_recent_parallel_tool_turns_survive_as_complete_groups():
    items = [{"role": "user", "content": "original question"}]
    for n in range(12):
        ids = (f"call_{n}_a", f"call_{n}_b")
        items.extend({"type": "function_call", "name": "lookup_0", "call_id": key, "arguments": "{}"} for key in ids)
        items.extend({"type": "function_call_output", "call_id": key, "output": "x" * 1800} for key in reversed(ids))
    result = prepare_context(items, threshold=32_000, responses=True, tools=_catalog(265, 3500), max_chars=LIMIT)
    assert result.tool_index and len(result.prompt) <= LIMIT
    assert result.items[0] == items[0] and result.items[-12:] == items[-12:]
    assert result.folded and result.folded % 4 == 0
    for key in ("call_10_a", "call_10_b", "call_11_a", "call_11_b"):
        assert result.prompt.count(key) == 2
