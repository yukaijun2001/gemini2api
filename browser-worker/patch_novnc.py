"""Fix the old Debian noVNC build's path join.

Ubuntu noble ships a 2021-era noVNC whose ui.js builds the WebSocket URL as
``ws://host:port/ + path``. Our path is absolute (``/admin/.../ws``), so that
produces ``//admin/...`` and the WebSocket route is never matched. Newer noVNC
resolves the path with ``new URL(path, location.href)`` and handles absolute
paths correctly. Patch the old expression so both forms work.
"""
from pathlib import Path
import sys


UI_JS = Path(sys.argv[1] if len(sys.argv) > 1 else "/usr/share/novnc/app/ui.js")
OLD = "url += '/' + path;"
NEW = "url += path.startsWith('/') ? path : '/' + path;"


def main() -> None:
    text = UI_JS.read_text(encoding="utf-8")
    if NEW in text:
        print("noVNC path join already patched")
        return
    if OLD not in text:
        raise SystemExit(
            "noVNC ui.js layout changed; refusing to build a viewer with a broken WebSocket path"
        )
    UI_JS.write_text(text.replace(OLD, NEW, 1), encoding="utf-8")
    print("patched noVNC path join")


if __name__ == "__main__":
    main()
