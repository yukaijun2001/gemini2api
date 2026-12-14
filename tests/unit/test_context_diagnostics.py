"""Synthetic effective turns only: no request logging or browser integration."""

import pytest

from app.core.agent_context import prepare_context
from app.core.context_diagnostics import context_overflow
from app.utils.tools import build_tool_prompt


ERROR = "prompt too long (maximum 200000)"


def test_measures_the_actual_shortened_tool_prefix_including_choice():
    tools = [{"name": "private_tool", "description": "private_schema" * 400}]
    items = [{"role": "user", "content": "私密🌟"}]
    prompt = build_tool_prompt("私密🌟", tools, "required", max_chars=2048)
    assert len(prompt) < len(build_tool_prompt("私密🌟", tools, "required"))
    error = context_overflow(ERROR, prompt=prompt, items=items, tools=tools, threshold=32000)
    assert error.startswith(ERROR)
    assert "messages=3 (system/developer~0, latest user~3)" in error
    assert f"tool prefix={len(prompt) - 3} (1 tool)" in error
    assert "disable unused plugins/MCP" in error
    assert "private" not in error and "私密" not in error


@pytest.mark.parametrize("responses", [True, False])
def test_instructions_and_developer_text_count_once_after_folding(responses):
    instructions = "private_rules" * 16000
    items = [
        {"role": "developer", "content": [{"type": "input_text", "text": "private_dev"}]},
        {"role": "user", "content": "old request"},
        {"role": "assistant", "content": "old answer" * 4000},
        {"role": "user", "content": "new"},
    ]
    options = dict(responses=responses, instructions=instructions, threshold=32000)
    context = prepare_context(items, **options)
    assert context.folded and len(context.prompt) > 200000
    error = context_overflow(ERROR, prompt=context.prompt, items=context.items, tools=[], **options)
    system = f"System: {instructions}\n\nSystem: private_dev"
    assert f"messages={len(context.prompt)} (system/developer~{len(system)}, latest user~3)" in error
    assert "tool prefix=0 (0 tools)" in error
    assert "reduce workspace instructions" in error and "private" not in error


def test_latest_user_text_is_not_history_or_token_count():
    items = [{"role": "user", "content": [{"type": "input_text", "text": "新" * 200001}]}]
    context = prepare_context(items, threshold=0, responses=True)
    error = context_overflow(ERROR, prompt=context.prompt, items=context.items, tools=None, responses=True)
    assert "latest user~200001" in error and "reduce attached text" in error
    assert "新" not in error and "enable compaction" not in error


@pytest.mark.parametrize("responses, count", [(True, 1), (False, 1), (False, 2)])
def test_tool_history_matches_the_protocol_call_labels(responses, count):
    items = [{"role": "user", "content": "go"}]
    for n in range(count):
        ref = f"private_id_{n}"
        fn = {"name": "private_fn", "arguments": "private_input"}
        if responses:
            items.append({"type": "function_call", "call_id": ref, **fn})
            items.append({"type": "function_call_output", "call_id": ref, "output": "private_result"})
        else:
            items.append({"role": "assistant", "tool_calls": [{"id": ref, "function": fn}]})
            items.append({"role": "tool", "tool_call_id": ref, "content": "private_result"})
    context = prepare_context(items, responses=responses, threshold=0)
    error = context_overflow(ERROR, prompt=context.prompt, items=context.items, tools=None, responses=responses)
    assert f"messages={len(context.prompt)}" in error and "latest user~2" in error
    assert "enable compaction" in error and "private" not in error


@pytest.mark.parametrize("tools", [None, [{"name": "private_tool"}]])
def test_native_resume_does_not_mislabel_a_partial_transcript(tools):
    items = [{"role": "system", "content": "old"}, {"role": "user", "content": "now"}]
    prompt = build_tool_prompt("now", tools)
    assert context_overflow(ERROR, prompt=prompt, items=items, tools=tools) == ERROR
    assert context_overflow(ERROR, prompt="other prefix: now", items=items[1:], tools=tools) == ERROR


def test_malformed_data_cannot_mask_the_validation_error():
    assert context_overflow(ERROR, prompt="x", items=[None], tools=[]) == ERROR
    assert context_overflow(ERROR, prompt="x", items=[], tools=[None]) == ERROR
    bad = [{"type": "function_call", "arguments": {"invalid": object()}}]
    assert context_overflow(ERROR, prompt="x", items=bad, tools=None, responses=True) == ERROR


def test_pinned_workspace_requires_action_even_if_tool_catalog_is_larger():
    items = [{'role': 'system', 'content': 'PRIVATE_RULE' * 3400}, {'role': 'user', 'content': 'short'}]
    tools = [{'name': 'example', 'description': 'PRIVATE_TOOL' * 7000}]
    prompt = prepare_context(items, tools=tools, threshold=0).prompt
    error = context_overflow('over limit', prompt=prompt, items=items, tools=tools, max_chars=32000)
    assert 'reduce workspace instructions' in error and 'PRIVATE_' not in error
