import json
import struct
from pathlib import Path

import pytest

from berth.atspi import DolphinView, collect
from berth.context import ContextNeed, WindowContext, context_need, read_contexts
from berth.desktop import DesktopApp, command_from_exec, load_apps, match_class
from berth.hypr import (
    Monitor,
    Window,
    dispatch_request,
    exec_on_workspace,
    monitors_from_json,
    move_window,
    windows_from_json,
)
from berth.layout import abuts, insertion_plan, partitions, placement_plan
from berth.profile import (
    LayoutLeaf,
    LayoutSplit,
    Profile,
    ProfileError,
    SavedWindow,
    WorkspaceSave,
    check_directory,
    check_url,
    delete_profile,
    load_profile,
    rename_profile,
    save_profile,
)
from berth.cli import main
from berth.session import _land_on_split, _node_box, _settled, assess, capture, capture_desk, restore
from berth.tabs import chromium_session_dir, chromium_windows_for, parse_session, read_current_session, urls_for_windows



def monitor() -> Monitor:
    return Monitor(id=1, make="ASUS", model="PA32", serial="SBL", description="ASUS PA32 SBL", name="HDMI-A-1")


def window(
    address,
    class_name,
    workspace,
    x,
    y,
    name="1",
    width=0,
    height=0,
    floating=False,
    fullscreen=0,
    pid=0,
    title="",
) -> Window:
    return Window(
        address=address,
        class_name=class_name,
        workspace_id=workspace,
        workspace_name=name,
        monitor_id=1,
        x=x,
        y=y,
        width=width,
        height=height,
        floating=floating,
        fullscreen=fullscreen,
        pid=pid,
        title=title,
    )


def apps() -> dict[str, DesktopApp]:
    return {
        "foot.desktop": DesktopApp("foot.desktop", ("foot",)),
        "org.kde.kate.desktop": DesktopApp("org.kde.kate.desktop", ("kate",), startup_wm_class="kate"),
    }


def _dolphin_apps() -> dict[str, DesktopApp]:
    found = apps()
    found["org.kde.dolphin.desktop"] = DesktopApp("org.kde.dolphin.desktop", ("dolphin",))
    return found


def test_capture_keeps_one_workspace_in_tiled_order():
    windows = [
        window("0x2", "foot", 9, 100, 0),
        window("0x1", "kate", 9, 0, 0),
        window("0x3", "foot", 2, 0, 0),
        window("0x4", "foot", -98, 0, 0, name="special:scratchpad"),
    ]
    profile = capture(windows, [monitor()], 9, apps())
    assert profile.workspace == 9
    assert profile.make == "ASUS"
    assert [item.desktop for item in profile.windows] == ["org.kde.kate.desktop", "foot.desktop"]


def test_capture_ignores_geometry_and_process_fields():
    raw = [
        {
            "address": "0x10",
            "class": "foot",
            "workspace": {"id": 3, "name": "3"},
            "monitor": 1,
            "at": [40, 80],
            "size": [640, 480],
            "floating": True,
            "fullscreen": 2,
            "pid": 99,
            "cmdline": ["sh", "-c", "echo owned"],
        }
    ]
    parsed = windows_from_json(raw)
    assert parsed[0].pid == 99
    profile = capture(parsed, [monitor()], 3, apps())
    text = json.dumps(
        {
            "windows": [{"desktop": item.desktop, "class": item.class_name} for item in profile.windows],
        }
    )
    for forbidden in ("640", "480", "cmdline", "owned", "floating", "pid"):
        assert forbidden not in text
    assert profile.windows[0].desktop == "foot.desktop"


def test_unknown_class_is_stored_and_not_launched(tmp_path: Path):
    profile = capture([window("0x1", "OuGrid.App", 4, 0, 0)], [monitor()], 4, apps())
    assert profile.windows[0].desktop is None
    assert profile.windows[0].class_name == "OuGrid.App"
    hypr = FakeHypr()
    reports = restore(profile, hypr, apps(), wait_s=0)
    assert reports[0].action == "could not place"
    assert all("exec_cmd" not in item for item in hypr.dispatches)


def test_restore_moves_an_open_window_and_does_not_launch():
    profile = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    hypr = FakeHypr()
    hypr.windows = [window("0xabc", "foot", 2, 0, 0)]
    reports = restore(profile, hypr, apps(), wait_s=0)
    assert reports[0].action == "moved"
    assert any(item.startswith("hl.dsp.window.move") and "0xabc" in item for item in hypr.dispatches)
    assert all("exec_cmd" not in item for item in hypr.dispatches)
    assert all("focus" not in item for item in hypr.dispatches)


def test_restore_leaves_a_window_that_is_already_there():
    profile = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    hypr = FakeHypr()
    hypr.windows = [window("0xabc", "foot", 9, 0, 0)]
    reports = restore(profile, hypr, apps(), wait_s=0)
    assert [report.line() for report in reports] == ["existing restore already matched"]
    assert hypr.dispatches == []


def test_restore_follows_electron_when_the_real_window_maps_on_the_focused_workspace():
    """TradingView's first map keeps the silent rule. The chart maps later, on the focused workspace."""
    found = {
        "tradingview.desktop": DesktopApp("tradingview.desktop", ("tradingview",), startup_wm_class="TradingView"),
        "ougrid.desktop": DesktopApp("ougrid.desktop", ("ougrid.sh",), startup_wm_class="OuGrid.App"),
    }
    profile = Profile(
        workspace=4,
        make="ASUS",
        model="PA32",
        serial="SBL",
        windows=(SavedWindow(desktop="tradingview.desktop"), SavedWindow(desktop="ougrid.desktop")),
        layout=LayoutSplit("right", 1.416, LayoutLeaf(0), LayoutLeaf(1)),
    )
    hypr = _ElectronSpawn(origin=2)
    reports = restore(profile, hypr, found, wait_s=0)
    moves = [item for item in hypr.dispatches if "window.move" in item and "workspace =" in item]
    assert any("0xchart" in item and "workspace = '4'" in item for item in moves)
    assert all("0xshell" not in item for item in moves)
    assert any("splitratio 1.416 exact" in item for item in hypr.dispatches)
    assert [report.action for report in reports if report.action == "could not place"] == []
    chart = next(item for item in hypr.windows if item.address == "0xchart")
    assert chart.workspace_id == 4


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def test_restore_adopts_the_chart_when_the_next_read_replaces_the_shell():
    found = {
        "tradingview.desktop": DesktopApp("tradingview.desktop", ("tradingview",), startup_wm_class="TradingView"),
    }
    profile = Profile(
        workspace=4,
        make="ASUS",
        model="PA32",
        serial="SBL",
        windows=(SavedWindow(desktop="tradingview.desktop"),),
    )
    hypr = _LateChart(origin=2)
    clock = _Clock()
    reports = restore(profile, hypr, found, wait_s=3, sleep=clock.sleep, now=clock)
    assert any("0xchart" in item and "workspace = '4'" in item for item in hypr.dispatches)
    assert all("0xshell" not in item for item in hypr.dispatches)
    assert any(report.action == "moved" for report in reports)
    assert hypr.execs == 1
    assert clock.t < 0.75


def test_a_pair_that_does_not_fill_the_monitor_is_still_the_split():
    """TradingView is padded to a square. OuGrid splits that square, not the monitor."""
    trading = window("0xtv", "tradingview", 4, 0, 24, width=1536, height=1704)
    grid = window("0xgrid", "OuGrid.App", 4, 1536, 24, width=1536, height=1704)
    work = window("0xwork", "", 4, 0, 24, width=3840, height=2136)

    class Pair:
        def clients(self) -> list[Window]:
            return [trading, grid]

        def dispatch(self, expression: str) -> None:
            raise AssertionError(expression)

    assert _land_on_split(
        Pair(),
        new_address="0xgrid",
        target_address="0xtv",
        target_box=work,
        anchor="0xtv",
        monitor=Monitor(
            id=1,
            make="ASUS",
            model="PA32",
            serial="SBL",
            description="ASUS PA32 SBL",
            name="HDMI-A-1",
            width=3840,
            height=2160,
            reserved=(0, 24, 0, 0),
        ),
        sleep=lambda _seconds: None,
        moved=lambda: (_ for _ in ()).throw(AssertionError("moved")),
    )


def test_the_split_waits_until_the_box_stops_changing():
    sizes = [(10, 10), (20, 20), (30, 30), (40, 40), (40, 40)]

    class Changing:
        def __init__(self) -> None:
            self.reads = 0

        def clients(self) -> list[Window]:
            width, height = sizes[min(self.reads, len(sizes) - 1)]
            self.reads += 1
            return [window("0xa", "foot", 4, 0, 0, width=width, height=height)]

    slept: list[float] = []
    found = _settled(Changing(), "0xa", slept.append)
    assert found is not None
    assert (found.width, found.height) == (40, 40)
    assert slept == [0.05, 0.05, 0.05, 0.05]


def test_a_one_map_app_is_taken_on_the_first_read():
    profile = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    hypr = FakeHypr(spawn_workspace=9)
    clock = _Clock()
    restore(profile, hypr, apps(), wait_s=3, sleep=clock.sleep, now=clock)
    assert clock.t == 0


def test_restore_launches_with_the_workspace_rule_and_moves_the_new_address():
    profile = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    hypr = FakeHypr(spawn_workspace=2)
    reports = restore(profile, hypr, apps(), wait_s=0)
    launch = next(item for item in hypr.dispatches if "exec_cmd" in item)
    assert launch == exec_on_workspace("foot", 9)
    assert "9 silent" in launch
    assert "focus" not in launch
    move = next(item for item in hypr.dispatches if "window.move" in item)
    assert "0xnew" in move
    assert "0xold" not in move
    assert reports[-1].action == "moved"


def test_restore_matches_startup_wm_class_without_using_the_class_as_a_command():
    kate = {"org.kde.kate.desktop": DesktopApp("org.kde.kate.desktop", ("kate",), "kate")}
    assert match_class("Kate", kate).desktop_id == "org.kde.kate.desktop"
    profile = capture([window("0x1", "Kate", 3, 0, 0)], [monitor()], 3, kate)
    hypr = FakeHypr(spawn_class="Kate", spawn_workspace=3)
    reports = restore(profile, hypr, kate, wait_s=0)
    assert reports[0].action == "opened"
    assert "kate" in hypr.dispatches[-1]
    assert "Kate" not in hypr.dispatches[-1]


