"""Save the windows on one workspace and open them there again."""

from __future__ import annotations

import shlex
import time
from dataclasses import dataclass, replace

from berth.context import WindowContext, directory_is_openable
from berth.desktop import DesktopApp, match_class
from berth.hypr import (
    HyprError,
    Hyprland,
    Monitor,
    Window,
    exec_on_workspace,
    focus_window,
    focus_workspace,
    move_in_direction,
    move_window,
    place_workspace,
    split_ratio,
    swap_split,
    toggle_split,
)
from berth.layout import (
    Placement,
    abuts,
    direction_toward,
    hyprland_direction,
    infer_tree,
    new_is_second,
    partitions,
    insertion_plan,
    placement_plan,
)
from berth.profile import LayoutLeaf, LayoutNode, LayoutSplit, Profile, ProfileError, SavedWindow, WorkspaceSave

_WAIT_S = 5.0
# A new Chromium window is opened by the browser that is already running.
# The launcher exits at once. Several real tabs can stay unmapped well past
# the five seconds that are enough for Warp, Kate, and Dolphin.
_CHROMIUM_WAIT_S = 30.0
_POLL_S = 0.1
_SETTLE_S = 0.05
_SETTLE_TRIES = 20
_SPLIT_MOVES = 12
# After the shell maps, the real TradingView, OuGrid, Chromium, or Warp
# window can follow. The split is applied to whichever address is returned,
# so these apps are held only until that later address appears, or for this
# long when no later address comes.
_SPAWN_QUIET_S = 0.75
_REMAP_DESKTOPS = frozenset({
    "tradingview.desktop",
    "ougrid.desktop",
    "chromium.desktop",
    "dev.warp.warp.desktop",
})
_REMAP_CLASSES = frozenset({
    "tradingview",
    "ougrid.app",
    "chromium",
    "dev.warp.warp",
})


@dataclass(frozen=True)
class Report:
    action: str
    label: str = ""
    detail: str = ""

    def line(self) -> str:
        if self.action == "matched" and not self.label:
            return "existing restore already matched"
        if self.action == "occupied" and not self.label:
            return "cannot properly restore, kept occupied layout"
        if self.detail:
            return f"{self.action} {self.label}: {self.detail}"
        return f"{self.action} {self.label}"


@dataclass(frozen=True)
class Assessment:
    """The restore gate, read before any launch or move.

    ``line`` is the sentence the bar matches. ``moves`` is set only when a
    desk would build and a claimed window is still on another saved number.
    ``slots`` explains a desk, or a workspace whose state word is not the
    verdict. ``code`` is 0 when a later restore may run or has nothing to do.
    """

    line: str
    code: int
    moves: tuple[str, ...] = ()
    slots: tuple[str, ...] = ()

    def lines(self) -> tuple[str, ...]:
        return (self.line, *self.moves, *self.slots)


def capture(
    windows: list[Window],
    monitors: list[Monitor],
    workspace_id: int,
    apps: dict[str, DesktopApp],
    contexts: dict[str, WindowContext] | None = None,
) -> Profile:
    if workspace_id < 1:
        raise ProfileError(f"workspace {workspace_id} is not a normal workspace")
    on_workspace = [window for window in windows if window.workspace_id == workspace_id and not window.special]
    if not on_workspace and any(window.workspace_id == workspace_id and window.special for window in windows):
        raise ProfileError(f"workspace {workspace_id} is a special workspace")
    monitor = _monitor_for(windows, monitors, workspace_id)
    ordered, layout = infer_tree(on_workspace)
    known = contexts or {}
    saved: list[SavedWindow] = []
    for window in ordered:
        context = known.get(window.address) or WindowContext()
        app = _app_for(window.class_name, apps)
        if app is not None:
            saved.append(
                SavedWindow(
                    desktop=app.desktop_id,
                    directory=context.directory,
                    session=context.session,
                    urls=context.urls,
                )
            )
        elif window.class_name:
            saved.append(
                SavedWindow(
                    class_name=window.class_name,
                    directory=context.directory,
                    session=context.session,
                    urls=context.urls,
                )
            )
    return Profile(
        workspace=workspace_id,
        make=monitor.make,
        model=monitor.model,
        serial=monitor.serial,
        windows=tuple(saved),
        layout=layout,
        kind="workspace",
    )


def capture_desk(
    windows: list[Window],
    monitors: list[Monitor],
    workspace_id: int,
    apps: dict[str, DesktopApp],
    contexts: dict[str, WindowContext] | None = None,
) -> Profile:
    """Record every non-empty workspace on the monitor that owns ``workspace_id``."""
    monitor = _monitor_for(windows, monitors, workspace_id)
    ids = sorted(
        {
            window.workspace_id
            for window in windows
            if window.monitor_id == monitor.id and window.workspace_id >= 1 and not window.special
        }
    )
    slots = [
        _slot_from(capture(windows, monitors, item, apps, contexts))
        for item in ids
    ]
    if not slots:
        raise ProfileError("that monitor has no windows to save")
    return Profile(
        workspace=0,
        make=monitor.make,
        model=monitor.model,
        serial=monitor.serial,
        windows=(),
        kind="desk",
        workspaces=tuple(slots),
    )


def recorded_windows(
    windows: list[Window],
    monitors: list[Monitor],
    workspace_id: int,
    *,
    desk: bool,
) -> list[Window]:
    """Windows a save will record. Other monitors are not asked for context."""
    if not desk:
        return [window for window in windows if window.workspace_id == workspace_id and not window.special]
    monitor = _monitor_for(windows, monitors, workspace_id)
    return [
        window
        for window in windows
        if window.monitor_id == monitor.id and window.workspace_id >= 1 and not window.special
    ]


