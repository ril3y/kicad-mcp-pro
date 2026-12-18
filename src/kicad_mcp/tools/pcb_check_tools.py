"""Read-only copper checks on the open board: pcb_check_copper."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, cast

from kipy.board_types import ArcTrack
from kipy.proto.board.board_types_pb2 import BoardLayer, PadType
from mcp.server.fastmcp import FastMCP

from ..connection import get_board
from ..utils.layers import is_copper_layer
from ..utils.units import nm_to_mm
from . import copper_check
from .metadata import requires_kicad_running

_CHECKS = ("stacked_vias", "vias_in_pads", "tracks_in_islands")


def _layer_name(layer: int) -> str:
    """BL_In1_Cu -> In1.Cu."""
    try:
        return str(BoardLayer.Name(layer)).removeprefix("BL_").replace("_", ".")
    except ValueError:
        return f"layer {layer}"


def _xy(point: Any) -> copper_check.Point:  # noqa: ANN401 - kipy Vector2
    return (float(nm_to_mm(int(point.x))), float(nm_to_mm(int(point.y))))


def _ring(polyline: Any) -> copper_check.Ring:  # noqa: ANN401 - kipy PolyLine
    """A polyline's corners; an arc adds its start, middle and end."""
    ring: copper_check.Ring = []
    for node in polyline.nodes:
        if node.has_point:
            ring.append(_xy(node.point))
        elif node.has_arc:
            ring.extend((_xy(node.arc.start), _xy(node.arc.mid), _xy(node.arc.end)))
    return ring


def _net(item: Any) -> str:  # noqa: ANN401
    net = getattr(item, "net", None)
    return str(getattr(net, "name", "") or "")


