"""Small, comment-preserving updater for the local .env file (used to remember MT5 logins)."""
from __future__ import annotations

import re
import threading
from pathlib import Path

_lock = threading.Lock()
_KEY = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=")


def _quote(value: str) -> str:
    """Quote values containing spaces, '#' or quotes so python-dotenv reads them back verbatim."""
    if value == "" or re.fullmatch(r"[A-Za-z0-9_.:/\\@+\-]+", value):
        return value
    return "'" + value.replace("'", "\\'") + "'"


def update_env(path: Path | str, values: dict[str, object]) -> None:
    """Set ``KEY=value`` for each item, replacing existing lines in place and appending new keys.

    Other lines (comments, blank lines, unrelated keys) are kept exactly as they were.
    """
    path = Path(path)
    with _lock:
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        pending = {k: _quote(str(v)) for k, v in values.items()}
        out: list[str] = []
        for line in lines:
            m = _KEY.match(line)
            if m and m.group(1) in pending:
                key = m.group(1)
                out.append(f"{key}={pending.pop(key)}")
            else:
                out.append(line)
        out.extend(f"{k}={v}" for k, v in pending.items())
        path.write_text("\n".join(out) + "\n", encoding="utf-8")
