"""Installed desktop entries. The running process argv is never read."""

from __future__ import annotations

import configparser
import os
import shlex
from dataclasses import dataclass
from pathlib import Path

_FIELD_CODES = frozenset("fFuUdDnNickvm")


@dataclass(frozen=True)
class DesktopApp:
    desktop_id: str
    argv: tuple[str, ...]
    startup_wm_class: str | None = None

    @property
    def command(self) -> str:
        return shlex.join(self.argv)


def application_dirs() -> list[Path]:
    """XDG application directories. Later entries override the same desktop id."""
    extra = os.environ.get("XDG_DATA_DIRS", "/usr/local/share:/usr/share")
    home = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    dirs = [Path(part) / "applications" for part in extra.split(":") if part]
    dirs.append(home / "applications")
    return dirs


def load_apps(dirs: list[Path] | None = None) -> dict[str, DesktopApp]:
    """Map a desktop id to the app. The id is the file name, such as ``foot.desktop``."""
    found: dict[str, DesktopApp] = {}
    for directory in dirs if dirs is not None else application_dirs():
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.desktop")):
            app = _read_desktop(path)
            if app is not None:
                found[app.desktop_id] = app
    return found


def match_class(class_name: str, apps: dict[str, DesktopApp]) -> DesktopApp | None:
    """Match a Hyprland class to one desktop entry, ignoring case.

    The file id wins over StartupWMClass. An ambiguous match matches nothing,
    so restore does not launch a guessed program.
    """
    if not class_name:
        return None
    key = class_name.casefold()
    by_id = [app for app in apps.values() if app.desktop_id.casefold() == f"{key}.desktop"]
    if len(by_id) == 1:
        return by_id[0]
    if len(by_id) > 1:
        return None
    by_class = [
        app for app in apps.values() if app.startup_wm_class and app.startup_wm_class.casefold() == key
    ]
    if len(by_class) == 1:
        return by_class[0]
    return None


def command_from_exec(exec_line: str) -> tuple[str, ...]:
    """Turn an Exec line into argv. Field codes are dropped. The line is trusted."""
    argv: list[str] = []
    for token in shlex.split(exec_line, posix=True):
        cleaned = _strip_field_codes(token)
        if cleaned:
            argv.append(cleaned)
    return tuple(argv)


def _strip_field_codes(token: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(token):
        if token[index] != "%" or index + 1 >= len(token):
            out.append(token[index])
            index += 1
            continue
        code = token[index + 1]
        if code == "%":
            out.append("%")
        elif code not in _FIELD_CODES:
            out.append("%")
            out.append(code)
        index += 2
    return "".join(out)


def _read_desktop(path: Path) -> DesktopApp | None:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        parser.read(path, encoding="utf-8")
    except (OSError, configparser.Error, UnicodeError):
        return None
    if not parser.has_section("Desktop Entry"):
        return None
    entry = parser["Desktop Entry"]
    if entry.get("Type", "Application") != "Application":
        return None
    if entry.get("Hidden", "false").lower() == "true":
        return None
    exec_line = entry.get("Exec", "").strip()
    if not exec_line:
        return None
    argv = command_from_exec(exec_line)
    if not argv:
        return None
    startup = entry.get("StartupWMClass", "").strip() or None
    return DesktopApp(desktop_id=path.name, argv=argv, startup_wm_class=startup)
