"""Codex 客户端的 Responses 历史与 SSE 事件，均为离线协议测试。"""
import json
from unittest.mock import patch

import pytest

from app.core.responses_protocol import ResponsesStreamEncoder, build_responses_object, parse_responses_input
from app.utils.prompt import build_prompt_from_messages, extract_attachments


def _event(frame):
    event, data, blank = frame.splitlines()
    payload = json.loads(data.removeprefix("data: "))
    assert event == f"event: {payload['type']}" and blank == ""
    return payload


def test_custom_tool_history_keeps_raw_input_and_output():
    raw = '第一行\n+print("hello")\n'
    messages = parse_responses_input([
        {"type": "custom_tool_call", "call_id": "c1", "name": "apply_patch", "input": raw},
        {"type": "custom_tool_call_output", "call_id": "c1", "output": "ok"},
    ])
    assert messages == [
        {"role": "assistant", "content": f"(called tool apply_patch with input {raw})"},
        {"role": "tool", "content": "ok"},
    ]


def test_correlated_prompt_preserves_parallel_calls_and_out_of_order_results():
    messages = parse_responses_input([
        {"type": "function_call", "id": "fc_a", "call_id": "a", "name": "read", "arguments": '{"path":"x"}'},
        {"type": "custom_tool_call", "id": "ct_b", "call_id": "b", "name": "edit", "input": "x\n+y"},
        {"type": "custom_tool_call_output", "call_id": "b", "output": "updated"},
        {"type": "function_call_output", "call_id": "a", "output": [
            {"type": "input_text", "text": "contents"},
            {"type": "input_image", "image_url": "data:image/png;base64,aGk="},
        ]},
    ], correlate_calls=True)
    assert build_prompt_from_messages(messages).split("\n\n") == [
        'Assistant: [call_id=a] (called tool read with arguments {"path":"x"})',
        'Assistant: [call_id=b] (called tool edit with input x\n+y)',
        'Tool result: [call_id=b] updated',
        'Tool result: [call_id=a]\ncontents',
    ]
    assert extract_attachments(messages)[0]["data"] == b"hi"


def test_native_parallel_custom_call_uses_wrapped_input_and_native_ids():
    raw = 'line 1\n"line 2"'
    messages = parse_responses_input([
        {"type": "function_call", "call_id": "f", "name": "read", "arguments": "{}"},
        {"type": "custom_tool_call", "call_id": "c", "name": "edit", "input": raw},
        {"type": "custom_tool_call_output", "call_id": "c", "output": [{"type": "input_text", "text": "ok"}]},
        {"type": "function_call_output", "call_id": "f", "output": "done"},
    ], native_tool_calls=True, correlate_calls=True)
    calls = messages[0]["tool_calls"]
    assert [c["id"] for c in calls] == ["f", "c"]
    assert calls[0]["function"] == {"name": "read", "arguments": "{}"}
    assert json.loads(calls[1]["function"]["arguments"]) == {"input": raw}
    assert messages[1:] == [
        {"role": "tool", "tool_call_id": "c", "content": "ok"},
        {"role": "tool", "tool_call_id": "f", "content": "done"},
    ]


def test_response_echoes_previous_id_unless_explicitly_overridden():
    params = dict(model="m", status="completed", output=[], request_params={"previous_response_id": "resp_a"})
    assert build_responses_object(**params)["previous_response_id"] == "resp_a"
    assert build_responses_object(**params, previous_response_id="resp_b")["previous_response_id"] == "resp_b"


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_stream_identity_and_timestamp_are_stable(status):
    with patch("app.core.responses_protocol.time") as clock:
        clock.time.return_value = 101.5
        enc = ResponsesStreamEncoder("resp_2", "m", {"previous_response_id": "resp_1"})
        start = enc.created()
        clock.time.return_value = 109.5
        progress = enc.in_progress()
        clock.time.return_value = 132.5
        end = enc.completed([], {"output_tokens": 2}) if status == "completed" else enc.failed("broken")
    responses = [_event(frame)["response"] for frame in (start, progress, end)]
    assert [r["status"] for r in responses] == ["in_progress", "in_progress", status]
    assert {(r["id"], r["previous_response_id"], r["created_at"]) for r in responses} == {("resp_2", "resp_1", 101)}
    if status == "completed":
        assert responses[-1]["usage"]["total_tokens"] == 2
    else:
        assert responses[-1]["error"] == {"code": "internal_error", "message": "broken"}


def test_custom_tool_stream_passes_input_verbatim_and_keeps_item_and_call_ids_distinct():
    enc = ResponsesStreamEncoder("resp_1", "m", {})
    raw = '第一行\n+print("hello")\n'
    events = [_event(f) for f in enc.custom_tool_call("ct_1", 2, "call_b", "edit", raw)]
    assert [e["type"] for e in events] == [
        "response.output_item.added", "response.custom_tool_call_input.delta",
        "response.custom_tool_call_input.done", "response.output_item.done",
    ]
    assert [e["sequence_number"] for e in events] == list(range(4))
    assert all(e["output_index"] == 2 for e in events)
    added, delta, done, final = events
    assert added["item"] == {"id": "ct_1", "type": "custom_tool_call", "status": "in_progress",
                             "call_id": "call_b", "name": "edit", "input": ""}
    assert delta["item_id"] == done["item_id"] == "ct_1"
    assert delta["delta"] == done["input"] == raw
    assert final["item"] == {**added["item"], "status": "completed", "input": raw}


def test_summary_then_tool_keeps_output_indexes_through_completion():
    enc = ResponsesStreamEncoder("resp_1", "m", {})
    summary = [{"type": "summary_text", "text": text} for text in ("one", "two")]
    reason = {"id": "rs_1", "type": "reasoning", "summary": summary}
    tool = {"id": "ct_1", "type": "custom_tool_call", "call_id": "call_1",
            "status": "completed", "name": "edit", "input": "abc"}
    frames = enc.reasoning_summary(reason, 0) + enc.custom_tool_call("ct_1", 1, "call_1", "edit", "abc")
    frames.append(enc.completed([reason, tool], {}))
    events = [_event(frame) for frame in frames]
    assert [e["sequence_number"] for e in events] == list(range(len(events)))
    assert events[0]["item"]["summary"] == []
    for i, part in enumerate(summary):
        chunk = events[1 + 4 * i:5 + 4 * i]
        assert [e["type"] for e in chunk] == [
            "response.reasoning_summary_part.added", "response.reasoning_summary_text.delta",
            "response.reasoning_summary_text.done", "response.reasoning_summary_part.done",
        ]
        assert all((e["item_id"], e["output_index"], e["summary_index"]) == ("rs_1", 0, i) for e in chunk)
        assert chunk[1]["delta"] == chunk[2]["text"] == part["text"]
        assert chunk[3]["part"] == part
    output = events[-1]["response"]["output"]
    for phase in ("added", "done"):
        items = [e for e in events if e["type"] == f"response.output_item.{phase}"]
        assert [(e["output_index"], e["item"]["id"]) for e in items] == [(0, "rs_1"), (1, "ct_1")]
        if phase == "done":
            assert [e["item"] for e in items] == output == [reason, tool]
