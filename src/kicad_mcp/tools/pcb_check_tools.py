"""Read-only copper checks on the open board: pcb_check_copper."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from kipy.board_types import ArcTrack
from kipy.proto.board import board_commands_pb2
from kipy.proto.board.board_types_pb2 import BoardLayer, PadType
from mcp.server.fastmcp import FastMCP

from ..connection import get_board
from ..utils.arc_geometry import arc_points
from ..utils.layers import is_copper_layer
from ..utils.units import nm_to_mm
from . import copper_check
from .metadata import requires_kicad_running

_CHECKS = ("stacked_vias", "vias_in_pads", "tracks_in_islands")
_STEP_MM = 0.1  # arcs are followed with chords this long (sagitta well under 0.01 mm)


def _layer_name(layer: int) -> str:
    """BL_In1_Cu -> In1.Cu."""
    try:
        return str(BoardLayer.Name(layer)).removeprefix("BL_").replace("_", ".")
    except ValueError:
        return f"layer {layer}"


def _xy(point: Any) -> copper_check.Point:  # noqa: ANN401 - kipy Vector2
    return (float(nm_to_mm(int(point.x))), float(nm_to_mm(int(point.y))))


def _ring(polyline: Any) -> copper_check.Ring:  # noqa: ANN401 - kipy PolyLine
    """A polyline's corners; an arc node is followed along its curve."""
    ring: copper_check.Ring = []
    for node in polyline.nodes:
        if node.has_point:
            ring.append(_xy(node.point))
        elif node.has_arc:
            arc = node.arc
            ring.extend(arc_points(_xy(arc.start), _xy(arc.mid), _xy(arc.end), _STEP_MM))
    return ring


def _net(item: Any) -> str:  # noqa: ANN401
    net = getattr(item, "net", None)
    return str(getattr(net, "name", "") or "")


@dataclass
class _Coverage:
    """What a section could not look at, so a zero is not read as all clear."""

    notes: list[str] = field(default_factory=list)

    def add(self, note: str) -> None:
        self.notes.append(note)


def register(mcp: FastMCP) -> None:
    """Register the copper check tools."""

    @mcp.tool()
    @requires_kicad_running
    def pcb_check_copper(checks: list[str] | None = None, max_findings: int = 200) -> str:
        """Find stacked vias, vias in pads and inner tracks through other nets' pours.

        These are faults DRC does not report as such. One line per finding gives the
        net, layer, position and UUID. Reads the open board only; changes nothing.
        A section that could not see everything says so under its count.

        - stacked_vias: two vias on a shared copper layer where the hole of one meets
          the copper of the other. Blind and buried vias count only where their
          layer spans meet.
        - vias_in_pads: a via whose centre is on a pad's copper, on a layer both are
          on (any net; the line says whether the pad has the same net).
        - tracks_in_islands: candidates, not verdicts. A track on an inner layer with
          a filled zone island of another net on both sides of it, unless the track's
          net has a pad on that layer inside the island. The line says how far the
          run goes; a single point may be opposite thermal spokes. Zones must be
          filled (pcb_refill_zones).

        The report ends with the board's via count.

        Args:
            checks: Some of stacked_vias, vias_in_pads, tracks_in_islands. Default: all.
            max_findings: Lines listed per check; the counts are always complete.
        """
        chosen = list(_CHECKS) if not checks else [c.strip() for c in checks]
        unknown = [c for c in chosen if c not in _CHECKS]
        if unknown:
            return f"Unknown check(s): {', '.join(unknown)}. Use: {', '.join(_CHECKS)}."
        if max_findings < 0:
            return "max_findings must be 0 or more."
        board = get_board()
        try:
            order = [
                _layer_name(int(layer))
                for layer in sorted(int(x) for x in board.get_enabled_layers())
                if is_copper_layer(layer)
            ]
        except Exception as exc:  # noqa: BLE001 - say so instead of guessing a stack
            return f"Could not read the board's copper layers ({exc}); nothing was checked."
        if not order:
            return "The board reports no copper layers; nothing was checked."
        via_notes = _Coverage()
        vias = _read_vias(board, order, via_notes)
        sections: list[tuple[str, list[copper_check.Finding], list[str]]] = []
        if "stacked_vias" in chosen:
            found = copper_check.stacked_vias(vias, order)
            sections.append(("Stacked vias", found, via_notes.notes))
        pads: list[copper_check.Pad] = []
        presence_notes = _Coverage()  # which layers pads carry copper on
        shape_notes = _Coverage()  # pad outlines
        if "vias_in_pads" in chosen or "tracks_in_islands" in chosen:
            pads = _read_pads(board, order, "vias_in_pads" in chosen, presence_notes, shape_notes)
        if "vias_in_pads" in chosen:
            found = copper_check.vias_in_pads(vias, pads, order)
            notes = via_notes.notes + presence_notes.notes + shape_notes.notes
            sections.append(("Vias in pads", found, notes))
        if "tracks_in_islands" in chosen:
            island_notes = _Coverage()
            islands = _read_islands(board, order, island_notes)
            tracks = _read_tracks(board)
            found = copper_check.tracks_in_islands(tracks, islands, pads)
            sections.append(
                (
                    "Inner tracks through other nets' pours (candidates)",
                    found,
                    island_notes.notes + presence_notes.notes,
                )
            )
        lines: list[str] = []
        for title, findings, notes in sections:
            lines.append(f"{title}: {len(findings)}")
            lines.extend(f"- {finding.line()}" for finding in findings[:max_findings])
            if len(findings) > max_findings:
                lines.append(f"- ... {len(findings) - max_findings} more not listed")
            lines.extend(f"  Not fully checked: {note}" for note in notes)
        lines.append(f"Vias on the board: {len(vias)}")
        return "\n".join(lines)


