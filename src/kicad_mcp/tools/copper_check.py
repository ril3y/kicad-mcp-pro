"""Copper checks that DRC does not make: stacked vias, vias in pads, tracks through pours.

Pure geometry in mm, so the rules can be tested without KiCad. The tool that
reads the board is ``pcb_check_copper`` in ``pcb_check_tools``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

Point = tuple[float, float]
Ring = list[Point]
BoxT = tuple[float, float, float, float]


@dataclass
class Via:
    uuid: str
    net: str
    x: float
    y: float
    diameter: float  # the largest copper size of its padstack
    drill: float
    layers: frozenset[str]  # copper layers it connects


@dataclass
class Pad:
    uuid: str
    net: str
    owner: str  # "R1 pad 2"
    x: float
    y: float
    layers: frozenset[str]  # copper layer names the pad is on
    shapes: dict[str, Ring] = field(default_factory=dict)  # layer -> outline, where read


@dataclass
class Track:
    uuid: str
    net: str
    layer: str
    path: list[Point]  # a straight track has two points; an arc is followed closely
    width: float = 0.2


_BAND_MM = 0.25


class _Bands:
    """A ring's edges bucketed by horizontal band, for fast even-odd tests."""

    def __init__(self, ring: Ring) -> None:
        self.bands: dict[int, list[tuple[float, float, float, float]]] = {}
        count = len(ring)
        for i in range(count):
            ax, ay = ring[i]
            bx, by = ring[(i + 1) % count]
            if ay == by:
                continue  # a level edge never crosses a horizontal ray
            low, high = min(ay, by), max(ay, by)
            for band in range(math.floor(low / _BAND_MM), math.floor(high / _BAND_MM) + 1):
                self.bands.setdefault(band, []).append((ax, ay, bx, by))

    def inside(self, point: Point) -> bool:
        x, y = point
        hit = False
        for ax, ay, bx, by in self.bands.get(math.floor(y / _BAND_MM), ()):
            if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
                hit = not hit
        return hit


@dataclass
class Island:
    zone: str  # zone name, or its uuid when unnamed
    net: str
    layer: str
    outline: Ring
    holes: list[Ring] = field(default_factory=list)
    clearance: float = 0.2  # the zone's copper clearance
    box: BoxT = field(init=False)
    _outline: _Bands = field(init=False, repr=False)
    _holes: list[tuple[BoxT, _Bands]] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self.box = ring_box(self.outline)
        self._outline = _Bands(self.outline)
        self._holes = [(ring_box(hole), _Bands(hole)) for hole in self.holes]

    def filled(self, point: Point) -> bool:
        """Whether the point is on this island's copper (inside, not in a hole)."""
        if not _in_box(point, self.box) or not self._outline.inside(point):
            return False
        return not any(_in_box(point, box) and bands.inside(point) for box, bands in self._holes)


@dataclass
class Finding:
    kind: str  # "stacked via", "via in pad", "track through pour"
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


def ring_box(ring: Ring) -> BoxT:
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


def _in_box(point: Point, box: BoxT) -> bool:
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


def _layers_text(layers: frozenset[str] | set[str], order: list[str] | None = None) -> str:
    rank = {name: index for index, name in enumerate(order or [])}
    return ",".join(sorted(layers, key=lambda name: (rank.get(name, 999), name)))


def stacked_vias(vias: list[Via], order: list[str] | None = None) -> list[Finding]:
    """Pairs of vias on a shared layer where the hole of one meets the copper of the other."""
    if not vias:
        return []
    cell = max(2.0, max(via.diameter for via in vias))  # no pair reaches past one cell
    grid: dict[tuple[int, int], list[int]] = {}
    for index, via in enumerate(vias):
        grid.setdefault((math.floor(via.x / cell), math.floor(via.y / cell)), []).append(index)
    findings: list[Finding] = []
    for index, via in enumerate(vias):
        gx, gy = math.floor(via.x / cell), math.floor(via.y / cell)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for other_index in grid.get((gx + dx, gy + dy), []):
                    if other_index <= index:
                        continue
                    other = vias[other_index]
                    shared = via.layers & other.layers
                    if not shared:
                        continue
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
                                _layers_text(shared, order),
                                via.x,
                                via.y,
                                via.uuid,
                                f"hole meets via {other.uuid} (net {other.net or '(none)'}) at "
                                f"({other.x:.3f}, {other.y:.3f}), {-gap:.3f} mm overlap",
                            )  # fmt: skip
                        )
    return findings


