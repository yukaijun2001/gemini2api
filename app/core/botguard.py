"""Google WAA / BotGuard 内容绑定令牌（processSession 的 ``inner[3]``）。

网页端每个生成请求都会在 ``inner[3]`` 放一个 ``!`` 开头的令牌、``inner[4]`` 放 32 位
十六进制盐值。令牌来自 Google 下发的多态 VM：页面加载时向 WAA 要一份 bytecode + 解算脚本，
在浏览器里执行 ``botguard.bg(bytecode).invoke(cb, false, [{qh, cid}])``，
其中 ``qh = SHA256(prompt + salt_hex)``。

这里用 ``mini-racer``（进程内 V8）实现同一套流程：

1. ``POST waa-pa.clients6.google.com/$rpc/google.internal.waa.v1.Waa/Create``
   取 ``[["bfkj", null, [.., script_url], <build>, <bytecode>, ...]]``；
2. ``GET`` 脚本地址拿到 BotGuard 脚本；
3. 在 V8 里灌入浏览器环境桩（window/document/navigator/crypto + 定时器队列），
   ``botguard.bg(bytecode, cb)`` 初始化，主动排空定时器；
4. ``invoke(cb, false, [{qh, cid}])`` 产出令牌。

V8 是同步阻塞的，所以签名在独立线程里跑（``asyncio.to_thread``），不占事件循环。
bytecode 与脚本按进程缓存（默认 10 分钟），避免每个请求都打一次 WAA。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

WAA_CREATE_URL = "https://waa-pa.clients6.google.com/$rpc/google.internal.waa.v1.Waa/Create"
# Chrome 稳定版内置 API key（网页端 Waa/Create 用的同一个），不是用户凭据
WAA_API_KEY = "AIzaSyBGb5fGAyC-pRcRU6MUHb__b_vKha71HRE"
GEMINI_WAA_SERVICE_KEY = "br1aemAN9owlYRs9NnsA"
WAA_CACHE_TTL = 180.0
_WAA_TIMEOUT = 20.0

# BotGuard 在纯 V8 里运行需要的浏览器环境桩：window/document/navigator/screen/crypto
# 与「有定时器就立刻排空」的事件循环替身。改动前先跑 tests/unit/test_botguard.py。
ENVIRONMENT_STUBS = r"""
var window = globalThis;
// 每次新建 isolate 先删掉本地持久化的随机源种子（见 _invoke）与前一次的 BotGuard 实例
window.__crypto_seed = null;
window.__bg_instance = undefined;

var self = globalThis;
var top = globalThis;
var parent = globalThis;

function atob(b64) {
    var chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=';
    var str = String(b64).replace(/=+$/, '');
    if (str.length % 4 === 1) throw new Error('InvalidLength');
    for (var bc = 0, bs, buffer, idx = 0, output = '';
        buffer = str.charAt(idx++);
        ~buffer && (bs = bc % 4 ? bs * 64 + buffer : buffer,
            bc++ % 4) ? output += String.fromCharCode(255 & bs >> (-2 * bc & 6)) : 0
    ) { buffer = chars.indexOf(buffer); }
    return output;
}

function btoa(bin) {
    var chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=';
    var str = String(bin);
    for (var block, charCode, idx = 0, map = chars, output = '';
        str.charAt(idx | 0) || (map = '=', idx % 1);
        output += map.charAt(63 & block >> 8 - idx % 1 * 8)) {
        charCode = str.charCodeAt(idx += 3 / 4);
        if (charCode > 0xFF) throw new Error('InvalidCharacter');
        block = block << 8 | charCode;
    }
    return output;
}
window.atob = atob;
window.btoa = btoa;

var __timer_callbacks = [];
var __interval_callbacks = [];
window.setTimeout = function(fn) { if (typeof fn === 'function') __timer_callbacks.push(fn); return 1; };
window.clearTimeout = function() {};
window.setInterval = function(fn) { if (typeof fn === 'function') __interval_callbacks.push(fn); return 1; };
window.clearInterval = function() {};
window.setTimeout = window.setTimeout;
window.queueMicrotask = function(fn) { if (typeof fn === 'function') __timer_callbacks.push(fn); };

window.location = {
    href: "https://gemini.google.com/app",
    hostname: "gemini.google.com",
    protocol: "https:",
    origin: "https://gemini.google.com"
};

