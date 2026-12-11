import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest


def _read_api_key(cwd, key_file=None, api_key=None):
    # conftest sets API_KEY in this process; clear it to exercise a fresh deployment.
    env = {
        name: value for name, value in os.environ.items()
        if name.upper() not in {"API_KEY", "GEMINI2API_API_KEY_FILE"}
    }
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    if key_file is not None:
        env["GEMINI2API_API_KEY_FILE"] = str(key_file)
    if api_key is not None:
        env["API_KEY"] = api_key
    proc = subprocess.run(
        [sys.executable, "-c", "from app.config import settings; print(settings.api_key)"],
        cwd=cwd, env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_bootstrap_key_survives_recreation_without_dotenv(tmp_path):
    first = tmp_path / "first-container"
    second = tmp_path / "next-container"
    data = tmp_path / "data"
    for directory in (first, second, data):
        directory.mkdir()
    key_file = data / "bootstrap-api-key"

    generated = _read_api_key(first, key_file)
    assert re.fullmatch(r"sk-[a-zA-Z0-9]{32}", generated)
    assert key_file.read_text(encoding="utf-8").strip() == generated
    if os.name == "posix":
        assert stat.S_IMODE(key_file.stat().st_mode) == 0o600

    # A legacy Compose env_file can inject API_KEY even if its value is blank.
    assert _read_api_key(second, key_file, api_key="") == generated
    assert not (first / ".env").exists()
    assert not (second / ".env").exists()


@pytest.mark.parametrize("source", ["environment", "dotenv"])
def test_explicit_key_wins_without_overwriting_bootstrap_key(tmp_path, source):
    key_file = tmp_path / "bootstrap-api-key"
    key_file.write_text("sk-previously-generated\n", encoding="utf-8")
    dotenv = tmp_path / ".env"
    explicit_key = "sk-configured-explicitly"
    if source == "dotenv":
        dotenv.write_text(f"API_KEY={explicit_key}\n", encoding="utf-8")

    effective = _read_api_key(tmp_path, key_file, api_key=explicit_key if source == "environment" else None)

    assert effective == explicit_key
    assert key_file.read_text(encoding="utf-8") == "sk-previously-generated\n"
    if source == "dotenv":
        assert dotenv.read_text(encoding="utf-8") == f"API_KEY={explicit_key}\n"
    else:
        assert not dotenv.exists()


def test_without_bootstrap_path_preserves_legacy_dotenv_persistence(tmp_path):
    generated = _read_api_key(tmp_path)
    assert re.fullmatch(r"sk-[a-zA-Z0-9]{32}", generated)
    assert (tmp_path / ".env").read_text(encoding="utf-8") == f"API_KEY={generated}\n"
    assert _read_api_key(tmp_path) == generated
