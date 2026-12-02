"""Chromium tabs for one window.

The list comes from Chromium's own session file under ~/.config/chromium.
The running process argv is never read, and a path from that argv is never
opened. Pixel bounds in the session are ignored. Each Hyprland window is
paired with the session window whose selected tab title is the same.

The http and https tabs of each window are what a profile stores. The
session-storage id is not.
"""

from __future__ import annotations

import os
import re
import stat
import struct
from dataclasses import dataclass
from pathlib import Path
from berth.hypr import Window
from berth.profile import ProfileError, check_chromium_tab, check_url

_MAX_SESSION_BYTES = 8_000_000
_MAX_URLS = 64
_MARKER = 255
_SUFFIX = " - Chromium"


@dataclass(frozen=True)
class BrowserWindow:
    window_id: int
    title: str
    urls: tuple[str, ...]
    storage_ids: tuple[str, ...] = ()


def chromium_session_dir(home: Path | None = None) -> Path | None:
    """The Default profile's Sessions directory, with no symlink along the way."""
    return _owned(home, (".config", "chromium", "Default", "Sessions"), directory=True)


def _owned(home: Path | None, parts: tuple[str, ...], *, directory: bool) -> Path | None:
    current = home if home is not None else Path.home()
    try:
        info = current.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return None
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid():
            return None
        last = index == len(parts) - 1
        if directory or not last:
            if not stat.S_ISDIR(info.st_mode):
                return None
        elif not stat.S_ISREG(info.st_mode):
            return None
    return current


def read_current_session(directory: Path) -> bytes | None:
    """The newest Session_* file whose initial state was fully written."""
    found: list[tuple[int, str]] = []
    try:
        names = [path.name for path in directory.iterdir()]
    except OSError:
        return None
    for name in names:
        stamp = _stamp(name)
        if stamp is not None:
            found.append((stamp, name))
    for _, name in sorted(found, reverse=True):
        data = _read_regular(directory / name)
        if data is not None and _has_marker(data):
            return data
    return None


def parse_session(data: bytes) -> tuple[BrowserWindow, ...] | None:
    """Normal browser windows in the session. None means the file is not usable."""
    records = _records(data)
    if records is None:
        return None
    tabs: dict[int, _Tab] = {}
    windows: dict[int, _SessionWindow] = {}
    for command, payload in records:
        if command == _MARKER:
            continue
        _apply(command, payload, tabs, windows)
    built: list[BrowserWindow] = []
    for window_id, window in windows.items():
        if window.closed or window.kind not in (None, 0):
            continue
        members: list[tuple[int, int, str, str]] = []
        for tab_id, tab in tabs.items():
            if tab.closed or tab.window != window_id:
                continue
            current = _current(tab)
            if current is None:
                continue
            url, title = current
            members.append((tab.index if tab.index is not None else 10**9, tab_id, url, title))
        if not members:
            continue
        members.sort()
        chosen = next((item for item in members if item[0] == window.selected), members[0])
        urls: list[str] = []
        for _, _, url, _ in members:
            accepted = _accept(url)
            if accepted is not None:
                urls.append(accepted)
        title = chosen[3] or _bare_url(chosen[2])
        if not urls or len(urls) > _MAX_URLS or not title:
            continue
        storage_ids = _storage_ids(members, tabs)
        built.append(
            BrowserWindow(window_id=window_id, title=title, urls=tuple(urls), storage_ids=storage_ids)
        )
    return tuple(built)


def _storage_ids(members: list[tuple[int, int, str, str]], tabs: dict[int, _Tab]) -> tuple[str, ...]:
    found: list[str] = []
    seen: set[str] = set()
    for _, tab_id, _, _ in members:
        storage_id = tabs[tab_id].storage_id
        if not storage_id or storage_id in seen:
            continue
        seen.add(storage_id)
        found.append(storage_id)
    return tuple(found)