window.document = {
    createElement: function(tag) {
        var name = String(tag || '').toUpperCase();
        var el = {
            tagName: name,
            style: {},
            src: "",
            _onload: null,
            get onload() { return this._onload; },
            set onload(fn) { this._onload = fn; if (typeof fn === 'function') setTimeout(fn, 0); },
            setAttribute: function(k, v) { el[k] = v; },
            getAttribute: function(k) { return el[k] || null; },
            appendChild: function(c) { if (c && typeof c.onload === 'function') setTimeout(c.onload, 0); },
            removeChild: function() {},
            addEventListener: function(event, handler) {
                el["on" + event] = handler;
                if (event === "load" && typeof handler === 'function') setTimeout(handler, 0);
            },
            removeEventListener: function() {},
            contentWindow: {
                location: { href: "https://gemini.google.com/_/bscframe" },
                postMessage: function() {},
                eval: function(code) { return window.eval(code); }
            }
        };
        return el;
    },
    documentElement: { appendChild: function(c) { if (c && typeof c.onload === 'function') setTimeout(c.onload, 0); }, removeChild: function() {} },
    head: { appendChild: function(c) { if (c && typeof c.onload === 'function') setTimeout(c.onload, 0); } },
    body: { appendChild: function(c) { if (c && typeof c.onload === 'function') setTimeout(c.onload, 0); }, removeChild: function() {} },
    getElementsByTagName: function() { return []; },
    querySelector: function() { return null; },
    querySelectorAll: function() { return []; },
    cookie: ""
};

