"""processSession/WebChannel 协议层单测：JSPB 编码、99 槽 payload、帧解析。"""

import base64
import asyncio
import json
from urllib.parse import parse_qs

from app.core import process_session as ps


def _decode_jspb(data: bytes) -> dict:
    """极简 protobuf 解码（仅测试用）：字段号 -> 值/字节。"""
    out: dict[int, list] = {}
    i = 0
    while i < len(data):
        key = 0
        shift = 0
        while True:
            byte = data[i]
            i += 1
            key |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        field, wire = key >> 3, key & 7
        if wire == 0:
            value = 0
            shift = 0
            while True:
                byte = data[i]
                i += 1
                value |= (byte & 0x7F) << shift
                shift += 7
                if not byte & 0x80:
                    break
        elif wire == 2:
            length = 0
            shift = 0
            while True:
                byte = data[i]
                i += 1
                length |= (byte & 0x7F) << shift
                shift += 7
                if not byte & 0x80:
                    break
            value = data[i:i + length]
            i += length
        else:  # pragma: no cover
            raise AssertionError(f"unexpected wire type {wire}")
        out.setdefault(field, []).append(value)
    return out


def test_encode_jspb_scalar_and_nested():
    raw = ps.encode_jspb([1, None, "en", [4, 27, 28], [0], [1]])
    fields = _decode_jspb(raw)
    assert fields[1] == [1]
    assert 2 not in fields  # None 省略
    assert fields[3] == [b"en"]
    assert fields[4] == [b"\x04\x1b\x1c"]  # packed
    assert fields[5] == [b"\x00"]
    assert fields[6] == [b"\x01"]  # 全 int 列表按 packed 编码


def test_build_inner_temporary_chat_slots():
    request = ps.ProcessSessionRequest(
        prompt="1+1等于几？",
        model_hash="797f3d0293f288ad",
        model_mode=3,
        thinking_level=2,
        temporary_chat=True,
    )
    inner = ps.build_inner(request)
    assert inner[0][0] == ""  # 正文槽为空，prompt 在 req1
    assert inner[1] == ["en"]
    assert len(inner[4]) == 32  # 随机盐
    assert inner[7] == 1
    assert inner[17] == [[0]]
    assert inner[30] == [4, 27, 28, 16, 19, 12]
    assert inner[41] == [1]   # 与网页端普通会话一致（[2] 会让上游稳定回拒答套话）
    assert inner[45] == 1  # Temporary Chat
    assert inner[59] == request.request_id
    assert inner[79] == 3
    assert inner[80] == 2
    assert inner[98] == 1


def test_message_slots_are_nested_messages_not_packed():
    """网页端 inner 的 7/18/42 槽是子消息，不能按 packed 重复字段发。

    真机复现：网关 payload 与网页 payload 逐字段对比时只缺这三个子字段；把网关 payload
    用浏览器通道重放，上游返回 400 ``Request contains an invalid argument``。
    """
    request = ps.ProcessSessionRequest(prompt="x", model_hash="hash", model_mode=3, thinking_level=4)
    fields = _decode_jspb(ps.encode_jspb(ps.build_inner(request)))
    assert fields[7] == [b"\x08\x00"]                    # {1: 0}
    assert fields[18] == [b"\x0a\x02\x08\x00"]           # {1: {1: 0}}
    assert fields[42] == [b"\x08\x01"]                   # {1: 1}
    # 真正的 repeated 字段仍然是 packed（网页端第 31 槽 6 字节）。
    assert fields[31] == [b"\x04\x1b\x1c\x10\x13\x0c"]


def test_webchannel_headers_encode_message_payloads_nested():
    request = ps.ProcessSessionRequest(prompt="x", model_hash="hash", model_mode=3, thinking_level=1)
    headers = ps.build_channel_headers(
        request=request, api_key="k", server_token="s", sapisid_hash="", elapsed_ms=0,
    )
    lines = headers.split("\r\n")
    env = [l for l in lines if l.startswith("x-goog-ext-73010989-bin:")][0]
    clock = [l for l in lines if l.startswith("x-goog-ext-73010990-bin:")][0]
    assert base64.b64decode(env.split(":", 1)[1]) == b"\x08\x00"
    assert base64.b64decode(clock.split(":", 1)[1]) == b"\x08\x00\x10\x00\x18\x00"


def _candidate_frame(text: str = "hello", token: str = "", cid: str = "c_x") -> list:
    candidate = [
        "rc_x",
        [text],
        None, None, None, None, None, None,
        [1],
    ]
    payload = [None, [cid, "r_x"], None, None, [candidate]]
    if token:
        payload.extend([None] * (25 - len(payload)))
        payload.append(token)
    container = [0, ["r_x"], None, [None, None, None, payload]]
    message = [None, ["1", None, None, None, None, None, [container]]]
    return [[4, [message]]]


def test_parse_frame_items_candidate_and_token():
    events = ps.parse_frame_items(_candidate_frame("你好"))
    candidate = [e for e in events if e.kind == "candidate"][0]
    assert candidate.text == "你好"
    assert candidate.conversation_id == "c_x"

    events = ps.parse_frame_items(_candidate_frame("你好", token="AwAAAA"))
    token = [e for e in events if e.kind == "token"][0]
    assert token.token == "AwAAAA"
    assert token.conversation_id == "c_x"


def test_parse_frame_items_status_error():
    frame = [[1, {"__sm__": {"status": [[[3, "Invalid JSON payload"]]]}}]]
    try:
        ps.parse_frame_items(frame)
    except ps.ProcessSessionError as exc:
        assert exc.status_code == 400
        assert "Invalid JSON" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ProcessSessionError")


