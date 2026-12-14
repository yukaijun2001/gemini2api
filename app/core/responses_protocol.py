"""OpenAI Responses API（/v1/responses）协议纯函数：input 解析、响应组装、流式事件编码。
无状态，不碰账号池/网络——生成本身仍由 account_pool.generate/generate_stream 完成。"""
import json
import time
import uuid


def _content_part_to_chat_shape(part: dict) -> dict | None:
    """Responses 内容块 -> 内部（chat 兼容）内容块。input_text/output_text -> text；
    input_image -> OpenAI 的 image_url 形状（供 extract_attachments 识别）。"""
    ptype = part.get("type")
    if ptype in ("input_text", "output_text"):
        return {"type": "text", "text": part.get("text", "")}
    if ptype == "input_image":
        url = part.get("image_url")
        if isinstance(url, dict):
            url = url.get("url", "")
        return {"type": "image_url", "image_url": {"url": url}}
    return None


def _message_item_to_internal(item: dict) -> dict:
    role = item.get("role", "user")
    content = item.get("content")
    if isinstance(content, str):
        return {"role": role, "content": content}
    if isinstance(content, list):
        parts = []
        for part in content:
            if not isinstance(part, dict):
                continue
            converted = _content_part_to_chat_shape(part)
            if converted:
                parts.append(converted)
        return {"role": role, "content": parts}
    return {"role": role, "content": ""}


_TOOL_CALL_TYPES = ("function_call", "custom_tool_call")
_TOOL_OUTPUT_TYPES = ("function_call_output", "custom_tool_call_output", "tool_result")


def _input_item_to_internal(item: dict, *, correlate_calls: bool) -> dict | None:
    itype = item.get("type")
    if itype in (None, "message"):
        return _message_item_to_internal(item)
    # Gemini 只看到拍平后的 content，不能靠输出顺序给并行工具的结果配对。
    call_id = item.get("call_id") or item.get("tool_use_id")
    label = f"[call_id={call_id}] " if correlate_calls and call_id else ""
    if itype in _TOOL_CALL_TYPES:
        name = item.get("name", "")
        field = "input" if itype == "custom_tool_call" else "arguments"
        value = item.get(field, "")
        if correlate_calls and not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
        return {"role": "assistant", "content": f"{label}(called tool {name} with {field} {value})"}
    if itype in _TOOL_OUTPUT_TYPES:
        output = item.get("output", item.get("content", ""))
        if correlate_calls and isinstance(output, list):
            # 保留工具返回的图片；不要为加标签把整个内容块数组转成字符串。
            output = [_content_part_to_chat_shape(p) or p for p in output if isinstance(p, dict)]
            if label:
                output.insert(0, {"type": "text", "text": label.rstrip()})
        elif label:
            output = label + _tool_output_text(output)
        return {"role": "tool", "content": output}
    return None


def _tool_output_text(output) -> str:
    """function_call_output 的 output：字符串原样；内容块数组取其中的文本；其它序列化成 JSON。"""
    if isinstance(output, str):
        return output
    if isinstance(output, list):
        return "\n".join(p["text"] for p in output
                         if isinstance(p, dict) and isinstance(p.get("text"), str))
    return "" if output is None else json.dumps(output, ensure_ascii=False)


def _flat_text(content) -> str | None:
    """assistant 文本内容（字符串或文本块数组）→ 字符串；没有文本时 None（OpenAI 的工具调用轮次形态）。"""
    if isinstance(content, list):
        content = "\n".join(p["text"] for p in content
                            if isinstance(p, dict) and isinstance(p.get("text"), str))
    return content or None


def _append_native_tool_item(messages: list[dict], item: dict) -> bool:
    """第三方路径：工具调用与结果转成 OpenAI chat 的原生形态
    （assistant.tool_calls + 带 tool_call_id 的 tool 消息）。处理了返回 True。

    严格按 OpenAI SDK 校验的上游（书生端砚的 deepseek / glm / kimi / qwen 等）不认「assistant 纯文本
    描述的调用 + 不带 tool_call_id 的 tool 消息」，Codex 的工具循环第二轮必 400。连续的调用（并行
    工具调用）、以及紧跟在 assistant 文本后面的调用，并进同一条 assistant 消息。
    """
    itype = item.get("type")
    if itype in _TOOL_CALL_TYPES:
        args = {"input": item.get("input", "")} if itype == "custom_tool_call" else item.get("arguments", "")
        if not isinstance(args, str):
            args = json.dumps(args, ensure_ascii=False)
        call = {"id": item.get("call_id") or item.get("id") or f"call_{uuid.uuid4().hex[:24]}",
                "type": "function",
                "function": {"name": item.get("name") or "", "arguments": args or "{}"}}
        last = messages[-1] if messages else None
        if last is not None and last.get("role") == "assistant":
            last["content"] = _flat_text(last.get("content"))
            last["tool_calls"] = [*(last.get("tool_calls") or []), call]
        else:
            messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
        return True
    if itype in _TOOL_OUTPUT_TYPES:
        call_id = item.get("call_id") or item.get("tool_use_id") or item.get("id") or ""
        messages.append({"role": "tool", "tool_call_id": call_id,
                         "content": _tool_output_text(item.get("output", item.get("content", "")))})
        return True
    return False


