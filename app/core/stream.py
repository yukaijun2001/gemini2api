import asyncio
import contextlib
import json
from contextvars import ContextVar
from typing import Any, AsyncGenerator, AsyncIterator


async def split_into_chunks(text: str, delay: float = 0.03) -> AsyncGenerator[str, None]:
    words = text.split(" ")
    for i, word in enumerate(words):
        chunk = word if i == len(words) - 1 else word + " "
        yield chunk
        await asyncio.sleep(delay)


def format_sse(data: dict | str) -> str:
    if isinstance(data, dict):
        return f"data: {json.dumps(data)}\n\n"
    return f"data: {data}\n\n"


SSE_KEEPALIVE_INTERVAL: float = 10.0
SSE_KEEPALIVE_FRAME: str = ": ping\n\n"

# A tool-using Chat request buffers the answer to parse its JSON, but it must
# not hide the browser's selection acknowledgement from the HTTP layer.
_chat_ready: ContextVar[asyncio.Event | None] = ContextVar('chat_ready', default=None)


@contextlib.contextmanager
def chat_admission():
    signal = asyncio.Event()
    token = _chat_ready.set(signal)
    try:
        yield signal
    finally:
        _chat_ready.reset(token)


def pending_chat_admission() -> asyncio.Event | None:
    signal = _chat_ready.get()
    return signal if signal is not None and not signal.is_set() else None


async def iter_with_keepalive(agen, interval: float | None = None) -> AsyncIterator[tuple[str, Any]]:
    """包住 async 生成器 agen：
      - 每个上游事件 → yield ("evt", evt)
      - 上游静默超过 interval → yield ("ping", None)
      - 上游正常结束 → 本生成器正常结束
      - 上游抛异常 → 事件耗尽处原样重抛，交给调用方既有 try/except
    interval 默认 None → 在【调用时】从模块常量 SSE_KEEPALIVE_INTERVAL 解析（可被 monkeypatch）。
    实现要点：后台 task 消费 agen 塞进 Queue；主循环 wait_for(queue.get(), interval)
    超时只取消安全的 queue.get()，绝不取消 anext（避免击穿上游生成器）。"""
    if interval is None:
        interval = SSE_KEEPALIVE_INTERVAL
    queue: asyncio.Queue = asyncio.Queue()

    async def _pump():
        try:
            async for evt in agen:
                await queue.put(("evt", evt))
        except Exception as e:  # noqa: BLE001 上游异常透传给调用方
            await queue.put(("err", e))
        else:
            await queue.put(("done", None))

    task = asyncio.create_task(_pump())
    try:
        while True:
            try:
                kind, payload = await asyncio.wait_for(queue.get(), timeout=interval)
            except asyncio.TimeoutError:
                yield ("ping", None)
                continue
            if kind == "done":
                return
            if kind == "err":
                raise payload
            yield ("evt", payload)
    finally:
        task.cancel()
        with contextlib.suppress(BaseException):
            await task


async def sse_keepalive_during(task: asyncio.Task, interval: float | None = None):
    """在后台 task 完成前周期 yield SSE comment ping，防止网关首字节/读超时。

    关键：task 在某个 interval 窗口内【抛异常】完成时，wait_for 会原样重抛该异常而非
    TimeoutError。绝不能让它逃出本生成器——否则会击穿调用方的 try/except。故非超时的完成
    （成功或异常）一律 return，让控制权落回调用方的 task.result()，由那里统一做错误映射。"""
    if interval is None:
        interval = SSE_KEEPALIVE_INTERVAL
    while not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=interval)
        except asyncio.TimeoutError:
            yield SSE_KEEPALIVE_FRAME
        except Exception:
            return
