"""管理面板登录会话的空闲过期时间。"""

from pathlib import Path


_AUTH = Path(__file__).resolve().parents[2] / "static" / "app" / "auth.js"


def test_panel_session_timeout_is_24_hours():
    source = _AUTH.read_text(encoding="utf-8")

    assert "const SESSION_TIMEOUT = 24 * 60 * 60 * 1000;" in source
    assert "clearToken()" in source
    assert "/login.html" in source
