"""Agent tool catalogs must fit as a whole or reach preflight intact."""

import json
from copy import deepcopy

from app.utils.tools import build_tool_prompt


def _schemas(prompt):
    return [
        json.loads(line.removeprefix("  Parameters: "))
        for line in prompt.split("\n")
        if line.startswith("  Parameters: ")
    ]


def test_default_and_exact_fit_preserve_original_format():
    tools = [{"function": {"name": "find", "description": "搜索", "parameters": {"type": "object"}}}]
    original = build_tool_prompt("hi", tools, "required")
    assert original.startswith(
        'You have access to the following tools:\n- find: 搜索\n  Parameters: {"type": "object"}\n\n'
    )
    assert "You MUST use one of the available tools. \n" in original
    assert original.endswith("\n\nUser message: hi")
    assert build_tool_prompt("hi", tools, "required", max_chars=len(original)) == original
    assert build_tool_prompt("hi", [], max_chars=1) == "hi"


def test_lossless_compaction_before_any_description_shortening():
    schema = {
        "type": "object",
        "properties": {f"field_{i}": {"$ref": "#/$defs/value"} for i in range(6000)},
        "$defs": {"value": {"type": "string", "enum": ["a: b, c", "保留 空格"], "description": "keep " * 100}},
        "required": ["field_5999"],
    }
    tools = [{"name": "find", "description": "search " * 100, "input_schema": schema}]
    original = build_tool_prompt("go", tools)
    expected = original.replace(
        json.dumps(schema, ensure_ascii=False), json.dumps(schema, ensure_ascii=False, separators=(",", ":"))
    )
    assert len(original) > 200_000 and len(expected) < len(original)
    assert build_tool_prompt("go", tools, max_chars=len(expected)) == expected


def test_large_catalog_keeps_every_tool_choice_instructions_and_history():
    tools = [
        {
            "function": {
                "name": f"lookup_{i}",
                "description": f"Search collection {i}. " + "details " * 400,
                "parameters": {
                    "type": "object",
                    "required": ["q"],
                    "properties": {"q": {"type": "string", "description": "search term", "minLength": 1}},
                    "additionalProperties": False,
                },
            }
        }
        for i in range(100)
    ]
    choice = {"function": {"name": "lookup_99"}}
    history = "System: do not modify\nTool: " + "数据🔍" * 10_000 + "\nUser: use the latest request"
    original = build_tool_prompt(history, tools, choice)
    result = build_tool_prompt(history, tools, choice, max_chars=200_000)
    assert len(result) <= 200_000 < len(original)
    assert (
        result.split("\n\nYou MUST use the tool: lookup_99. ", 1)[1]
        == original.split("\n\nYou MUST use the tool: lookup_99. ", 1)[1]
    )
    assert result.endswith("\n\nUser message: " + history)
    assert _schemas(result) == [tool["function"]["parameters"] for tool in tools]
    for i in range(len(tools)):
        assert f"- lookup_{i}: Search collection {i}. details " in result


def test_only_shorten_schema_annotations_not_arguments_refs_or_literal_data():
    long_note = 'Property documentation: "quoted"\n\\' * 500
    literal = {"description": "literal data " * 100, "properties": {"x": {"description": "unchanged " * 100}}}
    schema = {
        "type": "object",
        "required": ["description"],
        "additionalProperties": False,
        "properties": {"description": {"$ref": "#/$defs/description"}},
        "$defs": {
            "description": {
                "type": "array",
                "minItems": 1,
                "description": long_note,
                "items": {
                    "oneOf": [
                        {"type": "object", "description": long_note, "const": literal},
                        {"type": "string", "pattern": r"^[a-z]+$"},
                    ]
                },
            }
        },
        "enum": [literal],
        "examples": [literal],
        "default": literal,
        "x-extra": literal,
    }
    tools = [{"name": "inspect", "parameters": schema}]
    before = deepcopy(tools)
    result = build_tool_prompt("go", tools, max_chars=20_000)
    assert len(result) <= 20_000
    assert tools == before
    (actual,) = _schemas(result)
    node = actual["$defs"]["description"]
    for child in (node, node["items"]["oneOf"][0]):
        assert child["description"].startswith("Property documentation:")
        assert child["description"].endswith("…")
        child["description"] = long_note
    assert actual == schema


def test_impossible_budget_returns_complete_oversized_catalog_for_preflight():
    schema = {"type": "string", "enum": ["x" * 201_000]}
    tools = [{"name": "first", "parameters": schema}, {"name": "last", "parameters": {}}]
    result = build_tool_prompt("keep me", tools, max_chars=200_000)
    assert len(result) > 200_000
    assert _schemas(result) == [schema, {}]
    assert "- first:" in result and "- last:" in result
    assert result.endswith("\n\nUser message: keep me")
