"""One JSON profile per name, under ~/.config/omarchy/berth/."""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CHROMIUM_TAB = re.compile(r"[0-9a-f]{8}_[0-9a-f]{4}_[0-9a-f]{4}_[0-9a-f]{4}_[0-9a-f]{12}")
_MAX_BYTES = 1_000_000
_MAX_URLS = 64
_MAX_URL_LENGTH = 2048
_MAX_CHROMIUM_TABS = 256


class ProfileError(ValueError):
    pass


@dataclass(frozen=True)
class SavedWindow:
    desktop: str | None = None
    class_name: str | None = None
    directory: str | None = None
    session: str | None = None
    urls: tuple[str, ...] | None = None
    chromium_tabs: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Split:
    """One dwindle border. 1.0 is an even split. Prefer the layout tree."""

    direction: str
    ratio: float


@dataclass(frozen=True)
class LayoutLeaf:
    window: int


@dataclass(frozen=True)
class LayoutSplit:
    """A dwindle parent. ``right`` puts the first child on the left. ``bottom`` puts it on top."""

    direction: str
    ratio: float
    first: LayoutNode
    second: LayoutNode


LayoutNode = LayoutLeaf | LayoutSplit


@dataclass(frozen=True)
class WorkspaceSave:
    """One numbered workspace inside a desk."""

    workspace: int
    windows: tuple[SavedWindow, ...]
    layout: LayoutNode | None = None


@dataclass(frozen=True)
class Profile:
    workspace: int
    make: str
    model: str
    serial: str
    windows: tuple[SavedWindow, ...]
    layout: LayoutNode | None = None
    kind: str = "workspace"
    workspaces: tuple[WorkspaceSave, ...] = ()

    @property
    def split(self) -> Split | None:
        """The only border, when the tree is exactly two tiled windows."""
        node = self.layout
        if (
            isinstance(node, LayoutSplit)
            and isinstance(node.first, LayoutLeaf)
            and isinstance(node.second, LayoutLeaf)
        ):
            return Split(direction=node.direction, ratio=node.ratio)
        return None


def profile_dir() -> Path:
    override = os.environ.get("BERTH_PROFILE_DIR")
    if override:
        return Path(override)
    return Path.home() / ".config" / "omarchy" / "berth"


def check_directory(path: str) -> str:
    """An absolute directory with no ``..`` segment. Existence is checked at launch."""
    if not path or "\x00" in path or "\n" in path or "\r" in path:
        raise ProfileError("a directory must be an absolute path")
    if not path.startswith("/") or "\\" in path:
        raise ProfileError("a directory must be an absolute path")
    parts = [part for part in path.split("/") if part]
    if ".." in parts or "." in parts:
        raise ProfileError("a directory must not contain . or ..")
    return "/" + "/".join(parts)


def check_url(url: str) -> str:
    """An http or https URL with no userinfo and no leading dash."""
    if (
        not url
        or len(url) > _MAX_URL_LENGTH
        or url.startswith("-")
        or any(ord(char) < 33 or ord(char) == 127 for char in url)
    ):
        raise ProfileError("a tab url must be http or https")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.username or parts.password:
        raise ProfileError("a tab url must be http or https")
    host = parts.hostname
    if not host or host.startswith(".") or ".." in host:
        raise ProfileError("a tab url must be http or https")
    return url


def check_urls(urls: object) -> tuple[str, ...]:
    if not isinstance(urls, list) or not urls or len(urls) > _MAX_URLS:
        raise ProfileError("a window has a tab list berth cannot store")
    checked: list[str] = []
    for url in urls:
        if not isinstance(url, str):
            raise ProfileError("a tab url must be a string")
        checked.append(check_url(url))
    return tuple(checked)


def check_chromium_tab(value: object) -> str:
    """One Chromium session-storage id. It survives a restart. The window session id does not."""
    if not isinstance(value, str) or not _CHROMIUM_TAB.fullmatch(value):
        raise ProfileError("a chromium tab id must be a session storage id")
    return value