def _slot_from(profile: Profile) -> WorkspaceSave:
    return WorkspaceSave(workspace=profile.workspace, windows=profile.windows, layout=profile.layout)


def restore(
    profile: Profile,
    hypr: Hyprland,
    apps: dict[str, DesktopApp],
    *,
    wait_s: float = _WAIT_S,
    sleep=time.sleep,
    now=time.monotonic,
    contexts: dict[str, WindowContext] | None = None,
    observe=None,
    into: int | None = None,
) -> list[Report]:
    """Restore one workspace, or a whole desk.

    ``into`` retargets a workspace profile. A desk keeps its saved numbers.
    The pre-check runs before any launch or move. An empty target is built.
    A target that is already the saved layout reports that and stops. Any
    other occupied target stops the whole restore.
    """
    if profile.kind == "desk":
        if into is not None:
            raise ProfileError("a desk restores its saved workspace numbers")
        return _restore_desk(
            profile,
            hypr,
            apps,
            wait_s=wait_s,
            sleep=sleep,
            now=now,
            contexts=contexts,
            observe=observe,
        )
    return _restore_workspace(
        profile,
        hypr,
        apps,
        wait_s=wait_s,
        sleep=sleep,
        now=now,
        contexts=contexts,
        observe=observe,
        into=into,
        gate=True,
    )


def assess(
    profile: Profile,
    hypr: Hyprland,
    apps: dict[str, DesktopApp],
    *,
    contexts: dict[str, WindowContext] | None = None,
    into: int | None = None,
) -> Assessment:
    """Read the same gate as ``restore`` without focusing, launching, or moving."""
    if profile.kind == "desk":
        if into is not None:
            raise ProfileError("a desk restores its saved workspace numbers")
        return _assess_desk(profile, hypr, apps, contexts)
    return _assess_workspace(profile, hypr, apps, contexts, into)


def _assess_workspace(
    profile: Profile,
    hypr: Hyprland,
    apps: dict[str, DesktopApp],
    contexts: dict[str, WindowContext] | None,
    into: int | None,
) -> Assessment:
    profile, monitor = _retarget(profile, hypr, into)
    if monitor is None:
        return _unplaced(profile)
    state = _saved_state(profile, hypr, apps, contexts)
    if not profile.windows and state == "empty":
        return Assessment(f"workspace {profile.workspace} has nothing to open", 0)
    return _from_state(state, profile.workspace, desk=False)


def _assess_desk(
    profile: Profile,
    hypr: Hyprland,
    apps: dict[str, DesktopApp],
    contexts: dict[str, WindowContext] | None,
) -> Assessment:
    if _same_monitor(hypr.monitors(), profile) is None:
        return _unplaced(profile)
    slots = [_as_workspace(profile, slot) for slot in profile.workspaces]
    if not slots:
        return Assessment(Report("could not place", "desk", "the desk has no workspaces").line(), 1)
    reserved = _reserve_desk(slots, hypr.clients(), apps, contexts)
    states = [
        _saved_state(
            slot,
            hypr,
            apps,
            contexts,
            ignore={address for address, workspace_id in reserved.items() if workspace_id != slot.workspace},
        )
        for slot in slots
    ]
    slots_text = tuple(f"workspace {slot.workspace} {state}" for slot, state in zip(slots, states))
    if all(state == "matched" for state in states):
        return Assessment(Report("matched").line(), 0, slots=slots_text)
    if all(state == "empty" for state in states):
        return Assessment(
            "Empty. Restore will build it.",
            0,
            moves=_desk_moves(slots, hypr.clients(), apps, contexts),
            slots=slots_text,
        )
    return Assessment(Report("occupied").line(), 1, slots=slots_text)


def _retarget(profile: Profile, hypr: Hyprland, into: int | None) -> tuple[Profile, Monitor | None]:
    monitors = hypr.monitors()
    if into is not None:
        if isinstance(into, bool) or not isinstance(into, int) or into < 1:
            raise ProfileError(f"workspace {into} is not a normal workspace")
        monitor = _monitor_owning(hypr, monitors, into)
        return (
            replace(
                profile,
                workspace=into,
                make=monitor.make if monitor is not None else profile.make,
                model=monitor.model if monitor is not None else profile.model,
                serial=monitor.serial if monitor is not None else profile.serial,
            ),
            monitor,
        )
    return profile, _same_monitor(monitors, profile)


def _unplaced(profile: Profile) -> Assessment:
    label = f"{profile.make} {profile.model} {profile.serial}".strip() or "saved monitor"
    return Assessment(Report("could not place", label, "that monitor is not connected").line(), 1)


def _from_state(state: str, workspace_id: int, *, desk: bool) -> Assessment:
    if state == "empty":
        verdict, line, code = "empty", "Empty. Restore will build it.", 0
    elif state == "partial":
        verdict, line, code = (
            "partial",
            "Partly there. Restore will keep the matches and open the missing windows.",
            0,
        )
    elif state == "matched":
        verdict, line, code = "matched", Report("matched").line(), 0
    else:
        verdict, line, code = "occupied", Report("occupied").line(), 1
    slots = () if not desk and verdict == state else (f"workspace {workspace_id} {state}",)
    return Assessment(line, code, slots=slots)


def _desk_moves(
    slots: list[Profile],
    windows: list[Window],
    apps: dict[str, DesktopApp],
    contexts: dict[str, WindowContext] | None,
) -> tuple[str, ...]:
    """Labels for windows ``restore`` will move after an all-empty desk verdict."""
    known = contexts or {}
    used: set[str] = set()
    lines: list[str] = []
    for slot in slots:
        for saved in slot.windows:
            match = _take_match(saved, windows, apps, used, slot.workspace, known, None)
            if match is None:
                continue
            used.add(match.address)
            if match.workspace_id == slot.workspace:
                continue
            label = saved.desktop or saved.class_name or "window"
            lines.append(f"Restore will move {label} onto workspace {slot.workspace}.")
    return tuple(lines)


