"""PCB read tools: board contents, stackup, impedance, ampacity, creepage, design rules."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

from kipy.board_types import (
    Net,
    Track,
    Via,
)
from kipy.geometry import Vector2
from kipy.proto.board.board_types_pb2 import BoardLayer, ViaType
from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..connection import (
    get_board,
)
from ..models.common import _FootprintLike
from ..models.pcb import (
    CreepageCheckInput,
    ImpedanceForTraceInput,
    SetStackupInput,
)
from ..utils.ampacity import (
    ipc2221_current_capacity_a,
    recommended_fuse_rating_a,
)
from ..utils.arc_geometry import _circle, arc_bounds, arc_points
from ..utils.board_tracks import segments_for_net
from ..utils.cache import ttl_cache
from ..utils.impedance import copper_thickness_mm, trace_impedance
from ..utils.layers import resolve_layer_name
from ..utils.sexpr import _extract_block
from ..utils.units import _coord_nm, nm_to_mm
from .board_file import (
    _normalize_board_content,
    _parse_board_footprint_blocks,
)
from .metadata import headless_compatible, requires_kicad_running
from .pcb import (
    _apply_stackup_to_board,
    _board_is_open,
    _current_stackup_specs,
    _footprint_layers_from_block,
    _format_layer_breakdown,
    _format_selection_id,
    _get_pcb_file_for_sync,
    _impedance_context_for_layer,
    _is_copper_stackup_layer,
    _iter_board_pads_with_refs,
    _limit,
    _limiting_segment,
    _matches_layer_filter,
    _matches_layer_filter_name,
    _paginate,
    _refuse_if_board_file_open,
    _required_creepage_mm,
    _resolve_read_source,
    _stackup_state_path,
    _total_stackup_thickness_mm,
    _transactional_board_write,
    _write_stackup_state,
)
from .schematic_transfer import _parse_netlist_text as _parse_netlist_text  # re-export

_KEEPOUT_FLAGS = ("copper", "vias", "tracks", "pads", "footprints")


def _mm(value_nm: float) -> str:
    return _mm_text(value_nm / 1_000_000)


_ARC_STEP_MM = 0.05  # longest chord when following an arc
_ARC_STEP_RAD = 0.02  # and at most this angle per chord: under 0.01% area error at any radius


def _mm_text(value_mm: float) -> str:
    rounded = round(value_mm, 4) + 0.0  # + 0.0 turns -0.0 into 0.0
    return f"{rounded:.4f}".rstrip("0").rstrip(".")


def _nm_point(vector: Any) -> tuple[float, float]:  # noqa: ANN401
    return vector.x_nm / 1e6, vector.y_nm / 1e6


def _ring_mm(polyline: Any) -> list[tuple[float, float]]:  # noqa: ANN401
    """A KiCad PolyLine message as points in mm, its arcs followed along the curve."""
    points: list[tuple[float, float]] = []
    for node in polyline.nodes:
        if node.HasField("arc"):
            arc = node.arc
            start, mid, end = (_nm_point(p) for p in (arc.start, arc.mid, arc.end))
            circle = _circle(start, mid, end)
            step = _ARC_STEP_MM if circle is None else min(_ARC_STEP_MM, circle[2] * _ARC_STEP_RAD)
            points.extend(arc_points(start, mid, end, step))
        else:
            points.append(_nm_point(node.point))
    return points


def _vertices_text(polyline: Any) -> str:  # noqa: ANN401
    """The outline's defining points in mm; an arc is shown as arc(start mid end)."""
    parts = []
    for node in polyline.nodes:
        if node.HasField("arc"):
            arc = node.arc
            parts.append(
                "arc("
                + " ".join(f"({_mm(p.x_nm)}, {_mm(p.y_nm)})" for p in (arc.start, arc.mid, arc.end))
                + ")"
            )
        else:
            parts.append(f"({_mm(node.point.x_nm)}, {_mm(node.point.y_nm)})")
    return " ".join(parts)


def _bounds_mm(polyline: Any) -> tuple[float, float, float, float] | None:  # noqa: ANN401
    """Exact (min x, min y, max x, max y) of a PolyLine message, arcs included."""
    xs: list[float] = []
    ys: list[float] = []
    for node in polyline.nodes:
        if node.HasField("arc"):
            arc = node.arc
            x0, y0, x1, y1 = arc_bounds(*(_nm_point(p) for p in (arc.start, arc.mid, arc.end)))
            xs += [x0, x1]
            ys += [y0, y1]
        else:
            x, y = _nm_point(node.point)
            xs.append(x)
            ys.append(y)
    return (min(xs), min(ys), max(xs), max(ys)) if xs else None


def _ring_area_mm2(points: list[tuple[float, float]]) -> float:
    """Shoelace area of a closed ring of points."""
    following = points[1:] + points[:1]
    twice = sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(points, following, strict=True))
    return abs(twice) / 2


