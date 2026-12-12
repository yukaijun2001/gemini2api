"""Gemini Web ``processSession`` (WebChannel) 生成通道。

网页端实际走的是
``https://geminiweb-pa.clients6.google.com/v1/processSession``：
先握手拿 gsessionid/SID，再用 ``req0___data__``（99 槽会话配置）与
``req1___data__``（本轮用户输入）上行，然后长轮询读帧。老接口
``BardChatUi/.../StreamGenerate`` 与本接口的请求体、响应帧都不是一回事。

本模块只负责协议本身：JSPB(protobuf) 编码、帧解析、WebChannel 会话。
模型路由、失败套话识别、图片下载、超时预算仍由 ``gemini_client`` 负责。

形状与网页端**普通会话**（保存历史）一致，并按网页端携带内容绑定令牌：

* 与网页端同一套 99 槽 payload，用户输入只放在 ``req1`` 的 prompt 槽，不带
  ``Human:`` 之类前缀；
* 模型头第 7 槽 = 0（保存历史的普通会话），不写 ``inner[45]``（那是 Temporary Chat 槽）；
* ``inner[3]`` = WAA + BotGuard 令牌（见 ``app.core.botguard``），``inner[4]`` = 它绑定的 32 位盐；
  拿不到令牌时按网页端“WAA 不可用”形态写 null，照常发送；
* 服务端不依赖上游的会话续接令牌：上下文由本服务按完整历史重发
  （见 routers/openai.py 的 ``_resume_target``）。

真机对照（同一个 Ultra 账号、同一个问题）：
Temporary Chat + ``inner[41]=[2]`` 会稳定拿到“我只是一个语言模型……”的拒答，
普通会话 + 网页端其余槽位（``inner[41]=[1]``、``inner[91]=1``、``inner[3]`` 带令牌）
才能拿到正常回答。
"""

from __future__ import annotations

import asyncio
import base64
import codecs
import json
import logging
import random
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, AsyncIterator
from urllib.parse import quote

logger = logging.getLogger(__name__)

PROCESS_SESSION_URL = "https://geminiweb-pa.clients6.google.com/v1/processSession"
ORIGIN = "https://gemini.google.com"
# 网页端模型头第 8 槽的功能编号（Ultra / 登录态）
FEATURES = [4, 33, 22, 5, 6, 8, 16, 19, 20, 38]
CHANNEL_END_MESSAGE = [None, None, None, [1]]
CHANNEL_COMMITTED = "response_committed"

_SESSION_PATTERN = re.compile(r'\["c","([^"]+)"')


class ProcessSessionError(RuntimeError):
    """processSession 协议层错误（握手 / 上行 / 下行状态）。"""

    def __init__(self, message: str, *, status_code: int = 502, retryable: bool = True):
        super().__init__(message)
        self.status_code = status_code
        self.retryable = retryable


# ---------------------------------------------------------------------------
# JSPB / protobuf 编码
# ---------------------------------------------------------------------------


def _varint(value: int) -> bytes:
    out = bytearray()
    value = int(value)
    while True:
        byte = value & 0x7F
        value >>= 7
        out.append(byte | 0x80 if value else byte)
        if not value:
            return bytes(out)


def _tag(field_number: int, wire_type: int) -> bytes:
    return _varint((field_number << 3) | wire_type)


class JspbMessage(list):
    """显式标记“这个槽是子消息”。

    JSPB 数组有歧义：``[0]`` 既可能是 packed 的重复字段（线上直接写 0 的字节），也可能是子消息
    ``{1: 0}``（字节 ``08 00``）。网页端 inner 的第 7/18/42 槽是**子消息**；按 packed 发过去
    上游会回 ``400 Request contains an invalid argument``（真机复现：网关与网页请求逐字段对比时
    只有这 3 个字段的子字段缺失，重放网关 payload 得到完全相同的 400）。
    """