def _restore_workspace(
    profile: Profile,
    hypr: Hyprland,
    apps: dict[str, DesktopApp],
    *,
    wait_s: float,
    sleep,
    now,
    contexts: dict[str, WindowContext] | None,
    observe,
    into: int | None,
    gate: bool,
    reserved: dict[str, int] | None = None,
) -> list[Report]:
    monitors = hypr.monitors()
    if into is not None:
        if isinstance(into, bool) or not isinstance(into, int) or into < 1:
            raise ProfileError(f"workspace {into} is not a normal workspace")
        monitor = _monitor_owning(hypr, monitors, into)
        profile = replace(
            profile,
            workspace=into,
            make=monitor.make if monitor is not None else profile.make,
            model=monitor.model if monitor is not None else profile.model,
            serial=monitor.serial if monitor is not None else profile.serial,
        )
    else:
        monitor = _same_monitor(monitors, profile)
    if monitor is None:
        label = f"{profile.make} {profile.model} {profile.serial}".strip() or "saved monitor"
        return [Report("could not place", label, "that monitor is not connected")]
    if gate:
        state = _saved_state(profile, hypr, apps, contexts)
        if state == "matched":
            return [Report("matched")]
        if state == "different":
            return [Report("occupied")]
    try:
        hypr.dispatch(place_workspace(profile.workspace, monitor.description))
    except HyprError as exc:
        return [Report("could not place", f"workspace {profile.workspace}", str(exc))]

    reports: list[Report] = []
    used: set[str] = set()
    placed: dict[int, str] = {}
    opened: dict[int, _Opened] = {}
    try:
        origin = hypr.active_workspace_id()
    except HyprError:
        origin = None
    anchor: str | None = None
    present = _matched_windows(profile, hypr, apps, contexts) if gate else {}
    steps, keep_open = _steps(profile, set(present))
    if keep_open:
        known = {window.address for window in hypr.clients()}
        for index, found in present.items():
            used.add(found.address)
            placed[index] = found.address
            opened[index] = _Opened(found.address, frozenset(known), False, (found.address,))
        if present:
            anchor = next(iter(present.values())).address
    for step in steps:
        if step.target is not None and step.target in opened:
            previous = opened[step.target].address
            refreshed = _rehome(profile, step.target, opened[step.target], hypr, apps, used, reports)
            if refreshed is not None:
                opened[step.target] = refreshed
                placed[step.target] = refreshed.address
                if anchor == previous:
                    anchor = refreshed.address
        target_address = placed.get(step.target) if step.target is not None else None
        found = _find(hypr.clients(), target_address) if target_address else None
        target_box = _node_box(found, hypr.clients(), monitor) if found is not None else None
        cursor_home = _aim_spawn(hypr, found, origin)
        opened_one = _place_one(
            profile,
            step.leaf,
            hypr,
            apps,
            used,
            reports,
            wait_s,
            sleep,
            now,
            contexts,
            None,
            reserved,
        )
        if cursor_home is not None:
            _restore_cursor(hypr, cursor_home)
        if opened_one is None:
            continue
        opened_one = _rehome(profile, step.leaf, opened_one, hypr, apps, used, reports)
        if opened_one is None:
            continue
        opened[step.leaf] = opened_one
        address = opened_one.address
        placed[step.leaf] = address
        if anchor is None:
            anchor = address
        if step.target is None or step.direction is None or step.ratio is None:
            continue
        layout_name = _tiled_layout(hypr, profile.workspace)
        if layout_name != "dwindle":
            reports.append(
                Report("kept", f"{layout_name} layout", f"workspace {profile.workspace}")
            )
            continue
        if step.target in opened:
            previous = opened[step.target].address
            refreshed = _rehome(profile, step.target, opened[step.target], hypr, apps, used, reports)
            if refreshed is not None:
                opened[step.target] = refreshed
                placed[step.target] = refreshed.address
                if anchor == previous:
                    anchor = refreshed.address
                if refreshed.address != previous:
                    landed = _find(hypr.clients(), refreshed.address)
                    target_box = _node_box(landed, hypr.clients(), monitor) if landed is not None else None
        target_address = placed.get(step.target)
        if target_address is None or target_box is None:
            reports.append(Report("could not place", "split", "the window it splits was not placed"))
            continue
        _arrange(
            profile,
            hypr,
            reports,
            origin,
            new_address=address,
            target_address=target_address,
            target_box=target_box,
            anchor=anchor,
            direction=step.direction,
            ratio=step.ratio,
            monitor=monitor,
            sleep=sleep,
            as_second=step.as_second,
        )
    return reports