def test_exec_line_drops_field_codes_and_keeps_the_program():
    assert command_from_exec("dolphin %U") == ("dolphin",)
    assert command_from_exec('env FOO=1 dolphin %f') == ("env", "FOO=1", "dolphin")
    assert command_from_exec("foot --title 100%%") == ("foot", "--title", "100%")


def test_desktop_file_supplies_the_command(tmp_path: Path):
    desktop = tmp_path / "foot.desktop"
    desktop.write_text("[Desktop Entry]\nType=Application\nExec=foot %F\nStartupWMClass=Foot\n", encoding="utf-8")
    loaded = load_apps([tmp_path])
    assert loaded["foot.desktop"].command == "foot"
    assert match_class("Foot", loaded).command == "foot"


def test_profile_round_trip_rejects_symlink_and_geometry(tmp_path: Path):
    profile = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    path = save_profile(tmp_path, "coding", profile)
    loaded = load_profile(tmp_path, "coding")
    assert loaded.windows[0].desktop == "foot.desktop"
    text = path.read_text(encoding="utf-8")
    for forbidden in ("at", "size", "pid", "cmdline", "floating"):
        assert forbidden not in text
    link = tmp_path / "alias.json"
    link.symlink_to(path)
    with pytest.raises(ProfileError):
        load_profile(tmp_path, "alias")
    broken = json.loads(text)
    broken["windows"][0]["pid"] = 4
    path.write_text(json.dumps(broken), encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profile(tmp_path, "coding")


def test_monitors_keep_make_model_serial():
    parsed = monitors_from_json(
        [{"id": 1, "name": "DP-1", "description": "A B C", "make": "A", "model": "B", "serial": "C"}]
    )
    assert (parsed[0].make, parsed[0].model, parsed[0].serial) == ("A", "B", "C")


def test_dispatch_keeps_a_url_whose_path_is_instances():
    command = exec_on_workspace("chromium --new-window https://cloud.vast.ai/instances/", 2)
    request = dispatch_request(command)
    assert request.startswith(b"/dispatch ")
    assert b"https://cloud.vast.ai/instances/" in request
    assert b"hyprctl" not in request


def test_move_does_not_follow_focus():
    expression = move_window("0xabc", 9)
    assert "follow = false" in expression
    assert "focus(" not in expression


def test_capture_records_the_dragged_split_without_pixel_sizes(tmp_path: Path):
    windows = [
        window("0xoug", "foot", 4, 2175, 26, width=897, height=1702),
        window("0xtv", "kate", 4, 0, 26, width=2175, height=1702),
    ]
    profile = capture(windows, [monitor()], 4, apps())
    assert [item.desktop for item in profile.windows] == ["org.kde.kate.desktop", "foot.desktop"]
    assert profile.split is not None
    assert profile.split.direction == "right"
    assert profile.split.ratio == pytest.approx(1.416)
    path = save_profile(tmp_path, "trading", profile)
    text = path.read_text(encoding="utf-8")
    assert "2175" not in text
    assert "1702" not in text
    loaded = load_profile(tmp_path, "trading")
    assert loaded.split is not None
    assert loaded.split.ratio == pytest.approx(1.416)


def test_capture_records_a_vertical_split_and_a_third_tile():
    stacked = [
        window("0x2", "foot", 4, 0, 800, width=1000, height=200),
        window("0x1", "kate", 4, 0, 0, width=1000, height=800),
    ]
    profile = capture(stacked, [monitor()], 4, apps())
    assert profile.split is not None
    assert profile.split.direction == "bottom"
    assert profile.split.ratio == pytest.approx(round(2 * 800 / 1000, 3))
    three = stacked + [window("0x3", "foot", 4, 1000, 0, width=400, height=1000)]
    tree = capture(three, [monitor()], 4, apps())
    assert tree.split is None
    assert isinstance(tree.layout, LayoutSplit)
    assert tree.layout.direction == "right"
    assert tree.layout.ratio == pytest.approx(1.429)
    assert isinstance(tree.layout.first, LayoutSplit)
    assert tree.layout.first.direction == "bottom"
    assert [item.desktop for item in tree.windows] == [
        "org.kde.kate.desktop",
        "foot.desktop",
        "foot.desktop",
    ]


def test_restore_sets_the_split_after_launch_and_returns_focus():
    windows = [
        window("0xtv", "kate", 4, 0, 26, width=2175, height=1702),
        window("0xoug", "foot", 4, 2175, 26, width=897, height=1702),
    ]
    profile = capture(windows, [monitor()], 4, apps())
    hypr = FakeHypr(spawn_workspace=4, origin=2)
    reports = restore(profile, hypr, apps(), wait_s=0)
    launches = [item for item in hypr.dispatches if "exec_cmd" in item]
    assert len(launches) == 2
    assert all("focus" not in item for item in launches)
    second = hypr.dispatches.index(launches[-1])
    assert hypr.dispatches.index(next(item for item in hypr.dispatches if "splitratio" in item)) > second
    assert hypr.dispatches[-1] == "hl.dsp.focus({ workspace = '2' })"
    assert not any(
        item.startswith("hl.dsp.focus({ window") and hypr.dispatches.index(item) < second
        for item in hypr.dispatches
    )
    assert reports[-1].action == "split"


def test_capture_workspace_of_six_keeps_every_split_ratio(tmp_path: Path):
    """Workspace 3 on 2026-11-26: Kate and five Dolphins, every border even."""
    windows = [
        window("0xkate", "org.kde.kate", 3, 0, 35, width=1920, height=1063),
        window("0xumi", "org.kde.dolphin", 3, 1920, 35, width=960, height=1063),
        window("0xstaging", "org.kde.dolphin", 3, 2880, 35, width=960, height=1063),
        window("0xabf", "org.kde.dolphin", 3, 0, 1098, width=1920, height=1062),
        window("0xud", "org.kde.dolphin", 3, 1920, 1098, width=960, height=1062),
        window("0xabf2", "org.kde.dolphin", 3, 2880, 1098, width=960, height=1062),
    ]
    profile = capture(windows, [monitor()], 3, _dolphin_apps())
    assert [item.desktop for item in profile.windows] == [
        "org.kde.kate.desktop",
        "org.kde.dolphin.desktop",
        "org.kde.dolphin.desktop",
        "org.kde.dolphin.desktop",
        "org.kde.dolphin.desktop",
        "org.kde.dolphin.desktop",
    ]
    root = profile.layout
    assert isinstance(root, LayoutSplit)
    assert (root.direction, root.ratio) == ("right", 1.0)
    assert isinstance(root.first, LayoutSplit)
    assert (root.first.direction, root.first.ratio) == ("bottom", 1.0)
    assert isinstance(root.second, LayoutSplit)
    assert (root.second.direction, root.second.ratio) == ("bottom", 1.0)
    plan = placement_plan(root)
    assert [(step.leaf, step.target, step.direction) for step in plan] == [
        (0, None, None),
        (2, 0, "right"),
        (1, 0, "bottom"),
        (4, 2, "bottom"),
        (3, 2, "right"),
        (5, 4, "right"),
    ]
    path = save_profile(tmp_path, "workspace3", profile)
    text = path.read_text(encoding="utf-8")
    for forbidden in ("1920", "1063", "2880", "1098"):
        assert forbidden not in text
    loaded = load_profile(tmp_path, "workspace3")
    assert isinstance(loaded.layout, LayoutSplit)
    assert loaded.layout.second.ratio == 1.0


def test_capture_keeps_a_dragged_ratio_inside_a_group():
    windows = [
        window("0xkate", "org.kde.kate", 3, 0, 35, width=1920, height=1063),
        window("0xumi", "org.kde.dolphin", 3, 1920, 35, width=1200, height=1063),
        window("0xstaging", "org.kde.dolphin", 3, 3120, 35, width=720, height=1063),
        window("0xabf", "org.kde.dolphin", 3, 0, 1098, width=1920, height=1062),
        window("0xud", "org.kde.dolphin", 3, 1920, 1098, width=960, height=1062),
        window("0xabf2", "org.kde.dolphin", 3, 2880, 1098, width=960, height=1062),
    ]
    profile = capture(windows, [monitor()], 3, _dolphin_apps())
    root = profile.layout
    assert isinstance(root, LayoutSplit)
    assert isinstance(root.second, LayoutSplit)
    assert isinstance(root.second.first, LayoutSplit)
    assert root.second.first.direction == "right"
    assert root.second.first.ratio == pytest.approx(1.25)


def test_even_columns_pick_the_middle_cut():
    windows = [
        window("0xa", "kate", 1, 0, 0, width=100, height=100),
        window("0xb", "foot", 1, 100, 0, width=100, height=100),
        window("0xc", "foot", 1, 200, 0, width=100, height=100),
    ]
    profile = capture(windows, [monitor()], 1, apps())
    root = profile.layout
    assert isinstance(root, LayoutSplit)
    assert root.direction == "right"
    assert root.ratio == pytest.approx(0.667)
    assert isinstance(root.first, LayoutLeaf)
    assert isinstance(root.second, LayoutSplit)
    assert root.second.ratio == pytest.approx(1.0)


def test_restore_moves_a_window_onto_the_leaf_it_splits_and_returns_focus():
    windows = [
        window("0xa", "kate", 5, 0, 0, width=200, height=100),
        window("0xb", "foot", 5, 200, 0, width=100, height=100),
        window("0xc", "foot", 5, 200, 100, width=100, height=100),
    ]
    profile = capture(windows, [monitor()], 5, apps())
    assert isinstance(profile.layout, LayoutSplit)
    assert profile.layout.direction == "right"
    hypr = FakeHypr(spawn_workspace=5, origin=2, spawn_width=80, spawn_height=80, spawn_gap=400)
    reports = restore(profile, hypr, apps(), wait_s=0)
    launches = [item for item in hypr.dispatches if "exec_cmd" in item]
    assert len(launches) == 3
    assert all("focus" not in item for item in launches)
    moves = [item for item in hypr.dispatches if "direction = " in item]
    assert moves
    assert any("splitratio" in item for item in hypr.dispatches)
    assert hypr.dispatches[-1] == "hl.dsp.focus({ workspace = '2' })"
    assert any(report.action == "split" for report in reports)
    exec_at = [index for index, item in enumerate(hypr.dispatches) if "exec_cmd" in item]
    # The first window is the anchor. The first split is arranged after the second launch.
    between = hypr.dispatches[exec_at[1] + 1 : exec_at[2]]
    assert any(item.startswith("hl.dsp.focus({ workspace = '2' })") for item in between)


def test_capture_keeps_a_dolphin_folder_and_a_kate_session(tmp_path: Path):
    folder = tmp_path / "Umi Yatsugake"
    folder.mkdir()
    other = tmp_path / "STAGING"
    other.mkdir()
    windows = [
        window("0xkate", "org.kde.kate", 3, 0, 0, width=200, height=100, pid=11),
        window("0xumi", "org.kde.dolphin", 3, 200, 0, width=100, height=100, pid=22),
        window("0xstaging", "org.kde.dolphin", 3, 200, 100, width=100, height=100, pid=33),
    ]
    contexts = {
        "0xkate": WindowContext(session="JAVjasna"),
        "0xumi": WindowContext(directory=str(folder)),
        "0xstaging": WindowContext(directory=str(other)),
    }
    profile = capture(windows, [monitor()], 3, _dolphin_apps(), contexts)
    assert profile.windows[0].session == "JAVjasna"
    assert profile.windows[1].directory == str(folder)
    assert profile.windows[2].directory == str(other)
    path = save_profile(tmp_path, "workspace3", profile)
    text = path.read_text(encoding="utf-8")
    assert "JAVjasna" in text
    assert "Umi Yatsugake" in text
    assert "pid" not in text
    loaded = load_profile(tmp_path, "workspace3")
    hypr = FakeHypr(spawn_workspace=3, origin=2, spawn_width=80, spawn_height=80, spawn_gap=400)
    restore(loaded, hypr, _dolphin_apps(), wait_s=0)
    launches = [item for item in hypr.dispatches if "exec_cmd" in item]
    assert len(launches) == 3
    assert all("focus" not in item for item in launches)
    assert any("--start JAVjasna" in item and "kate" in item for item in launches)
    assert any("--new-window" in item and "Umi Yatsugake" in item for item in launches)
    assert any("--new-window" in item and str(other) in item for item in launches)
    assert "cmdline" not in text


def test_directory_and_session_reject_a_path_trick(tmp_path: Path):
    profile = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    path = save_profile(tmp_path, "coding", profile)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["windows"][0]["directory"] = "/tmp/../etc"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profile(tmp_path, "coding")
    payload["windows"][0].pop("directory")
    payload["windows"][0]["session"] = "JAVjasna/../../x"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profile(tmp_path, "coding")
    assert check_directory("/mnt/bundleofjoy/Media/STAGING") == "/mnt/bundleofjoy/Media/STAGING"


class _Tree:
    """One accessibility tree. ``children`` is not read for a file list."""

    turned_on = False

    def __init__(self) -> None:
        self.child_reads: list[str] = []
        self.nodes = {
            (" :1", "/app"): ("application", "dolphin", "", 1, [(" :1", "/frame")]),
            (" :1", "/frame"): (
                "frame",
                "Umi — Dolphin",
                "",
                3,
                [(" :1", "/files"), (" :1", "/tabs"), (" :1", "/go")],
            ),
            (" :1", "/files"): ("list", "files", "", 40, [(" :1", "/row")]),
            (" :1", "/row"): ("table cell", "secret", "", 0, []),
            (" :1", "/tabs"): ("page tab list", "Umi", "", 1, [(" :1", "/tab")]),
            (" :1", "/tab"): ("page tab", "Umi", "/tmp/not-the-shown-folder", 0, []),
            (" :1", "/go"): (
                "push button",
                "Go to Location on Path",
                "<html><tt>/mnt/shown</tt></html>",
                0,
                [],
            ),
        }

    def root_children(self, timeout: float):
        del timeout
        return [(" :1", "/app")]

    def name(self, dest: str, path: str, timeout: float) -> str:
        del timeout
        return self.nodes[(dest, path)][1]

    def pid(self, dest: str, timeout: float) -> int:
        del dest, timeout
        return 7

    def describe(self, dest: str, path: str, timeout: float):
        del timeout
        role, name, description, count, _kids = self.nodes[(dest, path)]
        return role, name, description, count

    def children(self, dest: str, path: str, timeout: float):
        del dest, timeout
        self.child_reads.append(path)
        return list(self.nodes[(" :1", path)][4])


def test_dolphin_walk_reads_the_location_and_skips_the_file_list():
    tree = _Tree()
    found = collect(tree, {7}, now=lambda: 0.0, sleep=lambda _seconds: None)
    assert found[7].location == "<html><tt>/mnt/shown</tt></html>"
    assert "/files" not in tree.child_reads
    assert "/row" not in tree.child_reads


def test_a_profile_without_a_folder_does_not_open_accessibility(monkeypatch):
    def boom(_pids):
        raise AssertionError("accessibility walk")

    monkeypatch.setattr("berth.context.dolphin_views", boom)
    live = window("0xd", "org.kde.dolphin", 1, 0, 0, pid=7)
    assert read_contexts([live], ContextNeed(directories=False, sessions=False, urls=False)) == {}
    profile = Profile(
        workspace=1,
        make="ASUS",
        model="PA32",
        serial="SBL",
        windows=(SavedWindow(desktop="chromium.desktop", urls=("https://x.com/home",)),),
    )
    need = context_need(profile)
    assert need.directories is False
    assert need.sessions is False
    assert need.urls is True
    desk = Profile(
        workspace=0,
        make="ASUS",
        model="PA32",
        serial="SBL",
        windows=(),
        kind="desk",
        workspaces=(
            WorkspaceSave(
                workspace=3,
                windows=(SavedWindow(desktop="org.kde.dolphin.desktop", directory="/mnt/shown"),),
            ),
        ),
    )
    assert context_need(desk).directories is True


def test_the_location_tip_is_the_open_folder(tmp_path, monkeypatch):
    folder = tmp_path / "Umi"
    folder.mkdir()
    monkeypatch.setattr(
        "berth.context.dolphin_views",
        lambda _pids: {9: DolphinView(
            location=f"<html><tt>{folder}</tt></html>",
            tabs=(("other", "/tmp"),),
        )},
    )
    found = read_contexts([window("0xd", "org.kde.dolphin", 1, 0, 0, pid=9)])
    assert found["0xd"].directory == str(folder)


def test_a_lone_window_is_snapshotted_as_the_work_area():
    """Omarchy pads a single window to a square. The dwindle node is the work area."""
    square = window("0xkate", "org.kde.kate", 3, 858, 35, width=2125, height=2125)
    screen = Monitor(
        id=1,
        make="ASUS",
        model="PA32",
        serial="SBL",
        description="ASUS PA32 SBL",
        name="HDMI-A-1",
        width=3840,
        height=2160,
        reserved=(0, 35, 0, 0),
    )
    snapshot = _node_box(square, [square], screen)
    assert (snapshot.x, snapshot.y, snapshot.width, snapshot.height) == (0, 35, 3840, 2125)
    left = window("0xkate", "org.kde.kate", 3, 0, 35, width=1920, height=2125)
    right = window("0xdolphin", "org.kde.dolphin", 3, 1920, 35, width=1920, height=2125)
    assert partitions(snapshot, left, right)
    assert not partitions(square, left, right)
    # A second tiled window is the node Hyprland reports.
    assert _node_box(left, [left, right], screen) is left


def test_a_shared_edge_is_not_a_sibling_split():
    """The window that split Kate can touch the full-height leaf beside it."""
    kate = window("0xkate", "kate", 3, 0, 35, width=1920, height=531)
    beside = window("0xnew", "dolphin", 3, 960, 35, width=960, height=531)
    column = window("0xud", "dolphin", 3, 1920, 35, width=1920, height=2125)
    assert abuts(beside, column)
    assert not partitions(column, beside, column)
    top = window("0xtop", "dolphin", 3, 1920, 35, width=1920, height=1062)
    bottom = window("0xbot", "dolphin", 3, 1920, 1097, width=1920, height=1063)
    assert partitions(column, top, bottom)


def test_restore_does_not_aim_until_the_boxes_partition_the_snapshot():
    """An occupied workspace that is already the saved tree is not rearranged."""
    windows = [
        window("0xa", "kate", 5, 0, 0, width=100, height=100),
        window("0xb", "foot", 5, 100, 0, width=100, height=200),
    ]
    profile = capture(windows, [monitor()], 5, apps())
    hypr = FakeHypr(origin=2)
    hypr.windows = [
        window("0xlive-a", "kate", 5, 0, 0, width=100, height=100),
        window("0xlive-b", "foot", 5, 100, 0, width=100, height=200),
    ]
    reports = restore(profile, hypr, apps(), wait_s=0)
    assert [report.line() for report in reports] == ["existing restore already matched"]
    assert hypr.dispatches == []


def test_restore_keeps_a_split_that_already_fills_the_work_area():
    """Two open windows already are the saved split. Their boxes are the halves, not the pre-split leaf."""
    screen = Monitor(
        id=1,
        make="ASUS",
        model="PA32",
        serial="SBL",
        description="ASUS PA32 SBL",
        name="HDMI-A-1",
        width=3840,
        height=2160,
        reserved=(0, 35, 0, 0),
    )
    left = window("0xwarp", "foot", 2, 0, 35, width=1920, height=2125)
    right = window("0xpage", "kate", 2, 1920, 35, width=1920, height=2125)
    profile = capture([left, right], [screen], 2, apps())
    hypr = FakeHypr(origin=2)
    hypr.monitors = lambda: [screen]
    hypr.windows = [
        window("0xwarp", "foot", 2, 0, 35, width=1920, height=2125),
        window("0xpage", "kate", 2, 1920, 35, width=1920, height=2125),
    ]
    reports = restore(profile, hypr, apps(), wait_s=0)
    assert [report.line() for report in reports] == ["existing restore already matched"]
    assert hypr.dispatches == []


def test_restore_does_not_set_the_ratio_when_the_move_only_shares_an_edge():
    """A different occupied tree is left where it is."""
    windows = [
        window("0xa", "kate", 5, 0, 0, width=100, height=100),
        window("0xb", "foot", 5, 100, 0, width=100, height=200),
    ]
    profile = capture(windows, [monitor()], 5, apps())
    hypr = FakeHypr(origin=2, shrink=False)
    hypr.windows = [
        window("0xlive-a", "kate", 5, 0, 0, width=100, height=100),
        window("0xlive-b", "foot", 5, 0, 100, width=100, height=200),
    ]
    reports = restore(profile, hypr, apps(), wait_s=0)
    assert [report.line() for report in reports] == ["cannot properly restore, kept occupied layout"]
    assert hypr.dispatches == []


def test_restore_matches_the_dolphin_folder_and_the_kate_session(tmp_path: Path):
    umi = tmp_path / "Umi"
    staging = tmp_path / "STAGING"
    umi.mkdir()
    staging.mkdir()
    saved = [
        window("0xumi", "org.kde.dolphin", 3, 0, 0, width=100, height=100, pid=1),
        window("0xstaging", "org.kde.dolphin", 3, 100, 0, width=100, height=100, pid=2),
    ]
    recorded = {
        "0xumi": WindowContext(directory=str(umi)),
        "0xstaging": WindowContext(directory=str(staging)),
    }
    profile = capture(saved, [monitor()], 3, _dolphin_apps(), recorded)
    hypr = FakeHypr(origin=2)
    hypr.windows = [
        window("0xstaging", "org.kde.dolphin", 3, 0, 0, width=100, height=100, pid=2),
        window("0xumi", "org.kde.dolphin", 3, 100, 0, width=50, height=100, pid=1),
    ]
    reports = restore(
        profile,
        hypr,
        _dolphin_apps(),
        wait_s=0,
        contexts={
            "0xstaging": WindowContext(directory=str(staging)),
            "0xumi": WindowContext(directory=str(umi)),
        },
    )
    assert [report.line() for report in reports] == ["cannot properly restore, kept occupied layout"]
    assert hypr.dispatches == []

    kate_profile = capture(
        [window("0xk", "kate", 9, 0, 0, pid=8)],
        [monitor()],
        9,
        apps(),
        {"0xk": WindowContext(session="JAVjasna")},
    )
    kate_hypr = FakeHypr()
    kate_hypr.windows = [
        window("0xother", "kate", 2, 0, 0, pid=8),
        window("0xjas", "kate", 4, 10, 0, pid=9),
    ]
    restore(
        kate_profile,
        kate_hypr,
        apps(),
        wait_s=0,
        contexts={
            "0xother": WindowContext(session="notes"),
            "0xjas": WindowContext(session="JAVjasna"),
        },
    )
    assert any("0xjas" in item and "window.move" in item for item in kate_hypr.dispatches)
    assert all("0xother" not in item for item in kate_hypr.dispatches)


def test_restore_grows_the_workspace3_tree_when_spawn_splits_the_window_under_the_cursor():
    """Silent spawn splits the leaf under the cursor. The ratio is set on the saved leaf."""
    windows = [
        window("0xkate", "org.kde.kate", 3, 0, 35, width=1920, height=1063),
        window("0xabf", "org.kde.dolphin", 3, 0, 1098, width=1920, height=1062),
        window("0xumi", "org.kde.dolphin", 3, 1920, 35, width=960, height=1063),
        window("0xstaging", "org.kde.dolphin", 3, 2880, 35, width=960, height=1063),
        window("0xud", "org.kde.dolphin", 3, 1920, 1098, width=960, height=1062),
        window("0xabf2", "org.kde.dolphin", 3, 2880, 1098, width=960, height=1062),
    ]
    profile = capture(windows, [monitor()], 3, _dolphin_apps())
    for cursor in ((50, 50), (3000, 1200)):
        hypr = DwindleHypr(cursor=cursor, origin=2)
        reports = restore(profile, hypr, _dolphin_apps(), wait_s=0)
        assert [report.action for report in reports if report.action == "could not place"] == []
        assert sum(report.action == "split" for report in reports) == 5
        boxes = {leaf.address: leaf.box for leaf in hypr.tree.leaves}
        assert set(hypr.spawned) == set(boxes)
        # Plan order: Kate, Umi, Name/ABF, UD_Download, STAGING, _UD/ABF.
        kate, umi, name, download, staging, other = (boxes[address] for address in hypr.spawned)
        assert kate[0] < umi[0]
        assert name[1] > kate[1]
        assert staging[0] > umi[0]
        assert download[1] > umi[1]
        assert other[0] > download[0]
        assert _same_column(kate, name)
        assert _same_row(umi, staging)
        assert _same_row(download, other)


def test_a_missing_kate_splits_the_dolphin_that_kept_its_column():
    """Closing only Kate leaves _Name as the left column. Kate returns above it."""
    windows = [
        window("0xkate", "org.kde.kate", 3, 0, 35, width=1920, height=1063),
        window("0xabf", "org.kde.dolphin", 3, 0, 1098, width=1920, height=1062),
        window("0xumi", "org.kde.dolphin", 3, 1920, 35, width=960, height=1063),
        window("0xstaging", "org.kde.dolphin", 3, 2880, 35, width=960, height=1063),
        window("0xud", "org.kde.dolphin", 3, 1920, 1098, width=960, height=1062),
        window("0xabf2", "org.kde.dolphin", 3, 2880, 1098, width=960, height=1062),
    ]
    profile = capture(windows, [monitor()], 3, _dolphin_apps())
    assert isinstance(profile.layout, LayoutSplit)
    plan = insertion_plan(profile.layout, {1, 2, 3, 4, 5})
    assert plan is not None
    assert [(step.leaf, step.target, step.direction, step.as_second) for step in plan] == [
        (0, 1, "bottom", False),
    ]
    name_only = insertion_plan(profile.layout, {0, 2, 3, 4, 5})
    assert name_only is not None
    assert [(step.leaf, step.target, step.direction, step.as_second) for step in name_only] == [
        (1, 0, "bottom", True),
    ]
    assert insertion_plan(profile.layout, {2, 3, 4, 5}) is None

    hypr = DwindleHypr(cursor=(50, 50), origin=2)
    built = restore(profile, hypr, _dolphin_apps(), wait_s=0)
    assert [report.action for report in built if report.action == "could not place"] == []
    kate_address, _umi, name_address, download, staging, other = hypr.spawned
    right_before = {
        address: list(hypr.tree.find(address).box)
        for address in (download, staging, other, hypr.spawned[1])
    }
    hypr.tree.remove(kate_address)
    hypr.force_split = 2
    reports = restore(profile, hypr, _dolphin_apps(), wait_s=0)
    assert [report.action for report in reports if report.action == "could not place"] == []
    assert sum(report.action == "opened" for report in reports) == 1
    fresh = hypr.spawned[-1]
    kate = hypr.tree.find(fresh).box
    name = hypr.tree.find(name_address).box
    assert _same_column(kate, name)
    assert kate[1] < name[1]
    for address, box in right_before.items():
        assert hypr.tree.find(address).box == box


def _same_column(one: list[float], other: list[float]) -> bool:
    return abs(one[0] - other[0]) <= 2 and abs(one[2] - other[2]) <= 2


def _same_row(one: list[float], other: list[float]) -> bool:
    return abs(one[1] - other[1]) <= 2 and abs(one[3] - other[3]) <= 2


def _chromium_apps() -> dict[str, DesktopApp]:
    found = apps()
    found["chromium.desktop"] = DesktopApp("chromium.desktop", ("chromium",), "chromium")
    return found


def _pickle_string(text: str) -> bytes:
    raw = text.encode("utf-8")
    payload = struct.pack("<i", len(raw)) + raw
    return payload + b"\x00" * ((4 - len(payload) % 4) % 4)


def _pickle_string16(text: str) -> bytes:
    raw = text.encode("utf-16-le")
    payload = struct.pack("<i", len(text)) + raw
    return payload + b"\x00" * ((4 - len(payload) % 4) % 4)


def _navigation_command(tab_id: int, index: int, url: str, title: str) -> bytes:
    body = struct.pack("<ii", tab_id, index) + _pickle_string(url) + _pickle_string16(title)
    payload = struct.pack("<I", len(body)) + body
    return struct.pack("<HB", len(payload) + 1, 6) + payload


def _id_command(command: int, first: int, second: int) -> bytes:
    payload = struct.pack("<ii", first, second)
    return struct.pack("<HB", len(payload) + 1, command) + payload


def _storage_command(tab_id: int, storage_id: str) -> bytes:
    body = struct.pack("<i", tab_id) + _pickle_string(storage_id)
    payload = struct.pack("<I", len(body)) + body
    return struct.pack("<HB", len(payload) + 1, 19) + payload


_SUB = "85584d42_01de_4d41_81b4_ec98c8421cff"
_CLIP1 = "46f25fa3_b9dc_424b_b8ff_dad384044a8b"
_CLIP2 = "1554d4b5_edc4_42f1_a312_dadb11c43b3e"
_NEW = "ddc6dca9_0176_4367_9ecf_b1c1301a16af"
_SHOW = "a29fcdfd_5669_47ca_b48a_9326687f3727"
_GROK1 = "fd248dd0_a75f_42a7_890f_f3bafdd39d49"
_GROK2 = "2398a6ba_d612_4ff8_9fab_b08e7f603920"
_VAST = "17e0087b_c509_489d_977b_cf788bf7097f"
_CLOSED = "19aefa2f_810d_4e1e_87ea_da63e779c3e4"


def _session_bytes() -> bytes:
    """Two live windows, a closed tab, a popup, and urls that must not be stored."""
    parts = [
        b"SNSS" + struct.pack("<i", 3),
        _id_command(0, 1, 10),
        _id_command(2, 10, 0),
        _navigation_command(10, 0, "https://example.com/old", "Old"),
        _storage_command(10, _CLOSED),
        _id_command(16, 10, 0),
        struct.pack("<HB", 1, 255),
        _id_command(0, 7, 1),
        _id_command(2, 1, 0),
        _navigation_command(1, 0, "https://example.com/watch", "A talk - YouTube"),
        _navigation_command(1, 1, "javascript:alert(1)", "Script"),
        _storage_command(1, _SUB),
        _id_command(7, 1, 0),
        _id_command(0, 7, 2),
        _id_command(2, 2, 1),
        _navigation_command(2, 0, "file:///tmp/secret", "Local"),
        _navigation_command(2, 4, "https://example.com/next", "Next"),
        _storage_command(2, _CLIP1),
        _prune(2),
        _id_command(7, 2, 4),
        _id_command(8, 7, 0),
        _id_command(9, 7, 0),
        _id_command(0, 8, 3),
        _id_command(2, 3, 0),
        _navigation_command(3, 0, "https://example.org/one", "Vast"),
        _storage_command(3, _SHOW),
        _id_command(0, 8, 4),
        _id_command(2, 4, 1),
        _navigation_command(4, 0, "https://user:secret@example.org/hidden", "Hidden"),
        _navigation_command(4, 1, "https://example.org/two", "Other"),
        _storage_command(4, _VAST),
        _id_command(8, 8, 1),
        _id_command(9, 8, 0),
        _id_command(0, 9, 5),
        _navigation_command(5, 0, "https://example.net/popup", "Popup"),
        _id_command(9, 9, 1),
    ]
    return b"".join(parts)


def _prune(tab_id: int) -> bytes:
    """Drop navigation index 0 and shift the later entry down."""
    payload = struct.pack("<iii", tab_id, 0, 1)
    return struct.pack("<HB", len(payload) + 1, 24) + payload


def test_chromium_session_keeps_each_windows_http_tabs():
    parsed = parse_session(_session_bytes())
    assert parsed is not None
    assert [(item.window_id, item.title, item.urls, item.storage_ids) for item in parsed] == [
        (7, "A talk - YouTube", ("https://example.com/watch", "https://example.com/next"), (_SUB, _CLIP1)),
        (8, "Other", ("https://example.org/one", "https://example.org/two"), (_SHOW, _VAST)),
    ]
    youtube = window("0xy", "chromium", 1, 0, 0, title="A talk - YouTube")
    vast = window("0xv", "chromium", 2, 0, 0, title="Other - Chromium")
    same = window("0xs", "chromium", 1, 10, 0, title="A talk - YouTube")
    assert urls_for_windows([youtube, vast], _session_bytes()) == {
        "0xy": ("https://example.com/watch", "https://example.com/next"),
        "0xv": ("https://example.org/one", "https://example.org/two"),
    }
    assert urls_for_windows([youtube, same], _session_bytes()) == {}


def test_chromium_title_count_is_not_part_of_the_match():
    from berth.tabs import _hypr_title

    assert _hypr_title("(337) YubiKey Setup - YouTube - Chromium") == "YubiKey Setup - YouTube"
    assert _hypr_title("Jasna Server - Chromium") == "Jasna Server"
    counted = b"".join(
        [
            b"SNSS" + struct.pack("<i", 3),
            struct.pack("<HB", 1, 255),
            _id_command(0, 7, 1),
            _id_command(2, 1, 0),
            _navigation_command(1, 0, "https://example.com/watch", "(340) Even Your YubiKey - YouTube"),
            _id_command(8, 7, 0),
            _id_command(0, 8, 2),
            _id_command(2, 2, 0),
            _navigation_command(2, 0, "https://example.com/post", "(1) Jason Fried / X"),
            _id_command(8, 8, 0),
        ]
    )
    youtube = window("0xy", "chromium", 1, 0, 0, title="(342) Even Your YubiKey - YouTube - Chromium")
    posted = window("0xj", "chromium", 1, 10, 0, title="Jason Fried / X - Chromium")
    paired = chromium_windows_for([youtube, posted], counted)
    assert paired["0xy"].urls == ("https://example.com/watch",)
    assert paired["0xj"].urls == ("https://example.com/post",)


def test_one_leftover_chromium_window_keeps_its_id_when_the_title_lags():
    youtube = window("0xy", "chromium", 1, 0, 0, title="A talk - YouTube")
    moved = window("0xv", "chromium", 2, 0, 0, title="A different clip - Chromium")
    paired = chromium_windows_for([youtube, moved], _session_bytes())
    assert paired["0xy"].window_id == 7
    assert paired["0xv"].window_id == 8
    assert chromium_windows_for(
        [youtube, moved, window("0x3", "chromium", 2, 0, 0, title="Third")],
        _session_bytes(),
    ) == {"0xy": paired["0xy"]}


def test_session_dir_rejects_a_symlink_and_reads_the_newest_marked_file(tmp_path: Path):
    home = tmp_path / "home"
    sessions = home / ".config" / "chromium" / "Default" / "Sessions"
    sessions.mkdir(parents=True)
    (sessions / "Tabs_1").write_bytes(b"SNSS")
    (sessions / "Session_1").write_bytes(_session_bytes())
    newer = sessions / "Session_2"
    newer.write_bytes(b"SNSS" + struct.pack("<i", 3) + _id_command(0, 1, 1))
    assert chromium_session_dir(home) == sessions
    assert read_current_session(sessions) == _session_bytes()
    linked = tmp_path / "linked-home"
    linked.mkdir()
    config = linked / ".config"
    config.mkdir()
    (config / "chromium").symlink_to(home / ".config" / "chromium")
    assert chromium_session_dir(linked) is None


_TALK = ("https://example.com/watch", "https://example.com/next")
_SHOW_URLS = ("https://example.org/one", "https://example.org/two")
_VAST_URLS = ("https://example.net/vast",)


def test_dolphin_location_tip_is_the_visible_folder(tmp_path):
    from berth.context import _path_in_location_tip

    folder = tmp_path / "Screenshots"
    folder.mkdir()
    text = f"<html>Go to any location on the path ‘<tt>{folder}</tt>’</html>"
    assert _path_in_location_tip(text) == str(folder)
    assert _path_in_location_tip("Home") is None


def test_profile_stores_chromium_urls_and_rejects_other_schemes(tmp_path: Path):
    with pytest.raises(ProfileError):
        check_url("file:///tmp/secret")
    with pytest.raises(ProfileError):
        check_url("javascript:alert(1)")
    with pytest.raises(ProfileError):
        check_url("--new-window")
    with pytest.raises(ProfileError):
        check_url("https://user:secret@example.com/a")
    profile = capture(
        [window("0x1", "chromium", 1, 0, 0)],
        [monitor()],
        1,
        _chromium_apps(),
        {"0x1": WindowContext(chromium_tabs=(_SUB, _CLIP1), urls=_TALK)},
    )
    path = save_profile(tmp_path, "pages", profile)
    loaded = load_profile(tmp_path, "pages")
    assert loaded.windows[0].urls == _TALK
    assert loaded.windows[0].chromium_tabs is None
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert "chromium_tabs" not in payload["windows"][0]
    assert "chromium_id" not in payload["windows"][0]
    payload["windows"][0]["urls"] = ["file:///tmp/secret"]
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profile(tmp_path, "pages")


def test_restore_moves_a_chromium_window_with_the_same_tabs():
    """The same URL list is the window. Another Chromium window stays put."""
    on_one = [
        window("0xy", "chromium", 1, 0, 0),
        window("0xc", "chromium", 1, 100, 0),
    ]
    profile_one = capture(
        on_one,
        [monitor()],
        1,
        _chromium_apps(),
        {
            "0xy": WindowContext(urls=_TALK),
            "0xc": WindowContext(urls=_SHOW_URLS),
        },
    )
    assert [item.urls for item in profile_one.windows] == [_TALK, _SHOW_URLS]
    hypr = FakeHypr(origin=4)
    hypr.windows = [
        window("0xvast", "chromium", 4, 0, 0),
        window("0xshow", "chromium", 5, 0, 0),
        window("0xtalk", "chromium", 4, 10, 0),
    ]
    reports = restore(
        profile_one,
        hypr,
        _chromium_apps(),
        wait_s=0,
        contexts={
            "0xvast": WindowContext(urls=_VAST_URLS),
            "0xshow": WindowContext(urls=_SHOW_URLS),
            "0xtalk": WindowContext(urls=_TALK),
        },
    )
    assert all("exec_cmd" not in item for item in hypr.dispatches)
    moves = [item for item in hypr.dispatches if "window.move" in item]
    assert any("0xtalk" in item and "workspace = '1'" in item for item in moves)
    assert any("0xshow" in item and "workspace = '1'" in item for item in moves)
    assert all("0xvast" not in item for item in hypr.dispatches)
    assert [report.action for report in reports] == ["moved", "moved"]

    profile_two = capture(
        [window("0xv", "chromium", 2, 0, 0)],
        [monitor()],
        2,
        _chromium_apps(),
        {"0xv": WindowContext(urls=_VAST_URLS)},
    )
    other = FakeHypr(origin=1)
    other.windows = [
        window("0xtalk", "chromium", 1, 0, 0),
        window("0xshow", "chromium", 1, 100, 0),
        window("0xvast", "chromium", 9, 0, 0),
    ]
    restore(
        profile_two,
        other,
        _chromium_apps(),
        wait_s=0,
        contexts={
            "0xtalk": WindowContext(urls=_TALK),
            "0xshow": WindowContext(urls=_SHOW_URLS),
            "0xvast": WindowContext(urls=_VAST_URLS),
        },
    )
    assert all("exec_cmd" not in item for item in other.dispatches)
    assert any("0xvast" in item and "workspace = '2'" in item for item in other.dispatches)
    assert all("0xtalk" not in item and "0xshow" not in item for item in other.dispatches)


def test_chromium_tab_window_can_map_after_five_seconds():
    """Several real tabs stay unmapped after the launcher has exited."""
    profile = capture(
        [window("0xv", "chromium", 2, 0, 0)],
        [monitor()],
        2,
        _chromium_apps(),
        {"0xv": WindowContext(urls=_TALK)},
    )
    hypr = _HoldChromium(spawn_workspace=2, spawn_class="chromium")
    clock = _Clock()

    def sleep(seconds: float) -> None:
        clock.sleep(seconds)
        if clock.t >= 6 and not hypr.windows:
            hypr.windows.append(window("0xlate", "chromium", 2, 0, 0, width=80, height=80))

    reports = restore(profile, hypr, _chromium_apps(), sleep=sleep, now=clock)
    assert [report.line() for report in reports if report.action == "could not place"] == []
    assert any(report.action == "opened" for report in reports)
    assert clock.t >= 6


def test_restore_opens_a_chromium_window_while_another_is_already_running():
    """Workspace 2's Chromium window does not block workspace 1's tabs."""
    profile = capture(
        [
            window("0xy", "chromium", 1, 0, 0),
            window("0xg", "chromium", 1, 100, 0),
        ],
        [monitor()],
        1,
        _chromium_apps(),
        {
            "0xy": WindowContext(urls=_TALK),
            "0xg": WindowContext(urls=_SHOW_URLS),
        },
    )
    hypr = FakeHypr(spawn_workspace=4, origin=4)
    hypr.windows = [window("0xjasna", "chromium", 2, 0, 0)]
    reports = restore(
        profile,
        hypr,
        _chromium_apps(),
        wait_s=0,
        contexts={"0xjasna": WindowContext(urls=_VAST_URLS)},
    )
    launches = [item for item in hypr.dispatches if "exec_cmd" in item]
    assert len(launches) == 2
    assert all("--new-window" in item and "1 silent" in item for item in launches)
    assert any("https://example.com/watch" in item for item in launches)
    assert any("https://example.org/one" in item for item in launches)
    assert all("0xjasna" not in item for item in hypr.dispatches)
    assert [report.action for report in reports if report.action == "could not place"] == []


def test_restore_launches_chromium_on_the_saved_workspace():
    profile = capture(
        [window("0xv", "chromium", 2, 0, 0)],
        [monitor()],
        2,
        _chromium_apps(),
        {"0xv": WindowContext(urls=_TALK)},
    )
    hypr = FakeHypr(spawn_workspace=4, origin=4)
    reports = restore(profile, hypr, _chromium_apps(), wait_s=0)
    launch = next(item for item in hypr.dispatches if "exec_cmd" in item)
    assert "--new-window" in launch
    assert "2 silent" in launch
    assert "https://example.com/watch" in launch
    assert "https://example.com/next" in launch
    assert any("0xnew" in item and "workspace = '2'" in item for item in hypr.dispatches)
    assert reports[-1].action == "moved"


def test_desk_opens_each_chromium_window_on_its_workspace():
    found = _chromium_apps()
    windows = [
        window("0xa", "chromium", 1, 0, 0),
        window("0xb", "chromium", 2, 0, 0),
    ]
    desk = capture_desk(
        windows,
        [monitor()],
        1,
        found,
        {"0xa": WindowContext(urls=_TALK), "0xb": WindowContext(urls=_SHOW_URLS)},
    )
    hypr = FakeHypr(spawn_workspace=4, origin=4)
    restore(desk, hypr, found, wait_s=0)
    launches = [item for item in hypr.dispatches if "exec_cmd" in item]
    assert len(launches) == 2
    assert any("--new-window" in item and "1 silent" in item and "https://example.com/watch" in item for item in launches)
    assert any("--new-window" in item and "2 silent" in item and "https://example.org/one" in item for item in launches)


def test_restore_leaves_a_scrolling_workspace_on_that_layout():
    windows = [
        window("0xa", "kate", 1, 0, 0, width=100, height=100),
        window("0xb", "foot", 1, 100, 0, width=100, height=100),
    ]
    profile = capture(windows, [monitor()], 1, apps())
    hypr = FakeHypr(origin=2, spawn_workspace=1)
    hypr.workspace_layout = lambda workspace_id: "scrolling"
    reports = restore(profile, hypr, apps(), wait_s=0)
    assert any(report.action == "kept" and report.label == "scrolling layout" for report in reports)
    assert all("splitratio" not in item and "togglesplit" not in item for item in hypr.dispatches)
    matched = FakeHypr(origin=2)
    matched.windows = [
        window("0xa", "kate", 1, 0, 0, width=100, height=100),
        window("0xb", "foot", 1, 100, 0, width=100, height=100),
    ]
    matched.workspace_layout = lambda workspace_id: "scrolling"
    reports = restore(profile, matched, apps(), wait_s=0)
    assert [report.line() for report in reports] == ["existing restore already matched"]
    assert matched.dispatches == []


def test_save_shape_keeps_a_workspace_and_a_desk(tmp_path: Path):
    profile = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    path = save_profile(tmp_path, "coding", profile)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["kind"] == "workspace"
    assert payload["workspace"] == 9
    payload.pop("kind")
    path.write_text(json.dumps(payload), encoding="utf-8")
    loaded = load_profile(tmp_path, "coding")
    assert loaded.kind == "workspace"
    assert loaded.workspace == 9

    windows = [
        window("0xa", "kate", 2, 0, 0, width=100, height=100),
        window("0xb", "foot", 1, 0, 0),
        window("0xc", "foot", 4, 0, 0),
        window("0xd", "foot", -98, 0, 0, name="special:scratchpad"),
    ]
    desk = capture_desk(windows, [monitor()], 2, apps())
    assert [slot.workspace for slot in desk.workspaces] == [1, 2, 4]
    desk_path = save_profile(tmp_path, "home", desk)
    stored = json.loads(desk_path.read_text(encoding="utf-8"))
    assert stored["kind"] == "desk"
    assert "windows" not in stored
    assert [item["workspace"] for item in stored["workspaces"]] == [1, 2, 4]
    round_trip = load_profile(tmp_path, "home")
    assert round_trip.kind == "desk"
    assert round_trip.workspaces[1].windows[0].desktop == "org.kde.kate.desktop"


def test_restore_into_an_empty_workspace_uses_that_id():
    profile = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    hypr = FakeHypr(spawn_workspace=2)
    reports = restore(profile, hypr, apps(), wait_s=0, into=4)
    launch = next(item for item in hypr.dispatches if "exec_cmd" in item)
    assert "4 silent" in launch
    assert any("workspace = '4'" in item and "0xnew" in item for item in hypr.dispatches)
    assert reports[-1].action == "moved"


def test_restore_opens_a_missing_window_beside_one_already_there():
    windows = [
        window("0xa", "kate", 5, 0, 0, width=100, height=100),
        window("0xb", "foot", 5, 100, 0, width=100, height=100),
    ]
    profile = capture(windows, [monitor()], 5, apps())
    hypr = FakeHypr(spawn_workspace=5, origin=2, spawn_class="foot")
    hypr.windows = [window("0xlive", "kate", 5, 0, 0, width=100, height=100)]
    reports = restore(profile, hypr, apps(), wait_s=0)
    launches = [item for item in hypr.dispatches if "exec_cmd" in item]
    assert launches == [exec_on_workspace("foot", 5)]
    assert any(report.action == "opened" and report.label == "foot.desktop" for report in reports)
    assert all("kate" not in item for item in launches)


def test_restore_refuses_an_occupied_workspace_before_it_launches():
    profile = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    hypr = FakeHypr()
    hypr.windows = [window("0xabc", "kate", 9, 0, 0)]
    reports = restore(profile, hypr, apps(), wait_s=0)
    assert [report.line() for report in reports] == ["cannot properly restore, kept occupied layout"]
    assert hypr.dispatches == []
    with pytest.raises(ProfileError):
        restore(
            Profile(
                workspace=0,
                make="ASUS",
                model="PA32",
                serial="SBL",
                windows=(),
                kind="desk",
                workspaces=(),
            ),
            hypr,
            apps(),
            into=3,
        )


def test_desk_restore_builds_empty_workspaces_and_stops_when_one_is_occupied():
    windows = [
        window("0xa", "kate", 1, 0, 0),
        window("0xb", "foot", 2, 0, 0),
    ]
    desk = capture_desk(windows, [monitor()], 1, apps())
    empty = FakeHypr(spawn_workspace=1, origin=4)
    reports = restore(desk, empty, apps(), wait_s=0)
    launches = [item for item in empty.dispatches if "exec_cmd" in item]
    assert any("1 silent" in item and "kate" in item for item in launches)
    assert any("2 silent" in item and "foot" in item for item in launches)
    assert [report.action for report in reports if report.action == "could not place"] == []

    occupied = FakeHypr()
    occupied.windows = [window("0xlive", "kate", 1, 0, 0)]
    reports = restore(desk, occupied, apps(), wait_s=0)
    assert [report.line() for report in reports] == ["cannot properly restore, kept occupied layout"]
    assert occupied.dispatches == []

    matched = FakeHypr()
    matched.windows = [
        window("0xa", "kate", 1, 0, 0),
        window("0xb", "foot", 2, 0, 0),
    ]
    reports = restore(desk, matched, apps(), wait_s=0)
    assert [report.line() for report in reports] == ["existing restore already matched"]
    assert matched.dispatches == []

    misplaced = FakeHypr(spawn_workspace=1, origin=4)
    misplaced.windows = [window("0xfoot", "foot", 1, 0, 0)]
    reports = restore(desk, misplaced, apps(), wait_s=0)
    assert any("0xfoot" in item and "workspace = '2'" in item for item in misplaced.dispatches)
    launches = [item for item in misplaced.dispatches if "exec_cmd" in item]
    assert any("kate" in item and "1 silent" in item for item in launches)
    assert all("foot" not in item for item in launches)

    parked = FakeHypr(spawn_workspace=1, origin=4)
    parked.windows = [window("0xfoot", "foot", 9, 0, 0)]
    reports = restore(desk, parked, apps(), wait_s=0)
    assert any("0xfoot" in item and "workspace = '2'" in item for item in parked.dispatches)
    launches = [item for item in parked.dispatches if "exec_cmd" in item]
    assert len(launches) == 1
    assert "kate" in launches[0]
    assert [report.action for report in reports if report.action == "could not place"] == []


def test_check_reads_the_gate_and_does_not_dispatch():
    profile = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    empty = FakeHypr()
    result = assess(profile, empty, apps())
    assert result.lines() == ("Empty. Restore will build it.",)
    assert result.code == 0
    assert empty.dispatches == []

    stranger = FakeHypr()
    stranger.windows = [window("0xabc", "kate", 9, 0, 0)]
    refused = assess(profile, stranger, apps())
    assert refused.lines() == (
        "cannot properly restore, kept occupied layout",
        "workspace 9 different",
    )
    assert refused.code == 1
    assert stranger.dispatches == []

    present = FakeHypr()
    present.windows = [window("0xabc", "foot", 9, 0, 0)]
    matched = assess(profile, present, apps())
    assert matched.lines() == ("existing restore already matched",)
    assert matched.code == 0
    assert present.dispatches == []

    both = [
        window("0xa", "kate", 5, 0, 0, width=100, height=100),
        window("0xb", "foot", 5, 100, 0, width=100, height=100),
    ]
    pair = capture(both, [monitor()], 5, apps())
    partial = FakeHypr()
    partial.windows = [window("0xlive", "kate", 5, 0, 0, width=100, height=100)]
    opened = assess(pair, partial, apps())
    assert opened.line == "Partly there. Restore will keep the matches and open the missing windows."
    assert opened.code == 0
    assert opened.slots == ()
    assert partial.dispatches == []

    blank = Profile(
        workspace=3,
        make="ASUS",
        model="PA32",
        serial="SBL",
        windows=(),
    )
    nowhere = FakeHypr()
    assert assess(blank, nowhere, apps()).lines() == ("workspace 3 has nothing to open",)
    assert nowhere.dispatches == []

    retarget = FakeHypr()
    moved = assess(profile, retarget, apps(), into=4)
    assert moved.line == "Empty. Restore will build it."
    assert retarget.dispatches == []


def test_check_desk_names_a_move_and_does_not_dispatch():
    windows = [
        window("0xa", "kate", 1, 0, 0),
        window("0xb", "foot", 2, 0, 0),
    ]
    desk = capture_desk(windows, [monitor()], 1, apps())
    misplaced = FakeHypr()
    misplaced.windows = [window("0xfoot", "foot", 1, 0, 0)]
    result = assess(desk, misplaced, apps())
    assert result.line == "Empty. Restore will build it."
    assert result.moves == ("Restore will move foot.desktop onto workspace 2.",)
    assert result.slots == ("workspace 1 empty", "workspace 2 empty")
    assert result.code == 0
    assert misplaced.dispatches == []

    occupied = FakeHypr()
    occupied.windows = [window("0xlive", "kate", 1, 0, 0)]
    blocked = assess(desk, occupied, apps())
    assert blocked.line == "cannot properly restore, kept occupied layout"
    assert blocked.moves == ()
    assert blocked.slots == ("workspace 1 matched", "workspace 2 empty")
    assert blocked.code == 1
    assert occupied.dispatches == []

    with pytest.raises(ProfileError, match="saved workspace numbers"):
        assess(desk, FakeHypr(), apps(), into=3)


def test_rename_and_delete_keep_the_saved_profile(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("BERTH_PROFILE_DIR", str(tmp_path))
    saved = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    save_profile(tmp_path, "desk", saved)
    assert main(["rename", "desk", "home"]) == 0
    assert capsys.readouterr().out == "renamed desk to home\n"
    assert load_profile(tmp_path, "home").workspace == 9
    assert not (tmp_path / "desk.json").exists()
    assert rename_profile(tmp_path, "home", "home") == tmp_path / "home.json"
    save_profile(tmp_path, "other", saved)
    with pytest.raises(ProfileError, match="already exists"):
        rename_profile(tmp_path, "home", "other")
    assert main(["delete", "home"]) == 0
    assert not (tmp_path / "home.json").exists()
    assert (tmp_path / "other.json").is_file()
    assert main(["delete", "missing"]) == 1
    assert "cannot read" in capsys.readouterr().err


def test_save_text_is_appended_to_the_state_log(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("BERTH_STATE_DIR", str(tmp_path))
    from berth.cli import _append_log

    _append_log(["saved 2 windows on workspace 2", "wrote /tmp/x"])
    text = (tmp_path / "berth.log").read_text(encoding="utf-8")
    assert "saved 2 windows on workspace 2" in text
    assert "wrote /tmp/x" in text


def test_list_prints_profile_stems(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.setenv("BERTH_PROFILE_DIR", str(tmp_path))
    save_profile(tmp_path, "desk", capture_desk([window("0xa", "kate", 1, 0, 0)], [monitor()], 1, apps()))
    (tmp_path / "session.toml").write_text('profile = "desk"\n', encoding="utf-8")
    (tmp_path / "notes.txt").write_text("no", encoding="utf-8")
    assert main(["list"]) == 0
    assert capsys.readouterr().out == "desk\n"


def test_split_ratio_outside_hyprland_range_is_rejected(tmp_path: Path):
    profile = capture([window("0x1", "foot", 9, 0, 0)], [monitor()], 9, apps())
    path = save_profile(tmp_path, "coding", profile)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["split"] = {"direction": "right", "ratio": 4}
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ProfileError):
        load_profile(tmp_path, "coding")


class FakeHypr:
    def __init__(
        self,
        spawn_workspace: int = 9,
        spawn_class: str = "foot",
        origin: int = 2,
        spawn_width: int = 0,
        spawn_height: int = 0,
        spawn_gap: int = 0,
        shrink: bool = True,
    ):
        self.windows: list[Window] = []
        self.dispatches: list[str] = []
        self.spawn_workspace = spawn_workspace
        self.spawn_class = spawn_class
        self.origin = origin
        self.spawn_width = spawn_width
        self.spawn_height = spawn_height
        self.spawn_gap = spawn_gap
        self.shrink = shrink

    def clients(self) -> list[Window]:
        return list(self.windows)

    def monitors(self) -> list[Monitor]:
        return [monitor()]

    def active_workspace_id(self) -> int:
        return self.origin

    def dispatch(self, expression: str) -> None:
        self.dispatches.append(expression)
        if "direction = " in expression and "window.move" in expression:
            self._land(expression)
            return
        if "window.move" in expression and "workspace =" in expression:
            self._move_workspace(expression)
            return
        if "exec_cmd" not in expression:
            return
        count = sum(1 for item in self.dispatches if "exec_cmd" in item)
        address = "0xnew" if count == 1 else f"0xnew{count}"
        class_name = self.spawn_class
        if "'dolphin'" in expression:
            class_name = "org.kde.dolphin"
        elif "exec_cmd('chromium" in expression:
            class_name = "chromium"
        elif "'kate'" in expression and self.spawn_class.casefold() != "kate":
            class_name = "kate"
        self.windows.append(
            window(
                address,
                class_name,
                self.spawn_workspace,
                count * self.spawn_gap,
                0,
                name=str(self.spawn_workspace),
                width=self.spawn_width,
                height=self.spawn_height,
            )
        )
        if count == 1:
            self.windows.append(window("0xold", "other", 2, 0, 0))

    def _move_workspace(self, expression: str) -> None:
        address = expression.split("address:", 1)[-1].split("'", 1)[0]
        workspace_id = int(expression.split("workspace = '", 1)[1].split("'", 1)[0])
        moved: list[Window] = []
        for item in self.windows:
            if item.address != address:
                moved.append(item)
                continue
            moved.append(
                window(
                    item.address,
                    item.class_name,
                    workspace_id,
                    item.x,
                    item.y,
                    name=str(workspace_id),
                    width=item.width,
                    height=item.height,
                    floating=item.floating,
                    fullscreen=item.fullscreen,
                    pid=item.pid,
                )
            )
        self.windows = moved

    def _land(self, expression: str) -> None:
        address = expression.split("address:", 1)[-1].split("'", 1)[0]
        direction = expression.split("direction = '", 1)[-1].split("'", 1)[0]
        moved = next((item for item in self.windows if item.address == address), None)
        if moved is None or moved.width <= 0:
            return
        others = [item for item in self.windows if item.address != address and item.width > 0 and item.height > 0]
        ranked: list[tuple[float, Window]] = []
        for item in others:
            dx = (item.x + item.width / 2) - (moved.x + moved.width / 2)
            dy = (item.y + item.height / 2) - (moved.y + moved.height / 2)
            if direction == "l" and dx >= -1:
                continue
            if direction == "r" and dx <= 1:
                continue
            if direction == "u" and dy >= -1:
                continue
            if direction == "d" and dy <= 1:
                continue
            ranked.append((dx * dx + dy * dy, item))
        if not ranked:
            return
        target = min(ranked, key=lambda item: item[0])[1]
        if not self.shrink:
            self.windows = [
                _beside(moved, target, direction) if item.address == address else item for item in self.windows
            ]
            return
        kept, landed = _split_target(target, moved, direction)
        self.windows = [
            landed if item.address == address else kept if item.address == target.address else item
            for item in self.windows
        ]


def _beside(moved: Window, target: Window, direction: str) -> Window:
    if direction in {"l", "r"}:
        x = target.x - moved.width if direction == "l" else target.x + target.width
        return window(
            moved.address,
            moved.class_name,
            moved.workspace_id,
            x,
            target.y,
            name=moved.workspace_name,
            width=moved.width,
            height=moved.height,
        )
    y = target.y - moved.height if direction == "u" else target.y + target.height
    return window(
        moved.address,
        moved.class_name,
        moved.workspace_id,
        target.x,
        y,
        name=moved.workspace_name,
        width=moved.width,
        height=moved.height,
    )


def _split_target(target: Window, moved: Window, direction: str) -> tuple[Window, Window]:
    """The moved window and the target fill the target's previous box."""
    if direction in {"l", "r"}:
        half = max(1, target.width // 2)
        if direction == "r":
            kept_box = (target.x, target.y, target.width - half, target.height)
            moved_box = (target.x + target.width - half, target.y, half, target.height)
        else:
            kept_box = (target.x + half, target.y, target.width - half, target.height)
            moved_box = (target.x, target.y, half, target.height)
    else:
        half = max(1, target.height // 2)
        if direction == "d":
            kept_box = (target.x, target.y, target.width, target.height - half)
            moved_box = (target.x, target.y + target.height - half, target.width, half)
        else:
            kept_box = (target.x, target.y + half, target.width, target.height - half)
            moved_box = (target.x, target.y, target.width, half)
    kept = window(
        target.address,
        target.class_name,
        target.workspace_id,
        kept_box[0],
        kept_box[1],
        name=target.workspace_name,
        width=kept_box[2],
        height=kept_box[3],
    )
    landed = window(
        moved.address,
        moved.class_name,
        moved.workspace_id,
        moved_box[0],
        moved_box[1],
        name=moved.workspace_name,
        width=moved_box[2],
        height=moved_box[3],
    )
    return kept, landed


class _HoldChromium(FakeHypr):
    """Records the launch and leaves the window for the test clock to reveal."""

    def dispatch(self, expression: str) -> None:
        self.dispatches.append(expression)


class _Tile:
    def __init__(self, box: list[float], address: str | None = None):
        self.box = box
        self.address = address
        self.parent: "_Tile | None" = None
        self.split_top = False
        self.ratio = 1.0
        self.children: list[_Tile] = []

    def leaf(self) -> bool:
        return not self.children


class _Dwindle:
    """Hyprland 0.56 dwindle, enough of it to grow a tree in a test.

    A spawn with no focal point splits the leaf closest to ``cursor``.
    ``force_split`` 2 makes the new window the second child. A directional
    move removes the window and inserts it at a point one pixel outside its
    old box.
    """

    def __init__(self, cursor: tuple[float, float], work: tuple[float, float, float, float] = (0, 0, 3840, 2125)):
        self.cursor = cursor
        self.work = work
        self.root: _Tile | None = None
        self.leaves: list[_Tile] = []

    def add(
        self,
        address: str,
        focal: tuple[float, float] | None = None,
        override: str | None = None,
        force_split: int = 0,
    ) -> None:
        if self.root is None:
            leaf = _Tile(list(self.work), address)
            self.root = leaf
            self.leaves.append(leaf)
            return
        opening = self.closest(focal if focal is not None else self.cursor)
        if opening is None:
            opening = self.leaves[0]
        width, height = opening.box[2], opening.box[3]
        side_by_side = width > height
        if override in {"l", "r"}:
            split_top = False
            new_is_first = override == "l"
        elif override in {"u", "d"}:
            split_top = True
            new_is_first = override == "u"
        elif force_split == 2:
            split_top = False
            new_is_first = False
        else:
            split_top = not side_by_side
            if focal is None:
                new_is_first = False
            elif split_top:
                new_is_first = focal[1] < opening.box[1] + height / 2
            else:
                new_is_first = focal[0] < opening.box[0] + width / 2
        fresh = _Tile([0, 0, 0, 0], address)
        parent = _Tile(list(opening.box))
        parent.split_top = split_top
        parent.children = [fresh, opening] if new_is_first else [opening, fresh]
        self._replace(opening, parent)
        fresh.parent = parent
        opening.parent = parent
        self.leaves.append(fresh)
        self.recalc()

    def remove(self, address: str) -> None:
        leaf = self.find(address)
        if leaf is None:
            return
        parent = leaf.parent
        if parent is None:
            self.root = None
            self.leaves = []
            return
        sibling = parent.children[0] if parent.children[1] is leaf else parent.children[1]
        self._replace(parent, sibling)
        sibling.parent = parent.parent
        self.leaves = [item for item in self.leaves if item is not leaf]
        self.recalc()

    def move(self, address: str, direction: str) -> None:
        leaf = self.find(address)
        if leaf is None:
            return
        x, y, width, height = leaf.box
        focal = {
            "r": (x + width + 1, y + height / 2),
            "l": (x - 1, y + height / 2),
            "d": (x + width / 2, y + height + 1),
            "u": (x + width / 2, y - 1),
        }[direction]
        override = self._override(leaf, direction)
        self.remove(address)
        self.add(address, focal=focal, override=override)

    def focus_layout(self, address: str, message: str) -> None:
        leaf = self.find(address)
        if leaf is None or leaf.parent is None:
            return
        parent = leaf.parent
        if message == "togglesplit":
            parent.split_top = not parent.split_top
        elif message == "swapsplit":
            parent.children = [parent.children[1], parent.children[0]]
        elif message.startswith("splitratio"):
            parent.ratio = float(message.split()[1])
        self.recalc()

    def closest(self, point: tuple[float, float]) -> _Tile | None:
        found: _Tile | None = None
        best = -1.0
        for leaf in self.leaves:
            distance = _rect_distance(point, leaf.box)
            if found is None or distance < best:
                found = leaf
                best = distance
        return found

    def find(self, address: str) -> _Tile | None:
        return next((leaf for leaf in self.leaves if leaf.address == address), None)

    def recalc(self) -> None:
        if self.root is None:
            return
        self.root.box = list(self.work)
        self.root.parent = None
        self._recalc(self.root)

    def _recalc(self, node: _Tile) -> None:
        if node.leaf():
            return
        x, y, width, height = node.box
        if node.split_top:
            first = height / 2 * node.ratio
            node.children[0].box = [x, y, width, first]
            node.children[1].box = [x, y + first, width, height - first]
        else:
            first = width / 2 * node.ratio
            node.children[0].box = [x, y, first, height]
            node.children[1].box = [x + first, y, width - first, height]
        self._recalc(node.children[0])
        self._recalc(node.children[1])

    def _replace(self, old: _Tile, new: _Tile) -> None:
        parent = old.parent
        new.parent = parent
        if parent is None:
            self.root = new
            return
        parent.children = [new if child is old else child for child in parent.children]

    def _override(self, leaf: _Tile, direction: str) -> str | None:
        parent = leaf.parent
        if parent is None or not parent.children[0].leaf() or not parent.children[1].leaf():
            return None
        first = parent.children[0] is leaf
        if direction == "r" and not parent.split_top and first:
            return "r"
        if direction == "l" and not parent.split_top and not first:
            return "l"
        if direction == "d" and parent.split_top and first:
            return "d"
        if direction == "u" and parent.split_top and not first:
            return "u"
        return None


def _rect_distance(point: tuple[float, float], box: list[float]) -> float:
    x, y = point
    left, top, width, height = box
    right = left + width
    bottom = top + height
    dx = 0.0 if left <= x <= right else min(abs(x - left), abs(x - right))
    dy = 0.0 if top <= y <= bottom else min(abs(y - top), abs(y - bottom))
    return dx * dx + dy * dy


class DwindleHypr:
    def __init__(self, cursor: tuple[float, float], origin: int = 2, workspace: int = 3, force_split: int = 0):
        self.tree = _Dwindle(cursor)
        self.dispatches: list[str] = []
        self.origin = origin
        self.workspace = workspace
        self.focused: str | None = None
        self._count = 0
        self.spawned: list[str] = []
        self.classes: dict[str, str] = {}
        self.force_split = force_split

    def clients(self) -> list[Window]:
        found: list[Window] = []
        for leaf in self.tree.leaves:
            x, y, width, height = _int_box(leaf.box)
            found.append(
                window(
                    leaf.address or "",
                    self.classes.get(leaf.address or "", "org.kde.dolphin"),
                    self.workspace,
                    x,
                    y,
                    name=str(self.workspace),
                    width=width,
                    height=height,
                )
            )
        return found

    def monitors(self) -> list[Monitor]:
        return [monitor()]

    def active_workspace_id(self) -> int:
        return self.origin

    def dispatch(self, expression: str) -> None:
        self.dispatches.append(expression)
        if "exec_cmd" in expression:
            self._count += 1
            address = "0xnew" if self._count == 1 else f"0xnew{self._count}"
            self.spawned.append(address)
            self.classes[address] = "org.kde.kate" if "kate" in expression else "org.kde.dolphin"
            focal = None
            if self.focused:
                leaf = self.tree.find(self.focused)
                if leaf is not None:
                    x, y, width, height = leaf.box
                    focal = (x + width / 2, y + height / 2)
            self.tree.add(address, focal=focal, force_split=self.force_split)
            return
        if "direction = " in expression and "window.move" in expression:
            address = _address(expression)
            direction = expression.split("direction = '", 1)[-1].split("'", 1)[0]
            self.tree.move(address, direction)
            return
        if expression.startswith("hl.dsp.focus({ workspace"):
            self.focused = None
            return
        if expression.startswith("hl.dsp.focus({ window"):
            self.focused = _address(expression)
            return
        if "hl.dsp.layout" in expression and self.focused:
            message = expression.split("layout('", 1)[-1].split("')", 1)[0]
            self.tree.focus_layout(self.focused, message)


def _address(expression: str) -> str:
    return expression.split("address:", 1)[-1].split("'", 1)[0]


class _ElectronSpawn(FakeHypr):
    """The shell honors workspace 4. OuGrid's launch is when the chart maps on workspace 2."""

    def dispatch(self, expression: str) -> None:
        self.dispatches.append(expression)
        if "direction = " in expression and "window.move" in expression:
            self._land(expression)
            return
        if "window.move" in expression and "workspace =" in expression:
            self._move_workspace(expression)
            return
        if "exec_cmd" not in expression:
            return
        if "tradingview" in expression:
            self.windows.append(window("0xshell", "tradingview", 4, 0, 35, width=2125, height=2125))
            return
        if "ougrid" in expression:
            self.windows = [item for item in self.windows if item.address != "0xshell"]
            self.windows.append(window("0xchart", "tradingview", 2, 0, 1098, width=1920, height=1062))
            self.windows.append(window("0xgrid", "OuGrid.App", 4, 0, 35, width=1920, height=2125))


class _LateChart(FakeHypr):
    """The chart replaces the shell on the third look, while the spawn is still being watched."""

    def __init__(self, origin: int = 2):
        super().__init__(spawn_workspace=4, origin=origin)
        self.shell_seen = 0
        self.execs = 0

    def clients(self) -> list[Window]:
        if any(item.address == "0xshell" for item in self.windows):
            self.shell_seen += 1
            if self.shell_seen >= 2:
                self.windows = [window("0xchart", "tradingview", 2, 0, 1098, width=1920, height=1062)]
        return list(self.windows)

    def dispatch(self, expression: str) -> None:
        self.dispatches.append(expression)
        if "window.move" in expression and "workspace =" in expression:
            self._move_workspace(expression)
            return
        if "exec_cmd" not in expression or "tradingview" not in expression:
            return
        self.execs += 1
        self.windows.append(window("0xshell", "tradingview", 4, 858, 35, width=2125, height=2125))


def _int_box(box: list[float]) -> tuple[int, int, int, int]:
    x = round(box[0])
    y = round(box[1])
    right = round(box[0] + box[2])
    bottom = round(box[1] + box[3])
    return x, y, right - x, bottom - y