def _polygon_area_mm2(polygon: Any) -> float:  # noqa: ANN401
    """Area of a KiCad PolygonWithHoles message: the outline less its holes."""
    area = _ring_area_mm2(_ring_mm(polygon.outline))
    return area - sum(_ring_area_mm2(_ring_mm(hole)) for hole in polygon.holes)


def _zone_layer_name(layer: int) -> str:
    return str(BoardLayer.Name(layer)).removeprefix("BL_")


def _zone_text(index: int, zone: Any, include_outline: bool) -> list[str]:  # noqa: ANN401
    """One zone, as pcb_get_zones lists it. Attributes a test double lacks are skipped."""
    zone_id = getattr(getattr(zone, "id", None), "value", "")
    layers = [_zone_layer_name(layer) for layer in getattr(zone, "layers", [])]
    parts = [f"{index}. id={zone_id or '?'}", f"name={getattr(zone, 'name', '') or '(unnamed)'}"]
    proto = getattr(zone, "proto", None)
    if bool(getattr(zone, "is_rule_area", lambda: False)()):
        rules = proto.rule_area_settings if proto is not None else None
        kept = [f for f in _KEEPOUT_FLAGS if rules is not None and getattr(rules, f"keepout_{f}")]
        parts.append(f"rule_area keepout={','.join(kept) or 'none'}")
    else:
        net = getattr(zone, "net", None)
        parts.append(f"net={getattr(net, 'name', '') or '(none)'}")
    parts.append(f"layers={','.join(layers) or '?'}")
    if hasattr(zone, "priority"):
        parts.append(f"priority={zone.priority}")
    if hasattr(zone, "filled"):
        by_layer: dict[str, float] = {}
        for fill_layer in getattr(proto, "filled_polygons", []):
            name = _zone_layer_name(fill_layer.layer)
            area = sum(_polygon_area_mm2(p) for p in fill_layer.shapes.polygons)
            by_layer[name] = by_layer.get(name, 0.0) + area
        fill = "filled" if zone.filled else "unfilled"
        if by_layer:
            fill += " area_mm2=" + ",".join(f"{k}:{v:.1f}" for k, v in by_layer.items())
        parts.append(fill)
    if bool(getattr(zone, "locked", False)):
        parts.append("locked")
    lines = [" ".join(parts)]
    polygons = list(getattr(getattr(proto, "outline", None), "polygons", []))
    boxes = [box for polygon in polygons if (box := _bounds_mm(polygon.outline))]
    if boxes:
        x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
        x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
        vertices = sum(len(polygon.outline.nodes) for polygon in polygons)
        holes = sum(len(polygon.holes) for polygon in polygons)
        lines.append(
            f"   bbox_mm=({_mm_text(x0)}, {_mm_text(y0)})-({_mm_text(x1)}, {_mm_text(y1)}) "
            f"outline_points={vertices} holes={holes}"
            + (f" polygons={len(polygons)}" if len(polygons) > 1 else "")
        )
        if include_outline:
            for number, polygon in enumerate(polygons, start=1):
                label = "outline_mm" if len(polygons) == 1 else f"outline{number}_mm"
                lines.append(f"   {label}=" + _vertices_text(polygon.outline))
    return lines