def chromium_windows_for(windows: list[Window], session: bytes) -> dict[str, BrowserWindow]:
    """Pair each Hyprland window with one session window by the selected tab title.

    The paired window carries the session-storage id of each open tab. That set
    is what save records. The window session id is only how tabs are grouped
    inside this file.
    """
    parsed = parse_session(session)
    if not parsed:
        return {}
    by_title: dict[str, list[BrowserWindow]] = {}
    for item in parsed:
        by_title.setdefault(_hypr_title(item.title), []).append(item)
    unique = {title: items[0] for title, items in by_title.items() if len(items) == 1}
    claims: dict[str, list[str]] = {}
    for window in windows:
        title = _hypr_title(window.title)
        if title not in unique:
            continue
        claims.setdefault(title, []).append(window.address)
    found: dict[str, BrowserWindow] = {}
    for title, addresses in claims.items():
        if len(addresses) == 1:
            found[addresses[0]] = unique[title]
    # The selected tab title in the session file can lag the live window.
    # One leftover on each side is that window. Two leftovers are not a guess.
    used = {item.window_id for item in found.values()}
    rest_windows = [window for window in windows if window.address not in found]
    rest_items = [item for item in parsed if item.window_id not in used]
    if len(rest_windows) == 1 and len(rest_items) == 1:
        found[rest_windows[0].address] = rest_items[0]
    return found


def urls_for_windows(windows: list[Window], session: bytes) -> dict[str, tuple[str, ...]]:
    """Pair each Hyprland window with one session window by the selected tab title."""
    return {address: item.urls for address, item in chromium_windows_for(windows, session).items()}


def _bare_url(url: str) -> str:
    parts = url.split("://", 1)
    return parts[1] if len(parts) == 2 else url


def _hypr_title(title: str) -> str:
    """Title used to pair a Hyprland window with a session window.

    Both sides drop the `` - Chromium`` suffix and one leading ``(digits) ``
    count. YouTube and X put that count in the document title, and the
    session file keeps it after Hyprland's title has moved on to a new count.
    """
    if title.endswith(_SUFFIX):
        title = title[: -len(_SUFFIX)]
    return re.sub(r"^\(\d+\) ", "", title)


def _accept(url: str) -> str | None:
    try:
        return check_url(url)
    except ProfileError:
        return None


def _stamp(name: str) -> int | None:
    if not name.startswith("Session_"):
        return None
    rest = name[len("Session_") :]
    if not rest.isdigit():
        return None
    return int(rest)


def _read_regular(path: Path) -> bytes | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_size > _MAX_SESSION_BYTES:
            return None
        return os.read(fd, info.st_size)
    finally:
        os.close(fd)


def _has_marker(data: bytes) -> bool:
    records = _records(data)
    return records is not None and any(command == _MARKER for command, _ in records)


def _records(data: bytes) -> list[tuple[int, bytes]] | None:
    if len(data) < 8 or data[:4] != b"SNSS":
        return None
    version = struct.unpack_from("<i", data, 4)[0]
    if version != 3:
        return None
    records: list[tuple[int, bytes]] = []
    offset = 8
    while offset + 2 <= len(data):
        size = struct.unpack_from("<H", data, offset)[0]
        offset += 2
        if size < 1 or offset + size > len(data):
            break
        records.append((data[offset], data[offset + 1 : offset + size]))
        offset += size
    if not any(command == _MARKER for command, _ in records):
        return None
    return records


@dataclass
class _Tab:
    window: int | None = None
    index: int | None = None
    navs: dict[int, tuple[str, str]] | None = None
    selected: int | None = None
    storage_id: str | None = None
    closed: bool = False

    def entries(self) -> dict[int, tuple[str, str]]:
        if self.navs is None:
            self.navs = {}
        return self.navs


@dataclass
class _SessionWindow:
    selected: int = 0
    closed: bool = False
    kind: int | None = None


def _tab(tabs: dict[int, _Tab], tab_id: int) -> _Tab:
    return tabs.setdefault(tab_id, _Tab())


def _window(windows: dict[int, _SessionWindow], window_id: int) -> _SessionWindow:
    return windows.setdefault(window_id, _SessionWindow())


