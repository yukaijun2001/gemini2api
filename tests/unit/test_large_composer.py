"""Do not append another full agent transcript to a nonempty editor."""

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest


@pytest.fixture(scope="module")
def runtime():
    path = Path(__file__).resolve().parents[2] / "browser-worker" / "worker.py"
    spec = importlib.util.spec_from_file_location("worker_composer_test", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class SendReached(Exception):
    """Stop right before submission, no need for a browser or live site."""


@pytest.mark.parametrize("mode", ["unchanged", "normalized", "partial", "stale", "covered", "quill"])
def test_large_agent_input_never_appended_or_partially_sent(runtime, tmp_path, monkeypatch, mode):
    async def run():
        data = ("line of synthetic text\r\n" * 7400)[:176_805]
        state = {"text": "", "writes": 0}

        async def fill(text, **kw):
            state["writes"] += 1
            state["text"] = {
                "normalized": text.replace("\r\n", "\n"),
                "partial": text[:-120],
                "stale": "old input\n" + text,
            }.get(mode, text)

        async def insert(text):
            state["writes"] += 1
            state["text"] += text

        async def read(*args, **kwargs):
            if mode == "quill" and args and "activeElement" in args[0]:
                return True
            return state["text"]

        editor = SimpleNamespace(
            count=AsyncMock(return_value=1),
            click=AsyncMock(),
            fill=fill,
            inner_text=read,
            evaluate=read,
            focus=AsyncMock(),
            input_value=AsyncMock(side_effect=runtime.PlaywrightError("not an input")),
        )
        if mode == "covered":
            editor.click.side_effect = runtime.PlaywrightError("covered")

        def locator(selector):
            if selector.startswith("rich-textarea"):
                return SimpleNamespace(
                    last=editor if mode == "quill" else SimpleNamespace(count=AsyncMock(return_value=0))
                )
            assert selector.startswith("button")
            raise SendReached

        page = SimpleNamespace(
            get_by_role=lambda *a, **k: SimpleNamespace(last=editor),
            locator=locator,
            keyboard=SimpleNamespace(press=AsyncMock(), insert_text=insert),
            is_closed=lambda: False,
        )
        account = runtime.AccountBrowser(
            "synthetic", tmp_path, expected_email="test@example.invalid", identity_verified=True, page=page
        )
        worker = runtime.BrowserWorker()
        for method in ("_prepare_conversation", "_select_thinking_level", "_select_model", "_dismiss_gemini_overlays"):
            monkeypatch.setattr(worker, method, AsyncMock(return_value=True))
        monkeypatch.setattr(runtime.asyncio, "sleep", AsyncMock())
        if mode in ("partial", "stale"):
            with pytest.raises(RuntimeError, match="composer input mismatch") as caught:
                await worker.generate(account, runtime.GenerateRequest(prompt=data))
            assert "synthetic text" not in str(caught.value)
        else:
            with pytest.raises(SendReached):
                await worker.generate(account, runtime.GenerateRequest(prompt=data))
        assert state["writes"] == 1, f"wrote {len(state['text'])} chars from {len(data)} input chars"

    asyncio.run(run())
