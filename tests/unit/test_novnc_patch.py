"""The worker image patches Ubuntu's old noVNC path join."""
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "browser-worker" / "patch_novnc.py"


def test_patch_novnc_keeps_a_single_leading_slash_and_is_idempotent(tmp_path):
    ui = tmp_path / "ui.js"
    ui.write_text("url += '/' + path;\n", encoding="utf-8")

    subprocess.run([sys.executable, str(SCRIPT), str(ui)], check=True)
    first = ui.read_text(encoding="utf-8")
    assert "url += path.startsWith('/') ? path : '/' + path;" in first

    subprocess.run([sys.executable, str(SCRIPT), str(ui)], check=True)
    assert ui.read_text(encoding="utf-8") == first
