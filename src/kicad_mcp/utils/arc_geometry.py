"""Geometry of a circular arc given as start, mid and end points.

KiCad stores arc tracks by three points on the curve. Treating them as the straight
chord from start to end misjudges where the copper is: a block test or a clearance
test against the chord misses the bulge. These helpers work on the real curve.
Units are whatever the caller uses (mm throughout this package); the y axis
direction does not matter.
"""

from __future__ import annotations

import math

Point = tuple[float, float]

_TAU = 2.0 * math.pi

# Board coordinates are whole nanometres; float error in arc math is far below this.
# Comparisons against a box allow this much so an arc touching the edge still counts.
TOLERANCE_MM = 1e-7


def _circle(start: Point, mid: Point, end: Point) -> tuple[float, float, float] | None:
    """Centre and radius of the circle through the three points, or None if collinear.

    Worked relative to ``start`` so that board coordinates tens of millimetres from the
    origin do not cost precision in the squared terms.
    """
    ox, oy = start
    bx, by = mid[0] - ox, mid[1] - oy
    cx, cy = end[0] - ox, end[1] - oy
    d = 2.0 * (bx * cy - by * cx)
    scale = max(abs(bx), abs(by), abs(cx), abs(cy), 1e-12)
    if abs(d) <= 1e-12 * scale * scale:
        return None
    b2, c2 = bx * bx + by * by, cx * cx + cy * cy
    ux = (cy * b2 - by * c2) / d
    uy = (bx * c2 - cx * b2) / d
    return ox + ux, oy + uy, math.hypot(ux, uy)


def _sweep(start: Point, mid: Point, end: Point, centre: Point) -> tuple[float, float]:
    """Start angle and signed sweep (positive = increasing angle) through mid."""
    cx, cy = centre
    a0 = math.atan2(start[1] - cy, start[0] - cx)
    am = math.atan2(mid[1] - cy, mid[0] - cx)
    a1 = math.atan2(end[1] - cy, end[0] - cx)
    forward = (a1 - a0) % _TAU
    if (am - a0) % _TAU <= forward:
        return a0, forward
    return a0, forward - _TAU


def _on_sweep(angle: float, a0: float, sweep: float) -> bool:
    if sweep >= 0:
        return (angle - a0) % _TAU <= sweep + 1e-12
    return (a0 - angle) % _TAU <= -sweep + 1e-12


def arc_bounds(start: Point, mid: Point, end: Point) -> tuple[float, float, float, float]:
    """Axis-aligned bounds (min_x, min_y, max_x, max_y) of the arc itself."""
    xs = [start[0], end[0]]
    ys = [start[1], end[1]]
    circle = _circle(start, mid, end)
    if circle is None:
        xs.append(mid[0])
        ys.append(mid[1])
        return min(xs), min(ys), max(xs), max(ys)
    cx, cy, r = circle
    a0, sweep = _sweep(start, mid, end, (cx, cy))
    for angle, px, py in (
        (0.0, cx + r, cy),
        (math.pi / 2, cx, cy + r),
        (math.pi, cx - r, cy),
        (-math.pi / 2, cx, cy - r),
    ):
        if _on_sweep(angle, a0, sweep):
            xs.append(px)
            ys.append(py)
    return min(xs), min(ys), max(xs), max(ys)


def _segment_distance(px: float, py: float, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    span = dx * dx + dy * dy
    t = 0.0 if span == 0 else max(0.0, min(1.0, ((px - a[0]) * dx + (py - a[1]) * dy) / span))
    return math.hypot(px - a[0] - t * dx, py - a[1] - t * dy)


def distance_to_arc(px: float, py: float, start: Point, mid: Point, end: Point) -> float:
    """Shortest distance from (px, py) to the arc."""
    circle = _circle(start, mid, end)
    if circle is None:
        ends = sorted((start, mid, end))
        return _segment_distance(px, py, ends[0], ends[-1])
    cx, cy, r = circle
    a0, sweep = _sweep(start, mid, end, (cx, cy))
    if _on_sweep(math.atan2(py - cy, px - cx), a0, sweep):
        return abs(math.hypot(px - cx, py - cy) - r)
    return min(math.hypot(px - start[0], py - start[1]), math.hypot(px - end[0], py - end[1]))


def arc_points(start: Point, mid: Point, end: Point, max_step_mm: float = 0.5) -> list[Point]:
    """Points along the arc from start to end, no more than ``max_step_mm`` apart."""
    circle = _circle(start, mid, end)
    if circle is None:
        return [start, end]
    cx, cy, r = circle
    a0, sweep = _sweep(start, mid, end, (cx, cy))
    steps = max(2, math.ceil(abs(sweep) * r / max(max_step_mm, 1e-6)))
    points = [
        (cx + r * math.cos(a0 + sweep * i / steps), cy + r * math.sin(a0 + sweep * i / steps))
        for i in range(1, steps)
    ]
    return [start, *points, end]
