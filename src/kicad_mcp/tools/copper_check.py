"""Copper checks that DRC does not make: stacked vias, vias in pads, tracks in islands.

Pure geometry in mm, so the rules can be tested without KiCad. The tool that
reads the board is ``pcb_check_copper`` in ``pcb_check_tools``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

Point = tuple[float, float]
Ring = list[Point]


@dataclass
class Via:
    uuid: str
    net: str
    x: float
    y: float
    diameter: float
    drill: float


@dataclass
class Pad:
    uuid: str
    net: str
    owner: str  # "R1 pad 2"
    x: float
    y: float
    layers: frozenset[str]  # copper layer names the pad is on
    shape: Ring  # outline on the layer it was read from


@dataclass
class Track:
    uuid: str
    net: str
    layer: str
    start: Point
    end: Point
    width: float = 0.2


@dataclass
class Island:
    zone: str  # zone name, or its uuid when unnamed
    net: str
    layer: str
    outline: Ring
    holes: list[Ring] = field(default_factory=list)
    clearance: float = 0.2  # the zone's copper clearance
    box: tuple[float, float, float, float] = field(init=False)

    def __post_init__(self) -> None:
        self.box = ring_box(self.outline)

    def filled(self, point: Point) -> bool:
        """Whether the point is on this island's copper (inside, not in a hole)."""
        if not _in_box(point, self.box) or not inside(point, self.outline):
            return False
        return not any(inside(point, hole) for hole in self.holes)


@dataclass
class Finding:
    kind: str  # "stacked via", "via in pad", "track in island"
    net: str
    layer: str
    x: float
    y: float
    uuid: str
    detail: str

    def line(self) -> str:
        return (
            f"{self.kind}: net {self.net or '(none)'}, {self.layer}, "
            f"({self.x:.3f}, {self.y:.3f}) mm, {self.uuid} - {self.detail}"
        )


def ring_box(ring: Ring) -> tuple[float, float, float, float]:
    xs = [p[0] for p in ring] or [0.0]
    ys = [p[1] for p in ring] or [0.0]
    return (min(xs), min(ys), max(xs), max(ys))


def inside(point: Point, ring: Ring) -> bool:
    """Even-odd test; a point on the outline counts as inside."""
    x, y = point
    hit = False
    count = len(ring)
    for i in range(count):
        ax, ay = ring[i]
        bx, by = ring[(i + 1) % count]
        if _on_segment(point, (ax, ay), (bx, by)):
            return True
        if (ay > y) != (by > y):
            cross = ax + (y - ay) * (bx - ax) / (by - ay)
            if x < cross:
                hit = not hit
    return hit


def _on_segment(p: Point, a: Point, b: Point, tol: float = 1e-6) -> bool:
    (px, py), (ax, ay), (bx, by) = p, a, b
    if abs((bx - ax) * (py - ay) - (by - ay) * (px - ax)) > tol * max(1.0, math.dist(a, b)):
        return False
    return (
        min(ax, bx) - tol <= px <= max(ax, bx) + tol
        and min(ay, by) - tol <= py <= max(ay, by) + tol
    )


def _in_box(point: Point, box: tuple[float, float, float, float]) -> bool:
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


