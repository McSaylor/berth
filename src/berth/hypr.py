"""Hyprland queries and the exec rule that pins a workspace."""

from __future__ import annotations

import json
import os
import socket
import subprocess
from dataclasses import dataclass


class HyprError(RuntimeError):
    pass


@dataclass(frozen=True)
class Monitor:
    id: int
    make: str
    model: str
    serial: str
    description: str
    name: str
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    reserved: tuple[int, int, int, int] = (0, 0, 0, 0)


@dataclass(frozen=True)
class Window:
    address: str
    class_name: str
    workspace_id: int
    workspace_name: str
    monitor_id: int
    x: int
    y: int
    width: int = 0
    height: int = 0
    floating: bool = False
    fullscreen: int = 0
    pid: int = 0
    title: str = ""

    @property
    def special(self) -> bool:
        return self.workspace_id < 0 or self.workspace_name.startswith("special")


def lua_string(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n")
    return f"'{escaped}'"


def dispatch_request(expression: str) -> bytes:
    """The socket line for one ``hl.dsp`` expression."""
    return f"/dispatch {expression}".encode()


def exec_command(command: str) -> str:
    """Start a program on the focused workspace. No workspace rule, no focus change."""
    if not command or command.startswith("-"):
        raise HyprError("refusing an empty command")
    return f"hl.dsp.exec_cmd({lua_string(command)})"


def exec_on_workspace(command: str, workspace_id: int) -> str:
    """Pin the spawn itself. Focusing the workspace first lands the window late."""
    if workspace_id < 1:
        raise HyprError(f"workspace id {workspace_id} is not a normal workspace")
    rule = f"{workspace_id} silent"
    return (
        f"hl.dsp.exec_cmd({lua_string(command)}, "
        f"{{ workspace = {lua_string(rule)} }})"
    )


def focus_window(address: str) -> str:
    if not address.startswith("0x"):
        raise HyprError(f"not a window address: {address}")
    return f"hl.dsp.focus({{ window = {lua_string('address:' + address)} }})"


def focus_workspace(workspace_id: int) -> str:
    if workspace_id < 1:
        raise HyprError(f"workspace id {workspace_id} is not a normal workspace")
    return f"hl.dsp.focus({{ workspace = {lua_string(str(workspace_id))} }})"


def split_ratio(ratio: float) -> str:
    """Set the focused window's dwindle split. 1.0 is an even split."""
    if ratio < 0.1 or ratio > 1.9:
        raise HyprError(f"split ratio {ratio} is outside 0.1 to 1.9")
    return f"hl.dsp.layout({lua_string(f'splitratio {ratio:.3f} exact')})"


def toggle_split() -> str:
    """Flip the focused window's parent between left/right and top/bottom."""
    return f"hl.dsp.layout({lua_string('togglesplit')})"


def swap_split() -> str:
    """Swap the two children of the focused window's parent."""
    return f"hl.dsp.layout({lua_string('swapsplit')})"


def move_in_direction(address: str, direction: str) -> str:
    """Retile a window toward ``l``, ``r``, ``u``, or ``d`` without a workspace change."""
    if direction not in {"l", "r", "u", "d"}:
        raise HyprError(f"not a dwindle direction: {direction}")
    if not address.startswith("0x"):
        raise HyprError(f"not a window address: {address}")
    return (
        "hl.dsp.window.move({ "
        f"direction = {lua_string(direction)}, "
        f"window = {lua_string('address:' + address)} "
        "})"
    )


def move_window(address: str, workspace_id: int) -> str:
    if workspace_id < 1:
        raise HyprError(f"workspace id {workspace_id} is not a normal workspace")
    if not address.startswith("0x"):
        raise HyprError(f"not a window address: {address}")
    return (
        "hl.dsp.window.move({ "
        f"workspace = {lua_string(str(workspace_id))}, "
        f"window = {lua_string('address:' + address)}, "
        "follow = false })"
    )


def _coord(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return int(value)


def _reserved(value: object) -> tuple[int, int, int, int]:
    """Hyprland's reserved insets are left, top, right, bottom."""
    if not isinstance(value, list) or len(value) < 4:
        return (0, 0, 0, 0)
    return (_coord(value[0]), _coord(value[1]), _coord(value[2]), _coord(value[3]))


def _pid(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value if value > 0 else 0


def windows_from_json(raw: object) -> list[Window]:
    if not isinstance(raw, list):
        raise HyprError("clients JSON is not a list")
    windows: list[Window] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        workspace = item.get("workspace") or {}
        at = item.get("at") or [0, 0]
        size = item.get("size") or [0, 0]
        if not isinstance(workspace, dict):
            workspace = {}
        if not isinstance(at, list):
            at = [0, 0]
        if not isinstance(size, list):
            size = [0, 0]
        windows.append(
            Window(
                address=str(item.get("address") or ""),
                class_name=str(item.get("class") or ""),
                workspace_id=int(workspace.get("id") or 0),
                workspace_name=str(workspace.get("name") or ""),
                monitor_id=int(item.get("monitor") or 0),
                x=int(at[0]) if at else 0,
                y=int(at[1]) if len(at) > 1 else 0,
                width=int(size[0]) if size else 0,
                height=int(size[1]) if len(size) > 1 else 0,
                floating=bool(item.get("floating")),
                fullscreen=int(item.get("fullscreen") or 0),
                pid=_pid(item.get("pid")),
                title=str(item.get("title") or ""),
            )
        )
    return windows


def monitors_from_json(raw: object) -> list[Monitor]:
    if not isinstance(raw, list):
        raise HyprError("monitors JSON is not a list")
    monitors: list[Monitor] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        monitors.append(
            Monitor(
                id=int(item.get("id") or 0),
                make=str(item.get("make") or ""),
                model=str(item.get("model") or ""),
                serial=str(item.get("serial") or ""),
                description=str(item.get("description") or ""),
                name=str(item.get("name") or ""),
                x=_coord(item.get("x")),
                y=_coord(item.get("y")),
                width=_coord(item.get("width")),
                height=_coord(item.get("height")),
                reserved=_reserved(item.get("reserved")),
            )
        )
    return monitors


def place_workspace(workspace_id: int, description: str) -> str:
    if workspace_id < 1:
        raise HyprError(f"workspace id {workspace_id} is not a normal workspace")
    if not description:
        raise HyprError("monitor has no description")
    return (
        "hl.dsp.workspace.move({ "
        f"workspace = {lua_string(str(workspace_id))}, "
        f"monitor = {lua_string('desc:' + description)} }})"
    )


class Hyprland:
    def clients(self) -> list[Window]:
        return windows_from_json(self._json(["hyprctl", "-j", "clients"]))

    def monitors(self) -> list[Monitor]:
        return monitors_from_json(self._json(["hyprctl", "-j", "monitors"]))

    def active_workspace_id(self) -> int:
        raw = self._json(["hyprctl", "-j", "activeworkspace"])
        return int(raw["id"])

    def workspace_layout(self, workspace_id: int) -> str:
        raw = self._json(["hyprctl", "-j", "workspaces"])
        if not isinstance(raw, list):
            return "dwindle"
        for item in raw:
            if isinstance(item, dict) and int(item.get("id") or 0) == workspace_id:
                return str(item.get("tiledLayout") or "dwindle")
        return "dwindle"

    def cursor_position(self) -> tuple[int, int]:
        raw = self._json(["hyprctl", "-j", "cursorpos"])
        if not isinstance(raw, dict):
            raise HyprError("cursor position is not an object")
        return int(raw.get("x") or 0), int(raw.get("y") or 0)

    def move_cursor(self, x: int, y: int) -> None:
        self.dispatch(f"hl.dsp.cursor.move({{ x = {int(x)}, y = {int(y)} }})")

    def dispatch(self, expression: str) -> None:
        """Send one dispatcher on the Hyprland socket.

        ``hyprctl dispatch`` scans its arguments for ``/instances``. A saved
        URL such as ``https://cloud.vast.ai/instances/`` is then answered as
        an instance list and the program never starts.
        """
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        if not runtime or not signature:
            raise HyprError("Hyprland socket is not available")
        path = os.path.join(runtime, "hypr", signature, ".socket.sock")
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(2)
                sock.connect(path)
                sock.sendall(dispatch_request(expression))
                chunks: list[bytes] = []
                while True:
                    try:
                        part = sock.recv(65536)
                    except TimeoutError:
                        break
                    if not part:
                        break
                    chunks.append(part)
                    if len(part) < 65536:
                        break
        except OSError as exc:
            raise HyprError(f"Hyprland socket failed: {exc}") from exc
        output = b"".join(chunks).decode().strip()
        if not output or output.lower().startswith("error"):
            raise HyprError(output or "Hyprland dispatch failed")

    def _json(self, argv: list[str]) -> object:
        result = subprocess.run(argv, check=False, capture_output=True, text=True)
        if result.returncode != 0:
            raise HyprError(result.stderr.strip() or result.stdout.strip() or "hyprctl failed")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise HyprError(f"hyprctl did not return JSON: {exc}") from exc
