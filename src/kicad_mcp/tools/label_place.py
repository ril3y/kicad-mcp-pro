"""Find clear spots for footprint reference labels (pure geometry, millimetres).

A box is ``(x1, y1, x2, y2)`` with ``x1 <= x2`` and ``y1 <= y2``. Obstacles are kept per
board side ("F" or "B"); a label only has to clear what is on its own side. The board
is its closed Edge.Cuts contours: a point is board material when it lies inside an odd
number of them, so cut-outs and concave outlines count.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

Box = tuple[float, float, float, float]
Point = tuple[float, float]

_BUCKET_MM = 5.0
_UNDER_PART = 1000.0
_MAX_STEPS = 60  # candidate positions per axis on each side of the part
_JOIN_MM = 0.002  # contour ends closer than this are joined


def grow(box: Box, by: float) -> Box:
    return (box[0] - by, box[1] - by, box[2] + by, box[3] + by)


def overlaps(a: Box, b: Box) -> bool:
    """True when the boxes share area (touching edges do not count)."""
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def gap(a: Box, b: Box) -> float:
    """Distance between two boxes; 0 when they touch or overlap."""
    dx = max(b[0] - a[2], a[0] - b[2], 0.0)
    dy = max(b[1] - a[3], a[1] - b[3], 0.0)
    return math.hypot(dx, dy)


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


def shifted(box: Box, x: float, y: float) -> Box:
    return (box[0] + x, box[1] + y, box[2] + x, box[3] + y)


def _cells(box: Box) -> Iterable[tuple[int, int]]:
    for gx in range(math.floor(box[0] / _BUCKET_MM), math.floor(box[2] / _BUCKET_MM) + 1):
        for gy in range(math.floor(box[1] / _BUCKET_MM), math.floor(box[3] / _BUCKET_MM) + 1):
            yield gx, gy


class Obstacles:
    """Boxes on one side of the board, bucketed for quick overlap tests."""

    def __init__(self) -> None:
        self._boxes: dict[int, tuple[Box, str]] = {}
        self._grid: dict[tuple[int, int], set[int]] = defaultdict(set)
        self._next = 0

    def add(self, box: Box, owner: str = "") -> int:
        key = self._next
        self._next += 1
        self._boxes[key] = (box, owner)
        for cell in _cells(box):
            self._grid[cell].add(key)
        return key

    def remove(self, key: int) -> None:
        box, _owner = self._boxes.pop(key)
        for cell in _cells(box):
            self._grid[cell].discard(key)

    def hit(self, box: Box) -> str | None:
        """The owner of an obstacle the box overlaps ("" for unnamed), or None."""
        seen: set[int] = set()
        for cell in _cells(box):
            for key in self._grid.get(cell, ()):
                if key in seen:
                    continue
                seen.add(key)
                other, owner = self._boxes[key]
                if overlaps(box, other):
                    return owner
        return None


def close_rings(pieces: list[list[Point]]) -> tuple[list[list[Point]], int]:
    """Join outline pieces into closed contours.

    Each piece is a run of points. A piece whose ends meet is a contour on its own;
    the rest are chained end to end. Returns the contours and the number of chains
    that could not be closed.
    """

    def key(p: Point) -> tuple[int, int]:
        return (round(p[0] / _JOIN_MM), round(p[1] / _JOIN_MM))

    def near(a: Point, b: Point) -> bool:
        return math.dist(a, b) <= _JOIN_MM * 1.5

    rings: list[list[Point]] = []
    open_pieces: list[list[Point]] = []
    for piece in pieces:
        if len(piece) < 2:
            continue
        if len(piece) >= 3 and near(piece[0], piece[-1]):
            rings.append(piece[:-1])
        else:
            open_pieces.append(piece)
    ends: dict[tuple[int, int], list[int]] = defaultdict(list)
    for index, piece in enumerate(open_pieces):
        for point in (piece[0], piece[-1]):
            gx, gy = key(point)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    ends[(gx + dx, gy + dy)].append(index)
    used = [False] * len(open_pieces)
    unclosed = 0
    for start in range(len(open_pieces)):
        if used[start]:
            continue
        used[start] = True
        chain = list(open_pieces[start])
        closed = False
        turned = False
        while True:
            if len(chain) >= 3 and near(chain[0], chain[-1]):
                closed = True
                break
            tail = chain[-1]
            following: list[Point] | None = None
            for index in ends.get(key(tail), []):
                if used[index]:
                    continue
                piece = open_pieces[index]
                if near(piece[0], tail):
                    following = piece[1:]
                elif near(piece[-1], tail):
                    following = list(reversed(piece))[1:]
                else:
                    continue
                used[index] = True
                break
            if following is None:
                if turned:
                    break
                # Nothing joins at this end: continue from the other one.
                chain.reverse()
                turned = True
                continue
            chain.extend(following)
        if closed:
            rings.append(chain[:-1])
        else:
            unclosed += 1
    return rings, unclosed


def _crosses_box(a: Point, b: Point, box: Box) -> bool:
    """True when the segment a-b passes through the box (Liang-Barsky clip)."""
    t0, t1 = 0.0, 1.0
    dx, dy = b[0] - a[0], b[1] - a[1]
    for p, q in (
        (-dx, a[0] - box[0]),
        (dx, box[2] - a[0]),
        (-dy, a[1] - box[1]),
        (dy, box[3] - a[1]),
    ):
        if p == 0:
            if q < 0:
                return False
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return False
    return True


class Outline:
    """The board's closed Edge.Cuts contours."""

    def __init__(self, rings: list[list[Point]], allowance: float = 0.0) -> None:
        # How far the contours may stray from the true edge (curves flattened to
        # chords); every fit test keeps this much extra room.
        self.allowance = allowance
        self.rings = [ring for ring in rings if len(ring) >= 3]
        self._segments: list[tuple[Point, Point]] = []
        self._grid: dict[tuple[int, int], list[int]] = defaultdict(list)
        boxes: list[Box] = []
        for ring in self.rings:
            boxes.append(
                (
                    min(p[0] for p in ring),
                    min(p[1] for p in ring),
                    max(p[0] for p in ring),
                    max(p[1] for p in ring),
                )
            )
            for i, a in enumerate(ring):
                b = ring[(i + 1) % len(ring)]
                index = len(self._segments)
                self._segments.append((a, b))
                box = (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))
                for cell in _cells(box):
                    self._grid[cell].append(index)
        self.box = union(boxes)

    def material(self, point: Point) -> bool:
        """Whether the point is on the board (inside an odd number of contours)."""
        x, y = point
        count = 0
        for ring in self.rings:
            hit = False
            for i, (ax, ay) in enumerate(ring):
                bx, by = ring[(i + 1) % len(ring)]
                if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
                    hit = not hit
            count += hit
        return count % 2 == 1

    def fits(self, box: Box, clearance: float) -> bool:
        """Whether the box, grown by ``clearance``, lies wholly on board material."""
        padded = grow(box, clearance + self.allowance)
        corners = (
            (padded[0], padded[1]),
            (padded[2], padded[1]),
            (padded[2], padded[3]),
            (padded[0], padded[3]),
        )
        if not all(self.material(corner) for corner in corners):
            return False
        seen: set[int] = set()
        for cell in _cells(padded):
            for index in self._grid.get(cell, ()):
                if index in seen:
                    continue
                seen.add(index)
                if _crosses_box(*self._segments[index], padded):
                    return False
        return True