window.navigator = {
    userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    platform: "Win32",
    language: "en-US",
    languages: ["en-US", "en"],
    hardwareConcurrency: 8,
    deviceMemory: 8,
    maxTouchPoints: 0,
    webdriver: false
};
window.screen = { width: 1920, height: 1080, availWidth: 1920, availHeight: 1040, colorDepth: 24, pixelDepth: 24 };
window.performance = { now: function() { return Date.now(); }, timing: { navigationStart: Date.now() - 5000 } };
// 用 xorshift32 而不是 Math.random：同一次签名里反复取随机数时不会重复同一序列，
// 且每次调用 _invoke 都会用新种子重建（见 _invoke）。
window.crypto = {
    getRandomValues: function(buffer) {
        if (!window.__crypto_seed) window.__crypto_seed = (Date.now() ^ 0x9e3779b9) >>> 0 || 1;
        var s = window.__crypto_seed;
        for (var i = 0; i < buffer.length; i++) {
            s ^= s << 13; s >>>= 0;
            s ^= s >>> 17;
            s ^= s << 5; s >>>= 0;
            buffer[i] = s & 0xff;
        }
        window.__crypto_seed = s;
        return buffer;
    }
};
window.history = { length: 2 };
"""

_DRAIN = """
var passes = 30;
while (passes-- > 0 && __timer_callbacks.length > 0) {
    var cbs = __timer_callbacks.splice(0, __timer_callbacks.length);
    for (var i = 0; i < cbs.length; i++) { try { cbs[i](); } catch (e) {} }
}
"""


@dataclass
class BotguardToken:
    token: str
    salt: str

    @property
    def ok(self) -> bool:
        return self.token.startswith("!") and len(self.salt) == 32


class _ChallengeCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bytecode = ""
        self._script = ""
        self._fetched_at = 0.0

    def get(self) -> tuple[str, str] | None:
        with self._lock:
            if self._bytecode and self._script and time.monotonic() - self._fetched_at < WAA_CACHE_TTL:
                return self._bytecode, self._script
        return None

    def put(self, bytecode: str, script: str) -> None:
        with self._lock:
            self._bytecode, self._script, self._fetched_at = bytecode, script, time.monotonic()

    def invalidate(self) -> None:
        with self._lock:
            self._bytecode, self._script, self._fetched_at = "", "", 0.0


_cache = _ChallengeCache()
# 只缓存脚本**文本**；V8 实例每次签名新建。
# 实测同一个 MiniRacer 里二次 eval 同一份 BotGuard 脚本会抛
# ``TypeError: M is not a function``（脚本内部状态不可重入），
# 复用时除第一次之外全部失败 —— 新建一个 isolate 约 0.3–0.9 秒，比失败重试便宜。


async def _fetch_challenge(http) -> tuple[str, str]:
    """WAA Create + 下载 BotGuard 脚本 → (bytecode, script)。"""
    resp = await http.post(
        WAA_CREATE_URL,
        data=json.dumps([GEMINI_WAA_SERVICE_KEY]).encode(),
        headers={
            "content-type": "application/json+protobuf",
            "x-goog-api-key": WAA_API_KEY,
            "x-user-agent": "grpc-web-javascript/0.1",
        },
        timeout=_WAA_TIMEOUT,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"WAA Create HTTP {resp.status_code}")
    data = json.loads(resp.text)
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        raise RuntimeError("WAA Create returned an unexpected payload")
    challenge = data[0]
    bytecode = challenge[4] if len(challenge) > 4 else ""
    script_path = ""
    if len(challenge) > 2 and isinstance(challenge[2], list) and len(challenge[2]) > 3:
        script_path = challenge[2][3] or ""
    if not bytecode or not script_path:
        raise RuntimeError("WAA challenge is missing bytecode or script url")
    url = "https:" + script_path if script_path.startswith("//") else script_path
    script_resp = await http.get(url, timeout=_WAA_TIMEOUT)
    if script_resp.status_code != 200 or not script_resp.text:
        raise RuntimeError(f"BotGuard script download HTTP {script_resp.status_code}")
    return bytecode, script_resp.text


def _new_runtime(script: str):
    """新建一个 V8 isolate 并灌入环境桩 + BotGuard 脚本。"""
    from py_mini_racer import MiniRacer

    mr = MiniRacer()
    mr.eval(ENVIRONMENT_STUBS)
    mr.eval(script)
    return mr


def _invoke(mr, bytecode: str, qh: str, cid: str) -> str:
    """在 V8 里初始化 BotGuard 并按 (qh, cid) 取令牌（同步、阻塞）。"""
    # 单次签名里 BotGuard 会被调用两次，第二次（真正 invoke）常见 ``M is not a function``。
    # 用真实浏览器种子之外的新随机源重建一次运行时状态即可稳定产出令牌。
    mr.eval("globalThis.__crypto_seed = " + str(int.from_bytes(os.urandom(4), "big") + 1) + ";")
    mr.eval("window.__raw_bytecode = " + json.dumps(bytecode) + ";")
    mr.eval("""
    (function() {
        window.__bg_instance = window.botguard.bg(window.__raw_bytecode, function() {});
    })();
    """ + _DRAIN)
    script = f"""
    (function() {{
        var bg = window.__bg_instance;
        if (!bg || typeof bg.invoke !== 'function') return "ERR:NoBgInstance";
        {_DRAIN}
        var token = null;
        var res = bg.invoke(function(t) {{ token = t; }}, false,
            [{{ qh: {json.dumps(qh)}, cid: {json.dumps(cid)} }}]);
        {_DRAIN}
        return token || res;
    }})()
    """
    value = mr.eval(script)
    return value if isinstance(value, str) else str(value)


async def sign(http, prompt: str, *, cid: str = "", timeout: float = 30.0) -> BotguardToken | None:
    """为 (prompt, salt) 生成 ``inner[3]`` 令牌与 ``inner[4]`` 盐值。

    失败一律返回 None（调用方按网页端「WAA 不可用时写 null」处理，绝不因此 500）。
    """
    salt = os.urandom(16).hex()
    qh = hashlib.sha256((prompt + salt).encode("utf-8")).hexdigest()
    last_error: Exception | str = "unknown"
    # 两轮：第 1 轮用缓存，失败就丢掉 challenge 重新拉一次。
    # 实测 bytecode/脚本与 V8 环境有轮换，同一份缓存偶发 ``E:M is not a function``；
    # 换一份新 challenge 后能立刻恢复，所以这里必须重试，而不是把请求降级成 null。
    for attempt in range(2):
        challenge = _cache.get()
        try:
            if challenge is None:
                challenge = await asyncio.wait_for(_fetch_challenge(http), timeout=timeout)
                _cache.put(*challenge)
            bytecode, script = challenge
            token = await asyncio.wait_for(
                asyncio.to_thread(_run_sign, script, bytecode, qh, cid), timeout=timeout
            )
        except Exception as exc:  # WAA 抖动 / V8 超时都不该拖垮生成
            last_error = exc
            _cache.invalidate()
            if attempt == 0:
                logger.info(
                    "BotGuard signing failed (%s: %s); refetching challenge and retrying",
                    type(exc).__name__, exc,
                )
            continue
        result = BotguardToken(token=token, salt=salt)
        if result.ok:
            return result
        last_error = f"token rejected: {token[:40]}"
        _cache.invalidate()
        if attempt == 0:
            logger.info("BotGuard token rejected; refetching challenge and retrying")
    logger.warning("BotGuard signing skipped after retry: %s", last_error)
    return None


def _run_sign(script: str, bytecode: str, qh: str, cid: str) -> str:
    mr = _new_runtime(script)
    try:
        return _invoke(mr, bytecode, qh, cid)
    finally:
        # 显式释放 V8 上下文（MiniRacer.__del__ 在未初始化完整时会抛 AttributeError）
        try:
            mr.close()
        except Exception:
            pass


def available() -> bool:
    """依赖是否装好（mini-racer 的 native 库存在）。"""
    try:
        from py_mini_racer import MiniRacer  # noqa: F401

        return True
    except Exception:
        return False
