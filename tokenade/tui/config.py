"""TUI configuration — all paths under ~/.tokenade/."""

import os
from pathlib import Path

from tokenade.core.utils.paths import tokenade_dir

TOKENADE_DIR = tokenade_dir()
SESSIONS_DIR = Path(os.environ.get("TOKENADE_SESSIONS_DIR", TOKENADE_DIR / "sessions"))
REQUESTS_DIR = Path(os.environ.get("TOKENADE_REQUESTS_DIR", TOKENADE_DIR / "requests"))
VAULT_DIR = Path(os.environ.get("TOKENADE_VAULT_DIR", TOKENADE_DIR / "vault"))
PLUGINS_DIR = Path(os.environ.get("TOKENADE_PLUGINS_DIR", TOKENADE_DIR / "plugins"))
CONFIG_FILE = TOKENADE_DIR / "config.yaml"

APP_TITLE = "Tokenade"
APP_SUBTITLE = "Session Portability Tool"
MAX_SESSIONS_DISPLAY = 100
MAX_PLUGINS_DISPLAY = 100


def ensure_dirs() -> None:
    """Create TUI data directories on demand."""
    for directory in (SESSIONS_DIR, REQUESTS_DIR, VAULT_DIR, PLUGINS_DIR):
        directory.mkdir(parents=True, exist_ok=True)
