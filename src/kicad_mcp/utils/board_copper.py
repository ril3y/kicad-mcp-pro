"""Board-level copper (tracks, arcs, vias) read from ``.kicad_pcb`` text, and compared.

Used by ``pcb_diff_copper`` to compare the board with a git revision. Only the
board's own top-level items are read; footprint contents are not copper routing.
Both net syntaxes are handled: KiCad 10.99 writes ``(net "name")`` in each item,
older boards write ``(net N)`` with a ``(net N "name")`` table at the top.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from .sexpr import _unescape_sexpr_string, top_level_blocks

_FLOAT = r"-?\d+(?:\.\d+)?(?:[eE]-?\d+)?"
_XY = {
    key: re.compile(rf"\({key}\s+({_FLOAT})\s+({_FLOAT})\)")
    for key in ("start", "mid", "end", "at")
}
_WIDTH = re.compile(rf"\(width\s+({_FLOAT})\)")
_SIZE = re.compile(rf"\(size\s+({_FLOAT})")
_DRILL = re.compile(rf"\(drill\s+({_FLOAT})")
_LAYER = re.compile(r'\(layer\s+"([^"]+)"\)')
_LAYERS = re.compile(r"\(layers((?:\s+\"[^\"]+\")+)\s*\)")
_UUID = re.compile(r'\((?:uuid|tstamp)\s+"?([^\s")]+)"?\)')
_NET_NAME = re.compile(r'\(net\s+"((?:\\.|[^"\\])*)"\)')
_NET_CODE = re.compile(r"\(net\s+(\d+)\)")
_NET_DECL = re.compile(r'\(net\s+(\d+)\s+"((?:\\.|[^"\\])*)"\)')

Point = tuple[float, float]


@dataclass(frozen=True)
class CopperItem:
    """One track, arc or via, in mm."""

    kind: str  # "track", "arc" or "via"
    uuid: str
    net: str
    layer: str  # "F.Cu"; for a via, its layers joined by ","
    start: Point
    end: Point
    mid: Point | None = None  # arcs only
    width: float = 0.0  # tracks and arcs: width; vias: size
    drill: float = 0.0

    @property
    def length(self) -> float:
        if self.kind == "via":
            return 0.0
        if self.kind == "arc" and self.mid is not None:
            return arc_length(self.start, self.mid, self.end)
        return math.dist(self.start, self.end)

    def key(self) -> tuple[object, ...]:
        """What must match for two items with one UUID to count as unchanged."""

        def r(p: Point | None) -> object:
            return None if p is None else (round(p[0], 4), round(p[1], 4))

        return (self.kind, self.net, self.layer, r(self.start), r(self.end), r(self.mid),
                round(self.width, 4), round(self.drill, 4))  # fmt: skip


def arc_length(start: Point, mid: Point, end: Point) -> float:
    """Length of the circular arc through start, mid and end (a straight line if flat)."""
    (ax, ay), (bx, by), (cx, cy) = start, mid, end
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return math.dist(start, end)
    sa, sb, sc = ax * ax + ay * ay, bx * bx + by * by, cx * cx + cy * cy
    ux = (sa * (by - cy) + sb * (cy - ay) + sc * (ay - by)) / d
    uy = (sa * (cx - bx) + sb * (ax - cx) + sc * (bx - ax)) / d
    radius = math.dist((ux, uy), start)
    a0 = math.atan2(ay - uy, ax - ux)
    am = math.atan2(by - uy, bx - ux)
    a1 = math.atan2(cy - uy, cx - ux)
    sweep = (a1 - a0) % (2 * math.pi)
    if (am - a0) % (2 * math.pi) > sweep:
        sweep = 2 * math.pi - sweep
    return radius * sweep


def _xy(block: str, key: str) -> Point | None:
    match = _XY[key].search(block)
    return (float(match.group(1)), float(match.group(2))) if match else None


def parse_copper(text: str, where: str = "the board") -> tuple[list[CopperItem], int]:
    """The board's tracks, arcs and vias, and how many such items could not be read.

    Raises ValueError when the text is not one well-formed s-expression.
    """
    _head, children = top_level_blocks(text, where)
    codes = {
        int(m.group(1)): _unescape_sexpr_string(m.group(2))
        for start, end, head, _atom in children
        if head == "net"
        for m in [_NET_DECL.fullmatch(text[start:end].strip())]
        if m
    }
    items: list[CopperItem] = []
    unreadable = 0
    for start, end, head, _atom in children:
        if head not in ("segment", "arc", "via"):
            continue
        block = text[start:end]
        item = _read_item(head, block, codes)
        if item is None:
            unreadable += 1
        else:
            items.append(item)
    return items, unreadable


def _read_item(head: str, block: str, codes: dict[int, str]) -> CopperItem | None:
    uuid = _UUID.search(block)
    if uuid is None:
        return None
    name = _NET_NAME.search(block)
    if name is not None:
        net = _unescape_sexpr_string(name.group(1))
    else:
        code = _NET_CODE.search(block)
        net = codes.get(int(code.group(1)), "") if code else ""
    if head == "via":
        at = _xy(block, "at")
        layers = _LAYERS.search(block)
        size, drill = _SIZE.search(block), _DRILL.search(block)
        if at is None or layers is None or size is None:
            return None
        names = ",".join(re.findall(r'"([^"]+)"', layers.group(1)))
        return CopperItem(
            "via", uuid.group(1), net, names, at, at, None, float(size.group(1)),
            float(drill.group(1)) if drill else 0.0,
        )  # fmt: skip
    a, b = _xy(block, "start"), _xy(block, "end")
    width, layer = _WIDTH.search(block), _LAYER.search(block)
    if a is None or b is None or width is None or layer is None:
        return None
    mid = _xy(block, "mid") if head == "arc" else None
    if head == "arc" and mid is None:
        return None
    kind = "arc" if head == "arc" else "track"
    return CopperItem(kind, uuid.group(1), net, layer.group(1), a, b, mid, float(width.group(1)))


@dataclass
class NetChange:
    added: list[CopperItem] = field(default_factory=list)
    removed: list[CopperItem] = field(default_factory=list)
    changed: list[tuple[CopperItem, CopperItem]] = field(default_factory=list)  # (old, new)


def diff_copper(old: Iterable[CopperItem], new: Iterable[CopperItem]) -> dict[str, NetChange]:
    """Per net: items only in ``new`` (added), only in ``old`` (removed), and changed.

    Items are matched by UUID. An item whose net changed is listed as changed
    under its new net and as removed under its old one.
    """
    before = {item.uuid: item for item in old}
    after = {item.uuid: item for item in new}
    nets: dict[str, NetChange] = {}
    for uuid, item in after.items():
        was = before.get(uuid)
        if was is None:
            nets.setdefault(item.net, NetChange()).added.append(item)
        elif was.key() != item.key():
            nets.setdefault(item.net, NetChange()).changed.append((was, item))
            if was.net != item.net:
                nets.setdefault(was.net, NetChange()).removed.append(was)
    for uuid, item in before.items():
        if uuid not in after:
            nets.setdefault(item.net, NetChange()).removed.append(item)
    return nets