def _span(start: int, end: int, order: list[str]) -> list[str] | None:
    """The copper layers from start to end in stack order, or None when unknown."""
    names = [_layer_name(start), _layer_name(end)]
    if not all(name in order for name in names):
        return None
    low, high = sorted(order.index(name) for name in names)
    return order[low : high + 1]


def _bl(name: str) -> int:
    """In1.Cu -> BL_In1_Cu."""
    return int(getattr(BoardLayer, "BL_" + name.replace(".", "_")))


def _presence(
    board: Any,  # noqa: ANN401 - kipy Board
    items: Sequence[Any],
    layers: list[str],
) -> dict[str, dict[str, bool]] | None:
    """Whether each pad or via has copper on each layer, as KiCad says; None if unknown.

    Layers KiCad answers "unknown" for are left out of an item's entry.
    """
    if not items:
        return {}
    command = board_commands_pb2.CheckPadstackPresenceOnLayers()
    try:
        command.board.CopyFrom(board.document)
        command.items.extend([item.id for item in items])
        command.layers.extend([_bl(name) for name in layers])
        response = board.client.send(command, board_commands_pb2.PadstackPresenceResponse)
    except Exception:  # noqa: BLE001 - an older KiCad, or no answer
        return None
    known: dict[str, dict[str, bool]] = {}
    for entry in response.entries:
        if entry.presence == board_commands_pb2.PSP_UNKNOWN:
            continue
        known.setdefault(entry.item.value, {})[_layer_name(int(entry.layer))] = (
            entry.presence == board_commands_pb2.PSP_PRESENT
        )
    return known


def _copper_size(padstack: Any, layer: str) -> float | None:  # noqa: ANN401 - kipy PadStack
    """The padstack's copper diameter on a layer, by its mode, in mm."""
    entries = {}
    for entry in getattr(padstack, "copper_layers", []):
        try:
            entries[_layer_name(int(entry.layer))] = max(int(entry.size.x), int(entry.size.y))
        except (AttributeError, TypeError, ValueError):
            continue
    if not entries:
        return None
    if layer in entries:
        size = entries[layer]
    elif layer not in ("F.Cu", "B.Cu") and "In1.Cu" in entries:
        size = entries["In1.Cu"]  # front / inner / back: In1 holds the inner size
    elif "F.Cu" in entries:
        size = entries["F.Cu"]  # normal: one size for every layer
    else:
        size = next(iter(entries.values()))
    return float(nm_to_mm(size))


def _read_vias(board: Any, order: list[str], notes: _Coverage) -> list[copper_check.Via]:  # noqa: ANN401
    raw = list(cast(Iterable[Any], board.get_vias()))
    presence = _presence(board, raw, order)
    if presence is None:
        notes.add(
            "KiCad did not say which layers carry via copper; every layer of a span was assumed"
        )
        presence = {}
    vias: list[copper_check.Via] = []
    assumed = unknown = 0
    for via in raw:
        padstack = via.padstack
        try:
            drill = padstack.drill
            span = _span(int(drill.start_layer), int(drill.end_layer), order)
        except (AttributeError, TypeError, ValueError):
            span = None
        if span is None:
            span = list(order)
            assumed += 1
        known = presence.get(str(via.id.value), {})
        sizes: dict[str, float] = {}
        for layer in span:
            if known.get(layer) is False:
                continue  # unused annulus removed there
            if layer not in known:
                unknown += 1
            size = _copper_size(padstack, layer)
            sizes[layer] = size if size is not None else float(nm_to_mm(int(via.diameter)))
        vias.append(
            copper_check.Via(
                str(via.id.value),
                _net(via),
                *_xy(via.position),
                float(nm_to_mm(int(via.drill_diameter))),
                frozenset(span),
                sizes,
            )  # fmt: skip
        )
    if assumed:
        notes.add(f"{assumed} via(s) gave no layer span and were taken as through vias")
    if unknown:
        notes.add(f"copper presence was unknown on {unknown} via layer(s); copper was assumed")
    return vias