def check_chromium_tabs(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value or len(value) > _MAX_CHROMIUM_TABS:
        raise ProfileError("a chromium window has a tab list berth cannot store")
    checked: list[str] = []
    seen: set[str] = set()
    for item in value:
        tab = check_chromium_tab(item)
        if tab in seen:
            raise ProfileError("a chromium window lists the same tab twice")
        seen.add(tab)
        checked.append(tab)
    return tuple(checked)


def check_session(name: str) -> str:
    """A Kate session name. It is passed to ``kate --start``, never as a path."""
    if (
        not name
        or name.startswith("-")
        or len(name) > 128
        or not name.isprintable()
        or any(char in name for char in "/\\\n\r\x00")
    ):
        raise ProfileError("a session name must not be a path or a flag")
    return name


def check_name(name: str) -> str:
    if not _NAME.fullmatch(name):
        raise ProfileError(
            "profile name must start with a letter or digit and contain only "
            "letters, digits, dots, underscores, and hyphens"
        )
    return name


def save_profile(directory: Path, name: str, profile: Profile) -> Path:
    check_name(name)
    if profile.kind not in ("workspace", "desk"):
        raise ProfileError(f"kind {profile.kind} is not a save shape")
    if profile.kind == "desk" and not profile.workspaces:
        raise ProfileError("a desk has no workspaces")
    directory.mkdir(parents=True, mode=0o755, exist_ok=True)
    target = directory / f"{name}.json"
    payload: dict[str, object] = {
        "version": 1,
        "kind": profile.kind,
        "monitor": {
            "make": profile.make,
            "model": profile.model,
            "serial": profile.serial,
        },
    }
    if profile.kind == "desk":
        payload["workspaces"] = [_slot_json(slot) for slot in profile.workspaces]
    else:
        payload["workspace"] = profile.workspace
        payload["windows"] = [_window_json(window) for window in profile.windows]
        if profile.layout is not None:
            payload["layout"] = _layout_json(profile.layout)
    data = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=f".{name}.", suffix=".tmp")
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(temporary, 0o644)
    os.replace(temporary, target)
    return target


def rename_profile(directory: Path, old: str, new: str) -> Path:
    """Rename one profile file. The saved windows stay as they are."""
    source = _owned_profile(directory, old)
    new = check_name(new)
    if source.stem == new:
        return source
    target = directory / f"{new}.json"
    try:
        target.lstat()
    except FileNotFoundError:
        pass
    else:
        raise ProfileError(f"{new} already exists")
    os.rename(source, target)
    return target


def delete_profile(directory: Path, name: str) -> None:
    """Remove one profile file. A symlink is refused."""
    os.unlink(_owned_profile(directory, name))


def _owned_profile(directory: Path, name: str) -> Path:
    check_name(name)
    path = directory / f"{name}.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ProfileError(f"cannot read {path}: {exc.strerror}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ProfileError(f"refusing {path}: not a regular file owned by you")
    finally:
        os.close(fd)
    return path


def load_profile(directory: Path, name: str) -> Profile:
    check_name(name)
    path = directory / f"{name}.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ProfileError(f"cannot read {path}: {exc.strerror}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ProfileError(f"refusing {path}: not a regular file owned by you")
        if info.st_size > _MAX_BYTES:
            raise ProfileError(f"refusing {path}: larger than {_MAX_BYTES} bytes")
        raw = os.read(fd, info.st_size)
    finally:
        os.close(fd)
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ProfileError(f"{path} is not JSON: {exc}") from exc
    return _parse(payload, path)


def _slot_json(slot: WorkspaceSave) -> dict[str, object]:
    payload: dict[str, object] = {
        "workspace": slot.workspace,
        "windows": [_window_json(window) for window in slot.windows],
    }
    if slot.layout is not None:
        payload["layout"] = _layout_json(slot.layout)
    return payload