def stacked_vias(vias: list[Via], cell: float = 2.0) -> list[Finding]:
    """Pairs of vias where the hole of one overlaps or touches the copper of the other."""
    grid: dict[tuple[int, int], list[int]] = {}
    for index, via in enumerate(vias):
        grid.setdefault((int(via.x // cell), int(via.y // cell)), []).append(index)
    findings: list[Finding] = []
    for index, via in enumerate(vias):
        gx, gy = int(via.x // cell), int(via.y // cell)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for other_index in grid.get((gx + dx, gy + dy), []):
                    if other_index <= index:
                        continue
                    other = vias[other_index]
                    reach = max(
                        via.drill / 2 + other.diameter / 2, via.diameter / 2 + other.drill / 2
                    )
                    gap = math.dist((via.x, via.y), (other.x, other.y)) - reach
                    if gap <= 1e-6:
                        nets = via.net if via.net == other.net else f"{via.net} / {other.net}"
                        findings.append(
                            Finding(
                                "stacked via",
                                nets,
                                "all",
                                via.x,
                                via.y,
                                via.uuid,
                                f"hole meets via {other.uuid} (net {other.net or '(none)'}) at "
                                f"({other.x:.3f}, {other.y:.3f}), {-gap:.3f} mm overlap",
                            )  # fmt: skip
                        )
    return findings


def vias_in_pads(vias: list[Via], pads: list[Pad]) -> list[Finding]:
    """Vias whose centre lies on a pad, of any net."""
    findings: list[Finding] = []
    boxes = [ring_box(pad.shape) for pad in pads]
    for via in vias:
        for pad, box in zip(pads, boxes, strict=True):
            if not _in_box((via.x, via.y), box) or not inside((via.x, via.y), pad.shape):
                continue
            same = "same net" if pad.net == via.net else f"pad net {pad.net or '(none)'}"
            layer = ", ".join(sorted(pad.layers))
            findings.append(
                Finding(
                    "via in pad",
                    via.net,
                    layer,
                    via.x,
                    via.y,
                    via.uuid,
                    f"inside {pad.owner} ({same})",
                )  # fmt: skip
            )
    return findings


def tracks_in_islands(tracks: list[Track], islands: list[Island], pads: list[Pad]) -> list[Finding]:
    """Tracks on an inner layer that run through another net's zone island.

    A track runs through an island when, at some point along it, the island's copper
    lies on both sides of it, just beyond the gap the zone keeps around the track.
    It is left out when its own net has a pad on that layer inside the island
    outline, since the track then has a reason to be there.
    """
    by_layer: dict[str, list[Island]] = {}
    for island in islands:
        by_layer.setdefault(island.layer, []).append(island)
    findings: list[Finding] = []
    for track in tracks:
        if track.layer in ("F.Cu", "B.Cu"):
            continue
        (ax, ay), (bx, by) = track.start, track.end
        length = math.dist(track.start, track.end)
        if length == 0:
            continue
        nx, ny = -(by - ay) / length, (bx - ax) / length  # unit normal
        samples = max(2, min(50, int(length / 0.5)))
        middle = ((ax + bx) / 2, (ay + by) / 2)
        for island in by_layer.get(track.layer, []):
            if island.net == track.net:
                continue
            reach = track.width / 2 + island.clearance + 0.05
            box = (
                island.box[0] - reach,
                island.box[1] - reach,
                island.box[2] + reach,
                island.box[3] + reach,
            )
            if not (_in_box(track.start, box) or _in_box(track.end, box) or _in_box(middle, box)):
                if not _segment_meets_box(track.start, track.end, box):
                    continue
            through = None
            for k in range(1, samples):
                t = k / samples
                px, py = ax + (bx - ax) * t, ay + (by - ay) * t
                left = (px + nx * reach, py + ny * reach)
                right = (px - nx * reach, py - ny * reach)
                if island.filled(left) and island.filled(right):
                    through = (px, py)
                    break
            if through is None:
                continue
            if any(
                pad.net == track.net
                and track.layer in pad.layers
                and _in_box((pad.x, pad.y), island.box)
                and inside((pad.x, pad.y), island.outline)
                for pad in pads
            ):
                continue
            findings.append(
                Finding(
                    "track in island",
                    track.net,
                    track.layer,
                    through[0],
                    through[1],
                    track.uuid,
                    f"runs through an island of zone {island.zone} (net {island.net or '(none)'})",
                )  # fmt: skip
            )
    return findings


def _segment_meets_box(a: Point, b: Point, box: tuple[float, float, float, float]) -> bool:
    """Whether segment a-b passes through the box (Liang-Barsky clip)."""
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