def _apply(
    command: int,
    payload: bytes,
    tabs: dict[int, _Tab],
    windows: dict[int, _SessionWindow],
) -> None:
    if command == 0 and len(payload) >= 8:
        window_id, tab_id = struct.unpack_from("<ii", payload, 0)
        tab = _tab(tabs, tab_id)
        tab.window = window_id
        tab.closed = False
        _window(windows, window_id)
    elif command == 2 and len(payload) >= 8:
        tab_id, index = struct.unpack_from("<ii", payload, 0)
        _tab(tabs, tab_id).index = index
    elif command == 6:
        parsed = _navigation(payload)
        if parsed is not None:
            tab_id, index, url, title = parsed
            _tab(tabs, tab_id).entries()[index] = (url, title)
    elif command == 19:
        parsed = _storage(payload)
        if parsed is not None:
            tab_id, storage_id = parsed
            _tab(tabs, tab_id).storage_id = storage_id
    elif command == 7 and len(payload) >= 8:
        tab_id, index = struct.unpack_from("<ii", payload, 0)
        _tab(tabs, tab_id).selected = index
    elif command == 8 and len(payload) >= 8:
        window_id, index = struct.unpack_from("<ii", payload, 0)
        _window(windows, window_id).selected = index
    elif command == 9 and len(payload) >= 8:
        window_id, kind = struct.unpack_from("<ii", payload, 0)
        _window(windows, window_id).kind = kind
    elif command == 16 and len(payload) >= 4:
        tab_id = struct.unpack_from("<i", payload, 0)[0]
        if tab_id in tabs:
            tabs[tab_id].closed = True
    elif command == 17 and len(payload) >= 4:
        window_id = struct.unpack_from("<i", payload, 0)[0]
        _window(windows, window_id).closed = True
    elif command == 5 and len(payload) >= 8:
        tab_id, index = struct.unpack_from("<ii", payload, 0)
        tab = tabs.get(tab_id)
        if tab is not None:
            for key in list(tab.entries()):
                if key >= index:
                    del tab.entries()[key]
    elif command == 24 and len(payload) >= 12:
        tab_id, index, count = struct.unpack_from("<iii", payload, 0)
        tab = tabs.get(tab_id)
        if tab is None or count <= 0:
            return
        entries = tab.entries()
        for key in list(entries):
            if index <= key < index + count:
                del entries[key]
            elif key >= index + count:
                entries[key - count] = entries.pop(key)
        if tab.selected is not None:
            if index <= tab.selected < index + count:
                tab.selected = index - 1
            elif tab.selected >= index + count:
                tab.selected -= count


def _storage(payload: bytes) -> tuple[int, str] | None:
    """Tab id and session-storage id from command 19. The pickle header is four bytes."""
    if len(payload) < 8:
        return None
    tab_id = struct.unpack_from("<i", payload, 4)[0]
    text, _ = _string(payload, 8, 4)
    if text is None:
        return None
    try:
        return tab_id, check_chromium_tab(text)
    except ProfileError:
        return None


def _navigation(payload: bytes) -> tuple[int, int, str, str] | None:
    """URL and title from an UpdateTabNavigation pickle. Bounds in the pickle are not read."""
    if len(payload) < 16:
        return None
    origin = 4
    tab_id, index = struct.unpack_from("<ii", payload, origin)
    url, cursor = _string(payload, 12, origin)
    title, _ = _string16(payload, cursor, origin)
    if url is None:
        return None
    return tab_id, index, url, title or ""


def _string(payload: bytes, cursor: int, origin: int) -> tuple[str | None, int]:
    cursor = _align(cursor, origin)
    if cursor + 4 > len(payload):
        return None, cursor
    length = struct.unpack_from("<i", payload, cursor)[0]
    cursor += 4
    if length < 0 or length > 65536 or cursor + length > len(payload):
        return None, cursor
    return payload[cursor : cursor + length].decode("utf-8", "replace"), cursor + length


def _string16(payload: bytes, cursor: int, origin: int) -> tuple[str | None, int]:
    cursor = _align(cursor, origin)
    if cursor + 4 > len(payload):
        return None, cursor
    length = struct.unpack_from("<i", payload, cursor)[0]
    cursor += 4
    if length < 0 or length > 4096 or cursor + length * 2 > len(payload):
        return None, cursor
    raw = payload[cursor : cursor + length * 2]
    return raw.decode("utf-16-le", "replace"), cursor + length * 2


def _align(cursor: int, origin: int) -> int:
    relative = cursor - origin
    return cursor + (4 - relative % 4) % 4


def _current(tab: _Tab) -> tuple[str, str] | None:
    entries = tab.entries()
    if not entries:
        return None
    keys = sorted(entries)
    chosen = keys[-1]
    if tab.selected is not None:
        for key in keys:
            if key >= tab.selected:
                chosen = key
                break
    return entries[chosen]