def test_frame_reader_handles_split_and_utf8():
    frames = [_candidate_frame("你好"), _candidate_frame("世界", token="AwAAAA")]
    raw = b""
    for frame in frames:
        body = json.dumps(frame, ensure_ascii=False)
        raw += str(len(body)).encode() + b"\n" + body.encode()
    reader = ps.FrameReader()
    out = []
    # 故意在 UTF-8 多字节字符中间切开
    for start in range(0, len(raw), 7):
        out.extend(reader.feed(raw[start:start + 7]))
    out.extend(reader.finish())
    assert len(out) == 2
    assert out[0][0][1][0][1][6][0][3][3][4][0][1] == ["你好"]


def test_build_channel_headers_contains_required_lines():
    request = ps.ProcessSessionRequest(
        prompt="x", model_hash="hash", model_mode=3, thinking_level=1,
        client_id="CLIENT", build_label="bl",
    )
    headers = ps.build_channel_headers(
        request=request, api_key="key", server_token="server",
        sapisid_hash="SAPISIDHASH 1_abc", elapsed_ms=10,
    )
    lines = headers.split("\r\n")
    assert "X-Goog-Api-Key:key" in lines
    assert "X-Server-Token:server" in lines
    assert "X-WebChannel-Content-Type:application/x-protobuf" in lines
    model_line = [l for l in lines if l.startswith("x-goog-ext-525001261-bin:")][0]
    model = _decode_jspb(base64.b64decode(model_line.split(":", 1)[1]))
    assert model[5] == [b"hash"]
    assert model.get(8, [0]) in ([0], [b"\x00"])  # 第 7 槽 = 0（普通会话）
    assert model[17] == [b"CLIENT"]
    # 网页端 build descriptor = {1: "bl", 5: {1: 1}}，不能只发字符串数组 ["bl"]。
    descriptor = _decode_jspb(model[18][0])
    assert descriptor[1] == [b"bl"]
    assert _decode_jspb(descriptor[5][0])[1] == [1]


def test_inner_carries_botguard_token_when_present():
    """网页端普通会话：inner[3]=WAA 令牌、inner[4]=它绑定的盐。"""
    request = ps.ProcessSessionRequest(
        prompt="x", model_hash="hash", model_mode=3, thinking_level=1,
        attestation_token="!" + "a" * 40, attestation_salt="b" * 32,
    )
    inner = ps.build_inner(request)
    assert inner[3] == "!" + "a" * 40
    assert inner[4] == "b" * 32
    assert inner[45] is None          # 普通会话不写 Temporary Chat 槽
    assert inner[41] == [1]
    assert inner[91] == 1


def test_inner_without_token_keeps_web_fallback_shape():
    request = ps.ProcessSessionRequest(prompt="x", model_hash="hash", model_mode=3, thinking_level=1)
    inner = ps.build_inner(request)
    assert inner[3] is None           # 网页端 WAA 不可用时写 null
    assert len(inner[4]) == 32        # 盐仍然随机生成


def test_model_header_marks_normal_conversation():
    request = ps.ProcessSessionRequest(prompt="x", model_hash="hash", model_mode=3, thinking_level=1)
    header = ps.build_channel_headers(request=request, api_key="k", server_token="s",
                                      sapisid_hash="", elapsed_ms=0)
    model_line = [l for l in header.split("\r\n") if l.startswith("x-goog-ext-525001261-bin:")][0]
    from tests.unit.test_process_session_protocol import _decode_jspb
    import base64
    model = _decode_jspb(base64.b64decode(model_line.split(":", 1)[1]))
    # 第 7 槽 = 0（普通会话）会编码成 varint，存在但值为 0
    assert model.get(8, [0]) in ([0], [b"\x00"], [])


def test_webchannel_data_encoding_matches_browser_base64_jspb():
    req0 = ps.build_req0(
        ps.ProcessSessionRequest("x", "hash", 3, 2, request_id="REQ"),
        ps.build_inner(ps.ProcessSessionRequest("x", "hash", 3, 2, request_id="REQ")),
    )
    req1 = ps.build_req1("你的模型id")
    assert ps._encode_webchannel_data(req0) == ps.encode_uri_component(
        base64.b64encode(ps.encode_jspb(req0)).decode("ascii")
    )
    assert ps._encode_webchannel_data(req1) == "EhQIAUoQCg7kvaDnmoTmqKHlnotpZA%3D%3D"
    assert ps._encode_webchannel_data(ps.CHANNEL_END_MESSAGE) == "IgEB"


def test_process_session_send_and_end_use_browser_form_encoding():
    class Response:
        status_code = 200
        text = ""

    class Http:
        def __init__(self):
            self.calls = []

        async def post(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return Response()

    request = ps.ProcessSessionRequest(
        prompt="你的模型id", model_hash="797f3d0293f288ad", model_mode=3,
        thinking_level=4, request_id="REQ",
    )
    http = Http()
    session = ps.ProcessSession(
        http, cookies={}, headers={}, request=request,
        api_key="key", server_token="server", sapisid_hash="",
    )
    session._gsessionid = "gsession"
    session._sid = "sid"
    payloads = {}

    async def run():
        req0 = ps.build_req0(request, ps.build_inner(request))
        req1 = ps.build_req1(request.prompt)
        payloads.update(req0=req0, req1=req1)
        await session.send(req0, req1)
        await session.end()

    asyncio.run(run())

    request_form = parse_qs(http.calls[0][1]["data"])
    assert request_form["count"] == ["2"]
    assert request_form["req0___data__"] == [ps.encode_data(payloads["req0"])]
    assert request_form["req1___data__"] == [ps.encode_data(payloads["req1"])]

    end_form = parse_qs(http.calls[1][1]["data"])
    assert end_form == {"count": ["1"], "ofs": ["2"], "req0___data__": [ps.encode_data(ps.CHANNEL_END_MESSAGE)]}
