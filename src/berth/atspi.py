"""Dolphin's open folder, over one accessibility connection.

The file list is not walked. A long child list is the view, and the location
is a button elsewhere in the window. One missed folder fails that match.
It does not start another scan.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

_BUDGET_S = 0.4
_RETRY_S = 0.05
_MAX_DEPTH = 8
_MAX_NODES = 2000
_MAX_CHILDREN = 30
_STOP = frozenset({"list", "table", "tree", "tree table", "menu", "menu bar"})
_WIDE = frozenset({
    "frame",
    "application",
    "panel",
    "filler",
    "page tab list",
    "layered pane",
    "split pane",
    "tool bar",
    "window",
    "scroll pane",
    "viewport",
})
_ROOT = "/org/a11y/atspi/accessible/root"
_REGISTRY = "org.a11y.atspi.Registry"


@dataclass
class DolphinView:
    location: str = ""
    current: str = ""
    tabs: tuple[tuple[str, str], ...] = ()


@dataclass
class _Bag:
    location: str = ""
    current: str = ""
    tabs: list[tuple[str, str]] = field(default_factory=list)
    done: bool = False


def dolphin_views(pids: set[int]) -> dict[int, DolphinView]:
    """The location tooltip and page tabs for each wanted Dolphin pid."""
    if not pids:
        return {}
    bus = JeepneyBus()
    try:
        if not bus.open():
            return {}
        return collect(bus, pids)
    except (OSError, TimeoutError):
        return {}
    finally:
        bus.close()


def collect(bus, pids: set[int], *, now=time.monotonic, sleep=time.sleep) -> dict[int, DolphinView]:
    """One walk. A second walk only if Berth just enabled accessibility and saw nothing."""
    deadline = now() + _BUDGET_S
    found = _walk(bus, pids, deadline, now)
    if bus.turned_on and not _satisfied(found, pids) and now() < deadline:
        sleep(min(_RETRY_S, max(0.0, deadline - now())))
        found = _walk(bus, pids, deadline, now)
    return found


def _satisfied(found: dict[int, DolphinView], pids: set[int]) -> bool:
    if not found:
        return False
    return all(pid in found and (found[pid].location or found[pid].tabs) for pid in pids)


def _walk(bus, pids: set[int], deadline: float, now) -> dict[int, DolphinView]:
    found: dict[int, DolphinView] = {}
    nodes = 0

    def descend(dest: str, path: str, depth: int, bag: _Bag) -> None:
        nonlocal nodes
        if bag.done or depth > _MAX_DEPTH or nodes >= _MAX_NODES or now() >= deadline:
            return
        nodes += 1
        described = bus.describe(dest, path, _limit(deadline, now))
        if described is None:
            return
        role, name, description, count = described
        if role == "page tab list" and name:
            bag.current = name
        elif role == "page tab":
            bag.tabs.append((name, description))
        elif name == "Go to Location on Path" and description:
            bag.location = description
            bag.done = True
            return
        kids = _children_if_needed(bus, dest, path, role, count, depth, deadline, now)
        for child_dest, child_path in kids:
            if bag.done or now() >= deadline:
                return
            descend(child_dest, child_path, depth + 1, bag)

    try:
        roots = bus.root_children(_limit(deadline, now))
    except TimeoutError:
        return {}
    for dest, path in roots:
        if now() >= deadline:
            break
        try:
            name = bus.name(dest, path, _limit(deadline, now))
        except TimeoutError:
            break
        if name.casefold() != "dolphin":
            continue
        try:
            pid = bus.pid(dest, _limit(deadline, now))
        except TimeoutError:
            break
        if pid not in pids:
            continue
        if pid in found and found[pid].location:
            continue
        bag = _Bag()
        try:
            descend(dest, path, 0, bag)
        except TimeoutError:
            _keep(found, pid, bag)
            return found
        _keep(found, pid, bag)
    return found


def _keep(found: dict[int, DolphinView], pid: int, bag: _Bag) -> None:
    if bag.location or (pid not in found and bag.tabs):
        found[pid] = DolphinView(location=bag.location, current=bag.current, tabs=tuple(bag.tabs))


def _children_if_needed(bus, dest: str, path: str, role: str, count: int | None, depth: int, deadline: float, now):
    if depth >= _MAX_DEPTH or role in _STOP:
        return []
    if count is None:
        try:
            kids = bus.children(dest, path, _limit(deadline, now))
        except TimeoutError:
            return []
        if len(kids) > _MAX_CHILDREN and role not in _WIDE:
            return []
        return kids
    if count <= 0:
        return []
    if count > _MAX_CHILDREN and role not in _WIDE:
        return []
    try:
        return bus.children(dest, path, _limit(deadline, now))
    except TimeoutError:
        return []


def _limit(deadline: float, now) -> float:
    remaining = deadline - now()
    if remaining <= 0:
        raise TimeoutError
    return max(remaining, _RETRY_S)


class JeepneyBus:
    """Session bus for the accessibility switch, and one socket for the tree."""

    turned_on = False

    def __init__(self) -> None:
        self._session = None
        self._a11y = None
        self._was_on: bool | None = None

    def open(self) -> bool:
        from jeepney import DBusAddress, Properties, new_method_call
        from jeepney.io.blocking import open_dbus_connection

        self._session = open_dbus_connection(bus="SESSION")
        status = DBusAddress("/org/a11y/bus", bus_name="org.a11y.Bus", interface="org.a11y.Status")
        enabled_body = self._body(self._session, Properties(status).get("IsEnabled"), 0.5)
        enabled = _variant(enabled_body[0]) if enabled_body else None
        if not isinstance(enabled, bool):
            return False
        self._was_on = enabled
        if not enabled:
            self.turned_on = True
            self._body(self._session, Properties(status).set("IsEnabled", "b", True), 0.5)
        bus = DBusAddress("/org/a11y/bus", bus_name="org.a11y.Bus", interface="org.a11y.Bus")
        address = self._body(self._session, new_method_call(bus, "GetAddress"), 0.5)
        if not address or not isinstance(address[0], str) or not address[0]:
            return False
        self._a11y = open_dbus_connection(bus=address[0])
        return True

    def close(self) -> None:
        try:
            if self.turned_on and self._session is not None:
                from jeepney import DBusAddress, Properties

                status = DBusAddress("/org/a11y/bus", bus_name="org.a11y.Bus", interface="org.a11y.Status")
                self._body(self._session, Properties(status).set("IsEnabled", "b", False), 0.5)
        except (OSError, TimeoutError):
            pass
        finally:
            for conn in (self._a11y, self._session):
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass
            self._a11y = None
            self._session = None

    def root_children(self, timeout: float) -> list[tuple[str, str]]:
        from jeepney import DBusAddress, new_method_call

        root = DBusAddress(_ROOT, bus_name=_REGISTRY, interface="org.a11y.atspi.Accessible")
        body = self._body(self._a11y, new_method_call(root, "GetChildren"), timeout)
        if not body:
            return []
        return [(str(dest), str(path)) for dest, path in body[0]]

    def name(self, dest: str, path: str, timeout: float) -> str:
        from jeepney import DBusAddress, Properties

        acc = DBusAddress(path, bus_name=dest, interface="org.a11y.atspi.Accessible")
        body = self._body(self._a11y, Properties(acc).get("Name"), timeout)
        if not body:
            return ""
        value = _variant(body[0])
        return value if isinstance(value, str) else ""

    def describe(self, dest: str, path: str, timeout: float) -> tuple[str, str, str, int | None] | None:
        from jeepney import DBusAddress, new_method_call

        acc = DBusAddress(path, bus_name=dest, interface="org.a11y.atspi.Accessible")
        # Qt's GetAll says the accessible interface is missing on child objects.
        # Get of each property still returns the value.
        name = self._property(acc, "Name", timeout)
        description = self._property(acc, "Description", timeout)
        count = self._property(acc, "ChildCount", timeout)
        role_body = self._body(self._a11y, new_method_call(acc, "GetRoleName"), timeout)
        role = role_body[0] if role_body and isinstance(role_body[0], str) else ""
        return (
            role,
            name if isinstance(name, str) else "",
            description if isinstance(description, str) else "",
            count if isinstance(count, int) else None,
        )

    def _property(self, acc, name: str, timeout: float):
        from jeepney import Properties

        body = self._body(self._a11y, Properties(acc).get(name), timeout)
        if not body:
            return None
        return _variant(body[0])

    def children(self, dest: str, path: str, timeout: float) -> list[tuple[str, str]]:
        from jeepney import DBusAddress, new_method_call

        acc = DBusAddress(path, bus_name=dest, interface="org.a11y.atspi.Accessible")
        body = self._body(self._a11y, new_method_call(acc, "GetChildren"), timeout)
        if not body:
            return []
        return [(str(item[0]), str(item[1])) for item in body[0]]

    def pid(self, dest: str, timeout: float) -> int:
        from jeepney.bus_messages import DBus

        body = self._body(self._a11y, DBus().GetConnectionUnixProcessID(dest), timeout)
        if not body or not isinstance(body[0], int):
            return 0
        return body[0]

    def _body(self, conn, message, timeout: float):
        from jeepney.low_level import MessageType

        if conn is None:
            return None
        reply = conn.send_and_get_reply(message, timeout=timeout)
        if reply.header.message_type is MessageType.error:
            return None
        return reply.body


def _variant(value):
    if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str) and value[0][:1].isalpha():
        return _variant(value[1])
    return value
