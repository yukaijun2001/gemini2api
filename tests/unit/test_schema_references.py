"""Only use shared parameter schemas when the normal catalog cannot fit."""

import json
from copy import deepcopy

import pytest

from app.utils.tools import build_tool_prompt


def _declarations(prompt):
    shared = {}
    tools = {}
    for line in prompt.split("\n"):
        if line.startswith("- "):
            name, description = line[2:].split(": ", 1)
        elif line.startswith("  Parameter schema: "):
            tools[name] = (description, shared[line.split(": ", 1)[1]])
        elif line.startswith("  Parameters: "):
            tools[name] = (description, json.loads(line.split(": ", 1)[1]))
        elif line.startswith("S") and line.partition(": ")[0][1:].isdigit():
            label, schema = line.split(": ", 1)
            assert label not in shared
            shared[label] = json.loads(schema)
    return shared, tools


def test_lossless_shared_schemas_keep_every_tool_and_unique_schema():
    schema = {
        "type": "object",
        "properties": {"q": {"$ref": "#/$defs/term"}},
        "$defs": {"term": {"enum": ["x" * 10_000, "a: b, c"], "description": "Full documentation. " * 10}},
        "required": ["q"],
    }
    other = {"type": "object", "properties": {"v": {"const": False}}, "additionalProperties": False}
    unique = {"type": "object", "properties": {"v": {"const": 0}}, "additionalProperties": False}
    description = "Search in this collection. " * 4
    tools = [{"function": {"name": f"find_{i}", "description": description, "parameters": schema}} for i in range(99)]
    tools.extend(
        [
            {"name": "reverse_order", "input_schema": dict(reversed(schema.items()))},
            {"name": "flag_a", "parameters": other},
            {"name": "number", "parameters": unique},
            {"name": "flag_b", "input_schema": deepcopy(other)},
        ]
    )
    before = deepcopy(tools)
    history = "System: 不裁剪\nUser: 搜索"
    choice = {"function": {"name": "find_98"}}
    original = build_tool_prompt(history, tools, choice)
    result = build_tool_prompt(history, tools, choice, max_chars=30_000)
    assert len(result) <= 30_000 and len(original) > 1_000_000
    assert tools == before
    shared, entries = _declarations(result)
    assert shared == {"S1": schema, "S2": other}
    assert len(entries) == len(tools)
    for i in range(99):
        assert entries[f"find_{i}"] == (description, schema)
    assert entries["reverse_order"][1] == schema
    assert entries["flag_a"][1] is entries["flag_b"][1]
    assert "- number: \n  Parameters: " in result
    assert type(entries["number"][1]["properties"]["v"]["const"]) is int
    assert result.endswith(original[original.index("\n\nYou MUST use the tool: find_98.") :])
    assert build_tool_prompt(history, tools, choice, max_chars=len(result)) == result


def test_shared_schema_shortens_only_annotations_when_full_does_not_fit():
    note = 'Quoted "documentation" with 中文\n\\' * 500
    schema = {"type": "string", "enum": ["x" * 700, "y"], "description": note}
    tools = [{"name": f"find_{i}", "description": "Search. " * 500, "parameters": schema} for i in range(10)]
    result = build_tool_prompt("go", tools, max_chars=3_000)
    assert len(result) <= 3_000
    shared, entries = _declarations(result)
    assert len(shared) == 1 and len(entries) == 10
    for desc, actual in entries.values():
        assert desc.startswith("Search. ") and desc.endswith("…")
        assert actual["description"].startswith('Quoted "documentation"') and actual["description"].endswith("…")
        assert {**actual, "description": note} == schema


@pytest.mark.parametrize("count", [1, 10])
def test_last_resort_omits_only_description_annotations(count):
    literal = {"description": "literal", "properties": {"description": {"description": "also data"}}}
    expected = {
        "type": "object",
        "properties": {"description": {"$ref": "#/$defs/description"}},
        "required": ["description"],
        "$defs": {"description": {"anyOf": [{"const": literal}, {"enum": [literal]}]}},
        "examples": [literal],
        "default": literal,
        "x-extra": literal,
        "additionalProperties": False,
    }
    expected["properties"].update({f"x{i}": {"type": "string"} for i in range(60)})
    schema = deepcopy(expected)
    schema["description"] = "Schema note"
    schema["$defs"]["description"]["anyOf"][0]["description"] = "Nested note"
    for field in schema["properties"].values():
        field["description"] = "Remove this annotation, not literal data."
    tools = [{"name": f"lookup_{i}", "description": "Fetch records", "parameters": schema} for i in range(count)]
    before = deepcopy(tools)
    result = build_tool_prompt("keep", tools, max_chars=4_000)
    assert len(result) <= 4_000 and tools == before
    shared, entries = _declarations(result)
    assert len(shared) == (1 if count > 1 else 0)
    assert entries == {f"lookup_{i}": ("Fetch records", expected) for i in range(count)}


def test_omit_tool_notes_only_if_needed_to_fit_names_and_schema():
    tools = [{"name": f"tool_{i}", "description": "Documentation. " * 20, "parameters": {}} for i in range(50)]
    result = build_tool_prompt("go", tools, max_chars=3_000)
    assert len(result) <= 3_000
    shared, entries = _declarations(result)
    assert not shared
    assert entries == {f"tool_{i}": ("", {}) for i in range(50)}


def test_impossible_shared_schema_returns_complete_compact_catalog():
    schema = {"description": "keep this", "enum": ["x" * 3000]}
    tools = [{"name": name, "description": "full " * 100, "parameters": schema} for name in ("first", "last")]
    expected = build_tool_prompt("go", tools).replace(json.dumps(schema), json.dumps(schema, separators=(",", ":")))
    assert build_tool_prompt("go", tools, max_chars=2_000) == expected