def _restore_desk(
    profile: Profile,
    hypr: Hyprland,
    apps: dict[str, DesktopApp],
    *,
    wait_s: float,
    sleep,
    now,
    contexts: dict[str, WindowContext] | None,
    observe,
) -> list[Report]:
    monitors = hypr.monitors()
    monitor = _same_monitor(monitors, profile)
    if monitor is None:
        label = f"{profile.make} {profile.model} {profile.serial}".strip() or "saved monitor"
        return [Report("could not place", label, "that monitor is not connected")]
    slots = [_as_workspace(profile, slot) for slot in profile.workspaces]
    if not slots:
        return [Report("could not place", "desk", "the desk has no workspaces")]
    reserved = _reserve_desk(slots, hypr.clients(), apps, contexts)
    states = [
        _saved_state(
            slot,
            hypr,
            apps,
            contexts,
            ignore={address for address, workspace_id in reserved.items() if workspace_id != slot.workspace},
        )
        for slot in slots
    ]
    if all(state == "matched" for state in states):
        return [Report("matched")]
    if not all(state == "empty" for state in states):
        return [Report("occupied")]
    for address, workspace_id in reserved.items():
        found = _find(hypr.clients(), address)
        if found is None or found.workspace_id == workspace_id:
            continue
        try:
            hypr.dispatch(move_window(address, workspace_id))
        except HyprError as exc:
            return [Report("could not place", address, str(exc))]
    reports: list[Report] = []
    for slot in slots:
        reports.extend(
            _restore_workspace(
                slot,
                hypr,
                apps,
                wait_s=wait_s,
                sleep=sleep,
                now=now,
                contexts=contexts,
                observe=observe,
                into=None,
                gate=False,
                reserved=reserved,
            )
        )
    return reports


def _as_workspace(desk: Profile, slot: WorkspaceSave) -> Profile:
    return Profile(
        workspace=slot.workspace,
        make=desk.make,
        model=desk.model,
        serial=desk.serial,
        windows=slot.windows,
        layout=slot.layout,
        kind="workspace",
    )


def _reserve_desk(
    slots: list[Profile],
    windows: list[Window],
    apps: dict[str, DesktopApp],
    contexts: dict[str, WindowContext] | None,
) -> dict[str, int]:
    """Claim each live window for one saved desk window before any tree is built."""
    known = contexts or {}
    reserved: dict[str, int] = {}
    used: set[str] = set()
    for slot in slots:
        for saved in slot.windows:
            match = _take_match(saved, windows, apps, used, slot.workspace, known, None)
            if match is None:
                continue
            used.add(match.address)
            reserved[match.address] = slot.workspace
    return reserved


def _saved_state(
    profile: Profile,
    hypr: Hyprland,
    apps: dict[str, DesktopApp],
    contexts: dict[str, WindowContext] | None,
    ignore: set[str] | None = None,
) -> str:
    """``empty``, ``partial``, ``matched``, or ``different`` for one target workspace.

    ``partial`` means every window already there belongs to the save, and at
    least one saved window is missing. Restore opens the missing ones.
    A window that belongs to none of the saved windows is ``different``.
    """
    live = [
        window
        for window in hypr.clients()
        if window.workspace_id == profile.workspace and not window.special
    ]
    skipped = ignore or set()
    live = [window for window in live if window.address not in skipped]
    if not live:
        return "empty"
    known = contexts or {}
    assigned: dict[int, str] = {}
    used: set[str] = set()
    missing = False
    for index, saved in enumerate(profile.windows):
        match = _take_match(saved, live, apps, used, profile.workspace, known, None)
        if match is None:
            missing = True
            continue
        used.add(match.address)
        assigned[index] = match.address
    if len(used) != len(live):
        return "different"
    if missing:
        return "partial"
    if _tiled_layout(hypr, profile.workspace) != "dwindle":
        ordered = sorted(live, key=lambda window: (window.y, window.x, window.address))
        sequence = [assigned[index] for index in range(len(profile.windows))]
        if sequence != [window.address for window in ordered]:
            return "different"
        return "matched"
    if _layout_matches(profile.layout, live, assigned):
        return "matched"
    return "different"


def _layout_matches(
    saved: LayoutNode | None,
    live_windows: list[Window],
    assigned: dict[int, str],
) -> bool:
    ordered, live = infer_tree(live_windows)
    if saved is None and live is None:
        return True
    if saved is None or live is None:
        return False
    return _node_matches(saved, live, ordered, assigned)


def _node_matches(saved: LayoutNode, live: LayoutNode, ordered: list[Window], assigned: dict[int, str]) -> bool:
    if isinstance(saved, LayoutLeaf) and isinstance(live, LayoutLeaf):
        if live.window < 0 or live.window >= len(ordered):
            return False
        return ordered[live.window].address == assigned.get(saved.window)
    if isinstance(saved, LayoutSplit) and isinstance(live, LayoutSplit):
        return (
            saved.direction == live.direction
            and round(saved.ratio, 3) == round(live.ratio, 3)
            and _node_matches(saved.first, live.first, ordered, assigned)
            and _node_matches(saved.second, live.second, ordered, assigned)
        )
    return False


def _monitor_owning(hypr: Hyprland, monitors: list[Monitor], workspace_id: int) -> Monitor | None:
    ids = {
        window.monitor_id
        for window in hypr.clients()
        if window.workspace_id == workspace_id and not window.special
    }
    if len(ids) == 1:
        found = [item for item in monitors if item.id == next(iter(ids))]
        if len(found) == 1:
            return found[0]
    if len(monitors) == 1:
        return monitors[0]
    return None


