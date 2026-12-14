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
            if args and "activeElement" in args[0]:
                return {"rich": mode == "quill", "editable": True, "focused": True, "chars": 0, "embedded": False}
            return state["text"]

        editor = SimpleNamespace(
            count=AsyncMock(return_value=1),
            click=AsyncMock(),
            press=AsyncMock(),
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
        if mode == "quill":
            assert state["writes"] > 1 and state["text"] == data
        else:
            assert state["writes"] == 1, f"wrote {len(state['text'])} chars from {len(data)} input chars"

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["large_draft", "cannot_clear", "lost_focus", "disabled"])
def test_rich_draft_must_be_empty_and_focused_before_insert(runtime, mode):
    async def run():
        old_chars = 176805
        contents = ["X" * old_chars]
        keys, writes = [], []

        async def evaluate(script, **kwargs):
            if "activeElement" in script:
                return {
                    "rich": True,
                    "editable": mode != "disabled",
                    "focused": mode != "lost_focus",
                    "chars": len(contents[0]),
                    "embedded": False,
                }
            return contents[0]

        async def press(key, **kw):
            keys.append(key)
            if key == "Backspace" and mode != "cannot_clear":
                contents[0] = ""

        async def insert(text):
            assert not contents[0]
            writes.append(text)
            contents[0] += text

        page = SimpleNamespace(keyboard=SimpleNamespace(insert_text=insert))
        editor = SimpleNamespace(
            click=AsyncMock(),
            evaluate=evaluate,
            press=press,
            focus=AsyncMock(),
            fill=AsyncMock(side_effect=AssertionError("must not use fill on a rich draft")),
        )
        if mode == "large_draft":
            await runtime.worker._fill_composer(page, editor, "hi")
            assert keys == ["ControlOrMeta+a", "Backspace"] and writes == ["hi"]
        else:
            with pytest.raises(RuntimeError, match="composer"):
                await runtime.worker._fill_composer(page, editor, "hi")
            assert not writes
            if mode != "cannot_clear":
                assert not keys

    asyncio.run(run())


def test_restored_rich_draft_is_gone_before_picker_and_not_sent(runtime, tmp_path, monkeypatch):
    async def run():
        draft = [174753]
        steps = []

        async def read(script, **kw):
            assert "activeElement" in script
            return {"rich": True, "editable": True, "focused": True, "chars": draft[0], "embedded": False}

        async def key(name, **kw):
            steps.append(name)
            if name == "Backspace":
                draft[0] = 0

        async def picker(*args):
            assert draft == [0], "stale draft was still present while selecting a model"
            steps.append("picker")
            raise runtime.PickerUnavailable("4 Hydrogen")

        editor = SimpleNamespace(evaluate=read, click=AsyncMock(), count=AsyncMock(return_value=1), press=key)
        page = SimpleNamespace(
            locator=lambda _: SimpleNamespace(last=editor),
            is_closed=lambda: False,
            keyboard=SimpleNamespace(insert_text=AsyncMock()),
        )
        account = runtime.AccountBrowser(
            "synthetic", tmp_path, expected_email="test@example.invalid", identity_verified=True, page=page
        )
        worker = runtime.BrowserWorker()
        worker._prepare_conversation = AsyncMock()
        worker._select_thinking_level = picker
        with pytest.raises(runtime.PickerUnavailable):
            await worker.generate(account, runtime.GenerateRequest(prompt="hi", model="gemini-4-hydrogen"))
        assert steps == ["ControlOrMeta+a", "Backspace", "picker"]
        page.keyboard.insert_text.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("payload", ["界🪴" * 100000, "row\n" * 2200, "a" * 8191 + "\r\n" + "b" * 9000, "x\r\n" * 2500])
def test_editor_blocks_are_bounded_and_lossless(runtime, payload):
    pieces = list(runtime._editor_blocks(payload))
    assert "".join(pieces) == payload
    assert all(0 < len(p) <= 8192 and p.count("\n") <= 96 for p in pieces)
    assert all(not (a.endswith("\r") and b.startswith("\n")) for a, b in zip(pieces, pieces[1:]))


@pytest.mark.parametrize("fail_at", ["focus", "disabled", "embedded", "timeout", "truncated", None])
def test_long_editor_drains_input_before_next_block_and_never_replays(runtime, monkeypatch, fail_at):
    async def run():
        payload = ("Unit test inventory line with a measured multi-line payload.\n" * 4000)[:176909]
        blocks = []

        async def insert(text):
            assert len(text) <= 8192 and text.count("\n") <= 96
            blocks.append(text)
            if fail_at == "timeout":
                raise TimeoutError()

        async def state(script, **kw):
            if "activeElement" not in script:
                return "".join(blocks)[:-1] if fail_at == "truncated" else "".join(blocks)
            return {
                "rich": True,
                "focused": not blocks or fail_at != "focus",
                "editable": not blocks or fail_at != "disabled",
                "chars": sum(map(len, blocks)),
                "embedded": bool(blocks) and fail_at == "embedded",
            }

        page = SimpleNamespace(keyboard=SimpleNamespace(insert_text=insert))
        editor = SimpleNamespace(click=AsyncMock(), press=AsyncMock(), evaluate=state)
        monkeypatch.setattr(runtime.asyncio, "sleep", AsyncMock())
        if fail_at:
            with pytest.raises(TimeoutError if fail_at == "timeout" else RuntimeError):
                await runtime.worker._fill_composer(page, editor, payload)
            if fail_at != "truncated":
                assert len(blocks) == 1
        else:
            await runtime.worker._fill_composer(page, editor, payload)
        assert payload.startswith("".join(blocks))
        if not fail_at or fail_at == "truncated":
            assert "".join(blocks) == payload

    asyncio.run(run())


def test_medium_multiline_turn_uses_one_editor_transaction(runtime, monkeypatch):
    async def run():
        prompt = ("Inventory record: synthetic sample; app=one; batch=3; zone=4.\n" * 400)[:17939]
        raw = []

        async def insert(text):
            # A rich editor can move the caret backwards when a previous
            # fragment ended in a paragraph break. Equal length is not proof.
            raw.insert(0, text)

        async def read(script, **kw):
            if "activeElement" in script:
                return {"focused": True, "editable": True, "rich": True, "chars": 0, "embedded": False}
            return "".join(raw)

        page = SimpleNamespace(keyboard=SimpleNamespace(insert_text=insert))
        editor = SimpleNamespace(click=AsyncMock(), evaluate=read)
        monkeypatch.setattr(runtime.asyncio, "sleep", AsyncMock())
        await runtime.worker._fill_composer(page, editor, prompt)
        assert raw == [prompt]

    asyncio.run(run())
