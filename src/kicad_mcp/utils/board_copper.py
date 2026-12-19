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

_FLOAT = r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"
_TWO = re.compile(rf"\(\s*\S+\s+({_FLOAT})\s+({_FLOAT})\s*\)", re.S)
_ONE = re.compile(rf"\(\s*\S+\s+({_FLOAT})(?:\s+{_FLOAT})?\s*\)", re.S)
_TEXT = re.compile(r'\(\s*\S+\s+"?((?:\\.|[^"\\\s()])*)"?\s*\)', re.S)
_QUOTED = re.compile(r'"((?:\\.|[^"\\])*)"')
_NET_DECL = re.compile(r'\(\s*net\s+(\d+)\s+"((?:\\.|[^"\\])*)"\s*\)', re.S)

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
    width: float = 0.0  # tracks and arcs: width; vias: front copper size
    drill: float = 0.0
    # Vias: copper sizes other than the front, by padstack mode, e.g.
    # (("inner", 0.5), ("B.Cu", 0.6)) for front/inner/back; () for one size.
    sizes: tuple[tuple[str, float], ...] = ()
    # Vias: back-drills as (kind, size, from layer, to layer).
    backdrills: tuple[tuple[str, float, str, str], ...] = ()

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
                round(self.width, 4), round(self.drill, 4),
                tuple((k, round(v, 4)) for k, v in self.sizes),
                tuple((k, round(v, 4), a, b) for k, v, a, b in self.backdrills))  # fmt: skip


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


def _children(block: str) -> dict[str, list[str]]:
    """An item's direct children by head, in order: (layer ...) etc."""
    _head, children = top_level_blocks(block, "an item")
    out: dict[str, list[str]] = {}
    for start, end, head, _atom in children:
        inner = block[start:end]
        out.setdefault(head, []).append(inner)
    return out


def _point(kids: dict[str, list[str]], key: str) -> Point | None:
    found = kids.get(key)
    match = _TWO.fullmatch(found[0].strip()) if found else None
    return (float(match.group(1)), float(match.group(2))) if match else None


def _number(kids: dict[str, list[str]], key: str) -> float | None:
    found = kids.get(key)
    match = _ONE.fullmatch(found[0].strip()) if found else None
    return float(match.group(1)) if match else None


def _text(kids: dict[str, list[str]], key: str) -> str | None:
    found = kids.get(key)
    match = _TEXT.fullmatch(found[0].strip()) if found else None
    return _unescape_sexpr_string(match.group(1)) if match else None


def _names(block: str) -> list[str]:
    return [_unescape_sexpr_string(m) for m in _QUOTED.findall(block)]


def parse_copper(text: str, where: str = "the board") -> tuple[list[CopperItem], int]:
    """The board's tracks, arcs and vias, and how many such items could not be read.

    Raises ValueError when the text is not one well-formed s-expression or is not
    a board.
    """
    head, children = top_level_blocks(text, where)
    if head != "kicad_pcb":
        raise ValueError(f"{where} is not a KiCad board (it starts with '{head or '?'}').")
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
        try:
            item = _read_item(head, text[start:end], codes)
        except ValueError:
            item = None
        if item is None:
            unreadable += 1
        else:
            items.append(item)
    return items, unreadable


def _read_item(head: str, block: str, codes: dict[int, str]) -> CopperItem | None:
    kids = _children(block)
    uuid = _text(kids, "uuid") or _text(kids, "tstamp")
    if not uuid:
        return None
    net = ""
    if "net" in kids:
        quoted = _QUOTED.search(kids["net"][0])
        if quoted:
            net = _unescape_sexpr_string(quoted.group(1))
        else:
            code = _number(kids, "net")
            net = codes.get(int(code), "") if code is not None else ""
    if head == "via":
        at, size, drill = _point(kids, "at"), _number(kids, "size"), _number(kids, "drill")
        layers = _names(kids["layers"][0]) if "layers" in kids else []
        if at is None or size is None or len(layers) < 2:
            return None
        return CopperItem(
            "via", uuid, net, ",".join(layers), at, at, None, size, drill or 0.0,
            _file_sizes(kids), _file_backdrills(kids),
        )  # fmt: skip
    a, b = _point(kids, "start"), _point(kids, "end")
    width = _number(kids, "width")
    layer = _names(kids["layer"][0]) if "layer" in kids else []
    if a is None or b is None or width is None or not layer:
        return None
    mid = _point(kids, "mid") if head == "arc" else None
    if head == "arc" and mid is None:
        return None
    kind = "arc" if head == "arc" else "track"
    return CopperItem(kind, uuid, net, layer[0], a, b, mid, width)


def _file_sizes(kids: dict[str, list[str]]) -> tuple[tuple[str, float], ...]:
    if "padstack" not in kids:
        return ()
    stack = _children(kids["padstack"][0])
    sizes: list[tuple[str, float]] = []
    for layer in stack.get("layer", []):
        name = _QUOTED.search(layer)  # (layer "Inner" (size 0.5)): the name comes first
        size = _number(_children(layer), "size")
        if name and size is not None:
            label = _unescape_sexpr_string(name.group(1))
            sizes.append(("inner" if label == "Inner" else label, size))
    return tuple(sorted(sizes))


def _file_backdrills(kids: dict[str, list[str]]) -> tuple[tuple[str, float, str, str], ...]:
    out: list[tuple[str, float, str, str]] = []
    for kind in ("backdrill", "tertiary_drill"):
        for block in kids.get(kind, []):
            inner = _children(block)
            size = _number(inner, "size")
            layers = _names(inner["layers"][0]) if "layers" in inner else []
            if size is not None and len(layers) == 2:
                out.append((kind, size, layers[0], layers[1]))
    return tuple(out)


def duplicates(items: Iterable[CopperItem]) -> list[str]:
    """UUIDs that more than one item carries."""
    seen: set[str] = set()
    repeated: list[str] = []
    for item in items:
        if item.uuid in seen and item.uuid not in repeated:
            repeated.append(item.uuid)
        seen.add(item.uuid)
    return repeated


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
