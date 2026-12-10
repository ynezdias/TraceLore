"""Load settings from a .env file, so keys never have to be typed into a shell.

Looked for in the current directory and its parents, then at the repository root. Variables
already set in the environment win. Values are never printed or logged.
TRACELORE_DOTENV=off turns this off (the test suite does, so a developer's keys stay out).
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import find_dotenv, load_dotenv

REPO_ROOT_ENV = Path(__file__).resolve().parents[2] / ".env"


def load_env() -> list[Path]:
    """Load .env files (without overriding); returns the files that were read."""
    if os.environ.get("TRACELORE_DOTENV", "").lower() in ("off", "0", "false", "no"):
        return []
    found: list[Path] = []
    near = find_dotenv(usecwd=True)
    for path in (Path(near) if near else None, REPO_ROOT_ENV):
        if path and path.is_file() and path.resolve() not in found:
            load_dotenv(path, override=False)
            found.append(path.resolve())
    return found