def parse_responses_input(input_data, instructions: str | None = None, *,
                          native_tool_calls: bool = False, correlate_calls: bool = False) -> list[dict]:
    """Responses 的 input → 内部 chat 形态的 messages。

    native_tool_calls=False（Gemini 路径，默认）：工具调用与结果拍成文本，Gemini 的 prompt 拼装不变。
    correlate_calls=True：在上述文本中标明 call_id，匹配可能乱序返回的并行工具结果。
    native_tool_calls=True（第三方路径）：转成 OpenAI chat 原生的 tool_calls / tool_call_id。
    """
    messages: list[dict] = []
    if instructions:
        messages.append({"role": "system", "content": instructions})

    if isinstance(input_data, str):
        messages.append({"role": "user", "content": input_data})
        return messages

    items = input_data if isinstance(input_data, list) else [input_data]
    for item in items:
        if not isinstance(item, dict):
            continue
        if native_tool_calls and _append_native_tool_item(messages, item):
            continue
        converted = _input_item_to_internal(item, correlate_calls=correlate_calls)
        if converted and native_tool_calls:
            # 严格的 chat 上游不认 developer 角色（Codex 会发），assistant / system 也只收字符串
            if converted.get("role") == "developer":
                converted["role"] = "system"
            if converted.get("role") in ("system", "assistant") and isinstance(converted.get("content"), list):
                converted["content"] = _flat_text(converted["content"]) or ""
        if converted:
            messages.append(converted)
    return messages


def new_response_id() -> str:
    return f"resp_{uuid.uuid4().hex}"


def _nested_usage(usage: dict | None) -> dict:
    usage = usage or {}
    input_tokens = usage.get("input_tokens", 0)
    output_tokens = usage.get("output_tokens", 0)
    return {
        "input_tokens": input_tokens,
        "input_tokens_details": {"cached_tokens": usage.get("cached_tokens", 0)},
        "output_tokens": output_tokens,
        "output_tokens_details": {"reasoning_tokens": usage.get("reasoning_tokens", 0)},
        "total_tokens": input_tokens + output_tokens,
    }


_ECHO_KEYS = ("tools", "tool_choice", "temperature", "top_p", "max_output_tokens",
              "store", "truncation", "parallel_tool_calls")


def build_responses_object(*, model: str, status: str, output: list[dict],
                           request_params: dict, usage: dict | None = None,
                           previous_response_id: str | None = None,
                           instructions: str | None = None,
                           error: dict | None = None,
                           response_id: str | None = None) -> dict:
    if previous_response_id is None:
        previous_response_id = request_params.get("previous_response_id")
    obj = {
        "id": response_id or new_response_id(),
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "model": model,
        "output": output,
        "usage": _nested_usage(usage),
        "previous_response_id": previous_response_id,
        "instructions": instructions,
        "error": error,
    }
    for key in _ECHO_KEYS:
        if key in request_params:
            obj[key] = request_params[key]
    return obj


