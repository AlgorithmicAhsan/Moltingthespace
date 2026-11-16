"""Load settings from a local `.env` file (git-ignored) into os.environ.

No extra dependency: KEY=VALUE lines, `#` comments, optional quotes. Variables already set in the
real environment win, so a key set with hidden input in the shell is never overwritten by the file.

    from mas.env import load_env; load_env()
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def load_env(path: str | Path | None = None) -> dict[str, str]:
    """Returns the keys it set (values are never printed or logged)."""
    p = Path(path) if path else ROOT / '.env'
    loaded: dict[str, str] = {}
    if not p.is_file():
        return loaded
    for line in p.read_text(encoding='utf-8-sig').splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key, value = key.strip().removeprefix('export ').strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value
            loaded[key] = value
    return loaded


def pilots_from_env() -> list[str]:
    """PILOT_1_USERNAME, PILOT_2_USERNAME, ... (placeholders like YOUR_FIRST_PILOT are ignored)."""
    out = []
    for i in range(1, 10):
        name = os.environ.get(f'PILOT_{i}_USERNAME', '').strip()
        if name and not name.upper().startswith('YOUR_'):
            out.append(name)
    return out