def _window_json(window: SavedWindow) -> dict[str, object]:
    payload: dict[str, object] = {}
    if window.desktop:
        payload["desktop"] = window.desktop
    elif window.class_name:
        payload["class"] = window.class_name
    else:
        raise ProfileError("a window needs a desktop id or a class")
    if window.directory:
        payload["directory"] = window.directory
    if window.session:
        payload["session"] = window.session
    if window.urls:
        payload["urls"] = list(window.urls)
    if window.chromium_tabs:
        payload["chromium_tabs"] = list(window.chromium_tabs)
    return payload


def _parse(payload: object, path: Path) -> Profile:
    if not isinstance(payload, dict) or payload.get("version") != 1:
        raise ProfileError(f"{path} is not a berth profile")
    kind = payload.get("kind", "workspace")
    if kind not in ("workspace", "desk"):
        raise ProfileError(f"{path} has a kind berth cannot restore")
    monitor = payload.get("monitor")
    if not isinstance(monitor, dict):
        raise ProfileError(f"{path} has no monitor")
    if kind == "desk":
        return _parse_desk(payload, path, monitor)
    workspace = payload.get("workspace")
    windows = payload.get("windows")
    if not isinstance(workspace, int) or isinstance(workspace, bool) or workspace < 1:
        raise ProfileError(f"{path} has no workspace id")
    if not isinstance(windows, list):
        raise ProfileError(f"{path} has no windows")
    if "workspaces" in payload:
        raise ProfileError(f"{path} mixes a workspace and a desk")
    windows = _parse_windows(windows, path)
    layout = _parse_layout(payload.get("layout"), path, len(windows))
    if layout is not None:
        leaves = _leaf_indexes(layout)
        if len(leaves) != len(set(leaves)):
            raise ProfileError(f"{path} lists the same window on two leaves")
    if payload.get("split") is not None:
        legacy = _parse_split(payload.get("split"), path)
        if layout is None and len(windows) >= 2:
            layout = LayoutSplit(legacy.direction, legacy.ratio, LayoutLeaf(0), LayoutLeaf(1))
    return Profile(
        workspace=workspace,
        make=str(monitor.get("make") or ""),
        model=str(monitor.get("model") or ""),
        serial=str(monitor.get("serial") or ""),
        windows=windows,
        layout=layout,
        kind="workspace",
    )


def _parse_desk(payload: dict[str, object], path: Path, monitor: dict[str, object]) -> Profile:
    if "windows" in payload or "workspace" in payload or "layout" in payload:
        raise ProfileError(f"{path} mixes a workspace and a desk")
    slots = payload.get("workspaces")
    if not isinstance(slots, list) or not slots:
        raise ProfileError(f"{path} has no workspaces")
    saved: list[WorkspaceSave] = []
    seen: set[int] = set()
    for item in slots:
        if not isinstance(item, dict):
            raise ProfileError(f"{path} has a workspace that is not an object")
        workspace = item.get("workspace")
        if not isinstance(workspace, int) or isinstance(workspace, bool) or workspace < 1:
            raise ProfileError(f"{path} has no workspace id")
        if workspace in seen:
            raise ProfileError(f"{path} lists workspace {workspace} twice")
        seen.add(workspace)
        windows = _parse_windows(item.get("windows"), path)
        layout = _parse_layout(item.get("layout"), path, len(windows))
        if layout is not None:
            leaves = _leaf_indexes(layout)
            if len(leaves) != len(set(leaves)):
                raise ProfileError(f"{path} lists the same window on two leaves")
        saved.append(WorkspaceSave(workspace=workspace, windows=windows, layout=layout))
    saved.sort(key=lambda slot: slot.workspace)
    return Profile(
        workspace=0,
        make=str(monitor.get("make") or ""),
        model=str(monitor.get("model") or ""),
        serial=str(monitor.get("serial") or ""),
        windows=(),
        kind="desk",
        workspaces=tuple(saved),
    )