def register(mcp: FastMCP) -> None:
    """Register the PCB read tools."""

    @mcp.tool()
    @requires_kicad_running
    @ttl_cache(ttl_seconds=5)
    def pcb_get_board_summary() -> str:
        """Summarize the current board."""
        board = get_board()
        tracks = board.get_tracks()
        footprints = board.get_footprints()
        vias = board.get_vias()
        zones = board.get_zones()
        nets = board.get_nets(netclass_filter=None)
        shapes = board.get_shapes()
        return "\n".join(
            [
                "Board summary:",
                f"- Tracks: {len(tracks)}",
                f"- Vias: {len(vias)}",
                f"- Footprints: {len(footprints)}",
                f"- Zones: {len(zones)}",
                f"- Nets: {len(nets)}",
                f"- Shapes: {len(shapes)}",
            ]
        )

    @mcp.tool()
    @requires_kicad_running
    def pcb_get_tracks(
        page: int = 1,
        page_size: int = 100,
        filter_layer: str = "",
        filter_net: str = "",
    ) -> str:
        """List board tracks with their UUIDs (for pcb_delete_items).

        To delete all the tracks of a net, use pcb_delete_net_copper.
        """
        all_tracks = [
            track
            for track in cast(Iterable[Track], get_board().get_tracks())
            if _matches_layer_filter(track.layer, filter_layer)
            and (not filter_net or (track.net.name or "").casefold() == filter_net.casefold())
        ]
        tracks, total, page_count = _paginate(all_tracks, page=page, page_size=page_size)
        if total == 0:
            if filter_layer or filter_net:
                return "No tracks match the supplied filters on the active board."
            return "No tracks are present on the active board."
        if not tracks:
            return f"Track page {page} is out of range. Available pages: 1-{page_count}."

        lines = [f"Tracks ({total} total):", f"- Page {page}/{page_count} | Showing {len(tracks)}"]
        for index, track in enumerate(tracks, start=1):
            lines.append(
                f"{index}. "
                f"({nm_to_mm(_coord_nm(track.start, 'x')):.2f}, "
                f"{nm_to_mm(_coord_nm(track.start, 'y')):.2f}) -> "
                f"({nm_to_mm(_coord_nm(track.end, 'x')):.2f}, "
                f"{nm_to_mm(_coord_nm(track.end, 'y')):.2f}) mm "
                f"layer={BoardLayer.Name(track.layer)} "
                f"width={nm_to_mm(track.width):.3f} mm "
                f"net={track.net.name or '(none)'} id={_format_selection_id(track)}"
            )
        return "\n".join(lines)

    @mcp.tool()
    @requires_kicad_running
    def pcb_get_vias(filter_net: str = "") -> str:
        """List board vias with their UUIDs (for pcb_delete_items).

        Args:
            filter_net: Only the vias of this net (the name as pcb_get_nets gives it).
        """
        vias, total = _limit(
            via
            for via in cast(Iterable[Via], get_board().get_vias())
            if not filter_net or (via.net.name or "").casefold() == filter_net.casefold()
        )
        if not vias:
            if filter_net:
                return f"No vias of net '{filter_net}' are present on the active board."
            return "No vias are present on the active board."

        lines = [f"Vias ({total} total):"]
        for index, via in enumerate(vias, start=1):
            lines.append(
                f"{index}. "
                f"({nm_to_mm(_coord_nm(via.position, 'x')):.2f}, "
                f"{nm_to_mm(_coord_nm(via.position, 'y')):.2f}) mm "
                f"diameter={nm_to_mm(via.diameter):.3f} mm "
                f"drill={nm_to_mm(via.drill_diameter):.3f} mm "
                f"net={via.net.name or '(none)'} type={ViaType.Name(via.type)} "
                f"id={_format_selection_id(via)}"
            )
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def pcb_get_footprints(
        page: int = 1,
        page_size: int = 50,
        filter_layer: str = "",
    ) -> str:
        """List board footprints.

        Reads the .kicad_pcb file of the project configured by
        ``kicad_set_project()`` so the answer always reflects the configured
        project — not whichever board pcbnew happens to have open. Live IPC
        is used only when the open board's file matches the configured one,
        so unsaved in-memory edits are visible in that case.
        """
        pcb_path, use_live = _resolve_read_source()

        if use_live:
            all_footprints = [
                footprint
                for footprint in cast(Iterable[_FootprintLike], get_board().get_footprints())
                if _matches_layer_filter(footprint.layer, filter_layer)
            ]
            footprints, total, page_count = _paginate(
                all_footprints, page=page, page_size=page_size
            )
            if total == 0:
                if filter_layer:
                    return "No footprints match the supplied layer filter on the active board."
                return "No footprints are present on the active board."
            if not footprints:
                return f"Footprint page {page} is out of range. Available pages: 1-{page_count}."
            lines = [
                f"Footprints ({total} total):",
                f"- Page {page}/{page_count} | Showing {len(footprints)}",
            ]
            for footprint in footprints:
                lines.append(
                    f"- {footprint.reference_field.text.value} "
                    f"({footprint.value_field.text.value}) "
                    f"@ ({nm_to_mm(_coord_nm(footprint.position, 'x')):.2f}, "
                    f"{nm_to_mm(_coord_nm(footprint.position, 'y')):.2f}) mm "
                    f"layer={BoardLayer.Name(footprint.layer)} "
                    f"id={_format_selection_id(footprint)}"
                )
            return "\n".join(lines)

        # Headless / project-mismatch path: parse the configured PCB file.
        # ``_resolve_read_source`` guarantees pcb_path is non-None whenever
        # ``use_live`` is False; the cast is just to satisfy the type checker.
        pcb_path = cast(Path, pcb_path)
        content = _normalize_board_content(pcb_path.read_text(encoding="utf-8"))
        parsed = _parse_board_footprint_blocks(content)
        entries = []
        for ref, info in parsed.items():
            layer_name = str(info.get("layer_name") or "F.Cu")
            if filter_layer and not _matches_layer_filter_name(layer_name, filter_layer):
                continue
            entries.append((ref, info, layer_name))
        entries.sort(key=lambda item: item[0])
        total = len(entries)
        if total == 0:
            if filter_layer:
                return "No footprints match the supplied layer filter in the configured PCB file."
            return "No footprints are present in the configured PCB file."

        page_count = max(1, (total + page_size - 1) // page_size)
        if page < 1 or page > page_count:
            return f"Footprint page {page} is out of range. Available pages: 1-{page_count}."
        slice_start = (page - 1) * page_size
        page_entries = entries[slice_start : slice_start + page_size]

        lines = [
            f"Footprints ({total} total):",
            f"- Page {page}/{page_count} | Showing {len(page_entries)} (headless / file-based)",
        ]
        for ref, info, layer_name in page_entries:
            x = info.get("x_mm")
            y = info.get("y_mm")
            x_str = f"{x:.2f}" if isinstance(x, int | float) else "?"
            y_str = f"{y:.2f}" if isinstance(y, int | float) else "?"
            lines.append(
                f"- {ref} ({info.get('value', '')}) "
                f"@ ({x_str}, {y_str}) mm layer={layer_name} "
                f"name={info.get('name', '')}"
            )
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def pcb_get_footprint_layers(reference: str) -> str:
        """List every layer referenced by a footprint block, including inner layers."""
        board_content = _normalize_board_content(
            _get_pcb_file_for_sync().read_text(encoding="utf-8")
        )
        footprints = _parse_board_footprint_blocks(board_content)
        entry = footprints.get(reference)
        if entry is None:
            return f"Footprint '{reference}' was not found in the board file."
        layers = _footprint_layers_from_block(str(entry["block"]))
        return json.dumps({"reference": reference, "layers": layers}, indent=2)

    @mcp.tool()
    @headless_compatible
    def pcb_get_net_traces(net_name: str, case_sensitive: bool = True) -> str:
        """List every routed track segment on ``net_name`` from the
        configured ``.kicad_pcb`` file directly (no live IPC required).

        Headless sibling of ``pcb_get_tracks`` — useful before fab, when
        pcbnew is closed, when running in CI, or when an MCP IPC session
        isn't available. Output reports per-segment width/layer/length plus
        a summary with the limiting (minimum) width across the net.
        """
        pcb_path = _get_pcb_file_for_sync()
        content = _normalize_board_content(pcb_path.read_text(encoding="utf-8"))
        segments = segments_for_net(content, net_name, case_sensitive=case_sensitive)
        if not segments:
            return f"No routed track segments were found for net '{net_name}' in {pcb_path.name}."
        min_width = min(seg.width_mm for seg in segments)
        max_width = max(seg.width_mm for seg in segments)
        total_length = sum(seg.length_mm for seg in segments)
        layer_counts: dict[str, int] = {}
        for seg in segments:
            layer_counts[seg.layer] = layer_counts.get(seg.layer, 0) + 1

        lines = [
            f"Net '{segments[0].net_name}' tracks in {pcb_path.name}:",
            f"- Segments: {len(segments)} ({_format_layer_breakdown(layer_counts)})",
            f"- Width range: {min_width:.3f} mm (min) - {max_width:.3f} mm (max)",
            f"- Total length: {total_length:.2f} mm",
        ]
        for index, seg in enumerate(segments, start=1):
            lines.append(
                f"{index}. "
                f"({seg.start_mm[0]:.3f}, {seg.start_mm[1]:.3f}) -> "
                f"({seg.end_mm[0]:.3f}, {seg.end_mm[1]:.3f}) mm  "
                f"layer={seg.layer} width={seg.width_mm:.3f} mm "
                f"length={seg.length_mm:.3f} mm"
            )
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def pcb_check_trace_ampacity(
        net_name: str,
        expected_current_a: float = 0.0,
        max_temp_rise_c: float = 20.0,
        copper_weight_oz: float = 1.0,
    ) -> str:
        """Estimate per-IPC-2221 ampacity for the narrowest routed segment
        on ``net_name`` and (optionally) verify it carries ``expected_current_a``.

        Reads the configured ``.kicad_pcb`` directly — no live IPC. Reports
        capacity at four standard ΔT thresholds (10/20/30/60 °C) plus a
        recommended automotive blade-fuse size (70 % of the ΔT 20 °C limit,
        rounded down to the next stocked ATO / mini-ATO rating).

        Scope notes:
        - Uses IPC-2221 §6.2 — the conservative chart-derived fit. IPC-2152
          is typically 30-50 % more permissive (it accounts for adjacent
          copper and thermal mass). For dense boards consider that derate.
        - Inner layers default to 1 oz copper. Many fabs run 0.5 oz inner
          on 4+ layer stackups; override ``copper_weight_oz`` accordingly.
          The tool does not yet parse the board's (stackup) block.
        - Vias are excluded from the routed-length sum. For nets that
          change layer mid-route this slightly understates total length
          (vias add negligible series resistance, so capacity is unaffected).
        """
        pcb_path = _get_pcb_file_for_sync()
        content = _normalize_board_content(pcb_path.read_text(encoding="utf-8"))
        segments = segments_for_net(content, net_name)
        if not segments:
            return f"No routed track segments were found for net '{net_name}' in {pcb_path.name}."

        limiting = _limiting_segment(segments)
        copper_mm = copper_thickness_mm(copper_weight_oz)
        external = limiting.layer in ("F.Cu", "B.Cu")
        capacity_at = {
            delta_t: ipc2221_current_capacity_a(
                limiting.width_mm,
                copper_mm,
                external=external,
                max_temp_rise_c=delta_t,
            )
            for delta_t in (10.0, 20.0, 30.0, 60.0)
        }
        chosen_capacity_a = ipc2221_current_capacity_a(
            limiting.width_mm,
            copper_mm,
            external=external,
            max_temp_rise_c=max_temp_rise_c,
        )
        fuse_a = recommended_fuse_rating_a(capacity_at[20.0])

        lines = [
            f"Net '{limiting.net_name}' ampacity (IPC-2221) in {pcb_path.name}:",
            f"- Limiting segment: {limiting.width_mm:.3f} mm wide on {limiting.layer} "
            f"({'external' if external else 'internal'} layer)",
            f"- Copper weight assumed: {copper_weight_oz:.2f} oz "
            f"(thickness {copper_mm * 1000:.1f} um)",
            "- Max continuous current vs ambient ΔT:",
            f"    ΔT 10 C: {capacity_at[10.0]:.2f} A",
            f"    ΔT 20 C: {capacity_at[20.0]:.2f} A  (reference)",
            f"    ΔT 30 C: {capacity_at[30.0]:.2f} A",
            f"    ΔT 60 C: {capacity_at[60.0]:.2f} A",
        ]
        if expected_current_a > 0.0:
            margin_pct = (
                100.0 * expected_current_a / chosen_capacity_a if chosen_capacity_a else 0.0
            )
            verdict = "OK" if expected_current_a <= chosen_capacity_a else "FAIL"
            lines.append(
                f"- Load check (expected {expected_current_a:.3f} A @ ΔT {max_temp_rise_c:.0f} C): "
                f"{verdict} ({margin_pct:.1f}% of capacity)"
            )
        if fuse_a > 0.0:
            lines.append(
                f"- Recommended fuse rating: {fuse_a:.1f} A "
                f"(70% of ΔT 20 C capacity, rounded to standard blade size)"
            )
        else:
            lines.append(
                "- Recommended fuse rating: trace is too narrow for any standard "
                "blade-fuse size below 70% of capacity."
            )
        return "\n".join(lines)

    @mcp.tool()
    @requires_kicad_running
    def pcb_get_nets() -> str:
        """List all board nets."""
        nets, total = _limit(cast(Iterable[Net], get_board().get_nets(netclass_filter=None)))
        if not nets:
            return "No nets are present on the active board."
        lines = [f"Nets ({total} total):"]
        lines.extend(f"- {net.name or '(unnamed)'}" for net in nets)
        return "\n".join(lines)

    @mcp.tool()
    @requires_kicad_running
    def pcb_get_zones(
        layer: str | None = None,
        net: str | None = None,
        include_outline: bool = False,
    ) -> str:
        """List the board's zones and rule areas with what is needed to edit them.

        Each zone gives its UUID (for pcb_delete_items), name, net or keepout flags,
        layers, priority, fill state with filled area per layer, and the outline's
        bounding box, point and hole counts.

        Args:
            layer: Only zones on this layer, e.g. "In1_Cu".
            net: Only zones on this net, e.g. "GND".
            include_outline: Also list every outline point, in mm.
        """
        zones = list(cast(Iterable[Any], get_board().get_zones()))
        if layer:
            wanted_layer = layer.strip().removeprefix("BL_").casefold()
            zones = [
                zone
                for zone in zones
                if any(
                    _zone_layer_name(z).casefold() == wanted_layer
                    for z in getattr(zone, "layers", [])
                )
            ]
        if net:
            zones = [
                zone for zone in zones if getattr(getattr(zone, "net", None), "name", None) == net
            ]
        zones, total = _limit(zones)
        if not zones:
            return (
                "No zones match on the active board."
                if layer or net
                else ("No zones are present on the active board.")
            )

        lines = [f"Zones ({total} total):"]
        for index, zone in enumerate(zones, start=1):
            lines.extend(_zone_text(index, zone, include_outline))
        return "\n".join(lines)

    @mcp.tool()
    @requires_kicad_running
    def pcb_get_shapes() -> str:
        """List graphical board shapes."""
        shapes, total = _limit(cast(Iterable[Any], get_board().get_shapes()))
        if not shapes:
            return "No graphic shapes are present on the active board."
        lines = [f"Shapes ({total} total):"]
        for index, shape in enumerate(shapes, start=1):
            layer = getattr(shape, "layer", BoardLayer.BL_UNDEFINED)
            lines.append(f"{index}. {type(shape).__name__} layer={BoardLayer.Name(layer)}")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def pcb_get_pads(references: list[str] | None = None, max_pads: int = 0) -> str:
        """List board pads with their nets and positions.

        Args:
            references: Only the pads of these parts, e.g. ["U2", "C8"]; all of
                them are listed. Without it the listing is of the whole board and
                is cut at the server's usual limit.
            max_pads: Cut the listing after this many pads (0 = no extra limit).
        """
        text = _all_pads_text(unlimited=bool(references))
        if not references:
            lines = text.splitlines()
        else:
            wanted = {reference.strip() for reference in references if reference.strip()}
            body = [
                line
                for line in text.splitlines()[1:]
                if line.split(". ", 1)[-1].split(":", 1)[0] in wanted
            ]
            lines = [f"Pads of {', '.join(sorted(wanted))} ({len(body)}):", *body]
        if max_pads and len(lines) > max_pads + 1:
            lines = [*lines[: max_pads + 1], f"... and {len(lines) - max_pads - 1} more"]
        return "\n".join(lines)

    def _all_pads_text(unlimited: bool = False) -> str:
        """List board pads.

        Reads from the configured project's ``.kicad_pcb`` so the answer
        reflects ``kicad_set_project()`` rather than whichever board pcbnew
        has open. Live IPC is used only when the open board's file matches
        the configured one (so unsaved in-memory edits surface in that case).
        """
        pcb_path, use_live = _resolve_read_source()

        if use_live:
            found = list(_iter_board_pads_with_refs())
            pad_entries, total = (found, len(found)) if unlimited else _limit(found)
            if not pad_entries:
                return "No pads are present on the active board."
            lines = [f"Pads ({total} total):"]
            for index, (pad, ref) in enumerate(pad_entries, start=1):
                lines.append(
                    f"{index}. {ref}:{pad.number} "
                    f"net={pad.net.name or '(none)'} "
                    f"@ ({nm_to_mm(_coord_nm(pad.position, 'x')):.2f}, "
                    f"{nm_to_mm(_coord_nm(pad.position, 'y')):.2f}) mm"
                )
            return "\n".join(lines)

        # Headless / project-mismatch path: parse the configured PCB file.
        # ``_resolve_read_source`` guarantees pcb_path is non-None whenever
        # ``use_live`` is False; the cast is just to satisfy the type checker.
        pcb_path = cast(Path, pcb_path)
        content = _normalize_board_content(pcb_path.read_text(encoding="utf-8"))
        parsed = _parse_board_footprint_blocks(content)
        rows: list[tuple[str, str, str, float | None, float | None]] = []
        pad_pat = re.compile(r"\(pad\s+\"([^\"]+)\"")
        # Net clause has two valid forms in .kicad_pcb files:
        #   - KiCad 8/9/10: (net "/GND_RTN")
        #   - KiCad 5/6/7 legacy: (net 1 "/GND_RTN")
        # Active KiCad 10 boards may still have legacy forms if they were
        # imported from older projects without a save-cycle re-write. Match
        # both with an optional leading net-id capture.
        net_pat = re.compile(r"\(net\s+(?:\d+\s+)?\"([^\"]+)\"\)")
        at_pat = re.compile(r"\(at\s+([-\d.]+)\s+([-\d.]+)")
        for ref, info in parsed.items():
            block = str(info.get("block", ""))
            fp_x = info.get("x_mm")
            fp_y = info.get("y_mm")
            fp_rot = info.get("rotation") or 0
            cursor = 0
            while cursor < len(block):
                m = pad_pat.search(block, cursor)
                if not m:
                    break
                ps, pe = _extract_block(block, m.start())
                pad_block = block[m.start() : m.start() + pe]
                pad_num = m.group(1)
                nm = net_pat.search(pad_block)
                net_name = nm.group(1) if nm else "(none)"
                am = at_pat.search(pad_block)
                # Compose board-absolute coords so the headless output matches
                # the live IPC path (which kipy reports board-absolute). The
                # ``(at x y)`` inside a ``(pad ...)`` block is relative to the
                # footprint origin AND further rotated by the footprint's
                # ``(at fx fy rot)`` value. Skip the math if anything is
                # missing.
                abs_x: float | None = None
                abs_y: float | None = None
                if (
                    am is not None
                    and isinstance(fp_x, int | float)
                    and isinstance(fp_y, int | float)
                ):
                    local_x = float(am.group(1))
                    local_y = float(am.group(2))
                    rad = math.radians(float(fp_rot))
                    cos_r = math.cos(rad)
                    sin_r = math.sin(rad)
                    # KiCad PCB rotation: counter-clockwise positive in math
                    # convention, but the schematic page Y axis points down so
                    # the displayed angle reads as clockwise. The composition
                    # below produces board-absolute mm matching what kipy
                    # reports via ``pad.position`` on the live IPC path.
                    rotated_x = local_x * cos_r - local_y * sin_r
                    rotated_y = local_x * sin_r + local_y * cos_r
                    abs_x = float(fp_x) + rotated_x
                    abs_y = float(fp_y) + rotated_y
                rows.append((ref, pad_num, net_name, abs_x, abs_y))
                cursor = m.start() + pe + 1

        rows.sort(key=lambda r: (r[0], int(r[1]) if r[1].isdigit() else 1_000_000, r[1]))
        total = len(rows)
        if total == 0:
            return "No pads are present in the configured PCB file."
        cap = get_config().max_items_per_response
        shown = rows[:cap]
        lines = [f"Pads ({total} total):"]
        for index, (ref, pad_num, net_name, px, py) in enumerate(shown, start=1):
            coord = ""
            if px is not None and py is not None:
                coord = f" @ ({px:.2f}, {py:.2f}) mm"
            lines.append(f"{index}. {ref}:{pad_num} net={net_name}{coord}")
        return "\n".join(lines)

    @mcp.tool()
    @requires_kicad_running
    def pcb_get_layers() -> str:
        """List enabled board layers."""
        layers = get_board().get_enabled_layers()
        names = [BoardLayer.Name(layer) for layer in layers]
        return "Enabled layers:\n" + "\n".join(f"- {name}" for name in names)

    @mcp.tool()
    @headless_compatible
    def pcb_get_stackup() -> str:
        """Show the current stackup."""
        try:
            layers = _current_stackup_specs()
        except ValueError as exc:
            return str(exc)

        lines = [f"Board stackup ({len(layers)} layers):"]
        for index, layer in enumerate(layers, start=1):
            extras: list[str] = []
            if layer.epsilon_r is not None:
                extras.append(f"Er={layer.epsilon_r:.3f}")
            if layer.loss_tangent is not None:
                extras.append(f"loss={layer.loss_tangent:.4f}")
            suffix = f" | {' | '.join(extras)}" if extras else ""
            lines.append(
                f"- {index}. {layer.name} | type={layer.type} | "
                f"thickness={layer.thickness_mm:.4f} mm | material={layer.material}{suffix}"
            )
        lines.append(f"- Total thickness: {_total_stackup_thickness_mm(layers):.4f} mm")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def pcb_set_stackup(layers: list[dict[str, object]]) -> str:
        """Set the active board stackup using a file-backed profile."""
        payload = SetStackupInput.model_validate({"layers": layers})
        copper_count = sum(1 for layer in payload.layers if _is_copper_stackup_layer(layer))
        if copper_count < 2:
            raise ValueError("A valid stackup needs at least two copper layers.")

        # The board first, checked again by the writer; the saved profile only once the
        # board has it, so the two never disagree. No reload: KiCad did not have the
        # board open, and if it opened it since, reverting would drop that new work.
        _refuse_if_board_file_open("stackup change")
        _transactional_board_write(lambda current: _apply_stackup_to_board(current, payload.layers))
        try:
            state_path: object = _write_stackup_state(payload.layers)
        except OSError as exc:
            # A profile from before would now disagree with the board and be trusted
            # by offline reads (impedance), so it goes; the board is read instead.
            stale = _stackup_state_path()
            try:
                stale.unlink(missing_ok=True)
                state_path = (
                    f"not saved ({exc}); the old profile was removed, so the board file is used"
                )
            except OSError as removal:
                state_path = (
                    f"not saved ({exc}), and the old profile {stale} could not be removed "
                    f"({removal}): it no longer matches the board, delete it by hand"
                )
        reload_message = (
            "The board file was changed while KiCad did not have it open. If it is open "
            "now, reload it there before editing."
        )
        return "\n".join(
            [
                f"Configured stackup with {len(payload.layers)} layers.",
                f"- Copper layers: {copper_count}",
                f"- Total thickness: {_total_stackup_thickness_mm(payload.layers):.4f} mm",
                f"- Saved stackup state: {state_path}",
                f"- {reload_message}",
            ]
        )

    @mcp.tool()
    @headless_compatible
    def pcb_get_impedance_for_trace(width_mm: float, layer_name: str) -> str:
        """Estimate trace impedance for the supplied width on the named stackup layer."""
        payload = ImpedanceForTraceInput(width_mm=width_mm, layer_name=layer_name)
        specs = _current_stackup_specs()
        trace_type, height_mm, er, copper_oz = _impedance_context_for_layer(
            specs,
            payload.layer_name,
        )
        impedance_ohm, effective_er = trace_impedance(
            payload.width_mm,
            height_mm,
            er,
            trace_type=trace_type,
            copper_oz=copper_oz,
        )
        return "\n".join(
            [
                "Trace impedance from current stackup:",
                f"- Layer: {resolve_layer_name(payload.layer_name)}",
                f"- Trace type: {trace_type}",
                f"- Width: {payload.width_mm:.4f} mm",
                f"- Reference dielectric height: {height_mm:.4f} mm",
                f"- Effective dielectric constant: {effective_er:.3f}",
                f"- Copper weight estimate: {copper_oz:.3f} oz",
                f"- Estimated impedance: {impedance_ohm:.2f} ohm",
            ]
        )

    @mcp.tool()
    @headless_compatible
    def pcb_check_creepage_clearance(
        voltage_v: float,
        pollution_degree: int = 2,
        material_group: int = 3,
    ) -> str:
        """Run a heuristic creepage clearance review against pad spacing."""
        payload = CreepageCheckInput(
            voltage_v=voltage_v,
            pollution_degree=pollution_degree,
            material_group=material_group,
        )
        if not _board_is_open():
            return (
                "Creepage review requires an active PCB opened through KiCad IPC. "
                "Open the board in KiCad and rerun this tool."
            )

        pads_with_ref = _iter_board_pads_with_refs()
        if len(pads_with_ref) < 2:
            return "At least two pads are required to evaluate creepage clearance."

        required_mm = _required_creepage_mm(
            payload.voltage_v,
            payload.pollution_degree,
            payload.material_group,
        )
        worst_pair: tuple[float, str, str, str, str] | None = None

        for left_index, (left_pad, left_ref) in enumerate(pads_with_ref):
            left_net = str(getattr(getattr(left_pad, "net", None), "name", "") or "")
            if not left_net:
                continue
            left_size = getattr(left_pad, "size", Vector2.from_xy_mm(1.0, 1.0))
            left_radius_mm = nm_to_mm(max(_coord_nm(left_size, "x"), _coord_nm(left_size, "y"))) / 2
            left_x_mm = nm_to_mm(_coord_nm(left_pad.position, "x"))
            left_y_mm = nm_to_mm(_coord_nm(left_pad.position, "y"))
            left_pin = str(left_pad.number)

            for right_pad, right_ref in pads_with_ref[left_index + 1 :]:
                right_net = str(getattr(getattr(right_pad, "net", None), "name", "") or "")
                if not right_net or right_net == left_net:
                    continue
                right_size = getattr(right_pad, "size", Vector2.from_xy_mm(1.0, 1.0))
                right_radius_mm = (
                    nm_to_mm(max(_coord_nm(right_size, "x"), _coord_nm(right_size, "y"))) / 2
                )
                right_x_mm = nm_to_mm(_coord_nm(right_pad.position, "x"))
                right_y_mm = nm_to_mm(_coord_nm(right_pad.position, "y"))
                center_distance_mm = math.hypot(left_x_mm - right_x_mm, left_y_mm - right_y_mm)
                edge_distance_mm = max(
                    0.0,
                    center_distance_mm - left_radius_mm - right_radius_mm,
                )
                right_pin = str(right_pad.number)
                candidate = (
                    edge_distance_mm,
                    f"{left_ref}.{left_pin}",
                    left_net,
                    f"{right_ref}.{right_pin}",
                    right_net,
                )
                if worst_pair is None or candidate[0] < worst_pair[0]:
                    worst_pair = candidate

        if worst_pair is None:
            return "No pad pairs on different named nets were available for creepage analysis."

        actual_mm, left_name, left_net, right_name, right_net = worst_pair
        verdict = "PASS" if actual_mm >= required_mm else "WARN"
        return "\n".join(
            [
                f"Creepage clearance review ({verdict}):",
                f"- Voltage: {payload.voltage_v:.1f} V",
                f"- Pollution degree: {payload.pollution_degree}",
                f"- Material group: {payload.material_group}",
                f"- Required creepage (IEC-inspired heuristic): {required_mm:.3f} mm",
                f"- Worst pad pair: {left_name} ({left_net}) vs {right_name} ({right_net})",
                f"- Estimated edge-to-edge clearance: {actual_mm:.3f} mm",
                "- Method: center spacing minus approximate pad radius on different nets.",
            ]
        )

    @mcp.tool()
    def pcb_get_selection() -> str:
        """List currently selected items in the PCB editor."""
        items = list(get_board().get_selection())
        if not items:
            return "No PCB items are currently selected."
        lines = [f"Selected items ({len(items)} total):"]
        for index, item in enumerate(items, start=1):
            lines.append(f"{index}. {type(item).__name__} id={_format_selection_id(item)}")
        return "\n".join(lines)

    @mcp.tool()
    def pcb_get_board_as_string() -> str:
        """Return the current board as a bounded S-expression string."""
        cfg = get_config()
        data = get_board().get_as_string()
        if len(data) > cfg.max_text_response_chars:
            return f"{data[: cfg.max_text_response_chars]}\n... [truncated]"
        return data

    @mcp.tool()
    def pcb_get_ratsnest() -> str:
        """Report currently unconnected board items using the latest DRC view."""
        board = get_board()
        nets = board.get_nets(netclass_filter=None)
        if not nets:
            return "The active board has no nets to analyze."
        return (
            "Live ratsnest extraction is not exposed by KiCad 10.x IPC. "
            "Run `get_unconnected_nets()` or `run_drc()` for an actionable list."
        )

    @mcp.tool()
    def pcb_get_design_rules() -> str:
        """Read the active board design rules file when available."""
        cfg = get_config()
        if cfg.project_dir is None:
            return "No active project is configured."

        from .routing_rules import _rules_file_path

        try:
            path = _rules_file_path()
        except ValueError as exc:
            return str(exc)
        if not path.exists():
            return f"The active board has no design rules file ({path.name})."

        content = path.read_text(encoding="utf-8", errors="ignore")
        if len(content) > cfg.max_text_response_chars:
            content = f"{content[: cfg.max_text_response_chars]}\n... [truncated]"
        return content