def register(mcp: FastMCP) -> None:
    """Register the copper check tools."""

    @mcp.tool()
    @requires_kicad_running
    def pcb_check_copper(checks: list[str] | None = None, max_findings: int = 200) -> str:
        """Find stacked vias, vias in pads and inner tracks inside other nets' islands.

        These are faults DRC does not report as such. One line per finding gives the
        net, layer, position and UUID. Reads the open board only; changes nothing.

        - stacked_vias: a via whose hole overlaps or touches another via's copper.
        - vias_in_pads: a via whose centre is on a pad (any net; the line says
          whether the pad has the same net).
        - tracks_in_islands: a track on an inner layer that runs through a filled zone
          island of another net (the island's copper is on both sides of it), unless
          the track's net has a pad on that layer inside the island. Zones must be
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
        raw_vias = list(cast(Iterable[Any], board.get_vias()))
        vias = [
            copper_check.Via(
                str(via.id.value),
                _net(via),
                *_xy(via.position),
                float(nm_to_mm(int(via.diameter))),
                float(nm_to_mm(int(via.drill_diameter))),
            )  # fmt: skip
            for via in raw_vias
        ]
        pads: list[copper_check.Pad] = []
        if "vias_in_pads" in chosen or "tracks_in_islands" in chosen:
            pads = _read_pads(board)
        sections: list[tuple[str, list[copper_check.Finding], str]] = []
        if "stacked_vias" in chosen:
            sections.append(("Stacked vias", copper_check.stacked_vias(vias), ""))
        if "vias_in_pads" in chosen:
            sections.append(("Vias in pads", copper_check.vias_in_pads(vias, pads), ""))
        if "tracks_in_islands" in chosen:
            islands, unfilled = _read_islands(board)
            note = (
                f"{unfilled} zone(s) have no fill and were not checked; run pcb_refill_zones."
                if unfilled
                else ""
            )
            tracks = _read_tracks(board)
            found = copper_check.tracks_in_islands(tracks, islands, pads)
            sections.append(("Inner tracks in other nets' islands", found, note))
        lines: list[str] = []
        for title, findings, note in sections:
            lines.append(f"{title}: {len(findings)}")
            lines.extend(f"- {finding.line()}" for finding in findings[:max_findings])
            if len(findings) > max_findings:
                lines.append(f"- ... {len(findings) - max_findings} more not listed")
            if note:
                lines.append(note)
        lines.append(f"Vias on the board: {len(vias)}")
        return "\n".join(lines)


def _read_pads(board: Any) -> list[copper_check.Pad]:  # noqa: ANN401 - kipy Board
    """Every pad with its copper layers and its outline on its first side."""
    copper_all: frozenset[str] | None = None
    entries: list[tuple[Any, str, frozenset[str], int]] = []
    for footprint in cast(Iterable[Any], board.get_footprints()):
        ref = str(footprint.reference_field.text.value)
        for pad in footprint.definition.pads:
            through = int(pad.pad_type) in (int(PadType.PT_PTH), int(PadType.PT_NPTH))
            if through:
                if copper_all is None:
                    copper_all = frozenset(_copper_layers(board))
                layers = copper_all
            else:
                layers = frozenset(
                    _layer_name(int(layer))
                    for layer in pad.padstack.layers
                    if is_copper_layer(int(layer))
                )
            if not layers:
                continue
            side = int(BoardLayer.BL_B_Cu if layers == {"B.Cu"} else BoardLayer.BL_F_Cu)
            entries.append((pad, f"{ref} pad {pad.number}", layers, side))
    shapes: dict[int, Any] = {}
    for side in sorted({entry[3] for entry in entries}):
        group = [entry[0] for entry in entries if entry[3] == side]
        for pad, polygon in zip(
            group, board.get_pad_shapes_as_polygons(group, cast(Any, side)), strict=True
        ):
            shapes[id(pad)] = polygon
    pads: list[copper_check.Pad] = []
    for pad, owner, layers, _side in entries:
        polygon = shapes.get(id(pad))
        if polygon is None:
            continue
        pads.append(
            copper_check.Pad(
                str(pad.id.value),
                _net(pad),
                owner,
                *_xy(pad.position),
                layers,
                _ring(polygon.outline),
            )  # fmt: skip
        )
    return pads


def _copper_layers(board: Any) -> list[str]:  # noqa: ANN401 - kipy Board
    try:
        layers = board.get_enabled_layers()
    except (AttributeError, RuntimeError):
        return ["F.Cu", "B.Cu"]
    return [_layer_name(int(layer)) for layer in layers if is_copper_layer(int(layer))]


def _read_islands(board: Any) -> tuple[list[copper_check.Island], int]:  # noqa: ANN401
    islands: list[copper_check.Island] = []
    unfilled = 0
    for zone in cast(Iterable[Any], board.get_zones()):
        if zone.is_rule_area():
            continue
        filled = zone.filled_polygons
        if not filled:
            unfilled += 1
            continue
        label = str(zone.name or zone.id.value)
        net = _net(zone)
        try:
            gap = float(nm_to_mm(int(zone.clearance or 0))) or 0.2
        except (TypeError, ValueError):
            gap = 0.2
        for layer, polygons in filled.items():
            for polygon in polygons:
                outline = _ring(polygon.outline)
                holes = [ring for ring in map(_ring, polygon.holes) if len(ring) >= 3]
                if len(outline) >= 3:
                    islands.append(
                        copper_check.Island(
                            label, net, _layer_name(int(layer)), outline, holes, gap
                        )
                    )
    return islands, unfilled


def _read_tracks(board: Any) -> list[copper_check.Track]:  # noqa: ANN401 - kipy Board
    tracks: list[copper_check.Track] = []
    for track in cast(Iterable[Any], board.get_tracks()):
        start, end = _xy(track.start), _xy(track.end)
        if isinstance(track, ArcTrack):
            # Split an arc at its middle so the middle point is on the arc.
            middle = _xy(track.mid)
            for a, b in ((start, middle), (middle, end)):
                tracks.append(
                    copper_check.Track(
                        str(track.id.value),
                        _net(track),
                        _layer_name(int(track.layer)),
                        a,
                        b,
                        float(nm_to_mm(int(track.width))),
                    )  # fmt: skip
                )
            continue
        tracks.append(
            copper_check.Track(
                str(track.id.value),
                _net(track),
                _layer_name(int(track.layer)),
                start,
                end,
                float(nm_to_mm(int(track.width))),
            )  # fmt: skip
        )
    return tracks
