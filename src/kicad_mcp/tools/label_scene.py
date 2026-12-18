"""Read what reference labels must keep clear of, for ``pcb_place_reference_labels``.

Builds, from the open board, the per-side obstacles (pads grown by their mask
margin, silkscreen and mask graphics, texts, other labels), the board outline as
closed contours, and the visible Reference labels with their drawn boxes. The
planning itself is pure geometry in ``label_place``.
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from kipy.board_types import (
    BoardArc,
    BoardBezier,
    BoardCircle,
    BoardPolygon,
    BoardRectangle,
    BoardSegment,
    BoardText,
    BoardTextBox,
    Field,
)
from kipy.geometry import Vector2
from kipy.proto.board.board_types_pb2 import BoardLayer, PadType
from kipy.proto.common.types.enums_pb2 import HorizontalAlignment, VerticalAlignment

from ..utils.units import nm_to_mm
from . import label_place
from .label_place import Box, Point

_SILK = {int(BoardLayer.BL_F_SilkS): "F", int(BoardLayer.BL_B_SilkS): "B"}
_MASK = {int(BoardLayer.BL_F_Mask): "F", int(BoardLayer.BL_B_Mask): "B"}
_COPPER = {int(BoardLayer.BL_F_Cu): "F", int(BoardLayer.BL_B_Cu): "B"}
_EDGE = int(BoardLayer.BL_Edge_Cuts)


@dataclass
class LabelSpot:
    """One visible Reference label on the silkscreen."""

    reference: str
    footprint: str  # footprint uuid
    side: str
    field: Any  # kipy Field
    drawn: Box | None  # None when KiCad did not measure it


@dataclass
class Scene:
    obstacles: dict[str, label_place.Obstacles]
    outline: label_place.Outline | None
    outline_problem: str
    labels: list[LabelSpot]
    bodies: dict[str, Box]  # footprint uuid -> its pads and silkscreen
    unmeasured: list[str] = field(default_factory=list)  # obstacles KiCad gave no box for


def _mm(point: Any) -> Point:  # noqa: ANN401 - kipy Vector2
    return (float(nm_to_mm(int(point.x))), float(nm_to_mm(int(point.y))))


def _box(box: Any) -> Box:  # noqa: ANN401 - kipy Box2
    x, y = nm_to_mm(int(box.pos.x)), nm_to_mm(int(box.pos.y))
    return (x, y, x + nm_to_mm(int(box.size.x)), y + nm_to_mm(int(box.size.y)))


def mask_margin_mm(pad: Any, board_margin: float) -> float:  # noqa: ANN401 - kipy Pad
    """The pad's solder-mask margin in mm: its own override, else the board's."""
    margin: float | None = None
    for name in ("front_outer_layers", "back_outer_layers"):
        try:
            settings = getattr(pad.padstack.proto, name).solder_mask_settings
            if settings.HasField("solder_mask_margin"):
                value = float(nm_to_mm(settings.solder_mask_margin.value_nm))
                margin = value if margin is None else max(margin, value)
        except (AttributeError, ValueError):
            continue
    return max(margin if margin is not None else board_margin, 0.0)


def board_mask_margin_mm(pcb_file: Path | None) -> float:
    """The board-wide pad_to_mask_clearance from the saved file, 0 when unknown."""
    if pcb_file is None:
        return 0.0
    try:
        with pcb_file.open(encoding="utf-8", errors="replace") as handle:
            head = handle.read(200_000)  # the setup block is near the top
    except OSError:
        return 0.0
    found = re.search(r"\(pad_to_mask_clearance\s+(-?[0-9.]+)\s*\)", head)
    return float(found.group(1)) if found else 0.0


def _stroke_mm(shape: Any) -> float:  # noqa: ANN401 - kipy BoardShape
    try:
        return float(nm_to_mm(int(shape.attributes.stroke.width)))
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _filled(shape: Any) -> bool:  # noqa: ANN401 - kipy BoardShape
    try:
        return bool(shape.attributes.fill.filled)
    except AttributeError:
        return True  # unknown: treat the whole area as ink


def _arc_points(start: Point, mid: Point, end: Point, pieces: int = 16) -> list[Point]:
    """Points along the circular arc through start, mid and end."""
    (ax, ay), (bx, by), (cx, cy) = start, mid, end
    d = 2 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
    if abs(d) < 1e-12:
        return [start, end]
    ux = (
        (ax**2 + ay**2) * (by - cy) + (bx**2 + by**2) * (cy - ay) + (cx**2 + cy**2) * (ay - by)
    ) / d
    uy = (
        (ax**2 + ay**2) * (cx - bx) + (bx**2 + by**2) * (ax - cx) + (cx**2 + cy**2) * (bx - ax)
    ) / d
    radius = math.dist((ux, uy), start)
    a0 = math.atan2(ay - uy, ax - ux)
    am = math.atan2(by - uy, bx - ux)
    a1 = math.atan2(cy - uy, cx - ux)

    def ccw(a: float, b: float) -> float:
        return (b - a) % (2 * math.pi)

    sweep = ccw(a0, a1)
    if ccw(a0, am) > sweep:  # mid is not on the counter-clockwise way round
        sweep -= 2 * math.pi
    points = [
        (
            ux + radius * math.cos(a0 + sweep * k / pieces),
            uy + radius * math.sin(a0 + sweep * k / pieces),
        )
        for k in range(pieces + 1)
    ]
    points[0], points[-1] = start, end
    return points


def _polyline_points(polyline: Any) -> list[Point]:  # noqa: ANN401 - kipy PolyLine
    points: list[Point] = []
    for node in polyline.nodes:
        if node.has_point:
            points.append(_mm(node.point))
        elif node.has_arc:
            points.extend(_arc_points(_mm(node.arc.start), _mm(node.arc.mid), _mm(node.arc.end)))
    return points


def edge_pieces(shape: Any) -> list[list[Point]] | None:  # noqa: ANN401 - kipy BoardShape
    """An Edge.Cuts shape as point runs; closed shapes repeat their first point."""
    if isinstance(shape, BoardSegment):
        return [[_mm(shape.start), _mm(shape.end)]]
    if isinstance(shape, BoardArc):
        return [_arc_points(_mm(shape.start), _mm(shape.mid), _mm(shape.end))]
    if isinstance(shape, BoardCircle):
        cx, cy = _mm(shape.center)
        radius = math.dist((cx, cy), _mm(shape.radius_point))
        ring = [
            (
                cx + radius * math.cos(2 * math.pi * k / 48),
                cy + radius * math.sin(2 * math.pi * k / 48),
            )
            for k in range(48)
        ]
        return [[*ring, ring[0]]]
    if isinstance(shape, BoardRectangle):
        (x1, y1), (x2, y2) = _mm(shape.top_left), _mm(shape.bottom_right)
        return [[(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)]]
    if isinstance(shape, BoardPolygon):
        runs: list[list[Point]] = []
        for polygon in shape.polygons:
            for line in (polygon.outline, *polygon.holes):
                points = _polyline_points(line)
                if len(points) >= 3:
                    runs.append([*points, points[0]])
        return runs
    if isinstance(shape, BoardBezier):
        p0, p1, p2, p3 = (
            _mm(shape.start),
            _mm(shape.control1),
            _mm(shape.control2),
            _mm(shape.end),
        )
        run = []
        for k in range(17):
            t = k / 16
            run.append(
                (
                    (1 - t) ** 3 * p0[0]
                    + 3 * (1 - t) ** 2 * t * p1[0]
                    + 3 * (1 - t) * t**2 * p2[0]
                    + t**3 * p3[0],
                    (1 - t) ** 3 * p0[1]
                    + 3 * (1 - t) ** 2 * t * p1[1]
                    + 3 * (1 - t) * t**2 * p2[1]
                    + t**3 * p3[1],
                )
            )
        return [run]
    return None


def _measure(board: Any, items: Sequence[Any]) -> list[Box | None]:  # noqa: ANN401
    """Bounding boxes in one request; item by item when the batch answer is short."""
    if not items:
        return []
    try:
        answer = list(board.get_item_bounding_box(list(items)))
    except Exception:  # noqa: BLE001 - fall back to single requests
        answer = []
    if len(answer) == len(items):
        return [None if box is None else _box(box) for box in answer]
    boxes: list[Box | None] = []
    for item in items:
        try:
            box = board.get_item_bounding_box(item)
        except Exception:  # noqa: BLE001
            box = None
        boxes.append(None if box is None else _box(box))
    return boxes


def read_scene(board: Any, board_margin: float = 0.0) -> Scene:  # noqa: ANN401, C901, PLR0912, PLR0915
    """Everything labels must clear, read from the open board."""
    # (item to measure, kind, sides, owner reference, footprint uuid, extra)
    entries: list[tuple[Any, str, tuple[str, ...], str, str, float]] = []
    edges: list[Any] = []
    labels: list[LabelSpot] = []
    label_rows: list[int] = []
    for footprint in cast(Iterable[Any], board.get_footprints()):
        ref = str(footprint.reference_field.text.value)
        uuid = str(footprint.id.value)
        for pad in footprint.definition.pads:
            if int(pad.pad_type) in (int(PadType.PT_PTH), int(PadType.PT_NPTH)):
                sides: tuple[str, ...] = ("F", "B")
            else:
                layers = {int(layer) for layer in pad.padstack.layers}
                sides = tuple(sorted(_COPPER[layer] for layer in layers if layer in _COPPER))
            if sides:
                entries.append((pad, "pad", sides, ref, uuid, mask_margin_mm(pad, board_margin)))
        for shape in footprint.definition.shapes:
            layer = int(shape.layer)
            if layer in _SILK:
                entries.append((shape, "silk", (_SILK[layer],), ref, uuid, 0.0))
            elif layer in _MASK:
                entries.append((shape, "mask", (_MASK[layer],), ref, uuid, 0.0))
            elif layer == _EDGE:
                edges.append(shape)
        for text in footprint.definition.texts:
            layer = int(getattr(text, "layer", -1))
            if layer not in _SILK:
                continue
            if isinstance(text, Field):
                if not text.visible:
                    continue
                if text.id == footprint.reference_field.id or str(text.name) == "Reference":
                    continue  # the Reference itself is added below
                entries.append((text.text, "text", (_SILK[layer],), ref, uuid, 0.0))
            elif isinstance(text, BoardText | BoardTextBox):
                entries.append((text, "text", (_SILK[layer],), ref, uuid, 0.0))
        for standard in (
            footprint.value_field,
            footprint.datasheet_field,
            footprint.description_field,
        ):
            if standard.visible and int(standard.layer) in _SILK:
                entries.append(
                    (standard.text, "text", (_SILK[int(standard.layer)],), ref, uuid, 0.0)
                )
        reference = footprint.reference_field
        if reference.visible and int(reference.layer) in _SILK:
            label_rows.append(len(entries))
            side = _SILK[int(reference.layer)]
            entries.append((reference.text, "label", (side,), ref, uuid, 0.0))
            labels.append(LabelSpot(ref, uuid, side, reference, None))
    for shape in cast(Iterable[Any], board.get_shapes()):
        layer = int(shape.layer)
        if layer in _SILK:
            entries.append((shape, "silk", (_SILK[layer],), "", "", 0.0))
        elif layer in _MASK:
            entries.append((shape, "mask", (_MASK[layer],), "", "", 0.0))
        elif layer == _EDGE:
            edges.append(shape)
    for text in cast(Iterable[Any], board.get_text()):
        layer = int(getattr(text, "layer", -1))
        if layer in _SILK:
            entries.append((text, "text", (_SILK[layer],), "", "", 0.0))

    boxes = _measure(board, [entry[0] for entry in entries])
    obstacles = {"F": label_place.Obstacles(), "B": label_place.Obstacles()}
    body_parts: dict[str, list[Box]] = {}
    unmeasured: list[str] = []
    for row, ((item, kind, sides, ref, uuid, margin), box) in enumerate(
        zip(entries, boxes, strict=True)
    ):
        owner = {
            "pad": f"pad of {ref}",
            "silk": f"silkscreen of {ref}" if ref else "board silkscreen",
            "mask": f"mask opening of {ref}" if ref else "board mask opening",
            "text": f"text of {ref}" if ref else "board text",
            "label": f"label {ref}",
        }[kind]
        if box is None:
            if kind != "label":
                unmeasured.append(owner)
            continue
        if kind == "label":
            labels[label_rows.index(row)].drawn = box
            obstacles[sides[0]].add(box, owner)
            continue
        if margin:
            box = label_place.grow(box, margin)
        pieces = [box]
        if kind == "silk" and isinstance(item, BoardRectangle) and not _filled(item):
            x1, y1, x2, y2 = box
            w = max(_stroke_mm(item), 0.12)
            if x2 - x1 > 2 * w and y2 - y1 > 2 * w:
                pieces = [
                    (x1, y1, x2, y1 + w),
                    (x1, y2 - w, x2, y2),
                    (x1, y1, x1 + w, y2),
                    (x2 - w, y1, x2, y2),
                ]
        if kind in ("pad", "silk") and uuid:
            body_parts.setdefault(uuid, []).extend(pieces)
        for side in sides:
            for piece in pieces:
                obstacles[side].add(piece, owner)
    bodies = {
        uuid: cast(Box, label_place.union(parts)) for uuid, parts in body_parts.items() if parts
    }

    runs: list[list[Point]] = []
    unknown_edges = 0
    for shape in edges:
        pieces_of = edge_pieces(shape)
        if pieces_of is None:
            unknown_edges += 1
            continue
        runs.extend(pieces_of)
    rings, unclosed = label_place.close_rings(runs)
    problem = ""
    if unknown_edges:
        problem = f"{unknown_edges} Edge.Cuts shape(s) of a kind this tool cannot read"
    elif unclosed:
        problem = f"the Edge.Cuts outline has {unclosed} open run(s) (not closed)"
    elif not rings:
        problem = "the board has no Edge.Cuts outline"
    outline = label_place.Outline(rings) if not problem else None
    return Scene(obstacles, outline, problem, labels, bodies, unmeasured)


def label_shapes(kicad: Any, label: LabelSpot, angles: Iterable[float]) -> dict[float, Box]:  # noqa: ANN401
    """The label's box around its anchor at each angle, centre-centre justified.

    Measured by KiCad on a copy of the text, so font, size, italic and mirroring all
    count. Angles KiCad cannot measure are left out.
    """
    shapes: dict[float, Box] = {}
    for angle in angles:
        try:
            text = copy.deepcopy(label.field.text.as_text())
            text.position = Vector2.from_xy(0, 0)
            text.attributes.angle = angle
            text.attributes.horizontal_alignment = HorizontalAlignment.HA_CENTER
            text.attributes.vertical_alignment = VerticalAlignment.VA_CENTER
            box = kicad.get_text_extents(text)
        except Exception:  # noqa: BLE001, S112 - leave this angle out
            continue
        if box is not None:
            shapes[float(angle)] = _box(box)
    return shapes
