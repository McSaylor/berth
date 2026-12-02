"""Kate session, Dolphin folder, and Chromium tabs for one window.

The process command line is never read. Dolphin's cwd is not the folder on
screen. The folder is the location tooltip in the accessibility tree.
Kate's session is the ``activeSession`` property on its application bus.
Chromium's session file supplies the http and https tabs of each window.

A check reads only the kinds of context the profile saved. A profile with no
folder does not open the accessibility bus.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from berth.atspi import DolphinView, dolphin_views
from berth.hypr import Window
from berth.profile import Profile, ProfileError, check_directory, check_session
from berth.tabs import chromium_session_dir, read_current_session, urls_for_windows

@dataclass(frozen=True)
class WindowContext:
    directory: str | None = None
    session: str | None = None
    urls: tuple[str, ...] | None = None
    chromium_tabs: tuple[str, ...] | None = None


@dataclass(frozen=True)
class ContextNeed:
    directories: bool = True
    sessions: bool = True
    urls: bool = True


def context_need(profile: Profile) -> ContextNeed:
    """Which live contexts a check or restore has to read."""
    windows = profile.windows
    if profile.kind == "desk":
        windows = tuple(window for slot in profile.workspaces for window in slot.windows)
    return ContextNeed(
        directories=any(window.directory for window in windows),
        sessions=any(window.session for window in windows),
        urls=any(window.urls for window in windows),
    )


def read_contexts(
    windows: list[Window],
    need: ContextNeed | None = None,
) -> dict[str, WindowContext]:
    """Map a window address to the context restore should reopen."""
    need = ContextNeed() if need is None else need
    dolphins = (
        [window for window in windows if _class_is(window, "dolphin") and window.pid > 0]
        if need.directories
        else []
    )
    kates = (
        [window for window in windows if _class_is(window, "kate") and window.pid > 0]
        if need.sessions
        else []
    )
    folders = _dolphin_folders({window.pid for window in dolphins}) if dolphins else {}
    found: dict[str, WindowContext] = {}
    for window in dolphins:
        directory = folders.get(window.pid)
        if directory:
            found[window.address] = WindowContext(directory=directory)
    for window in kates:
        session_name = _kate_session(window.pid)
        if session_name:
            found[window.address] = WindowContext(session=session_name)
    if need.urls:
        chromium = [window for window in windows if _class_is(window, "chromium")]
        if chromium:
            directory = chromium_session_dir()
            session = read_current_session(directory) if directory is not None else None
            if session is not None:
                for address, urls in urls_for_windows(chromium, session).items():
                    if urls:
                        found[address] = WindowContext(urls=urls)
    return found


def directory_is_openable(path: str) -> bool:
    try:
        checked = check_directory(path)
    except ProfileError:
        return False
    return Path(checked).is_dir()


def _class_is(window: Window, name: str) -> bool:
    key = window.class_name.casefold()
    return key == name or key == f"org.kde.{name}"


def _dolphin_folders(pids: set[int]) -> dict[int, str]:
    found: dict[int, str] = {}
    for pid, view in dolphin_views(pids).items():
        if pid not in pids:
            continue
        folder = _folder_from_view(view)
        if folder:
            found[pid] = folder
    return found


def _folder_from_view(view: DolphinView) -> str | None:
    """The folder Dolphin is showing, not the first tab in the bar."""
    pointed = _path_in_location_tip(view.location)
    if pointed:
        return pointed
    chosen = [item for item in view.tabs if item[0] == view.current] or list(view.tabs)
    for _name, description in chosen:
        folder = _open_directory(description)
        if folder:
            return folder
    return None


def _path_in_location_tip(text: str) -> str | None:
    match = re.search(r"<tt>(/[^<]+)</tt>", text)
    if match is None:
        return None
    return _open_directory(match.group(1))


def _open_directory(text: str) -> str | None:
    if not text:
        return None
    try:
        checked = check_directory(text)
    except ProfileError:
        return None
    if not Path(checked).is_dir():
        return None
    return checked


def _kate_session(pid: int) -> str | None:
    raw = _busctl_json(
        [
            "busctl",
            "--user",
            "--json=short",
            "get-property",
            f"org.kde.kate-{pid}",
            "/MainApplication",
            "org.kde.Kate.Application",
            "activeSession",
        ]
    )
    if not isinstance(raw, dict) or raw.get("type") != "s" or not isinstance(raw.get("data"), str):
        return None
    try:
        return check_session(raw["data"])
    except ProfileError:
        return None


def _busctl_json(argv: list[str]) -> object | None:
    result = subprocess.run(argv, check=False, capture_output=True, text=True, timeout=5)
    if result.returncode != 0 or not result.stdout.strip():
        return None
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