def msg(values: list) -> JspbMessage:
    """把一个数组显式编码成嵌套消息（见 JspbMessage）。"""
    return JspbMessage(values)


def encode_jspb(values: list) -> bytes:
    """把 JSPB 数组按下标 n -> protobuf 字段 n+1 编码。

    与网页端一致：``None`` 与空列表省略；整数写 varint；字符串写 length-delimited；
    非空整数列表写 packed；其余列表写嵌套消息。
    """
    out = bytearray()
    for index, value in enumerate(values):
        field_number = index + 1
        if value is None:
            continue
        if isinstance(value, bool):
            out += _tag(field_number, 0) + _varint(1 if value else 0)
        elif isinstance(value, int):
            out += _tag(field_number, 0) + _varint(value)
        elif isinstance(value, str):
            data = value.encode("utf-8")
            out += _tag(field_number, 2) + _varint(len(data)) + data
        elif isinstance(value, (list, tuple)):
            if isinstance(value, JspbMessage):
                nested = encode_jspb(list(value))
                out += _tag(field_number, 2) + _varint(len(nested)) + nested
            elif value and all(isinstance(item, int) and not isinstance(item, bool) for item in value):
                packed = b"".join(_varint(item) for item in value)
                out += _tag(field_number, 2) + _varint(len(packed)) + packed
            else:
                nested = encode_jspb(list(value))
                out += _tag(field_number, 2) + _varint(len(nested)) + nested
        else:  # pragma: no cover - 调用方只会传上面这些类型
            raise TypeError(f"unsupported JSPB value {type(value)!r} at slot {index}")
    return bytes(out)


def encode_data(values: list) -> str:
    """JSPB 数组 -> ``reqN___data__`` 的 base64 protobuf（与网页端一致）。"""
    return base64.b64encode(encode_jspb(values)).decode("ascii")


def _b64(values: list) -> str:
    return base64.b64encode(encode_jspb(values)).decode("ascii")


def encode_uri_component(value: str) -> str:
    """按网页端 ``encodeURIComponent`` 编码查询参数与表单值。"""
    return quote(value, safe="")


def _encode_webchannel_data(values: list) -> str:
    """Browser's WebChannel URL-form value: URI-escaped Base64(JSPB)."""
    return encode_uri_component(encode_data(values))


# ---------------------------------------------------------------------------
# 请求构造
# ---------------------------------------------------------------------------


@dataclass
class ProcessSessionRequest:
    prompt: str
    model_hash: str
    model_mode: int
    thinking_level: int
    language: str = "en"
    tier: int = 0
    enterprise_tier: int = 0
    client_id: str = ""
    build_label: str = ""
    auth_user: int = 0
    request_id: str = ""
    attachments: list | None = None
    temporary_chat: bool = False
    # 内容绑定令牌：inner[3]=attestation_token（"!" 开头）、inner[4]=attestation_salt（32 位 hex）。
    # 空串 = 网页端“WAA 不可用”形态，照发 null。
    attestation_token: str = ""
    attestation_salt: str = ""
    timeout: float = 120.0