def _parse_windows(windows: object, path: Path) -> tuple[SavedWindow, ...]:
    if not isinstance(windows, list):
        raise ProfileError(f"{path} has no windows")
    saved: list[SavedWindow] = []
    for item in windows:
        if not isinstance(item, dict):
            raise ProfileError(f"{path} has a window that is not an object")
        desktop = item.get("desktop")
        class_name = item.get("class")
        if desktop is not None and not isinstance(desktop, str):
            raise ProfileError(f"{path} has a desktop id that is not a string")
        if class_name is not None and not isinstance(class_name, str):
            raise ProfileError(f"{path} has a class that is not a string")
        if not desktop and not class_name:
            raise ProfileError(f"{path} has a window with nothing to match")
        for forbidden in ("at", "size", "floating", "fullscreen", "pid", "cmdline", "argv"):
            if forbidden in item:
                raise ProfileError(f"{path} stores {forbidden}, which berth does not restore")
        directory = item.get("directory")
        session_name = item.get("session")
        urls = item.get("urls")
        chromium_tabs = item.get("chromium_tabs")
        if directory is not None and not isinstance(directory, str):
            raise ProfileError(f"{path} has a directory that is not a string")
        if session_name is not None and not isinstance(session_name, str):
            raise ProfileError(f"{path} has a session that is not a string")
        if urls is not None:
            urls = check_urls(urls)
        if chromium_tabs is not None:
            chromium_tabs = check_chromium_tabs(chromium_tabs)
        saved.append(
            SavedWindow(
                desktop=desktop or None,
                class_name=class_name or None,
                directory=check_directory(directory) if directory else None,
                session=check_session(session_name) if session_name else None,
                urls=urls,
                chromium_tabs=chromium_tabs,
            )
        )
    return tuple(saved)


def _layout_json(node: LayoutNode) -> dict[str, object]:
    if isinstance(node, LayoutLeaf):
        return {"window": node.window}
    return {
        "direction": node.direction,
        "ratio": node.ratio,
        "first": _layout_json(node.first),
        "second": _layout_json(node.second),
    }


def _parse_layout(layout: object, path: Path, count: int, depth: int = 0) -> LayoutNode | None:
    if layout is None:
        return None
    if depth > 64:
        raise ProfileError(f"{path} has a layout that is too deep")
    if not isinstance(layout, dict):
        raise ProfileError(f"{path} has a layout that is not an object")
    if "window" in layout:
        index = layout.get("window")
        if isinstance(index, bool) or not isinstance(index, int):
            raise ProfileError(f"{path} has a layout window that is not an index")
        if index < 0 or index >= count:
            raise ProfileError(f"{path} has a layout window outside the window list")
        return LayoutLeaf(index)
    direction = layout.get("direction")
    ratio = _ratio(layout.get("ratio"), path)
    if direction not in ("right", "bottom"):
        raise ProfileError(f"{path} has a split direction berth cannot apply")
    return LayoutSplit(
        direction,
        ratio,
        _parse_layout(layout.get("first"), path, count, depth + 1) or _missing_child(path),
        _parse_layout(layout.get("second"), path, count, depth + 1) or _missing_child(path),
    )


def _parse_split(split: object, path: Path) -> Split:
    if not isinstance(split, dict):
        raise ProfileError(f"{path} has a split that is not an object")
    direction = split.get("direction")
    if direction not in ("right", "bottom"):
        raise ProfileError(f"{path} has a split direction berth cannot apply")
    return Split(direction=direction, ratio=_ratio(split.get("ratio"), path))


def _ratio(ratio: object, path: Path) -> float:
    if isinstance(ratio, bool) or not isinstance(ratio, int | float):
        raise ProfileError(f"{path} has a split ratio that is not a number")
    if not 0.1 <= float(ratio) <= 1.9:
        raise ProfileError(f"{path} has a split ratio outside 0.1 to 1.9")
    return float(ratio)


def _missing_child(path: Path) -> LayoutNode:
    raise ProfileError(f"{path} has a split with a missing side")


def _leaf_indexes(node: LayoutNode) -> list[int]:
    if isinstance(node, LayoutLeaf):
        return [node.window]
    return _leaf_indexes(node.first) + _leaf_indexes(node.second)