class ResponsesStreamEncoder:
    """流式 SSE 事件编码器：严格按官方顺序 + 递增 sequence_number，
    修正参考实现（kiro-go）漏发的 output_text.done / function_call_arguments.done，
    且不发送 [DONE]（新协议完成信号是 response.completed）。"""

    def __init__(self, response_id: str, model: str, request_params: dict):
        # 各阶段是同一条响应的快照，即使流跨秒，id / created_at 也不能变。
        self._initial = build_responses_object(model=model, status="in_progress", output=[],
                                               request_params=request_params, response_id=response_id)
        self._seq = 0

    def _send(self, event_type: str, payload: dict) -> str:
        body = dict(payload)
        body["type"] = event_type
        body["sequence_number"] = self._seq
        self._seq += 1
        return f"event: {event_type}\ndata: {json.dumps(body)}\n\n"

    def created(self) -> str:
        return self._send("response.created", {"response": self._initial})

    def in_progress(self) -> str:
        return self._send("response.in_progress", {"response": self._initial})

    def reasoning_summary(self, item: dict, output_index: int) -> list[str]:
        """只编码调用方提供的 summary，最终项与 response.completed.output 中的项一致。"""
        added = {"id": item["id"], "type": "reasoning", "status": "in_progress", "summary": []}
        frames = [self._send("response.output_item.added", {"output_index": output_index, "item": added})]
        for index, part in enumerate(item.get("summary") or []):
            ref = {"item_id": item["id"], "output_index": output_index, "summary_index": index}
            text = part.get("text", "")
            frames.append(self._send("response.reasoning_summary_part.added",
                                     {**ref, "part": {"type": "summary_text", "text": ""}}))
            frames.append(self._send("response.reasoning_summary_text.delta", {**ref, "delta": text}))
            frames.append(self._send("response.reasoning_summary_text.done", {**ref, "text": text}))
            frames.append(self._send("response.reasoning_summary_part.done", {**ref, "part": part}))
        frames.append(self._send("response.output_item.done", {"output_index": output_index, "item": item}))
        return frames

    def text_message_start(self, item_id: str, output_index: int) -> list[str]:
        item = {"id": item_id, "type": "message", "role": "assistant",
               "status": "in_progress", "content": []}
        frames = [self._send("response.output_item.added",
                             {"output_index": output_index, "item": item})]
        part = {"type": "output_text", "text": "", "annotations": []}
        frames.append(self._send("response.content_part.added",
                                 {"item_id": item_id, "output_index": output_index,
                                  "content_index": 0, "part": part}))
        return frames

    def text_delta(self, item_id: str, output_index: int, delta: str) -> str:
        return self._send("response.output_text.delta",
                          {"item_id": item_id, "output_index": output_index,
                           "content_index": 0, "delta": delta})

    def text_message_end(self, item_id: str, output_index: int, full_text: str) -> list[str]:
        frames = [self._send("response.output_text.done",
                             {"item_id": item_id, "output_index": output_index,
                              "content_index": 0, "text": full_text})]
        part = {"type": "output_text", "text": full_text, "annotations": []}
        frames.append(self._send("response.content_part.done",
                                 {"item_id": item_id, "output_index": output_index,
                                  "content_index": 0, "part": part}))
        item = {"id": item_id, "type": "message", "role": "assistant", "status": "completed",
               "content": [part]}
        frames.append(self._send("response.output_item.done",
                                 {"output_index": output_index, "item": item}))
        return frames

    def function_call(self, item_id: str, output_index: int, call_id: str,
                      name: str, arguments_json: str) -> list[str]:
        return self._tool_call(item_id, output_index, call_id, name, "function_call", "arguments", arguments_json)

    def custom_tool_call(self, item_id: str, output_index: int, call_id: str,
                         name: str, input_text: str) -> list[str]:
        return self._tool_call(item_id, output_index, call_id, name, "custom_tool_call", "input", input_text)

    def _tool_call(self, item_id: str, output_index: int, call_id: str, name: str,
                   call_type: str, field: str, value: str) -> list[str]:
        added = {"id": item_id, "type": call_type, "status": "in_progress",
                 "call_id": call_id, "name": name, field: ""}
        done = {**added, "status": "completed", field: value}
        ref = {"item_id": item_id, "output_index": output_index}
        event = f"response.{call_type}_{field}"
        return [
            self._send("response.output_item.added", {"output_index": output_index, "item": added}),
            self._send(f"{event}.delta", {**ref, "delta": value}),
            self._send(f"{event}.done", {**ref, field: value}),
            self._send("response.output_item.done", {"output_index": output_index, "item": done}),
        ]

    def completed(self, output: list[dict], usage: dict, *, stored: bool | None = None) -> str:
        obj = {**self._initial, "status": "completed", "output": output, "usage": _nested_usage(usage)}
        if stored is not None:
            obj['store'] = stored
        return self._send("response.completed", {"response": obj})

    def failed(self, message: str, code: str = "internal_error") -> str:
        obj = {**self._initial, "status": "failed", "error": {"code": code, "message": message}}
        return self._send("response.failed", {"response": obj})
