"""berth save, berth restore, and berth check, for a workspace or a desk."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

from berth.context import context_need, read_contexts
from berth.desktop import load_apps
from berth.hypr import HyprError, Hyprland
from berth.layout import describe_layout
from berth.profile import (
    LayoutSplit,
    ProfileError,
    SavedWindow,
    check_name,
    delete_profile,
    load_profile,
    profile_dir,
    rename_profile,
    save_profile,
)
from berth.session import assess, capture, capture_desk, recorded_windows, restore


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="berth", description="Record and restore a Hyprland workspace or desk.")
    commands = parser.add_subparsers(dest="command", required=True)

    save_command = commands.add_parser("save", help="record a workspace, or a desk with --desk")
    save_command.add_argument("name")
    save_command.add_argument(
        "--workspace",
        type=int,
        help="workspace id to record. The default is the workspace that has focus.",
    )
    save_command.add_argument(
        "--desk",
        action="store_true",
        help="record every non-empty workspace on the focused monitor",
    )

    restore_command = commands.add_parser("restore", help="open a saved workspace or desk")
    restore_command.add_argument("name")
    restore_command.add_argument(
        "--into",
        type=int,
        help="workspace id to build a workspace profile onto. A desk does not take this.",
    )

    check_command = commands.add_parser("check", help="read whether a profile can restore, without launching")
    check_command.add_argument("name")
    check_command.add_argument(
        "--into",
        type=int,
        help="workspace id to judge a workspace profile against. A desk does not take this.",
    )

    commands.add_parser("list", help="print saved profile names")

    rename_command = commands.add_parser("rename", help="rename a saved profile")
    rename_command.add_argument("name")
    rename_command.add_argument("new_name")

    delete_command = commands.add_parser("delete", help="delete a saved profile")
    delete_command.add_argument("name")

    args = parser.parse_args(argv)
    try:
        if args.command == "save":
            return _save(args.name, args.workspace, args.desk)
        if args.command == "check":
            return _check(args.name, args.into)
        if args.command == "list":
            return _list()
        if args.command == "rename":
            return _rename(args.name, args.new_name)
        if args.command == "delete":
            return _delete(args.name)
        return _restore(args.name, args.into)
    except (HyprError, ProfileError, OSError) as exc:
        line = f"berth: {exc}"
        print(line, file=sys.stderr)
        _append_log([line])
        return 1


def _save(name: str, workspace_id: int | None, desk: bool) -> int:
    if desk and workspace_id is not None:
        raise ProfileError("a desk save records the focused monitor")
    hypr = Hyprland()
    if workspace_id is None:
        workspace_id = hypr.active_workspace_id()
    apps = load_apps()
    clients = hypr.clients()
    monitors = hypr.monitors()
    contexts = read_contexts(recorded_windows(clients, monitors, workspace_id, desk=desk))
    if desk:
        profile = capture_desk(clients, monitors, workspace_id, apps, contexts)
    else:
        profile = capture(clients, monitors, workspace_id, apps, contexts)
    path = save_profile(profile_dir(), name, profile)
    lines: list[str] = []
    if profile.kind == "desk":
        lines.append(f"saved {len(profile.workspaces)} workspaces")
        for slot in profile.workspaces:
            lines.append(f"workspace {slot.workspace}")
            lines.extend(_window_lines(slot.windows, slot.layout))
    else:
        lines.append(f"saved {len(profile.windows)} windows on workspace {profile.workspace}")
        lines.extend(_window_lines(profile.windows, profile.layout))
    lines.append(f"wrote {path}")
    _emit(lines)
    return 0


def _window_lines(windows: tuple[SavedWindow, ...], layout: object) -> list[str]:
    labels = [_label(window) for window in windows]
    if isinstance(layout, LayoutSplit):
        return describe_layout(layout, labels)
    return [f"  {label}" for label in labels]


def _label(window: SavedWindow) -> str:
    name = window.desktop or window.class_name or "window"
    if window.session:
        return f"{name} --start {window.session}"
    if window.directory:
        return f"{name} {window.directory}"
    if window.chromium_tabs:
        count = len(window.chromium_tabs)
        noun = "tab" if count == 1 else "tabs"
        return f"{name} {count} {noun}"
    if window.urls:
        count = len(window.urls)
        noun = "tab" if count == 1 else "tabs"
        return f"{name} {count} {noun}"
    return name


def _check(name: str, into: int | None) -> int:
    profile = load_profile(profile_dir(), name)
    hypr = Hyprland()
    result = assess(
        profile,
        hypr,
        load_apps(),
        contexts=read_contexts(hypr.clients(), context_need(profile)),
        into=into,
    )
    _emit(list(result.lines()))
    return result.code


def _list() -> int:
    directory = profile_dir()
    if directory.is_dir():
        names = sorted(
            path.stem
            for path in directory.glob("*.json")
            if path.is_file() and not path.is_symlink() and _named(path.stem)
        )
        for name in names:
            print(name)
    return 0


def _rename(old: str, new: str) -> int:
    path = rename_profile(profile_dir(), old, new)
    print(f"renamed {old} to {path.stem}")
    return 0


def _delete(name: str) -> int:
    delete_profile(profile_dir(), name)
    print(f"deleted {name}")
    return 0


def _named(name: str) -> bool:
    try:
        check_name(name)
    except ProfileError:
        return False
    return True


def _restore(name: str, into: int | None) -> int:
    profile = load_profile(profile_dir(), name)
    hypr = Hyprland()
    reports = restore(
        profile,
        hypr,
        load_apps(),
        contexts=read_contexts(hypr.clients(), context_need(profile)),
        observe=read_contexts,
        into=into,
    )
    if not reports:
        _emit([f"workspace {profile.workspace} has nothing to open"])
        return 0
    _emit([report.line() for report in reports])
    failed = any(report.action in {"could not place", "occupied"} for report in reports)
    return 1 if failed else 0


def state_dir() -> Path:
    override = os.environ.get("BERTH_STATE_DIR")
    if override:
        return Path(override)
    base = os.environ.get("XDG_STATE_HOME")
    root = Path(base) if base else Path.home() / ".local" / "state"
    return root / "berth"


def _emit(lines: list[str]) -> None:
    if lines:
        print("\n".join(lines))
    _append_log(lines)


def _append_log(lines: list[str]) -> None:
    """Full save, check, and restore text for later diagnosis. The bar does not show it."""
    try:
        directory = state_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "berth.log"
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"\n{stamp}\n")
            for line in lines:
                handle.write(line + "\n")
    except OSError:
        return
