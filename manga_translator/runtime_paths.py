"""Runtime paths shared by the CLI, web server, and desktop application."""

from __future__ import annotations

import os
import sys


from typing import Optional

CONFIG_DIR_NAME = "config"
LOCALES_DIR_ENV = "MANGA_TRANSLATOR_LOCALES_DIR"


def get_application_dir() -> str:
    """Return the directory that owns user-editable application files."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))

    return os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def get_config_dir() -> str:
    """Return the external configuration directory.

    In packaged builds this is ``config`` next to the executable, never a
    directory below PyInstaller's ``_internal``/``sys._MEIPASS`` location.
    """
    return os.path.join(get_application_dir(), CONFIG_DIR_NAME)


def get_config_path(*parts: str) -> str:
    """Build an absolute path below the external configuration directory."""
    return os.path.join(get_config_dir(), *parts)


def get_locales_dir() -> Optional[str]:
    """Resolve the shared i18n JSON directory without importing any UI module."""
    env_dir = os.environ.get(LOCALES_DIR_ENV, "").strip()
    candidates = []
    if env_dir:
        candidates.append(os.path.abspath(env_dir))

    app_dir = get_application_dir()
    candidates.append(os.path.join(app_dir, "locales"))
    # Compatible fallback when desktop assets sit alongside the engine repo/bundle.
    candidates.append(os.path.join(app_dir, "desktop_qt_ui", "locales"))

    for candidate in candidates:
        if os.path.isdir(candidate):
            return os.path.abspath(candidate)
    return None
