"""Dwindle tree inferred from tiled rectangles.

Hyprland does not export the node tree. A cut is a line that splits one
rectangle into two rectangles. When both directions cut the whole box, the
wider box splits left/right and the taller box splits top/bottom, which is
how dwindle chooses a new split. When several cuts go the same way, the one
nearest the middle wins, and a tie keeps the earlier edge. 1.0 is an even
split. Pixel sizes are not stored.
"""

from __future__ import annotations

from dataclasses import dataclass

from berth.hypr import Window
from berth.profile import LayoutLeaf, LayoutNode, LayoutSplit

_EDGE = 1
_ABUT = 2


@dataclass(frozen=True)
class Placement:
    """One leaf in the order that grows the tree.

    ``target`` is the leaf this window splits. The new window is the second
    child when ``as_second`` is true, and the first child when it is false.
    The first placement of an empty workspace has no target.
    """

    leaf: int
    target: int | None
    direction: str | None
    ratio: float | None
    as_second: bool = True


def infer_tree(windows: list[Window]) -> tuple[list[Window], LayoutNode | None]:
    """Return windows with tiled leaves first, and the tree over those leaves."""
    tiled = [window for window in windows if _tiled(window)]
    tiled_addresses = {window.address for window in tiled}
    others = [window for window in windows if window.address not in tiled_addresses]
    if not tiled:
        return sorted(windows, key=_reading_order), None
    try:
        raw = _split(tiled)
    except ValueError:
        return sorted(windows, key=_reading_order), None
    leaves = _collect(raw)
    indexes = {window.address: index for index, window in enumerate(leaves)}
    layout = _number(raw, indexes)
    return leaves + sorted(others, key=_reading_order), layout


def _leaf_ids(node: LayoutNode) -> set[int]:
    if isinstance(node, LayoutLeaf):
        return {node.window}
    return _leaf_ids(node.first) | _leaf_ids(node.second)


def _present_anchor(node: LayoutNode, present: set[int]) -> int | None:
    """The one open leaf that currently fills ``node``, if it is not already a group."""
    found = [step.leaf for step in placement_plan(node) if step.leaf in present]
    if len(found) != 1:
        return None
    return found[0]


def insertion_plan(node: LayoutNode, present: set[int]) -> list[Placement] | None:
    """Open only the missing leaves, splitting the window that was left behind.

    A window that is already open is not moved. The plan is ``None`` when a
    missing side would have to become the sibling of a group: a new window
    can only split a leaf. The caller then keeps the empty-workspace order.
    """
    if not present:
        return placement_plan(node)
    return _insertion(node, present)


def _insertion(node: LayoutNode, present: set[int]) -> list[Placement] | None:
    if isinstance(node, LayoutLeaf):
        if node.window in present:
            return []
        return [Placement(node.window, None, None, None)]
    first_here = _leaf_ids(node.first) & present
    second_here = _leaf_ids(node.second) & present
    if not first_here and not second_here:
        return placement_plan(node)
    if first_here and second_here:
        left = _insertion(node.first, present)
        right = _insertion(node.second, present)
        if left is None or right is None:
            return None
        return left + right
    if len(first_here) > 1 or len(second_here) > 1:
        return None
    if first_here:
        anchor = _present_anchor(node.first, present)
        grown = placement_plan(node.second)
        inside = _insertion(node.first, present)
        if anchor is None or not grown or inside is None:
            return None
        opening = Placement(grown[0].leaf, anchor, node.direction, node.ratio, True)
        return [opening, *grown[1:], *inside]
    anchor = _present_anchor(node.second, present)
    grown = placement_plan(node.first)
    inside = _insertion(node.second, present)
    if anchor is None or not grown or inside is None:
        return None
    opening = Placement(grown[0].leaf, anchor, node.direction, node.ratio, False)
    return [opening, *grown[1:], *inside]


def placement_plan(node: LayoutNode) -> list[Placement]:
    """Order that creates each split while the new window is a direct child.

    A silent launch on an unfocused workspace splits the oldest tiled window.
    The plan records which leaf should have been split so restore can move
    the new window onto it. The ratio is applied at this moment: ``splitratio``
    only changes the focused window's parent, and a later window cannot reach
    a split whose children are both groups.
    """
    if isinstance(node, LayoutLeaf):
        return [Placement(node.window, None, None, None)]
    first = placement_plan(node.first)
    second = placement_plan(node.second)
    opening = Placement(second[0].leaf, first[0].leaf, node.direction, node.ratio)
    return [first[0], opening, *first[1:], *second[1:]]


