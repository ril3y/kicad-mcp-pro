"""Find clear spots for footprint reference labels (pure geometry, millimetres).

A box is ``(x1, y1, x2, y2)`` with ``x1 <= x2`` and ``y1 <= y2``. Obstacles are kept per
board side ("F" or "B"); a label only has to clear what is on its own side.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

Box = tuple[float, float, float, float]

_BUCKET_MM = 5.0
_UNDER_PART = 1000.0


def grow(box: Box, by: float) -> Box:
    return (box[0] - by, box[1] - by, box[2] + by, box[3] + by)


def overlaps(a: Box, b: Box) -> bool:
    """True when the boxes share area (touching edges do not count)."""
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def union(boxes: Iterable[Box]) -> Box | None:
    boxes = list(boxes)
    if not boxes:
        return None
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def centred(x: float, y: float, width: float, height: float) -> Box:
    return (x - width / 2, y - height / 2, x + width / 2, y + height / 2)


class Obstacles:
    """Boxes on one side of the board, bucketed for quick overlap tests."""

    def __init__(self) -> None:
        self._boxes: dict[int, tuple[Box, str]] = {}
        self._grid: dict[tuple[int, int], set[int]] = defaultdict(set)
        self._next = 0

    def _cells(self, box: Box) -> Iterable[tuple[int, int]]:
        for gx in range(math.floor(box[0] / _BUCKET_MM), math.floor(box[2] / _BUCKET_MM) + 1):
            for gy in range(math.floor(box[1] / _BUCKET_MM), math.floor(box[3] / _BUCKET_MM) + 1):
                yield gx, gy

    def add(self, box: Box, owner: str = "") -> int:
        key = self._next
        self._next += 1
        self._boxes[key] = (box, owner)
        for cell in self._cells(box):
            self._grid[cell].add(key)
        return key

    def remove(self, key: int) -> None:
        box, _owner = self._boxes.pop(key)
        for cell in self._cells(box):
            self._grid[cell].discard(key)

    def hit(self, box: Box) -> str | None:
        """The owner of an obstacle the box overlaps ("" for unnamed), or None."""
        seen: set[int] = set()
        for cell in self._cells(box):
            for key in self._grid.get(cell, ()):
                if key in seen:
                    continue
                seen.add(key)
                other, owner = self._boxes[key]
                if overlaps(box, other):
                    return owner
        return None


@dataclass
class Label:
    """A reference label to place."""

    reference: str
    side: str  # "F" or "B"
    centre: tuple[float, float]
    angle: float  # degrees, board frame, as drawn (0 or 90 after keep-upright)
    length: float  # along the text
    height: float  # across the text
    body: Box | None  # the part's pads and silkscreen together
    key: int | None = None  # its current box in the side's Obstacles

    def box(self, x: float, y: float, angle: float) -> Box:
        if round(angle) % 180 == 90:
            return centred(x, y, self.height, self.length)
        return centred(x, y, self.length, self.height)


@dataclass
class Placement:
    reference: str
    old: tuple[float, float]
    old_angle: float
    new: tuple[float, float] | None
    angle: float
    reason: str = ""
    moved_mm: float = 0.0
    box: Box | None = None
    blockers: list[str] = field(default_factory=list)


def _side_of(point: tuple[float, float], body: Box) -> str:
    """Which side of the body the point lies on: "top", "bottom", "left" or "right"."""
    cx, cy = (body[0] + body[2]) / 2, (body[1] + body[3]) / 2
    dx, dy = point[0] - cx, point[1] - cy
    half_w, half_h = max((body[2] - body[0]) / 2, 1e-6), max((body[3] - body[1]) / 2, 1e-6)
    if abs(dx) / half_w >= abs(dy) / half_h:
        return "right" if dx >= 0 else "left"
    return "bottom" if dy >= 0 else "top"


def is_clear(
    label: Label,
    box: Box,
    obstacles: Obstacles,
    inside: Box,
    edges: Obstacles,
    clearance: float,
) -> str | None:
    """Why the box is not a clear spot for the label, or None when it is."""
    padded = grow(box, clearance)
    if not (
        padded[0] >= inside[0]
        and padded[1] >= inside[1]
        and padded[2] <= inside[2]
        and padded[3] <= inside[3]
    ):
        return "board edge"
    if edges.hit(padded) is not None:
        return "board edge"
    owner = obstacles.hit(padded)
    if owner is not None:
        return owner or "an obstacle"
    return None


def place(
    label: Label,
    obstacles: Obstacles,
    board: Box,
    edges: Obstacles,
    *,
    clearance: float = 0.1,
    edge_clearance: float = 0.3,
    step: float = 0.25,
    reach: float = 5.0,
    angles: tuple[float, ...] = (0.0, 90.0),
) -> Placement:
    """The nearest clear spot for one label; updates ``obstacles`` when it moves."""
    inside = grow(board, -edge_clearance)
    result = Placement(label.reference, label.centre, label.angle, None, label.angle)
    if label.key is not None:
        obstacles.remove(label.key)
    current = label.box(*label.centre, label.angle)
    if not is_clear(label, current, obstacles, inside, edges, clearance):
        result.new, result.box, result.reason = label.centre, current, "already clear"
        label.key = obstacles.add(current, label.reference)
        return result
    around = label.body or centred(*label.centre, 0.0, 0.0)
    preferred = _side_of(label.centre, around) if label.body else ""
    cx, cy = label.centre
    span = int(math.ceil((max(around[2] - around[0], around[3] - around[1]) / 2 + reach) / step))
    bx, by = (around[0] + around[2]) / 2, (around[1] + around[3]) / 2
    candidates: list[tuple[float, float, float, float]] = []
    for i in range(-span, span + 1):
        for j in range(-span, span + 1):
            x, y = round(bx + i * step, 4), round(by + j * step, 4)
            moved = math.hypot(x - cx, y - cy)
            if moved > reach + max(around[2] - around[0], around[3] - around[1]):
                continue
            for angle in angles:
                box = label.box(x, y, angle)
                score = moved
                if preferred and _side_of((x, y), around) != preferred:
                    score += 1.0
                if round(angle) % 180 != round(label.angle) % 180:
                    score += 0.5
                if label.body and overlaps(box, label.body):
                    # Over its own part the label would sit under the part's body:
                    # only when nothing outside is clear.
                    score += _UNDER_PART
                candidates.append((score, x, y, angle))
    candidates.sort()
    blockers: dict[str, int] = defaultdict(int)
    for _score, x, y, angle in candidates:
        box = label.box(x, y, angle)
        why = is_clear(label, box, obstacles, inside, edges, clearance)
        if why is None:
            result.new, result.angle, result.box = (x, y), angle, box
            result.moved_mm = math.hypot(x - cx, y - cy)
            if label.body and overlaps(box, label.body):
                result.reason = "inside its part's outline (no clear spot outside)"
            label.key = obstacles.add(box, label.reference)
            return result
        blockers[why] += 1
    result.reason = f"no clear spot within {reach:g} mm"
    result.blockers = [name for name, _n in sorted(blockers.items(), key=lambda kv: -kv[1])[:3]]
    label.key = obstacles.add(current, label.reference)
    return result


__all__ = [
    "Box",
    "Label",
    "Obstacles",
    "Placement",
    "centred",
    "grow",
    "is_clear",
    "overlaps",
    "place",
    "union",
]