@dataclass
class Label:
    """A reference label to place."""

    reference: str
    side: str  # "F" or "B"
    centre: Point  # centre of the box it is drawn in now
    angle: float  # degrees, board frame, as drawn
    drawn: Box  # the box it is drawn in now
    body: Box | None  # the part's pads and silkscreen together
    shapes: dict[float, Box] = field(default_factory=dict)  # angle -> box around its anchor
    key: int | None = None  # its current box in the side's Obstacles

    def box(self, x: float, y: float, angle: float) -> Box:
        """The box the label would have, anchored centre-centre at (x, y)."""
        return shifted(self.shapes[angle], x, y)


@dataclass
class Placement:
    reference: str
    old: Point
    old_angle: float
    new: Point | None
    angle: float
    reason: str = ""
    moved_mm: float = 0.0
    box: Box | None = None
    blockers: list[str] = field(default_factory=list)


def _side_of(point: Point, body: Box) -> str:
    """Which side of the body the point lies on: "top", "bottom", "left" or "right"."""
    cx, cy = (body[0] + body[2]) / 2, (body[1] + body[3]) / 2
    dx, dy = point[0] - cx, point[1] - cy
    half_w, half_h = max((body[2] - body[0]) / 2, 1e-6), max((body[3] - body[1]) / 2, 1e-6)
    if abs(dx) / half_w >= abs(dy) / half_h:
        return "right" if dx >= 0 else "left"
    return "bottom" if dy >= 0 else "top"