def hyprland_direction(width: int, height: int) -> str | None:
    """Direction dwindle picks for a new split of a box this size. 1.0 multiplier."""
    if width <= 0 or height <= 0:
        return None
    return "right" if width > height else "bottom"


def abuts(one: Window, other: Window) -> bool:
    """True when the two rectangles share an edge and do not overlap."""
    if one.width <= 0 or one.height <= 0 or other.width <= 0 or other.height <= 0:
        return False
    overlap_x = min(one.x + one.width, other.x + other.width) - max(one.x, other.x)
    overlap_y = min(one.y + one.height, other.y + other.height) - max(one.y, other.y)
    if overlap_x > _ABUT and overlap_y > _ABUT:
        return False
    touch_x = abs(one.x + one.width - other.x) <= _ABUT or abs(other.x + other.width - one.x) <= _ABUT
    touch_y = abs(one.y + one.height - other.y) <= _ABUT or abs(other.y + other.height - one.y) <= _ABUT
    if touch_x and overlap_y > min(one.height, other.height) * 0.5:
        return True
    if touch_y and overlap_x > min(one.width, other.width) * 0.5:
        return True
    return False


def partitions(snapshot: Window, one: Window, other: Window) -> bool:
    """True when ``one`` and ``other`` are the two children of ``snapshot``.

    Sharing an edge is not enough. A window that split a neighbor can still
    touch this leaf. Both live boxes have to sit inside the leaf's box from
    before the split, and their union has to be that box.
    """
    if not _positive(snapshot) or not _positive(one) or not _positive(other):
        return False
    if not abuts(one, other):
        return False
    if not _inside(snapshot, one) or not _inside(snapshot, other):
        return False
    x = min(one.x, other.x)
    y = min(one.y, other.y)
    right = max(one.x + one.width, other.x + other.width)
    bottom = max(one.y + one.height, other.y + other.height)
    return (
        abs(x - snapshot.x) <= _ABUT
        and abs(y - snapshot.y) <= _ABUT
        and abs(right - (snapshot.x + snapshot.width)) <= _ABUT
        and abs(bottom - (snapshot.y + snapshot.height)) <= _ABUT
    )


def _positive(window: Window) -> bool:
    return window.width > 0 and window.height > 0


def _inside(snapshot: Window, box: Window) -> bool:
    return (
        box.x >= snapshot.x - _ABUT
        and box.y >= snapshot.y - _ABUT
        and box.x + box.width <= snapshot.x + snapshot.width + _ABUT
        and box.y + box.height <= snapshot.y + snapshot.height + _ABUT
    )


def direction_toward(source: Window, dest: Window) -> str | None:
    """``l`` ``r`` ``u`` ``d`` from the source center toward the destination center."""
    if source.width <= 0 or source.height <= 0 or dest.width <= 0 or dest.height <= 0:
        return None
    dx = (dest.x + dest.width / 2) - (source.x + source.width / 2)
    dy = (dest.y + dest.height / 2) - (source.y + source.height / 2)
    if abs(dx) < 1 and abs(dy) < 1:
        return None
    if abs(dx) >= abs(dy):
        return "r" if dx > 0 else "l"
    return "d" if dy > 0 else "u"


def new_is_second(new: Window, target: Window, direction: str) -> bool | None:
    """Whether ``new`` sits on the second side of ``target``. None if the boxes do not say."""
    if new.width <= 0 or target.width <= 0 or new.height <= 0 or target.height <= 0:
        return None
    if direction == "right":
        if new.x >= target.x + target.width - _ABUT:
            return True
        if target.x >= new.x + new.width - _ABUT:
            return False
        return None
    if direction == "bottom":
        if new.y >= target.y + target.height - _ABUT:
            return True
        if target.y >= new.y + new.height - _ABUT:
            return False
    return None


