"""Responses API 的 previous_response_id 历史：仅本进程、按调用方隔离，不保存请求级 instructions。"""

import json
import time
from collections import OrderedDict
from collections.abc import Callable
from threading import Lock


def _valid_key(scope: str, response_id: str) -> bool:
    return all(isinstance(part, str) and 0 < len(part) <= 256 for part in (scope, response_id))


class ResponseHistory:
    """仅存完整的 input + output 快照。按写入顺序淘汰，读取不延长有效期。"""

    def __init__(
        self,
        *,
        ttl_seconds: float = 3600,
        max_entries: int = 256,
        max_total_bytes: int = 32 * 1024 * 1024,
        max_response_bytes: int = 2 * 1024 * 1024,
        max_items: int = 2048,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._max_total_bytes = max_total_bytes
        self._max_response_bytes = min(max_response_bytes, max_total_bytes)
        self._max_items = max_items
        self._clock = clock
        self._lock = Lock()
        self._entries: OrderedDict[tuple[str, str], tuple[float, bytes]] = OrderedDict()
        self._total_bytes = 0

    def _prune(self, now: float) -> None:
        # 固定 TTL，最早写入的也最先过期；无需遍历所有历史。
        while self._entries:
            expires, data = next(iter(self._entries.values()))
            if expires > now and len(self._entries) <= self._max_entries and self._total_bytes <= self._max_total_bytes:
                break
            self._entries.popitem(last=False)
            self._total_bytes -= len(data)

    def save(self, scope: str, response_id: str, items: list[dict]) -> bool:
        if not _valid_key(scope, response_id):
            return False
        if not isinstance(items, list) or len(items) > self._max_items or not all(isinstance(i, dict) for i in items):
            return False
        # 锁外编码，既隔离调用方后续修改，也能按实际 UTF-8 字节数限制内存。
        try:
            data = json.dumps(items, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, OverflowError, RecursionError):
            return False
        if len(data) > self._max_response_bytes:
            return False

        key = (scope, response_id)
        with self._lock:
            now = self._clock()
            old = self._entries.pop(key, None)
            if old is not None:
                self._total_bytes -= len(old[1])
            self._entries[key] = (now + self._ttl, data)
            self._total_bytes += len(data)
            self._prune(now)
            return key in self._entries

    def get(self, scope: str, response_id: str) -> list[dict] | None:
        if not _valid_key(scope, response_id):
            return None
        with self._lock:
            self._prune(self._clock())
            entry = self._entries.get((scope, response_id))
        return json.loads(entry[1]) if entry is not None else None

    def discard(self, scope: str, response_id: str) -> None:
        if not _valid_key(scope, response_id):
            return
        with self._lock:
            old = self._entries.pop((scope, response_id), None)
            if old is not None:
                self._total_bytes -= len(old[1])

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0


response_history = ResponseHistory()