def _aim_spawn(hypr: Hyprland, found: Window | None, origin: int | None) -> tuple[int, int] | None:
    """Point the next spawn at ``found`` without changing the focused workspace.

    On this machine a new window splits the focused window when that window is
    on the same workspace, and otherwise the tile under the cursor. Moving the
    cursor onto the saved leaf keeps the focused workspace where it was.
    """
    if found is None or not found.address.startswith("0x"):
        return None
    if origin is not None and found.workspace_id == origin:
        try:
            hypr.dispatch(focus_window(found.address))
        except HyprError:
            return None
        return None
    move = getattr(hypr, "move_cursor", None)
    where = getattr(hypr, "cursor_position", None)
    if move is None or where is None or found.width <= 0 or found.height <= 0:
        return None
    try:
        saved = where()
        move(found.x + found.width // 2, found.y + found.height // 2)
    except HyprError:
        return None
    if not isinstance(saved, tuple) or len(saved) != 2:
        return None
    return int(saved[0]), int(saved[1])


def _restore_cursor(hypr: Hyprland, point: tuple[int, int]) -> None:
    move = getattr(hypr, "move_cursor", None)
    if move is None:
        return
    try:
        move(point[0], point[1])
    except HyprError:
        return


def _launch_command(app: DesktopApp, saved: SavedWindow) -> str | None:
    """Desktop argv plus the one piece of context that app accepts.

    Dolphin opens another window only with ``--new-window``. A bare ``dolphin``
    messages the running daemon and drops the workspace rule. Kate reopens a
    named session with ``--start``. Chromium opens one window for its own tab
    list with ``--new-window`` and those urls. The workspace rule stays on the
    exec, including when Chromium is already running.
    """
    argv = list(app.argv)
    if saved.urls and _program_is(argv, "chromium"):
        opened: list[str] = []
        inserted = False
        for token in argv:
            opened.append(token)
            if not inserted and token.rsplit("/", 1)[-1] == "chromium":
                opened.append("--new-window")
                inserted = True
        if not inserted:
            return None
        opened.extend(saved.urls)
        return shlex.join(opened)
    if saved.session and _program_is(argv, "kate"):
        argv.extend(["--start", saved.session])
        return shlex.join(argv)
    if saved.directory and _program_is(argv, "dolphin"):
        if not directory_is_openable(saved.directory):
            return None
        opened: list[str] = []
        inserted = False
        for token in argv:
            opened.append(token)
            if not inserted and token.rsplit("/", 1)[-1] == "dolphin":
                opened.append("--new-window")
                inserted = True
        opened.append(saved.directory)
        return shlex.join(opened)
    if saved.directory or saved.session or saved.urls:
        return None
    return shlex.join(argv)


def _tiled_layout(hypr: Hyprland, workspace_id: int) -> str:
    reader = getattr(hypr, "workspace_layout", None)
    if reader is None:
        return "dwindle"
    layout_name = reader(workspace_id)
    if not isinstance(layout_name, str) or not layout_name:
        return "dwindle"
    return layout_name


def _program_is(argv: list[str], name: str) -> bool:
    return any(token.rsplit("/", 1)[-1] == name for token in argv)


def _spawn_wait(saved: SavedWindow, wait_s: float) -> float:
    """How long to watch for the window this launch creates."""
    if wait_s == _WAIT_S and _is_chromium(saved) and saved.urls:
        return _CHROMIUM_WAIT_S
    return wait_s


def _is_chromium(saved: SavedWindow) -> bool:
    if saved.desktop and saved.desktop.casefold() == "chromium.desktop":
        return True
    return bool(saved.class_name) and saved.class_name.casefold() == "chromium"


def _maps_again(saved: SavedWindow) -> bool:
    """True when the first mapped window is a shell and the real one follows."""
    if saved.desktop and saved.desktop.casefold() in _REMAP_DESKTOPS:
        return True
    return bool(saved.class_name) and saved.class_name.casefold() in _REMAP_CLASSES


def _matched_windows(
    profile: Profile,
    hypr: Hyprland,
    apps: dict[str, DesktopApp],
    contexts: dict[str, WindowContext] | None,
) -> dict[int, Window]:
    """Saved indexes that are already on this workspace, in match order."""
    live = [
        window
        for window in hypr.clients()
        if window.workspace_id == profile.workspace and not window.special
    ]
    used: set[str] = set()
    found: dict[int, Window] = {}
    for index, saved in enumerate(profile.windows):
        match = _take_match(saved, live, apps, used, profile.workspace, contexts, None)
        if match is None:
            continue
        used.add(match.address)
        found[index] = match
    return found


def _steps(profile: Profile, present: set[int]) -> tuple[list[Placement], bool]:
    """Placements, and whether windows already open stay where they are.

    An empty workspace grows in ``placement_plan`` order. A missing leaf
    whose sibling is still one window splits that window, so Kate returns
    above the Dolphin that kept its column instead of beside it.
    """
    if profile.layout is None:
        steps = [Placement(index, None, None, None) for index in range(len(profile.windows)) if index not in present]
        return steps, bool(present)
    inserted = insertion_plan(profile.layout, present) if present else None
    if inserted is not None and present:
        covered = {step.leaf for step in inserted} | present
        rest = [Placement(index, None, None, None) for index in range(len(profile.windows)) if index not in covered]
        return inserted + rest, True
    planned = placement_plan(profile.layout)
    covered = {step.leaf for step in planned}
    rest = [Placement(index, None, None, None) for index in range(len(profile.windows)) if index not in covered]
    return planned + rest, False


@dataclass(frozen=True)
class _Opened:
    """One placed window and the addresses that existed before its launch.

    ``seen`` is the order the spawn's own windows appeared. Electron maps a
    shell under the exec rule, then maps the real window on the focused
    workspace. The last survivor is the one to keep.
    """

    address: str
    before: frozenset[str]
    launched: bool
    seen: tuple[str, ...]


def _place_one(
    profile: Profile,
    index: int,
    hypr: Hyprland,
    apps: dict[str, DesktopApp],
    used: set[str],
    reports: list[Report],
    wait_s: float,
    sleep,
    now,
    contexts: dict[str, WindowContext] | None,
    claim: str | None,
    reserved: dict[str, int] | None = None,
) -> _Opened | None:
    saved = profile.windows[index]
    label = saved.desktop or saved.class_name or "window"
    live = hypr.clients()
    match = _take_match(saved, live, apps, used, profile.workspace, contexts, claim, reserved)
    if match is not None:
        used.add(match.address)
        opened = _Opened(match.address, frozenset(window.address for window in live), False, (match.address,))
        if match.workspace_id == profile.workspace:
            reports.append(Report("already", label, f"workspace {profile.workspace}"))
            return opened
        try:
            hypr.dispatch(move_window(match.address, profile.workspace))
        except HyprError as exc:
            reports.append(Report("could not place", label, str(exc)))
            return None
        reports.append(Report("moved", label, f"workspace {profile.workspace}"))
        return opened

    app = apps.get(saved.desktop or "")
    if app is None and saved.desktop:
        app = next((item for item in apps.values() if item.desktop_id.casefold() == saved.desktop.casefold()), None)
    if app is None:
        reports.append(Report("could not place", label, "no desktop entry, so nothing was launched"))
        return None

    command = _launch_command(app, saved)
    if command is None:
        if saved.urls and _is_chromium(saved):
            detail = "the tab list cannot be launched"
        elif saved.directory:
            detail = "the folder is not openable"
        else:
            detail = "the session cannot be launched"
        reports.append(Report("could not place", label, detail))
        return None
    before = {window.address for window in live}
    try:
        hypr.dispatch(exec_on_workspace(command, profile.workspace))
    except HyprError as exc:
        reports.append(Report("could not place", label, str(exc)))
        return None
    limit = _spawn_wait(saved, wait_s)
    appeared, seen = _wait_for_new(hypr, before, saved, apps, limit, sleep, now)
    if appeared is None:
        reports.append(Report("could not place", label, f"no new window after {limit:.0f}s"))
        return None
    used.add(appeared.address)
    opened = _Opened(appeared.address, frozenset(before), True, seen)
    if appeared.workspace_id != profile.workspace:
        try:
            hypr.dispatch(move_window(appeared.address, profile.workspace))
        except HyprError as exc:
            reports.append(Report("could not place", label, str(exc)))
            return None
        reports.append(Report("moved", label, f"workspace {profile.workspace}"))
    else:
        reports.append(Report("opened", label, f"workspace {profile.workspace}"))
    return opened


def _arrange(
    profile: Profile,
    hypr: Hyprland,
    reports: list[Report],
    origin: int | None,
    *,
    new_address: str,
    target_address: str,
    target_box: Window,
    anchor: str,
    direction: str,
    ratio: float,
    monitor: Monitor,
    sleep,
    as_second: bool = True,
) -> None:
    """Move a new window onto the leaf it should split, set the ratio, then leave focus.

    A silent launch splits whichever tiled window the cursor rule picks, often
    the oldest. ``togglesplit``, ``swapsplit``, and ``splitratio`` edit only
    the focused window's parent, so they run after the new window and the
    target partition the target's box from before this split.
    """
    touched = False

    def _mark_moved() -> None:
        nonlocal touched
        touched = True

    try:
        if not _land_on_split(
            hypr,
            new_address=new_address,
            target_address=target_address,
            target_box=target_box,
            anchor=anchor,
            monitor=monitor,
            sleep=sleep,
            moved=_mark_moved,
        ):
            reports.append(Report("could not place", "split", "the window did not land on its split"))
            return
        hypr.dispatch(focus_window(new_address))
        touched = True
        _aim_split(
            hypr,
            new_address,
            target_address,
            target_box,
            direction,
            sleep,
            as_second=as_second,
        )
        hypr.dispatch(split_ratio(ratio))
        reports.append(Report("split", f"{direction} {ratio:.3f}", f"workspace {profile.workspace}"))
    except HyprError as exc:
        reports.append(Report("could not place", "split", str(exc)))
    finally:
        if touched and origin is not None and origin != profile.workspace:
            try:
                hypr.dispatch(focus_workspace(origin))
            except HyprError as exc:
                reports.append(Report("could not place", "focus", str(exc)))


def _land_on_split(
    hypr: Hyprland,
    *,
    new_address: str,
    target_address: str,
    target_box: Window,
    anchor: str,
    monitor: Monitor,
    sleep,
    moved,
) -> bool:
    """Move until the new window and the target partition ``target_box``.

    ``moved`` runs when a move is dispatched so the caller can return focus.
    When both windows are already open, ``target_box`` is the target's tile
    after the split, so the pair cannot fit inside it. The pair filling the
    work area is that same split.
    """
    if target_box.width <= 0 or target_box.height <= 0:
        return _land_without_snapshot(
            hypr,
            new_address=new_address,
            target_address=target_address,
            target_box=target_box,
            anchor=anchor,
            moved=moved,
        )
    seen: set[tuple[tuple[int, int, int, int], tuple[int, int, int, int]]] = set()
    for _ in range(_SPLIT_MOVES):
        fresh = _settled(hypr, new_address, sleep)
        landed = _settled(hypr, target_address, sleep)
        if fresh is None or landed is None:
            return False
        if (
            partitions(target_box, fresh, landed)
            or _partitions_work_area(fresh, landed, monitor)
            or _only_tiled_pair(hypr, fresh, landed)
        ):
            return True
        if fresh.width <= 0 or fresh.height <= 0 or landed.width <= 0 or landed.height <= 0:
            return False
        signature = (_box(fresh), _box(landed))
        if signature in seen:
            return False
        seen.add(signature)
        move = direction_toward(fresh, landed)
        if move is None:
            return False
        hypr.dispatch(move_in_direction(new_address, move))
        moved()
    fresh = _settled(hypr, new_address, sleep)
    landed = _settled(hypr, target_address, sleep)
    return fresh is not None and landed is not None and (
        partitions(target_box, fresh, landed) or _partitions_work_area(fresh, landed, monitor)
    )


def _only_tiled_pair(hypr: Hyprland, one: Window, other: Window) -> bool:
    """The two windows are the whole tiled workspace, so this parent is the split.

    A lone window is padded to a square, and the next spawn splits that square.
    The pair then does not fill the monitor. Requiring the work area makes
    ``splitratio`` never run.
    """
    if one.address == other.address or one.workspace_id != other.workspace_id or one.workspace_id < 1:
        return False
    if one.floating or other.floating or one.fullscreen != 0 or other.fullscreen != 0:
        return False
    if one.special or other.special or not abuts(one, other):
        return False
    tiled = {
        window.address
        for window in hypr.clients()
        if window.workspace_id == one.workspace_id
        and not window.special
        and not window.floating
        and window.fullscreen == 0
        and window.width > 0
        and window.height > 0
    }
    return tiled == {one.address, other.address}


def _partitions_work_area(one: Window, other: Window, monitor: Monitor) -> bool:
    """True when the two windows are the tiled pair that fills this monitor."""
    area = _work_area(monitor)
    if area is None or one.workspace_id != other.workspace_id:
        return False
    x, y, width, height = area
    snapshot = Window(
        address="0x0",
        class_name="",
        workspace_id=one.workspace_id,
        workspace_name="",
        monitor_id=monitor.id,
        x=x,
        y=y,
        width=width,
        height=height,
    )
    return partitions(snapshot, one, other)


def _land_without_snapshot(
    hypr: Hyprland,
    *,
    new_address: str,
    target_address: str,
    target_box: Window,
    anchor: str,
    moved,
) -> bool:
    """One move when the leaf had no size to snapshot. Tests use that path."""
    fresh = _find(hypr.clients(), new_address)
    landed = _find(hypr.clients(), target_address)
    reference = landed if landed is not None else target_box
    if fresh is not None and _needs_reinsert(fresh, reference, new_address, target_address, anchor):
        move = direction_toward(fresh, reference)
        if move is None:
            return False
        hypr.dispatch(move_in_direction(new_address, move))
        moved()
        fresh = _find(hypr.clients(), new_address)
        landed = _find(hypr.clients(), target_address)
        if fresh is None or landed is None or not abuts(fresh, landed):
            return False
    return fresh is not None and landed is not None


def _aim_split(
    hypr: Hyprland,
    new_address: str,
    target_address: str,
    target_box: Window,
    direction: str,
    sleep,
    *,
    as_second: bool,
) -> None:
    """Put the new window on the saved side of ``direction``.

    ``force_split`` 2 opens it on the right. A top or left child then needs
    the axis flipped and the children swapped. Geometry wins when the boxes
    are known.
    """
    fresh = _find(hypr.clients(), new_address)
    landed = _find(hypr.clients(), target_address)
    if fresh is None or landed is None or fresh.width <= 0 or landed.width <= 0:
        natural = hyprland_direction(target_box.width, target_box.height)
        if natural is not None and natural != direction:
            hypr.dispatch(toggle_split())
        if not as_second:
            hypr.dispatch(swap_split())
        return
    if new_is_second(fresh, landed, direction) is None:
        hypr.dispatch(toggle_split())
        fresh = _settled(hypr, new_address, sleep)
        landed = _settled(hypr, target_address, sleep)
    on_second = None if fresh is None or landed is None else new_is_second(fresh, landed, direction)
    if on_second is not None and on_second != as_second:
        hypr.dispatch(swap_split())


def _needs_reinsert(new: Window, target: Window, new_address: str, target_address: str, anchor: str) -> bool:
    if new.width <= 0 or new.height <= 0 or target.width <= 0 or target.height <= 0:
        return target_address != anchor and new_address != target_address
    return not abuts(new, target)


def _find(windows: list[Window], address: str) -> Window | None:
    return next((window for window in windows if window.address == address), None)


def _node_box(target: Window, windows: list[Window], monitor: Monitor) -> Window:
    """The dwindle node, not the size Hyprland reports for a lone window.

    ``layout:single_window_aspect_ratio`` pads one window inside the work
    area. The node that the next spawn splits is still the whole work area.
    """
    area = _work_area(monitor)
    if area is None or not _sole_tiled(target, windows):
        return target
    x, y, width, height = area
    return Window(
        address=target.address,
        class_name=target.class_name,
        workspace_id=target.workspace_id,
        workspace_name=target.workspace_name,
        monitor_id=target.monitor_id,
        x=x,
        y=y,
        width=width,
        height=height,
        floating=target.floating,
        fullscreen=target.fullscreen,
        pid=target.pid,
    )


def _sole_tiled(target: Window, windows: list[Window]) -> bool:
    if target.floating or target.fullscreen != 0 or target.special or target.width <= 0 or target.height <= 0:
        return False
    tiled = [
        window
        for window in windows
        if window.workspace_id == target.workspace_id
        and not window.special
        and not window.floating
        and window.fullscreen == 0
        and window.width > 0
        and window.height > 0
    ]
    return len(tiled) == 1 and tiled[0].address == target.address


def _work_area(monitor: Monitor) -> tuple[int, int, int, int] | None:
    if monitor.width <= 0 or monitor.height <= 0:
        return None
    left, top, right, bottom = monitor.reserved
    width = monitor.width - left - right
    height = monitor.height - top - bottom
    if width <= 0 or height <= 0:
        return None
    return (monitor.x + left, monitor.y + top, width, height)


def _box(window: Window) -> tuple[int, int, int, int]:
    return (window.x, window.y, window.width, window.height)


def _settled(hypr: Hyprland, address: str, sleep) -> Window | None:
    """Return the window once its box stays still across one poll.

    Two immediate reads can match in the middle of the open animation.
    The split is decided only after a read that followed a pause.
    """
    last = _find(hypr.clients(), address)
    if last is None:
        return None
    for _ in range(_SETTLE_TRIES):
        sleep(_SETTLE_S)
        found = _find(hypr.clients(), address)
        if found is None:
            return None
        if found.width > 0 and found.height > 0 and _box(found) == _box(last):
            return found
        last = found
    if last.width > 0 and last.height > 0:
        return last
    return None


def _monitor_for(windows: list[Window], monitors: list[Monitor], workspace_id: int) -> Monitor:
    ids = {
        window.monitor_id
        for window in windows
        if window.workspace_id == workspace_id and not window.special
    }
    if len(ids) == 1:
        found = [monitor for monitor in monitors if monitor.id == next(iter(ids))]
        if len(found) == 1:
            return found[0]
    if len(monitors) == 1:
        return monitors[0]
    raise ProfileError("could not tell which monitor owns that workspace")


def _same_monitor(monitors: list[Monitor], profile: Profile) -> Monitor | None:
    matches = [
        monitor
        for monitor in monitors
        if monitor.make == profile.make and monitor.model == profile.model and monitor.serial == profile.serial
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def _app_for(class_name: str, apps: dict[str, DesktopApp]) -> DesktopApp | None:
    return match_class(class_name, apps)


def _same_window(saved: SavedWindow, window: Window, apps: dict[str, DesktopApp]) -> bool:
    if window.special or not window.address:
        return False
    if saved.desktop:
        app = _app_for(window.class_name, apps)
        return app is not None and app.desktop_id.casefold() == saved.desktop.casefold()
    return bool(saved.class_name) and window.class_name.casefold() == saved.class_name.casefold()


def _take_match(
    saved: SavedWindow,
    windows: list[Window],
    apps: dict[str, DesktopApp],
    used: set[str],
    workspace_id: int,
    contexts: dict[str, WindowContext] | None,
    claim: str | None,
    reserved: dict[str, int] | None = None,
) -> Window | None:
    known = contexts or {}
    held = reserved or {}
    candidates = [
        window
        for window in windows
        if window.address not in used
        and held.get(window.address, workspace_id) == workspace_id
        and _same_window(saved, window, apps)
    ]
    if _is_chromium(saved) and not saved.urls:
        return None
    if saved.directory or saved.session or saved.urls:
        confirmed: list[Window] = []
        for window in candidates:
            context = known.get(window.address) or WindowContext()
            if saved.directory and context.directory != saved.directory:
                continue
            if saved.session and context.session != saved.session:
                continue
            if saved.urls and context.urls != saved.urls:
                continue
            confirmed.append(window)
        candidates = confirmed
    on_target = [window for window in candidates if window.workspace_id == workspace_id]
    pool = on_target or candidates
    if not pool:
        return None
    return sorted(pool, key=lambda window: (window.y, window.x, window.address))[0]


def _rehome(
    profile: Profile,
    index: int,
    opened: _Opened,
    hypr: Hyprland,
    apps: dict[str, DesktopApp],
    used: set[str],
    reports: list[Report],
) -> str | None:
    """Follow a spawn that mapped again after the exec rule was spent.

    Only addresses that appeared after this launch are eligible. A window
    that was already open is not a candidate.
    """
    saved = profile.windows[index]
    label = saved.desktop or saved.class_name or "window"
    clients = hypr.clients()
    order = list(opened.seen)
    for window in clients:
        if window.address in opened.before or not _same_window(saved, window, apps):
            continue
        if not opened.launched and window.address != opened.address:
            continue
        if window.address in used and window.address != opened.address:
            continue
        if window.address not in order:
            order.append(window.address)
    alive = [address for address in order if _find(clients, address) is not None]
    if not alive:
        reports.append(Report("could not place", label, "the window closed before it could be placed"))
        return None
    chosen_address = alive[-1]
    if chosen_address != opened.address:
        used.discard(opened.address)
        used.add(chosen_address)
    chosen = _find(clients, chosen_address)
    if chosen is None:
        return None
    if chosen.workspace_id != profile.workspace:
        try:
            hypr.dispatch(move_window(chosen.address, profile.workspace))
        except HyprError as exc:
            reports.append(Report("could not place", label, str(exc)))
            return None
        reports.append(Report("moved", label, f"workspace {profile.workspace}"))
    return _Opened(chosen_address, opened.before, opened.launched, tuple(order))


def _wait_for_new(
    hypr: Hyprland,
    before: set[str],
    saved: SavedWindow,
    apps: dict[str, DesktopApp],
    wait_s: float,
    sleep,
    now,
) -> tuple[Window | None, tuple[str, ...]]:
    """Return the window the split should use.

    A one-map app is returned on the read that first shows it. A shell that
    is followed by the real window is held until that later address is the
    newest, then for one poll. If no later address arrives, the shell is
    kept after ``_SPAWN_QUIET_S``.
    """
    deadline = now() + wait_s
    chosen: Window | None = None
    quiet_at: float | None = None
    seen: list[str] = []
    remap = _maps_again(saved)
    while True:
        fresh = [
            window
            for window in hypr.clients()
            if window.address not in before and _same_window(saved, window, apps)
        ]
        for window in fresh:
            if window.address not in seen:
                seen.append(window.address)
        alive = [address for address in seen if any(window.address == address for window in fresh)]
        latest = next((window for window in fresh if window.address == alive[-1]), None) if alive else None
        if latest is None:
            chosen = None
            quiet_at = None
        elif not remap:
            return latest, tuple(seen)
        elif chosen is None or latest.address != chosen.address:
            chosen = latest
            quiet_at = now() + (_POLL_S if len(seen) >= 2 else _SPAWN_QUIET_S)
        elif quiet_at is not None and now() >= quiet_at:
            return chosen, tuple(seen)
        if now() >= deadline:
            return chosen, tuple(seen)
        sleep(_POLL_S)
