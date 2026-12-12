"""多账号 Google 登录：标签邮箱匹配 /u/N 时自动切换 authuser。"""

import asyncio
import re
from types import SimpleNamespace

from app.core import gemini_client as gc


PAGE = """<title>Google Gemini</title>
<script>window.WIZ_global_data = {{"oPEP7c":"{email}","SNlM0e":"{token}","cfb2h":"boq_test","TuX5cc":"en"}};</script>
"""


class _Http:
    def __init__(self, pages):
        self.pages = pages
        self.cookies = SimpleNamespace(clear=lambda: None)
        self.calls = []

    async def get(self, url, **kwargs):
        self.calls.append(url)
        email, token = self.pages.get(url, ("", ""))
        return SimpleNamespace(status_code=200, text=PAGE.format(email=email, token=token), url=url)


def test_label_email_switches_to_matching_authuser(monkeypatch):
    async def noop(*args, **kwargs):
        pass

    monkeypatch.setattr(gc, "apply_jitter", noop)

    client = gc.GeminiWebClient(psid="p", psidts="t")
    client._expected_email = "zlatkadonhoe@gmail.com"
    client._http = _Http({
        gc.GOOGLE_HOME_URL: ("", ""),
        "https://gemini.google.com/?hl=en": ("free@gmail.com", "FREE"),
        "https://gemini.google.com/app?hl=en": ("free@gmail.com", "FREE"),
        "https://gemini.google.com/u/1/app?hl=en": ("zlatkadonhoe@gmail.com", "ULTRA"),
    })
    client._cookie_jar = SimpleNamespace(update_from_response=lambda r: None)
    monkeypatch.setattr(client, "_ensure_session_current", noop)
    monkeypatch.setattr(client, "_get_cookies", lambda url: {})

    asyncio.run(client._obtain_session_token())

    assert client._auth_user == 1
    assert client._session_token == "ULTRA"
    assert client.email == "zlatkadonhoe@gmail.com"
    assert any("/u/1/app" in url for url in client._http.calls)


def test_no_matching_authuser_keeps_default_account(monkeypatch):
    async def noop(*args, **kwargs):
        pass

    monkeypatch.setattr(gc, "apply_jitter", noop)

    client = gc.GeminiWebClient(psid="p", psidts="t")
    client._expected_email = "zlatkadonhoe@gmail.com"
    client._http = _Http({
        gc.GOOGLE_HOME_URL: ("", ""),
        "https://gemini.google.com/?hl=en": ("free@gmail.com", "FREE"),
        "https://gemini.google.com/app?hl=en": ("free@gmail.com", "FREE"),
        "https://gemini.google.com/u/1/app?hl=en": ("free@gmail.com", "FREE"),
        "https://gemini.google.com/u/2/app?hl=en": ("free@gmail.com", "FREE"),
        "https://gemini.google.com/u/3/app?hl=en": ("free@gmail.com", "FREE"),
    })
    client._cookie_jar = SimpleNamespace(update_from_response=lambda r: None)
    monkeypatch.setattr(client, "_ensure_session_current", noop)
    monkeypatch.setattr(client, "_get_cookies", lambda url: {})

    asyncio.run(client._obtain_session_token())

    assert client._auth_user == 0
    assert client._session_token == "FREE"
    assert client.email == "free@gmail.com"


def test_strict_selected_identity_does_not_accept_another_google_account(monkeypatch):
    async def noop(*args, **kwargs):
        pass

    monkeypatch.setattr(gc, "apply_jitter", noop)

    client = gc.GeminiWebClient(psid="p", psidts="t")
    client._expected_email = "ultra@example.com"
    client._strict_auth_user = True
    client._auth_user = 2
    client._http = _Http({
        gc.GOOGLE_HOME_URL: ("", ""),
        "https://gemini.google.com/u/2/?hl=en": ("free@example.com", "FREE"),
        "https://gemini.google.com/u/2/app?hl=en": ("free@example.com", "FREE"),
        "https://gemini.google.com/u/1/app?hl=en": ("free@example.com", "FREE"),
        "https://gemini.google.com/u/3/app?hl=en": ("free@example.com", "FREE"),
    })
    client._cookie_jar = SimpleNamespace(update_from_response=lambda r: None)
    monkeypatch.setattr(client, "_ensure_session_current", noop)
    monkeypatch.setattr(client, "_get_cookies", lambda url: {})

    asyncio.run(client._obtain_session_token())

    assert client._auth_user == 0
    assert client._session_token == ""
    assert client.email == ""
    assert client._last_reload_error == "Gemini page identity did not match the selected account"
