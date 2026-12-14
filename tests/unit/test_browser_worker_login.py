"""Browser-worker interactive login slot (headful Chromium + noVNC plumbing)."""
import asyncio
import base64
import importlib.util
import sys
from pathlib import Path
from urllib.parse import quote

import pytest


ROOT = Path(__file__).resolve().parents[2]


def _load_worker_module():
    spec = importlib.util.spec_from_file_location(
        "gemini2api_browser_worker_test", ROOT / "browser-worker" / "worker.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class _Proc:
    def __init__(self):
        self.returncode = None
        self.terminated = False
        self.killed = False

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = -9

    async def wait(self):
        self.returncode = 0 if self.returncode is None else self.returncode
        return self.returncode


class _Page:
    url = "https://gemini.google.com/app"

    def __init__(self, email="login@example.test"):
        self.email = email

    def is_closed(self):
        return False

    async def goto(self, url, **kwargs):
        self.url = url

    async def bring_to_front(self):
        return None

    async def evaluate(self, script):
        return self.email


class _Context:
    def __init__(self, page):
        self.pages = [page]
        self.closed = False

    def on(self, event, callback):
        return None

    async def add_init_script(self, script):
        return None

    async def new_page(self):
        return self.pages[0]

    async def cookies(self):
        return [
            {"name": "__Secure-1PSID", "value": "PSID", "domain": ".google.com",
             "path": "/", "expires": -1, "secure": True, "httpOnly": True},
            {"name": "OSID", "value": "OSID", "domain": "gemini.google.com",
             "path": "/", "expires": -1, "secure": True, "httpOnly": True},
        ]

    async def close(self):
        self.closed = True


class _Chromium:
    def __init__(self):
        self.context = None

    async def launch_persistent_context(self, path, **kwargs):
        assert kwargs["headless"] is False
        assert kwargs["env"]["DISPLAY"].startswith(":")
        self.context = _Context(_Page())
        return self.context


class _Playwright:
    def __init__(self):
        self.chromium = _Chromium()


@pytest.fixture
def worker_module(monkeypatch, tmp_path):
    module = _load_worker_module()
    monkeypatch.setattr(module, "DATA_DIR", tmp_path / "browser_states")
    module.DATA_DIR.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(module, "LOGIN_TIMEOUT", 900)
    module.worker._pw = _Playwright()
    procs = []

    async def fake_subprocess(*args, **kwargs):
        proc = _Proc()
        procs.append(proc)
        return proc

    async def no_wait(port, proc, timeout=8.0):
        return None

    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", fake_subprocess)
    monkeypatch.setattr(module.BrowserWorker, "_wait_for_port", no_wait)
    return module, procs


def test_create_and_complete_login_session(worker_module):
    module, procs = worker_module
    request = module.LoginSessionRequest(
        account_id="account-7", proxy="127.0.0.1:8080",
    )
    created = asyncio.run(module.worker.create_login_session(request))
    assert created["account_id"] == "account-7"
    assert created["state"] == "awaiting_login"
    profile = module.worker._profile_dir("account-7")
    assert profile.is_dir()
    assert len(procs) == 2  # Xvfb + x11vnc

    completed = asyncio.run(module.worker.complete_login_session(created["session_id"]))
    assert completed["email"] == "login@example.test"
    assert completed["auth_user"] == 0
    assert any(c["name"] == "__Secure-1PSID" for c in completed["cookies"])
    assert module.worker.get_login_session(created["session_id"]) is None
    assert profile.is_dir(), "the profile must survive for later generation"
    assert all(proc.terminated for proc in procs)
    assert module.worker._pw.chromium.context.closed is True


def test_cancel_deletes_the_unused_profile(worker_module):
    module, _ = worker_module
    request = module.LoginSessionRequest(account_id="account-8")
    created = asyncio.run(module.worker.create_login_session(request))
    profile = module.worker._profile_dir("account-8")
    assert profile.is_dir()

    cancelled = asyncio.run(module.worker.cancel_login_session(created["session_id"]))
    assert cancelled is True
    assert not profile.exists()
    assert module.worker.get_login_session(created["session_id"]) is None


def test_conversation_cid_extraction(worker_module):
    module, _ = worker_module
    worker_cls = module.BrowserWorker
    assert worker_cls._conversation_cid("c_browser_4ec55b38c2a38559") == "4ec55b38c2a38559"
    assert worker_cls._conversation_cid("4ec55b38c2a38559") == "4ec55b38c2a38559"
    assert worker_cls._conversation_cid(
        '["c_browser_4ec55b38c2a38559", null, null]'
    ) == "4ec55b38c2a38559"
    assert worker_cls._conversation_cid("pg-user-session-123456") == ""
    # Gemini also ships ids with a ``c_`` prefix and nested browser markers.
    assert worker_cls._conversation_cid("c_browser_c_abc123def456") == "c_abc123def456"
    assert worker_cls._conversation_cid("c_abc123def456") == "c_abc123def456"
    assert worker_cls._conversation_cid(
        "https://gemini.google.com/u/2/app/4ec55b38c2a38559?hl=en"
    ) == "4ec55b38c2a38559"
    assert worker_cls._conversation_cid("short") == ""


def test_conversation_cache_is_bounded_and_reuses_the_exact_url(worker_module):
    module, _ = worker_module
    account = module.AccountBrowser(account_id="account-9", profile_dir=Path("/tmp/x"))
    limit = module.MAX_CONVERSATION_CACHE
    for index in range(limit + 5):
        cid = f"{index:016x}"
        module.BrowserWorker._remember_conversation(
            account, f"c_browser_{cid}", cid,
            f"https://gemini.google.com/app/{cid}?hl=en",
        )
    assert len(account.conversation_urls) <= limit
    newest = f"{limit + 4:016x}"
    assert account.conversation_urls[newest].endswith(f"/app/{newest}?hl=en")
    assert account.conversation_urls[f"c_browser_{newest}"].endswith(f"/app/{newest}?hl=en")


def test_capture_must_contain_the_actual_prompt(worker_module):
    module, _ = worker_module
    captured = module.CapturedRequest(
        sequence=1, created_at=0.0, url="", method="POST", headers={}, body="",
    )
    prompt = "记住数字 8642"
    payload = base64.b64encode(b"\x08\x01\x12\x08" + prompt.encode("utf-8")).decode()
    captured.body = f"count=1&ofs=0&req0___data__={quote(payload, safe='')}"
    assert module.BrowserWorker._capture_matches_prompt(captured, prompt) is True
    # A history/poll request without this prompt must not be mistaken for a send.
    history = base64.b64encode(b"\x08\x01history-only").decode()
    captured.body = f"count=0&ofs=0&req0___data__={quote(history, safe='')}"
    assert module.BrowserWorker._capture_matches_prompt(captured, prompt) is False
    captured.body = "count=0"
    assert module.BrowserWorker._capture_matches_prompt(captured, prompt) is False


def test_model_display_names_map_to_the_gemini_picker(worker_module):
    module, _ = worker_module
    display = module.BrowserWorker._model_display
    assert display("gemini-4-carbon") == "4 Carbon"
    assert display("gemini-4-neon") == "4 Neon"
    assert display("gemini-4-hydrogen") == "4 Hydrogen"
    assert display("gemini-auto") == "Auto"
    assert display("carbon") == "4 Carbon"


def test_totp_code_matches_rfc6238_and_2fa_vip_algorithm(worker_module):
    module, _ = worker_module
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # base32 of b"12345678901234567890"
    assert module.totp_code(secret, at=59) == "287082"
    assert module.totp_code(secret, at=1111111109) == "081804"
    # Spaces / lowercase / padding are accepted because users paste secrets
    # straight out of the authenticator setup page.
    assert module.totp_code("gezd gnbv gy3t qojq gezd gnbv gy3t qojq====", at=59) == "287082"
    assert module.totp_code(
        f"otpauth://totp/Google:user@example.test?secret={secret}&issuer=Google", at=59
    ) == "287082"
    with pytest.raises(ValueError, match="base32 secret"):
        module.totp_code("589382")
    with pytest.raises(ValueError):
        module.totp_code("not-base32!")


def test_google_captcha_and_error_markers_are_detected(worker_module):
    module, _ = worker_module
    captcha = (
        "Sign in\nEmail or phone\nType the text you hear or see\n"
        "Please enter the characters you see in the image above"
    )
    assert module.BrowserWorker._google_captcha(captcha) is True
    assert module.BrowserWorker._google_captcha("Just a normal sign-in page") is False
    assert module.BrowserWorker._google_login_error(
        "Couldn’t find your Google Account"
    ) == "Couldn't find your Google Account"
    assert module.BrowserWorker._google_login_error(
        "Couldn’t find this account\nIf you've signed in to YouTube..."
    ) == "Couldn't find this account"
    assert module.BrowserWorker._google_login_error("Wrong password") == "Wrong password"
    assert module.BrowserWorker._google_login_error("nothing here") == ""


def test_degraded_gemini_page_markers_are_detected(worker_module):
    module, _ = worker_module

    class _NoticePage:
        def __init__(self, notice):
            self.notice = notice

        async def evaluate(self, script):
            return self.notice

    # The DOM filter and actual English/Chinese markers are exercised in
    # test_worker_connection_ui.py. Only a classification crosses the boundary.
    check = module.BrowserWorker._page_has_generation_error
    assert asyncio.run(check(_NoticePage("connection"))) is True
    assert asyncio.run(check(_NoticePage("generation"))) is True
    assert asyncio.run(check(_NoticePage("clear"))) is False


def test_credential_login_session_does_not_expose_secrets_in_snapshot(worker_module):
    module, _ = worker_module
    request = module.LoginSessionRequest(
        account_id="account-10", email="user@example.test",
        password="super-secret", totp_secret="JBSWY3DPEHPK3PXP",
    )

    async def scenario():
        created = await module.worker.create_login_session(request)
        assert "super-secret" not in repr(created)
        assert "JBSWY3DPEHPK3PXP" not in repr(created)
        session = module.worker.get_login_session(created["session_id"])
        assert session.password == "super-secret"
        assert session.totp_secret == "JBSWY3DPEHPK3PXP"
        await module.worker.cancel_login_session(created["session_id"])

    asyncio.run(scenario())


def test_generate_request_accepts_tool_sized_prompts(worker_module):
    from app.core.browser_worker_client import MAX_WORKER_PROMPT_CHARS
    from pydantic import ValidationError

    module, _ = worker_module
    prompt = "x" * MAX_WORKER_PROMPT_CHARS
    assert module.GenerateRequest(prompt=prompt).prompt == prompt
    with pytest.raises(ValidationError):
        module.GenerateRequest(prompt=prompt + "!")


@pytest.mark.parametrize("endpoint", ["generate", "generate_stream"])
def test_worker_validation_does_not_return_the_input(worker_module, endpoint, monkeypatch):
    from fastapi.testclient import TestClient

    module, _ = worker_module
    monkeypatch.setattr(module, "WORKER_KEY", "")
    client = TestClient(module.app)
    result = client.post(f"/accounts/synthetic/{endpoint}", json={"prompt": "PRIVATE-INPUT" * 20000})
    assert result.status_code == 422
    assert "PRIVATE-INPUT" not in result.text and len(result.content) < 500
    assert result.json()["detail"][0] == {
        "type": "string_too_long", "loc": ["body", "prompt"], "ctx": {"max_length": 200000},
    }


class _FakeItem:
    def __init__(self, text):
        self.text = text
        self.clicked = False

    async def get_attribute(self, name, **kwargs):
        return None

    async def is_disabled(self, **kwargs):
        return False

    async def count(self):
        return 1

    async def inner_text(self):
        return self.text

    async def click(self, timeout=0):
        self.clicked = True


class _FakeItems:
    def __init__(self, items):
        self.items = items

    @property
    def last(self):
        return self.items[-1] if self.items else self

    def filter(self, **kwargs):
        return _FakeItems([item for item in self.items if kwargs['has_text'].search(item.text)])

    async def count(self):
        return len(self.items)

    def nth(self, index):
        return self.items[index]


class _FakeMenuPage:
    def __init__(self, items):
        self.items = items

    def locator(self, selector):
        return _FakeItems(self.items)

    def filter(self, **kwargs):
        return _FakeItems([])

    def get_by_role(self, role, name=None):
        return _FakeItems([])


def test_click_menu_item_matches_text_without_an_accessible_name(worker_module):
    module, _ = worker_module
    items = [_FakeItem("4 Hydrogen"), _FakeItem("4 Neon"), _FakeItem("4 Carbon")]
    page = _FakeMenuPage(items)
    assert asyncio.run(module.BrowserWorker._click_menu_item(page, "4 Carbon")) is True
    assert items[2].clicked is True
    assert items[0].clicked is False
    assert asyncio.run(module.BrowserWorker._click_menu_item(page, "Low")) is False


def test_thinking_level_name_matches_the_upstream_constants():
    from app.core.account_pool import _thinking_level_name
    from app.core.gemini_client import (
        THINKING_LEVEL_HIGH, THINKING_LEVEL_LOW, THINKING_LEVEL_MEDIUM,
    )

    assert _thinking_level_name(THINKING_LEVEL_HIGH) == "high"
    assert _thinking_level_name(THINKING_LEVEL_MEDIUM) == "medium"
    assert _thinking_level_name(THINKING_LEVEL_LOW) == "low"
    assert _thinking_level_name("high") == "high"