def _pad_layers(pad: Any, order: list[str]) -> frozenset[str]:  # noqa: ANN401 - kipy Pad
    if int(pad.pad_type) in (int(PadType.PT_PTH), int(PadType.PT_NPTH)):
        return frozenset(order)
    return frozenset(
        _layer_name(int(layer)) for layer in pad.padstack.layers if is_copper_layer(int(layer))
    )


def _shapes(board: Any, pads: Sequence[Any], layer: int) -> list[Any]:  # noqa: ANN401
    """Pad outlines on one layer, in order; one request per pad when the batch is short."""
    if not pads:
        return []
    try:
        answer = list(board.get_pad_shapes_as_polygons(list(pads), cast(Any, layer)))
    except Exception:  # noqa: BLE001 - ask one by one
        answer = []
    if len(answer) == len(pads):
        return answer
    shapes: list[Any] = []
    for pad in pads:
        try:
            shapes.append(board.get_pad_shapes_as_polygons(pad, cast(Any, layer)))
        except Exception:  # noqa: BLE001
            shapes.append(None)
    return shapes


def _read_pads(
    board: Any,  # noqa: ANN401 - kipy Board
    order: list[str],
    with_shapes: bool,
    notes: _Coverage,
    shape_notes: _Coverage,
) -> list[copper_check.Pad]:
    """Every pad with its copper layers; with_shapes adds its outline on each layer."""
    raw: list[Any] = []
    pads: list[copper_check.Pad] = []
    for footprint in cast(Iterable[Any], board.get_footprints()):
        ref = str(footprint.reference_field.text.value)
        for pad in footprint.definition.pads:
            layers = _pad_layers(pad, order)
            if not layers:
                continue
            raw.append(pad)
            pads.append(
                copper_check.Pad(
                    str(pad.id.value),
                    _net(pad),
                    f"{ref} pad {pad.number}",
                    *_xy(pad.position),
                    layers,
                )  # fmt: skip
            )
    presence = _presence(board, raw, order)
    if presence is None:
        notes.add(
            "KiCad did not say which layers carry pad copper; "
            "through pads were taken as on every layer"
        )
        for pad in pads:
            pad.unsure = pad.layers
    else:
        unknown = 0
        for pad in pads:
            known = presence.get(pad.uuid, {})
            pad.layers = frozenset(name for name in pad.layers if known.get(name, True))
            pad.unsure = frozenset(name for name in pad.layers if name not in known)
            unknown += len(pad.unsure)
        if unknown:
            notes.add(
                f"KiCad did not say whether pads have copper on {unknown} pad layer(s); "
                "copper was assumed there"
            )
    if not with_shapes:
        return pads
    missing = 0
    for name in order:
        layer = _bl(name)
        group = [index for index, pad in enumerate(pads) if name in pad.layers]
        polygons = _shapes(board, [raw[index] for index in group], layer)
        for index, polygon in zip(group, polygons, strict=True):
            ring = _ring(polygon.outline) if polygon is not None else []
            if len(ring) >= 3:
                pads[index].shapes[name] = ring
            else:
                missing += 1
    if missing:
        shape_notes.add(f"{missing} pad outline(s) on some layer were not available")
    return pads


def _read_islands(board: Any, order: list[str], notes: _Coverage) -> list[copper_check.Island]:  # noqa: ANN401
    islands: list[copper_check.Island] = []
    unfilled: list[str] = []
    inner = set(order) - {"F.Cu", "B.Cu"}
    for zone in cast(Iterable[Any], board.get_zones()):
        if zone.is_rule_area():
            continue
        names = {_layer_name(int(layer)) for layer in zone.layers}
        if not names & inner:
            continue  # only inner copper matters here
        label = str(zone.name or zone.id.value)
        if not zone.filled:
            unfilled.append(label)
            continue
        net = _net(zone)
        gap = float(nm_to_mm(int(zone.clearance or 0)))
        for layer, polygons in zone.filled_polygons.items():
            name = _layer_name(int(layer))
            if name not in inner:
                continue
            for polygon in polygons:
                outline = _ring(polygon.outline)
                holes = [ring for ring in map(_ring, polygon.holes) if len(ring) >= 3]
                if len(outline) >= 3:
                    islands.append(copper_check.Island(label, net, name, outline, holes, gap))
    if unfilled:
        notes.add(
            f"{len(unfilled)} inner zone(s) are not filled ({', '.join(unfilled[:5])}); "
            "run pcb_refill_zones"
        )
    return islands


def _read_tracks(board: Any) -> list[copper_check.Track]:  # noqa: ANN401 - kipy Board
    tracks: list[copper_check.Track] = []
    for track in cast(Iterable[Any], board.get_tracks()):
        start, end = _xy(track.start), _xy(track.end)
        if isinstance(track, ArcTrack):
            path = arc_points(start, _xy(track.mid), end, _STEP_MM)
        else:
            path = [start, end]
        tracks.append(
            copper_check.Track(
                str(track.id.value),
                _net(track),
                _layer_name(int(track.layer)),
                path,
                float(nm_to_mm(int(track.width))),
            )  # fmt: skip
        )
    return tracks