def vias_in_pads(vias: list[Via], pads: list[Pad], order: list[str] | None = None) -> list[Finding]:
    """Vias whose centre lies on a pad's copper, on a layer both are on, of any net."""
    findings: list[Finding] = []
    boxes = {
        (index, layer): ring_box(ring)
        for index, pad in enumerate(pads)
        for layer, ring in pad.shapes.items()
    }
    for via in vias:
        point = (via.x, via.y)
        for index, pad in enumerate(pads):
            hits = {
                layer
                for layer, ring in pad.shapes.items()
                if layer in via.layers
                and _in_box(point, boxes[(index, layer)])
                and inside(point, ring)
            }
            if not hits:
                continue
            same = "same net" if pad.net == via.net else f"pad net {pad.net or '(none)'}"
            findings.append(
                Finding(
                    "via in pad",
                    via.net,
                    _layers_text(hits, order),
                    via.x,
                    via.y,
                    via.uuid,
                    f"inside {pad.owner} ({same})",
                )  # fmt: skip
            )
    return findings


def _clip(a: Point, b: Point, box: BoxT) -> tuple[float, float] | None:
    """The part of segment a-b inside the box, as (t0, t1), or None (Liang-Barsky)."""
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
                return None
            continue
        t = q / p
        if p < 0:
            t0 = max(t0, t)
        else:
            t1 = min(t1, t)
        if t0 > t1:
            return None
    return t0, t1


def _through(track: Track, island: Island, spacing: float) -> tuple[int, float, Point | None]:
    """Samples along the track that have the island's copper on both sides.

    Probes go out from the track at a few distances past the zone's own gap, so a
    wider gap (a net class rule) is still seen. Returns (hits, longest run of
    consecutive hits in mm, first hit).
    """
    base = track.width / 2 + island.clearance
    probes = (base + 0.05, base + 0.25, base + 0.5)
    reach = probes[-1]
    box = (
        island.box[0] - reach,
        island.box[1] - reach,
        island.box[2] + reach,
        island.box[3] + reach,
    )
    hits = 0
    run = longest = 0.0
    first: Point | None = None
    for a, b in zip(track.path, track.path[1:], strict=False):
        length = math.dist(a, b)
        if length == 0:
            continue
        span = _clip(a, b, box)
        if span is None:
            run = 0.0
            continue
        nx, ny = -(b[1] - a[1]) / length, (b[0] - a[0]) / length
        t0, t1 = span
        count = max(1, math.ceil((t1 - t0) * length / spacing))
        step = (t1 - t0) * length / count
        for k in range(count + 1):
            t = t0 + (t1 - t0) * k / count
            px, py = a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t
            left = any(island.filled((px + nx * d, py + ny * d)) for d in probes)
            if left and any(island.filled((px - nx * d, py - ny * d)) for d in probes):
                hits += 1
                first = first or (px, py)
                run += step if k else 0.0
                longest = max(longest, run)
            else:
                run = 0.0
    return hits, longest, first


def tracks_in_islands(
    tracks: list[Track], islands: list[Island], pads: list[Pad], spacing: float = 0.25
) -> list[Finding]:
    """Candidates: inner-layer tracks that run through another net's zone island.

    At some sample along the track (every ``spacing`` mm, within reach of the
    island), the island's copper lies on both sides of it. One finding per track
    and island, with how far the run goes; a single sample is flagged as such,
    since opposite thermal spokes or a neck can give it. Left out when the track's
    own net has a pad on that layer inside the island outline.
    """
    by_layer: dict[str, list[Island]] = {}
    for island in islands:
        by_layer.setdefault(island.layer, []).append(island)
    findings: list[Finding] = []
    for track in tracks:
        if track.layer in ("F.Cu", "B.Cu") or len(track.path) < 2:
            continue
        for island in by_layer.get(track.layer, []):
            if island.net == track.net:
                continue
            hits, longest, first = _through(track, island, spacing)
            if not hits or first is None:
                continue
            if any(
                pad.net == track.net
                and track.layer in pad.layers
                and _in_box((pad.x, pad.y), island.box)
                and inside((pad.x, pad.y), island.outline)
                for pad in pads
            ):
                continue
            extent = (
                f"for about {longest:.2f} mm"
                if hits > 1
                else "at one point only (may be opposite thermal spokes or a neck)"
            )
            findings.append(
                Finding(
                    "track through pour",
                    track.net,
                    track.layer,
                    first[0],
                    first[1],
                    track.uuid,
                    f"zone {island.zone} (net {island.net or '(none)'}) has copper on both "
                    f"sides {extent}",
                )  # fmt: skip
            )
    return findings