def _page_duration(milliseconds: float) -> list:
    """毫秒 -> 网页端 [秒, 纳秒]；0 写 null，末尾 null 省略。"""
    seconds = int(milliseconds // 1000)
    nanos = int((milliseconds - seconds * 1000) * 1_000_000)
    value: list[Any] = [seconds or None, nanos or None]
    while value and value[-1] is None:
        value.pop()
    return value


def _request_timing(elapsed_ms: float, now: float | None = None) -> list:
    now = time.time() if now is None else now
    now_ms = int(now * 1000)
    return [_page_duration(elapsed_ms), _page_duration(now_ms), _host_timezone()]


def _host_timezone() -> str:
    """与网页端 IANA 时区名一致；优先 TZ，其次本机时区。"""
    import os

    tz = os.environ.get("TZ")
    if tz:
        return tz
    try:
        from datetime import datetime

        return datetime.now().astimezone().tzname() or "UTC"
    except Exception:
        return "UTC"


def build_model_header(request: ProcessSessionRequest, elapsed_ms: float) -> bytes:
    """构造 ``x-goog-ext-525001261-bin`` 的 protobuf 内容。"""
    level = int(request.thinking_level or 0)
    mode = int(request.model_mode or 0)
    enterprise = int(request.enterprise_tier or 0)
    tier = int(request.tier or 0)
    tier_slot = None if enterprise and tier not in (3, 6) else tier
    enterprise_slot = enterprise if enterprise and tier not in (3, 6) else None
    header = [
        1,
        None,
        None,
        None,
        request.model_hash,
        None,
        request.language,
        1 if request.temporary_chat else 0,
        FEATURES,
        None,
        None,
        tier_slot,
        enterprise_slot,
        None,
        mode or None,
        level or None,
        request.client_id,
        # Web Gemini serializes this as a nested client/build descriptor:
        # {1: build_label, 5: {1: 1}}. Sending only [build_label] gives a valid
        # protobuf frame but processSession rejects it with HTTP 400 invalid argument.
        [request.build_label, None, None, None, [1, None]],
        None,
        _request_timing(elapsed_ms),
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        _host_timezone(),
        # 网页端第 29 槽是嵌套消息 {1:1, 5:1}，不是 packed [1]。
        [1, None, None, None, 1],
    ]
    return encode_jspb(header)


def build_inner(request: ProcessSessionRequest) -> list:
    """构造 99 槽 inner（普通会话，首轮；Temporary Chat 只差 inner[45]）。"""
    salt = uuid.uuid4().hex
    if request.request_id:
        request_id = request.request_id
    else:
        request_id = str(uuid.uuid4()).upper()
        request.request_id = request_id

    message: list[Any] = ["", 0, None, None, None, None, 0]
    if request.attachments:
        # 老接口的附件形状 [[ [file_id], filename ]]。新接口的正文槽仍是同一结构，
        # 上传接口返回的 file_id 可以原样放入。
        message[3] = request.attachments

    inner: list[Any] = [None] * 99
    inner[0] = message
    inner[1] = [request.language]
    if request.attestation_token and request.attestation_salt:
        inner[3] = request.attestation_token
        inner[4] = request.attestation_salt
    else:
        inner[4] = salt
    # 7/18/42 槽在网页端是子消息（见 JspbMessage）；写成 packed 会被上游判 invalid argument。
    inner[6] = msg([0])
    inner[7] = 1
    inner[10] = 1
    inner[11] = 0
    inner[17] = msg([msg([0])])  # 网页端首轮 Turn Count 结构 {1: {1: 0}}
    inner[18] = 0
    inner[27] = 1
    inner[30] = [4, 27, 28, 16, 19, 12]
    inner[41] = msg([1])
    if request.temporary_chat:
        # 网页端 Temporary Chat 槽；普通会话不写（对齐网页端真实请求）
        inner[45] = 1
    inner[49] = 0
    inner[53] = 0
    inner[59] = request_id
    inner[61] = []
    inner[67] = 0
    inner[68] = 1
    inner[79] = request.model_mode
    if request.thinking_level:
        inner[80] = request.thinking_level
    inner[91] = 1
    inner[96] = 0
    inner[98] = 1
    return inner


def build_req0(request: ProcessSessionRequest, inner: list) -> list:
    return [[
        [1, request.model_hash, request.language, request.request_id],
        0,
        None,
        None,
        None,
        None,
        None,
        [None, None, None, None, [inner, None, None, 1]],
    ]]


def build_req1(prompt: str) -> list:
    return [None, [1, None, None, None, None, None, None, None, [prompt]]]


def build_channel_headers(
    *,
    request: ProcessSessionRequest,
    api_key: str,
    server_token: str,
    sapisid_hash: str,
    elapsed_ms: float,
) -> str:
    """``$httpHeaders``：作用于整个 WebChannel 会话的请求头。"""
    request_uuid = str(uuid.uuid4()).upper()
    lines = []
    if sapisid_hash:
        lines.extend([
            "Authorization:" + sapisid_hash,
            "X-Goog-AuthUser:" + str(request.auth_user or 0),
        ])
    lines.extend([
        "X-Goog-Api-Key:" + (api_key or ""),
        "X-Server-Token:" + (server_token or ""),
        "x-goog-ext-525001261-bin:" + base64.b64encode(
            build_model_header(request, elapsed_ms)
        ).decode("ascii"),
        # 网页端这里是子消息 {1: 0}（08 00），不是 packed 的单字节 00。
        "x-goog-ext-73010989-bin:" + _b64(msg([0])),
        "x-goog-ext-525005358-bin:" + _b64([request_uuid, 1]),
        # 同理：{1:0, 2:0, 3:0}（08 00 10 00 18 00）。
        "x-goog-ext-73010990-bin:" + _b64(msg([0, 0, 0])),
        # Captured from the live Gemini Web UI request. This is a WebChannel
        # protocol header; the URL-form reqN___data__ values are base64 JSPB.
        "X-WebChannel-Content-Type:application/x-protobuf",
    ])
    return "\r\n".join(lines) + "\r\n"


def build_sapisid_hash(cookies: dict) -> str:
    """按网页端以 SAPISID / __Secure-1PAPISID / __Secure-3PAPISID 计算授权头。"""
    import hashlib

    stamp = str(int(time.time()))
    parts = []
    for name, label in (
        ("SAPISID", "SAPISIDHASH"),
        ("__Secure-1PAPISID", "SAPISID1PHASH"),
        ("__Secure-3PAPISID", "SAPISID3PHASH"),
    ):
        value = cookies.get(name, "")
        if not value:
            continue
        digest = hashlib.sha1(f"{stamp} {value} {ORIGIN}".encode()).hexdigest()
        parts.append(f"{label} {stamp}_{digest}")
    return " ".join(parts)


def _zx() -> str:
    return str(random.randrange(1 << 31)) + str(random.randrange(1 << 31))


# ---------------------------------------------------------------------------
# 下行帧
# ---------------------------------------------------------------------------


@dataclass
class ProcessSessionEvent:
    kind: str  # text / thought / images / token / end / failure
    text: str = ""
    thought: str = ""
    candidate: int = 0
    images: list = field(default_factory=list)
    token: str = ""
    conversation_id: str = ""
    response_id: str = ""


def _list_at(value: Any, *path: int) -> list | None:
    for index in path:
        if not isinstance(value, list) or index >= len(value):
            return None
        value = value[index]
    return value if isinstance(value, list) else None


def _str_at(value: Any, *path: int) -> str:
    for index in path:
        if not isinstance(value, list) or index >= len(value):
            return ""
        value = value[index]
    return value if isinstance(value, str) else ""


def _int_at(value: Any, *path: int) -> int | None:
    for index in path:
        if not isinstance(value, list) or index >= len(value):
            return None
        value = value[index]
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _extract_images(candidate: list) -> list[dict]:
    """与 ``_extract_generated_images`` 同源的生图提取（只为协议层转交原始 URL）。"""
    try:
        arr = _list_at(candidate, 12, 7)
        if not arr:
            return []
        image_list = arr[0] if isinstance(arr[0], list) else None
        if not image_list:
            return []
        images = []
        for item in image_list:
            spec = _list_at(item, 0, 3)
            if not spec or len(spec) < 4:
                continue
            url = spec[3] if isinstance(spec[3], str) else ""
            if not url or "googleusercontent.com" not in url:
                continue
            mime = spec[5] if len(spec) > 5 and isinstance(spec[5], str) else "image/png"
            dims = _list_at(spec, 12)
            width = dims[0] if dims and isinstance(dims[0], (int, float)) else None
            height = dims[1] if dims and len(dims) > 1 and isinstance(dims[1], (int, float)) else None
            images.append({"url": url, "mime": mime, "width": width, "height": height})
        return images
    except Exception:
        return []


def _status_error(content: dict) -> ProcessSessionError | None:
    status = (content.get("__sm__") or {}).get("status")
    if not isinstance(status, list):
        return None
    # [[[3, "msg"]]] / [[{"error": {"code": 400, ...}}]]
    first = status[0] if status else None
    if isinstance(first, list) and first and isinstance(first[0], dict):
        error = first[0].get("error") or {}
        code = int(error.get("code") or 0)
        message = str(error.get("message") or error.get("status") or "unknown")
        retryable = code in (429, 500, 502, 503, 504) or code == 0
        return ProcessSessionError(
            f"processSession upstream error {code}: {message}",
            status_code=code or 502,
            retryable=retryable,
        )
    if isinstance(first, list) and first:
        if isinstance(first[0], list):
            code = first[0][0] if first[0] and isinstance(first[0][0], (int, float)) else 0
            message = first[0][1] if len(first[0]) > 1 and isinstance(first[0][1], str) else ""
        else:
            code = first[0] if isinstance(first[0], (int, float)) else 0
            message = first[1] if len(first) > 1 and isinstance(first[1], str) else ""
        if code == 16:
            return ProcessSessionError(
                f"processSession session signed out: {message}", status_code=401, retryable=True
            )
        if code:
            return ProcessSessionError(
                f"processSession upstream status {code}: {message}",
                status_code=400 if code == 3 else 502,
                retryable=code != 3,
            )
    return None



def _read_varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0; shift = 0
    while offset < len(data):
        byte = data[offset]; offset += 1
        value |= (byte & 0x7f) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7
        if shift > 63: break
    raise ValueError("invalid varint")


def _decode_jspb_message(data: bytes) -> list:
    """Decode base64 WebChannel JSPB into the list shape consumed below."""
    if not data: return []
    fields: dict[int, object] = {}; i = 0
    while i < len(data):
        key, i = _read_varint(data, i); number, wire = key >> 3, key & 7
        if number <= 0: raise ValueError("invalid field number")
        if wire == 0:
            value, i = _read_varint(data, i)
        elif wire == 2:
            length, i = _read_varint(data, i); end = i + length
            if end > len(data): raise ValueError("truncated field")
            raw = data[i:end]; i = end
            try: value = _decode_jspb_message(raw) or raw.decode("utf-8")
            except (ValueError, UnicodeDecodeError): value = raw.decode("utf-8")
        else: raise ValueError(f"unsupported wire type {wire}")
        if number in fields:
            old = fields[number]; fields[number] = old + [value] if isinstance(old, list) else [old, value]
        else: fields[number] = value
    out = [None] * max(fields)
    for n, value in fields.items(): out[n - 1] = value
    return out


def _decode_frame_content(content: str) -> list | None:
    try:
        raw = base64.b64decode(content + "=" * (-len(content) % 4), validate=True)
        return _decode_jspb_message(raw)
    except (ValueError, UnicodeDecodeError, base64.binascii.Error): return None

def parse_frame_items(items: list) -> list[ProcessSessionEvent]:
    """把一条 ``[[id, content], ...]`` 帧转成协议事件。"""
    events: list[ProcessSessionEvent] = []
    for item in items:
        if not isinstance(item, list) or len(item) < 2:
            continue
        content = item[1]
        # Poll frames commonly wrap the base64 protobuf as ["..."];
        # unwrap that transport envelope before decoding.
        if isinstance(content, list) and len(content) == 1 and isinstance(content[0], str):
            content = content[0]
        if isinstance(content, str):
            decoded = _decode_frame_content(content)
            if decoded is None:
                continue
            # Binary frames encode the message directly, whereas JSON-expanded
            # frames wrap it in an outer list. Normalize to the latter shape.
            content = [decoded] if len(decoded) > 1 and decoded[0] is None else decoded
        if isinstance(content, dict):
            error = _status_error(content)
            if error is not None:
                raise error
            continue
        if not isinstance(content, list) or not content:
            continue
        tag = content[0]
        if isinstance(tag, str):
            if tag == "noop":
                continue
            if tag == "close":
                events.append(ProcessSessionEvent(kind="end"))
                continue
            continue
        # 收尾帧 [null,null,null,[...]]
        if len(content) == 4 and content[1] is None and isinstance(content[3], list):
            events.append(ProcessSessionEvent(kind="end"))
            continue
        message = content[0]
        if isinstance(message, list) and len(message) == 4 and message[1] is None \
                and isinstance(message[3], list):
            events.append(ProcessSessionEvent(kind="end"))
            continue
        if not isinstance(message, list):
            continue
        containers = _list_at(message, 1, 6)
        if not containers:
            continue
        for container in containers:
            payload = _list_at(container, 3, 3)
            if not payload:
                continue
            session = _list_at(payload, 1)
            cid = session[0] if session and isinstance(session[0], str) else ""
            candidates = _list_at(payload, 4)
            if candidates:
                for index, candidate in enumerate(candidates):
                    if not isinstance(candidate, list) or len(candidate) < 2:
                        continue
                    text = _str_at(candidate, 1, 0)
                    thought = _str_at(candidate, 37, 0, 0)
                    images = _extract_images(candidate)
                    if text or thought or images:
                        events.append(ProcessSessionEvent(
                            kind="candidate",
                            text=text,
                            thought=thought,
                            candidate=index,
                            images=images,
                            conversation_id=cid,
                            response_id=_str_at(candidate, 0),
                        ))
            token = _str_at(payload, 25)
            if token:
                events.append(ProcessSessionEvent(kind="token", token=token, conversation_id=cid))
    return events


class FrameReader:
    """增量读取 ``长度\\nJSON`` 串联的长轮询帧。

    length 按 UTF-16 码元计，但 JSON 本身自定界：这里用 ``raw_decode`` 直接切，
    避免把中文/emoji 的码元数算错。
    """

    def __init__(self):
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._buffer = ""
        self._json = json.JSONDecoder()

    def feed(self, chunk: bytes) -> list[list]:
        self._buffer += self._decoder.decode(chunk)
        return self._drain()

    def finish(self) -> list[list]:
        self._buffer += self._decoder.decode(b"", final=True)
        return self._drain()

    def _drain(self) -> list[list]:
        frames = []
        while True:
            self._buffer = self._buffer.lstrip()
            if not self._buffer:
                break
            match = re.match(r"(\d+)\n", self._buffer)
            if not match:
                # 只收到长度行的一半，等下一块
                break
            body = self._buffer[match.end():]
            try:
                value, end = self._json.raw_decode(body)
            except json.JSONDecodeError:
                break
            self._buffer = body[end:]
            if isinstance(value, list):
                frames.append(value)
        return frames


# ---------------------------------------------------------------------------
# WebChannel 会话
# ---------------------------------------------------------------------------


class ProcessSession:
    """一次生成使用的 processSession 会话。"""

    def __init__(
        self,
        http,
        *,
        cookies,
        headers: dict,
        request: ProcessSessionRequest,
        api_key: str,
        server_token: str,
        sapisid_hash: str,
    ):
        self._http = http
        self._cookies = cookies
        self._headers = headers
        self._request = request
        self._api_key = api_key
        self._server_token = server_token
        self._sapisid_hash = sapisid_hash
        self._rid = random.randrange(100000)
        self._ofs = 0
        self._aid = 0
        self._gsessionid = ""
        self._sid = ""
        self._negotiated = False
        self._ended = False

    @property
    def request(self) -> ProcessSessionRequest:
        return self._request

    async def open(self) -> None:
        headers = build_channel_headers(
            request=self._request,
            api_key=self._api_key,
            server_token=self._server_token,
            sapisid_hash=self._sapisid_hash,
            elapsed_ms=0.0,
        )
        query = (
            f"VER=8&RID={self._rid}&CVER=22&X-HTTP-Session-Id=gsessionid"
            f"&%24httpHeaders={encode_uri_component(headers)}&zx={_zx()}&t=1"
        )
        resp = await self._http.post(
            PROCESS_SESSION_URL + "?" + query,
            data="count=0",
            cookies=self._cookies,
            headers=self._headers,
            timeout=self._request.timeout,
        )
        if resp.status_code != 200:
            raise ProcessSessionError(
                f"processSession handshake HTTP {resp.status_code}: {resp.text[:200]}",
                status_code=resp.status_code,
                retryable=resp.status_code >= 500,
            )
        self._gsessionid = resp.headers.get("X-HTTP-Session-Id", "")
        match = _SESSION_PATTERN.search(resp.text or "")
        if not match or not self._gsessionid:
            raise ProcessSessionError(
                f"processSession handshake returned no session: {(resp.text or '')[:200]}"
            )
        self._sid = match.group(1)
        self._rid += 1

    async def send_only(self, payload: list) -> None:
        """按网页端的分段上行：每条 WebChannel 数据先 JSPB 编码再 Base64。"""
        body = f"count=1&ofs={self._ofs}&req0___data__={_encode_webchannel_data(payload)}"
        query = (f"VER=8&gsessionid={encode_uri_component(self._gsessionid)}"
                 f"&SID={encode_uri_component(self._sid)}&RID={self._rid}&AID=0"
                 f"&zx={_zx()}&t=1")
        self._rid += 1
        self._ofs += 1
        resp = await self._http.post(PROCESS_SESSION_URL + "?" + query, data=body,
                                     cookies=self._cookies, headers=self._headers, timeout=self._request.timeout)
        if resp.status_code != 200:
            raise ProcessSessionError(f"processSession send HTTP {resp.status_code}: {resp.text[:200]}",
                                      status_code=resp.status_code, retryable=resp.status_code >= 500)

    async def send(self, req0: list, req1: list) -> None:
        # 浏览器抓包中这两个字段都是 base64(JSPB protobuf)，不是 JSON.stringify
        # 的数组文本。错误格式会得到 HTTP 200，但模型语义回复与网页端不同。
        body = (
            "count=2&ofs=0"
            f"&req0___data__={_encode_webchannel_data(req0)}"
            f"&req1___data__={_encode_webchannel_data(req1)}"
        )
        query = (
            f"VER=8&gsessionid={encode_uri_component(self._gsessionid)}"
            f"&SID={encode_uri_component(self._sid)}&RID={self._rid}&AID=0"
            f"&zx={_zx()}&t=1"
        )
        self._rid += 1
        self._ofs += 2
        resp = await self._http.post(
            PROCESS_SESSION_URL + "?" + query,
            data=body,
            cookies=self._cookies,
            headers=self._headers,
            timeout=self._request.timeout,
        )
        if resp.status_code != 200:
            raise ProcessSessionError(
                f"processSession send HTTP {resp.status_code}: {resp.text[:200]}",
                status_code=resp.status_code,
                retryable=resp.status_code >= 500,
            )

    async def poll(self, timeout: float) -> AsyncIterator[list]:
        query = (
            f"gsessionid={encode_uri_component(self._gsessionid)}&VER=8&RID=rpc"
            f"&SID={encode_uri_component(self._sid)}&AID={self._aid}&CI=0&TYPE=xmlhttp"
            f"&zx={_zx()}&t=1"
        )
        headers = dict(self._headers)
        for key in list(headers):
            if key.lower() == "content-type":
                headers.pop(key, None)
        reader = FrameReader()
        async with self._http.stream(
            "GET",
            PROCESS_SESSION_URL + "?" + query,
            cookies=self._cookies,
            headers=headers,
            timeout=timeout,
        ) as resp:
            if resp.status_code != 200:
                raise ProcessSessionError(
                    f"processSession poll HTTP {resp.status_code}",
                    status_code=resp.status_code,
                    retryable=resp.status_code >= 500,
                )
            async for chunk in resp.aiter_content():
                for frame in reader.feed(chunk):
                    for item in frame:
                        if isinstance(item, list) and item and isinstance(item[0], (int, float)):
                            self._aid = max(self._aid, int(item[0]))
                    yield frame
            for frame in reader.finish():
                for item in frame:
                    if isinstance(item, list) and item and isinstance(item[0], (int, float)):
                        self._aid = max(self._aid, int(item[0]))
                yield frame

    async def end(self) -> None:
        """收到续接令牌后按网页端发送结束消息。"""
        if self._ended:
            return
        self._ended = True
        body = (
            f"count=1&ofs={self._ofs}"
            f"&req0___data__={_encode_webchannel_data(CHANNEL_END_MESSAGE)}"
        )
        query = (
            f"VER=8&gsessionid={encode_uri_component(self._gsessionid)}"
            f"&SID={encode_uri_component(self._sid)}&RID={self._rid}&AID=0"
            f"&zx={_zx()}&t=1"
        )
        self._rid += 1
        self._ofs += 1
        try:
            await self._http.post(
                PROCESS_SESSION_URL + "?" + query,
                data=body,
                cookies=self._cookies,
                headers=self._headers,
                timeout=10,
            )
        except Exception as exc:  # pragma: no cover - 关闭失败不影响已拿到的回答
            logger.debug("processSession end message failed: %s", exc)

    async def terminate(self) -> None:
        query = (
            f"VER=8&gsessionid={encode_uri_component(self._gsessionid)}"
            f"&SID={encode_uri_component(self._sid)}&RID={self._rid}"
            f"&TYPE=terminate&zx={_zx()}"
        )
        headers = dict(self._headers)
        headers["content-type"] = "text/plain;charset=UTF-8"
        headers["sec-fetch-mode"] = "no-cors"
        try:
            await self._http.post(
                PROCESS_SESSION_URL + "?" + query,
                data=b"",
                cookies=self._cookies,
                headers=headers,
                timeout=10,
            )
        except Exception as exc:  # pragma: no cover
            logger.debug("processSession terminate failed: %s", exc)


async def stream_session(
    http,
    *,
    cookies,
    headers: dict,
    request: ProcessSessionRequest,
    api_key: str,
    server_token: str,
    sapisid_hash: str,
) -> AsyncIterator[ProcessSessionEvent]:
    """建立会话、上行、长轮询并逐条产出协议事件。"""
    session = ProcessSession(
        http,
        cookies=cookies,
        headers=headers,
        request=request,
        api_key=api_key,
        server_token=server_token,
        sapisid_hash=sapisid_hash,
    )
    await session.open()
    inner = build_inner(request)
    await session.send(build_req0(request, inner), build_req1(request.prompt))
    saw_text = False
    empty_polls = 0
    try:
        while True:
            frames_seen = 0
            terminal = False
            async for frame in session.poll(request.timeout):
                frames_seen += 1
                events = parse_frame_items(frame)
                for event in events:
                    if event.kind == "candidate" and event.text:
                        saw_text = True
                    yield event
                    if event.kind == "end":
                        terminal = True
                        break
                    if event.kind == "token" and event.token != CHANNEL_COMMITTED:
                        # 网页端收到续接令牌就结束本轮输出；结束消息与关闭在后台发。
                        # 令牌有时先于最后一帧正文到达：还没见过正文就继续读。
                        if saw_text:
                            terminal = True
                            break
                if terminal:
                    break
            if terminal:
                await session.end()
                asyncio.create_task(session.terminate())
                return
            if not frames_seen:
                empty_polls += 1
                if empty_polls >= 3:
                    return
            else:
                empty_polls = 0
    finally:
        if not session._ended:
            asyncio.create_task(session.terminate())