def is_clear(
    box: Box, obstacles: Obstacles, outline: Outline, clearance: float, edge_clearance: float
) -> str | None:
    """Why the box is not a clear spot, or None when it is."""
    if not outline.fits(box, edge_clearance):
        return "board edge"
    owner = obstacles.hit(grow(box, clearance))
    if owner is not None:
        return owner or "an obstacle"
    return None


def place(
    label: Label,
    obstacles: Obstacles,
    outline: Outline,
    *,
    clearance: float = 0.1,
    edge_clearance: float = 0.3,
    step: float = 0.25,
    reach: float = 5.0,
) -> Placement:
    """The nearest clear spot for one label; updates ``obstacles`` when it moves.

    Candidates are anchor positions whose label box is at most ``reach`` from the
    part (its pads and silkscreen), at each angle in ``label.shapes``. The grid step
    grows on large parts so that at most ``_MAX_STEPS`` positions are tried each way
    along each axis.
    """
    result = Placement(label.reference, label.centre, label.angle, None, label.angle)
    if label.key is not None:
        obstacles.remove(label.key)
    if is_clear(label.drawn, obstacles, outline, clearance, edge_clearance) is None:
        result.new, result.box, result.reason = label.centre, label.drawn, "already clear"
        label.key = obstacles.add(label.drawn, f"label {label.reference}")
        return result
    around = label.body or label.drawn
    preferred = _side_of(label.centre, around) if label.body else ""
    cx, cy = label.centre
    bx, by = (around[0] + around[2]) / 2, (around[1] + around[3]) / 2
    longest = max((max(s[2] - s[0], s[3] - s[1]) for s in label.shapes.values()), default=0.0)
    half_x = (around[2] - around[0]) / 2 + reach + longest
    half_y = (around[3] - around[1]) / 2 + reach + longest
    step_x = max(step, half_x / _MAX_STEPS)
    step_y = max(step, half_y / _MAX_STEPS)
    reach_x, reach_y = math.ceil(half_x / step_x), math.ceil(half_y / step_y)
    candidates: list[tuple[float, float, float, float]] = []
    for i in range(-reach_x, reach_x + 1):
        for j in range(-reach_y, reach_y + 1):
            x, y = round(bx + i * step_x, 4), round(by + j * step_y, 4)
            moved = math.hypot(x - cx, y - cy)
            for angle in label.shapes:
                box = label.box(x, y, angle)
                if gap(box, around) > reach:
                    continue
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
        why = is_clear(box, obstacles, outline, clearance, edge_clearance)
        if why is None:
            result.new, result.angle, result.box = (x, y), angle, box
            result.moved_mm = math.hypot(x - cx, y - cy)
            if label.body and overlaps(box, label.body):
                result.reason = "inside its part's outline (no clear spot outside)"
            label.key = obstacles.add(box, f"label {label.reference}")
            return result
        blockers[why] += 1
    result.reason = f"no clear spot within {reach:g} mm"
    result.blockers = [name for name, _n in sorted(blockers.items(), key=lambda kv: -kv[1])[:3]]
    label.key = obstacles.add(label.drawn, f"label {label.reference}")
    return result


__all__ = [
    "Box",
    "Label",
    "Obstacles",
    "Outline",
    "Placement",
    "centred",
    "close_rings",
    "gap",
    "grow",
    "is_clear",
    "overlaps",
    "place",
    "shifted",
    "union",
]