def describe_layout(node: LayoutNode, labels: list[str], indent: int = 2) -> list[str]:
    pad = " " * indent
    if isinstance(node, LayoutLeaf):
        return [f"{pad}{labels[node.window]}"]
    lines = [f"{pad}{node.direction} {node.ratio:.3f}"]
    lines.extend(describe_layout(node.first, labels, indent + 2))
    lines.extend(describe_layout(node.second, labels, indent + 2))
    return lines


def _tiled(window: Window) -> bool:
    return not window.floating and window.fullscreen == 0 and window.width > 0 and window.height > 0


def _reading_order(window: Window) -> tuple[int, int, str]:
    return (window.y, window.x, window.address)


@dataclass(frozen=True)
class _RawSplit:
    direction: str
    ratio: float
    first: "_RawSplit | Window"
    second: "_RawSplit | Window"


def _split(group: list[Window]) -> _RawSplit | Window:
    if len(group) == 1:
        return group[0]
    chosen = _choose_cut(group)
    if chosen is None:
        raise ValueError("no dwindle cut")
    horizontal, pos = chosen
    first = [window for window in group if _side(window, horizontal, pos) == "first"]
    second = [window for window in group if _side(window, horizontal, pos) == "second"]
    if not first or not second or len(first) + len(second) != len(group):
        raise ValueError("no dwindle cut")
    direction = "bottom" if horizontal else "right"
    return _RawSplit(direction, _ratio(first, second, horizontal), _split(first), _split(second))


def _choose_cut(group: list[Window]) -> tuple[bool, int] | None:
    x, y, width, height = _bounds(group)
    vertical = _cuts(group, horizontal=False)
    horizontal = _cuts(group, horizontal=True)
    if width > height:
        options = [(False, vertical), (True, horizontal)]
    else:
        options = [(True, horizontal), (False, vertical)]
    for is_horizontal, positions in options:
        if not positions:
            continue
        mid = (y + height / 2) if is_horizontal else (x + width / 2)
        return is_horizontal, min(positions, key=lambda pos: (abs(pos - mid), pos))
    return None


def _cuts(group: list[Window], horizontal: bool) -> list[int]:
    x, y, width, height = _bounds(group)
    start = y if horizontal else x
    span = height if horizontal else width
    end = start + span
    found: list[int] = []
    for pos in sorted({_end(window, horizontal) for window in group}):
        if pos <= start + _EDGE or pos >= end - _EDGE:
            continue
        sides = {_side(window, horizontal, pos) for window in group}
        if "cross" not in sides and "first" in sides and "second" in sides:
            found.append(pos)
    return found


def _side(window: Window, horizontal: bool, pos: int) -> str:
    start = _start(window, horizontal)
    end = _end(window, horizontal)
    if end <= pos + _EDGE:
        return "first"
    if start >= pos - _EDGE:
        return "second"
    return "cross"


def _ratio(first: list[Window], second: list[Window], horizontal: bool) -> float:
    group = first + second
    start = min(_start(window, horizontal) for window in group)
    end = max(_end(window, horizontal) for window in group)
    first_end = max(_end(window, horizontal) for window in first)
    span = end - start
    first_span = first_end - start
    if span <= 0 or first_span <= 0:
        return 1.0
    return round(min(1.9, max(0.1, 2 * first_span / span)), 3)


def _bounds(group: list[Window]) -> tuple[int, int, int, int]:
    x = min(window.x for window in group)
    y = min(window.y for window in group)
    right = max(window.x + window.width for window in group)
    bottom = max(window.y + window.height for window in group)
    return x, y, right - x, bottom - y


def _start(window: Window, horizontal: bool) -> int:
    return window.y if horizontal else window.x


def _end(window: Window, horizontal: bool) -> int:
    if horizontal:
        return window.y + window.height
    return window.x + window.width


def _collect(node: _RawSplit | Window) -> list[Window]:
    if isinstance(node, Window):
        return [node]
    return _collect(node.first) + _collect(node.second)


def _number(node: _RawSplit | Window, indexes: dict[str, int]) -> LayoutNode:
    if isinstance(node, Window):
        return LayoutLeaf(indexes[node.address])
    return LayoutSplit(node.direction, node.ratio, _number(node.first, indexes), _number(node.second, indexes))
