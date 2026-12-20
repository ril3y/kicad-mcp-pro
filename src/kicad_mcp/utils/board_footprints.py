"""Footprint placements read from ``.kicad_pcb`` text, and compared by UUID."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from .board_copper import _children, _names, _text
from .sexpr import top_level_blocks

_FLOAT = r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"
_AT = re.compile(rf"\(\s*at\s+({_FLOAT})\s+({_FLOAT})(?:\s+({_FLOAT}))?\s*\)", re.S)
_TRANSLATE = re.compile(rf"\(\s*translate\s+({_FLOAT})\s+({_FLOAT})\s*\)", re.S)
_ROTATE = re.compile(rf"\(\s*rotate\s+({_FLOAT})\s*\)", re.S)
_SCALE = re.compile(rf"\(\s*scale\s+({_FLOAT})\s+({_FLOAT})\s*\)", re.S)


@dataclass(frozen=True)
class Placement:
    """Where one footprint is: position (mm), rotation (degrees) and side."""

    uuid: str
    reference: str
    x: float
    y: float
    rotation: float
    layer: str
    scale: tuple[float, float] = (1.0, 1.0)


Where = tuple[float, float, float, tuple[float, float]]  # x, y, rotation, scale


def _placement(kids: dict[str, list[str]]) -> Where | None:
    """Position, rotation and scale: KiCad 11's ``(transform ...)`` or the older ``(at ...)``.

    As KiCad reads a transform, a part it lacks keeps its default (origin, 0 degrees,
    scale 1).
    """
    if kids.get("transform"):
        x = y = rotation = 0.0
        scale = (1.0, 1.0)
        for part in _children(kids["transform"][0]).values():
            block = part[0].strip()
            if m := _TRANSLATE.fullmatch(block):
                x, y = float(m.group(1)), float(m.group(2))
            elif m := _ROTATE.fullmatch(block):
                rotation = float(m.group(1))
            elif m := _SCALE.fullmatch(block):
                scale = (float(m.group(1)), float(m.group(2)))
            else:
                return None
        return x, y, rotation, scale
    at = _AT.fullmatch(kids["at"][0].strip()) if kids.get("at") else None
    if at is None:
        return None
    return float(at.group(1)), float(at.group(2)), float(at.group(3) or 0.0), (1.0, 1.0)


def parse_footprints(text: str, where: str = "the board") -> tuple[list[Placement], int]:
    """The board's footprints, and how many could not be read (no UUID or position)."""
    head, children = top_level_blocks(text, where)
    if head != "kicad_pcb":
        raise ValueError(f"{where} is not a KiCad board (it starts with '{head or '?'}').")
    found: list[Placement] = []
    unreadable = 0
    for start, end, child_head, _atom in children:
        if child_head != "footprint":
            continue
        block = text[start:end]
        try:
            kids = _children(block)
        except ValueError:
            unreadable += 1
            continue
        uuid = _text(kids, "uuid")
        try:
            where_at = _placement(kids)
        except ValueError:
            where_at = None
        if not uuid or where_at is None:
            unreadable += 1
            continue
        reference = ""
        for prop in kids.get("property", []):
            names = _names(prop)
            if len(names) >= 2 and names[0] == "Reference":
                reference = names[1]
                break
        found.append(
            Placement(
                uuid=uuid,
                reference=reference,
                x=where_at[0],
                y=where_at[1],
                rotation=where_at[2] % 360,
                layer=_text(kids, "layer") or "",
                scale=where_at[3],
            )
        )
    return found, unreadable


@dataclass
class FootprintChanges:
    added: list[Placement] = field(default_factory=list)
    removed: list[Placement] = field(default_factory=list)
    changed: list[tuple[Placement, Placement]] = field(default_factory=list)  # (old, new)


def _same_scale(a: Placement, b: Placement) -> bool:
    return all(math.isclose(p, q, abs_tol=1e-6) for p, q in zip(a.scale, b.scale, strict=True))


def _same(a: Placement, b: Placement) -> bool:
    turn = abs(a.rotation - b.rotation) % 360
    return (
        math.isclose(a.x, b.x, abs_tol=1e-4)
        and math.isclose(a.y, b.y, abs_tol=1e-4)
        and min(turn, 360 - turn) < 1e-3
        and a.layer == b.layer
        and a.reference == b.reference
        and _same_scale(a, b)
    )


def diff_footprints(old: Iterable[Placement], new: Iterable[Placement]) -> FootprintChanges:
    """Footprints added, removed, and moved, turned, flipped or renamed, by UUID."""
    before = {p.uuid: p for p in old}
    after = {p.uuid: p for p in new}
    changes = FootprintChanges()
    for uuid, placement in after.items():
        was = before.get(uuid)
        if was is None:
            changes.added.append(placement)
        elif not _same(was, placement):
            changes.changed.append((was, placement))
    changes.removed = [p for uuid, p in before.items() if uuid not in after]
    return changes


def describe_change(old: Placement, new: Placement) -> str:
    """What changed about one footprint, in words."""
    parts = []
    distance = math.dist((old.x, old.y), (new.x, new.y))
    if distance >= 1e-4:
        parts.append(
            f"moved {distance:.3f} mm from ({old.x:g}, {old.y:g}) to ({new.x:g}, {new.y:g})"
        )
    turn = abs(old.rotation - new.rotation) % 360
    if min(turn, 360 - turn) >= 1e-3:
        parts.append(f"turned from {old.rotation:g} to {new.rotation:g} degrees")
    if old.layer != new.layer:
        parts.append(f"flipped from {old.layer} to {new.layer}")
    if not _same_scale(old, new):
        (ox, oy), (nx, ny) = old.scale, new.scale
        parts.append(f"scaled from {ox:g} x {oy:g} to {nx:g} x {ny:g}")
    if old.reference != new.reference:
        parts.append(f"renamed from {old.reference}")
    return f"{new.reference or new.uuid} ({new.uuid}): " + ", ".join(parts)
