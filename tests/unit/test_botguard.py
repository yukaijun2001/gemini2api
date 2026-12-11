"""WAA / BotGuard 签名（路线 1）：环境桩、V8 不可重入、失败降级。

联网部分不跑；这里钉住纯逻辑与降级路径。
"""

import asyncio
import hashlib

from app.core import botguard


def test_token_ok_requires_prefix_and_32_char_salt():
    assert botguard.BotguardToken("!abc", "a" * 32).ok is True
    assert botguard.BotguardToken("abc", "a" * 32).ok is False
    assert botguard.BotguardToken("!abc", "a" * 31).ok is False


def test_environment_stubs_provide_browser_surface():
    stubs = botguard.ENVIRONMENT_STUBS
    for name in ("window.document", "window.navigator", "window.crypto",
                 "window.setTimeout", "window.screen", "window.performance"):
        assert name in stubs, f"BotGuard 桩缺少 {name}"
    assert "getRandomValues" in stubs
    assert "__timer_callbacks" in stubs


def test_sign_returns_none_when_waa_fails(monkeypatch):
    class _Http:
        async def post(self, *a, **kw):
            raise RuntimeError("network down")

    signed = asyncio.run(botguard.sign(_Http(), "hello"))
    assert signed is None


def test_sign_hashes_prompt_with_salt(monkeypatch):
    """qh 必须是 SHA256(prompt + salt_hex)，壳函数拿到的就是它。"""
    seen = {}

    async def fake_fetch(http):
        return "bytecode", "script"

    def fake_run(script, bytecode, qh, cid):
        seen["qh"] = qh
        seen["salt"] = None
        return "!" + "x" * 20

    monkeypatch.setattr(botguard, "_fetch_challenge", fake_fetch)
    monkeypatch.setattr(botguard, "_run_sign", fake_run)
    token = asyncio.run(botguard.sign(object(), "问题"))
    assert token is not None and token.ok
    expected = hashlib.sha256(("问题" + token.salt).encode("utf-8")).hexdigest()
    assert seen["qh"] == expected


def test_sign_drops_tokens_without_bang_prefix(monkeypatch):
    async def fake_fetch(http):
        return "bytecode", "script"

    monkeypatch.setattr(botguard, "_fetch_challenge", fake_fetch)
    monkeypatch.setattr(botguard, "_run_sign", lambda *a: "ERR:NoBgInstance")
    assert asyncio.run(botguard.sign(object(), "x")) is None
