"""PCB feature tools: zones, keepouts, holes, fiducials, blocks, teardrops, BGA fanout."""

from __future__ import annotations

import json
import math
import re
from typing import Any, cast

from kipy.board_types import (
    Track,
    Zone,
)
from kipy.geometry import Vector2
from kipy.proto.board import board_types_pb2
from kipy.proto.board.board_types_pb2 import BoardLayer, ZoneType
from mcp.server.fastmcp import FastMCP

from ..connection import (
    PERSISTENCE_HINT as _PERSISTENCE_HINT,
)
from ..connection import (
    board_transaction,
    get_board,
)
from ..models.pcb import (
    AddFiducialMarksInput,
    AddMountingHolesInput,
    AddTeardropsInput,
    AddZoneInput,
    KeepoutZoneInput,
)
from ..utils.layers import is_copper_layer, resolve_layer, resolve_layer_name
from ..utils.placement import (
    BGABall,
    ForceDirectedConfig,
    PlacementComponent,
    PlacementNet,
    force_directed_placement,
    generate_bga_fanout_plan,
)
from ..utils.units import _coord_nm, mm_to_nm
from .board_file import (
    _board_frame_mm,
    _normalize_board_content,
    _parse_board_footprint_blocks,
)
from .metadata import headless_compatible, requires_kicad_running
from .pcb import (
    _board_is_open,
    _fiducial_block,
    _finalize_file_based_board_edit,
    _find_net,
    _get_pcb_file_for_sync,
    _guard_file_based_board_edit,
    _iter_board_pads_with_refs,
    _load_pcb_state,
    _mounting_hole_block,
    _next_reference,
    _polygon_from_mm_points,
    _polygon_from_points,
    _rectangle_polygon,
    _refresh_uuid_fields,
    _replace_board_blocks,
    _replace_property_value,
    _replace_root_at,
    _save_pcb_state,
    _transactional_board_write,
)
from .schematic_transfer import _parse_netlist_text as _parse_netlist_text  # re-export


def register(mcp: FastMCP) -> None:
    """Register the PCB feature tools."""

    @mcp.tool()
    @requires_kicad_running
    def pcb_add_zone(
        net_name: str,
        layer: str,
        corners: list[dict[str, float]],
        clearance_mm: float = 0.3,
        min_width_mm: float = 0.25,
        thermal_relief: bool = True,
        thermal_gap_mm: float = 0.5,
        thermal_bridge_width_mm: float = 0.5,
        priority: int = 0,
        name: str = "",
    ) -> str:
        """Add a copper zone with an arbitrary polygon outline on one copper layer."""
        payload = AddZoneInput(
            net_name=net_name,
            layer=layer,
            corners=corners,
            clearance_mm=clearance_mm,
            min_width_mm=min_width_mm,
            thermal_relief=thermal_relief,
            thermal_gap_mm=thermal_gap_mm,
            thermal_bridge_width_mm=thermal_bridge_width_mm,
            priority=priority,
            name=name,
        )
        layer_value = resolve_layer(payload.layer)
        if "_Cu" not in BoardLayer.Name(layer_value):
            return "Copper zones can only be added to copper layers."

        unique_points: list[tuple[float, float]] = []
        seen_points: set[tuple[float, float]] = set()
        for corner in payload.corners:
            point = (float(corner.x_mm), float(corner.y_mm))
            if point not in seen_points:
                unique_points.append(point)
                seen_points.add(point)
        if len(unique_points) >= 2 and unique_points[0] == unique_points[-1]:
            unique_points.pop()
        if len(unique_points) < 3:
            return "Copper zones require at least three unique polygon corners."

        zone = Zone()
        zone.name = payload.name or f"{payload.net_name}_{resolve_layer_name(payload.layer)}_ZONE"
        zone.net = _find_net(payload.net_name)
        zone.layers = [layer_value]
        zone.priority = payload.priority
        zone.outline = _polygon_from_mm_points(unique_points)
        zone.clearance = mm_to_nm(payload.clearance_mm)
        zone.min_thickness = mm_to_nm(payload.min_width_mm)
        zone.proto.copper_settings.connection.zone_connection = (
            board_types_pb2.ZCS_THERMAL if payload.thermal_relief else board_types_pb2.ZCS_FULL
        )
        zone.proto.copper_settings.connection.thermal_spokes.gap.value_nm = mm_to_nm(
            payload.thermal_gap_mm
        )
        zone.proto.copper_settings.connection.thermal_spokes.width.value_nm = mm_to_nm(
            payload.thermal_bridge_width_mm
        )

        with board_transaction() as board:
            board.create_items([zone])
            board.refill_zones(block=True, max_poll_seconds=60.0)

        return (
            f"Added copper zone '{zone.name}' for net '{payload.net_name}' on {payload.layer}.\n"
            f"- Corners: {len(unique_points)}\n"
            f"- Clearance: {payload.clearance_mm:.3f} mm\n"
            f"- Minimum width: {payload.min_width_mm:.3f} mm\n"
            f"- Thermal relief: {'enabled' if payload.thermal_relief else 'solid'}\n"
            f"- Priority: {payload.priority}. {_PERSISTENCE_HINT}"
        )

    @mcp.tool()
    @requires_kicad_running
    def pcb_add_copper_zone(
        net_name: str,
        layer: str,
        corners: list[dict[str, float]],
        clearance_mm: float = 0.3,
        min_width_mm: float = 0.25,
        thermal_relief: bool = True,
        thermal_gap_mm: float = 0.5,
        thermal_bridge_width_mm: float = 0.5,
        priority: int = 0,
        name: str = "",
    ) -> str:
        """Backward-compatible alias for pcb_add_zone()."""
        return str(
            pcb_add_zone(
                net_name=net_name,
                layer=layer,
                corners=corners,
                clearance_mm=clearance_mm,
                min_width_mm=min_width_mm,
                thermal_relief=thermal_relief,
                thermal_gap_mm=thermal_gap_mm,
                thermal_bridge_width_mm=thermal_bridge_width_mm,
                priority=priority,
                name=name,
            )
        )

    @mcp.tool()
    @requires_kicad_running
    def pcb_set_keepout_zone(
        x_mm: float,
        y_mm: float,
        w_mm: float,
        h_mm: float,
        rules: list[str] | None = None,
        name: str = "MCP_Keepout",
    ) -> str:
        """Add a rectangular keepout (rule area) on every enabled copper layer.

        Args:
            x_mm: Centre of the rectangle, X in mm.
            y_mm: Centre of the rectangle, Y in mm.
            w_mm: Width in mm.
            h_mm: Height in mm.
            rules: Any of no_tracks, no_vias, no_copper, no_pads, no_footprints
                (default: no_tracks, no_vias, no_copper).
            name: Name of the rule area.
        """
        payload = KeepoutZoneInput(
            x_mm=x_mm,
            y_mm=y_mm,
            w_mm=w_mm,
            h_mm=h_mm,
            rules=rules or ["no_tracks", "no_vias", "no_copper"],
            name=name,
        )
        zone = Zone()
        zone.type = ZoneType.ZT_RULE_AREA
        zone.name = payload.name
        board = get_board()
        copper_layers = [layer for layer in board.get_enabled_layers() if is_copper_layer(layer)]
        zone.layers = copper_layers or [BoardLayer.BL_F_Cu, BoardLayer.BL_B_Cu]
        zone.outline = _rectangle_polygon(
            payload.x_mm,
            payload.y_mm,
            payload.w_mm,
            payload.h_mm,
        )
        zone.proto.rule_area_settings.keepout_tracks = "no_tracks" in payload.rules
        zone.proto.rule_area_settings.keepout_vias = "no_vias" in payload.rules
        zone.proto.rule_area_settings.keepout_copper = "no_copper" in payload.rules
        zone.proto.rule_area_settings.keepout_pads = "no_pads" in payload.rules
        zone.proto.rule_area_settings.keepout_footprints = "no_footprints" in payload.rules
        with board_transaction() as current_board:
            current_board.create_items([zone])
        return (
            f"Added keepout zone '{payload.name}' centred at ({payload.x_mm}, {payload.y_mm}) "
            f"mm, {payload.w_mm} x {payload.h_mm} mm, on "
            f"{', '.join(BoardLayer.Name(layer).removeprefix('BL_') for layer in zone.layers)} "
            f"with rules: {', '.join(payload.rules)}. {_PERSISTENCE_HINT}"
        )

    @mcp.tool()
    @headless_compatible
    def pcb_add_mounting_holes(
        diameter_mm: float = 3.2,
        clearance_mm: float = 6.35,
        pattern: str = "corners",
        margin_mm: float = 3.0,
        allow_open_board: bool = False,
    ) -> str:
        """Append standard mounting-hole footprints around the current board frame."""
        payload = AddMountingHolesInput(
            diameter_mm=diameter_mm,
            clearance_mm=clearance_mm,
            pattern=pattern,
            margin_mm=margin_mm,
            allow_open_board=allow_open_board,
        )
        if refusal := _guard_file_based_board_edit(
            "mounting-hole insertion",
            payload.allow_open_board,
        ):
            return refusal

        board_file = _get_pcb_file_for_sync()
        board_content = _normalize_board_content(
            board_file.read_text(encoding="utf-8", errors="ignore")
        )
        existing = _parse_board_footprint_blocks(board_content)
        min_x_mm, min_y_mm, max_x_mm, max_y_mm = _board_frame_mm(board_content, existing)
        positions = [
            (min_x_mm + payload.margin_mm, min_y_mm + payload.margin_mm),
            (max_x_mm - payload.margin_mm, min_y_mm + payload.margin_mm),
            (min_x_mm + payload.margin_mm, max_y_mm - payload.margin_mm),
            (max_x_mm - payload.margin_mm, max_y_mm - payload.margin_mm),
        ]
        if payload.pattern == "top_bottom":
            positions = [
                ((min_x_mm + max_x_mm) / 2, min_y_mm + payload.margin_mm),
                ((min_x_mm + max_x_mm) / 2, max_y_mm - payload.margin_mm),
            ]
        elif payload.pattern == "left_right":
            positions = [
                (min_x_mm + payload.margin_mm, (min_y_mm + max_y_mm) / 2),
                (max_x_mm - payload.margin_mm, (min_y_mm + max_y_mm) / 2),
            ]
        existing_refs = set(existing)
        additions: list[str] = []
        added_refs: list[str] = []
        for x_mm, y_mm in positions:
            reference = _next_reference(existing_refs, "H")
            added_refs.append(reference)
            additions.append(
                _mounting_hole_block(
                    reference,
                    x_mm,
                    y_mm,
                    payload.diameter_mm,
                    payload.clearance_mm,
                )
            )

        _transactional_board_write(
            lambda current: _replace_board_blocks(current, {}, additions),
            allow_open_board=payload.allow_open_board,
        )
        return "\n".join(
            [
                f"Added {len(additions)} mounting hole(s): {', '.join(added_refs)}.",
                _finalize_file_based_board_edit(payload.allow_open_board),
            ]
        )

    @mcp.tool()
    @headless_compatible
    def pcb_add_fiducial_marks(
        count: int = 3,
        diameter_mm: float = 1.0,
        margin_mm: float = 2.0,
        allow_open_board: bool = False,
    ) -> str:
        """Append simple fiducial footprints near the board corners."""
        payload = AddFiducialMarksInput(
            count=count,
            diameter_mm=diameter_mm,
            margin_mm=margin_mm,
            allow_open_board=allow_open_board,
        )
        if refusal := _guard_file_based_board_edit("fiducial insertion", payload.allow_open_board):
            return refusal

        board_file = _get_pcb_file_for_sync()
        board_content = _normalize_board_content(
            board_file.read_text(encoding="utf-8", errors="ignore")
        )
        existing = _parse_board_footprint_blocks(board_content)
        min_x_mm, min_y_mm, max_x_mm, max_y_mm = _board_frame_mm(board_content, existing)
        candidate_positions = [
            (min_x_mm + payload.margin_mm, min_y_mm + payload.margin_mm),
            (max_x_mm - payload.margin_mm, min_y_mm + payload.margin_mm),
            (min_x_mm + payload.margin_mm, max_y_mm - payload.margin_mm),
            (max_x_mm - payload.margin_mm, max_y_mm - payload.margin_mm),
            ((min_x_mm + max_x_mm) / 2, min_y_mm + payload.margin_mm),
            ((min_x_mm + max_x_mm) / 2, max_y_mm - payload.margin_mm),
        ]
        existing_refs = set(existing)
        additions: list[str] = []
        added_refs: list[str] = []
        for x_mm, y_mm in candidate_positions[: payload.count]:
            reference = _next_reference(existing_refs, "FID")
            added_refs.append(reference)
            additions.append(_fiducial_block(reference, x_mm, y_mm, payload.diameter_mm))

        _transactional_board_write(
            lambda current: _replace_board_blocks(current, {}, additions),
            allow_open_board=payload.allow_open_board,
        )
        return "\n".join(
            [
                f"Added {len(additions)} fiducial mark(s): {', '.join(added_refs)}.",
                _finalize_file_based_board_edit(payload.allow_open_board),
            ]
        )

    @mcp.tool()
    @headless_compatible
    def pcb_block_list() -> str:
        """List stored PCB design blocks created from selected footprints."""
        state = _load_pcb_state("pcb_blocks.json", {"blocks": {}})
        blocks = cast(dict[str, dict[str, Any]], state.get("blocks", {}))
        payload = {
            name: {
                "footprint_count": len(cast(list[object], block.get("footprints", []))),
            }
            for name, block in sorted(blocks.items())
        }
        return json.dumps(payload, indent=2)

    @mcp.tool()
    @headless_compatible
    def pcb_block_create_from_selection(name: str, references: list[str]) -> str:
        """Capture a reusable PCB design block from selected footprint references."""
        if not references:
            return "At least one footprint reference is required."

        board_content = _normalize_board_content(
            _get_pcb_file_for_sync().read_text(encoding="utf-8")
        )
        footprints = _parse_board_footprint_blocks(board_content)
        missing = [reference for reference in references if reference not in footprints]
        if missing:
            return f"These references were not found on the board: {', '.join(missing)}"

        selected = [footprints[reference] for reference in references]
        min_x = min(float(item["x_mm"]) for item in selected if item["x_mm"] is not None)
        min_y = min(float(item["y_mm"]) for item in selected if item["y_mm"] is not None)
        state = _load_pcb_state("pcb_blocks.json", {"blocks": {}})
        blocks = cast(dict[str, object], state.setdefault("blocks", {}))
        blocks[name] = {
            "footprints": [
                {
                    "reference": reference,
                    "block": str(footprints[reference]["block"]),
                    "dx_mm": float(footprints[reference]["x_mm"]) - min_x,
                    "dy_mm": float(footprints[reference]["y_mm"]) - min_y,
                    "rotation": int(footprints[reference]["rotation"]),
                }
                for reference in references
            ]
        }
        path = _save_pcb_state("pcb_blocks.json", state)
        return f"PCB block '{name}' saved to {path}."

    @mcp.tool()
    @headless_compatible
    def pcb_block_place(
        block_name: str,
        x_mm: float,
        y_mm: float,
        rotation_deg: int = 0,
    ) -> str:
        """Place a stored PCB design block by cloning its saved footprint blocks."""
        state = _load_pcb_state("pcb_blocks.json", {"blocks": {}})
        blocks = cast(dict[str, dict[str, Any]], state.get("blocks", {}))
        block = blocks.get(block_name)
        if block is None:
            return f"PCB block '{block_name}' was not found."

        board_content = _normalize_board_content(
            _get_pcb_file_for_sync().read_text(encoding="utf-8")
        )
        existing = _parse_board_footprint_blocks(board_content)
        existing_refs = set(existing.keys())
        additions: list[str] = []
        radians = math.radians(rotation_deg)
        for item in cast(list[dict[str, Any]], block.get("footprints", [])):
            original_ref = str(item.get("reference", "U"))
            prefix_match = re.match(r"([A-Za-z#]+)", original_ref)
            prefix = prefix_match.group(1) if prefix_match else "U"
            new_ref = _next_reference(existing_refs, prefix)
            dx_mm = float(item.get("dx_mm", 0.0))
            dy_mm = float(item.get("dy_mm", 0.0))
            rotated_dx = (dx_mm * math.cos(radians)) - (dy_mm * math.sin(radians))
            rotated_dy = (dx_mm * math.sin(radians)) + (dy_mm * math.cos(radians))
            updated_block = _refresh_uuid_fields(str(item.get("block", "")))
            updated_block = _replace_property_value(updated_block, "Reference", new_ref)
            updated_block = _replace_root_at(
                updated_block,
                x_mm=x_mm + rotated_dx,
                y_mm=y_mm + rotated_dy,
                rotation=(int(item.get("rotation", 0)) + rotation_deg) % 360,
            )
            additions.append(updated_block)

        _transactional_board_write(lambda current: _replace_board_blocks(current, {}, additions))
        return (
            f"Placed PCB block '{block_name}' at ({x_mm:.2f}, {y_mm:.2f}) mm "
            f"with {len(additions)} cloned footprint(s)."
        )

    @mcp.tool()
    @requires_kicad_running
    def pcb_add_teardrops(
        net_classes: list[str] | None = None,
        length_ratio: float = 1.4,
        width_ratio: float = 1.2,
        max_count: int = 100,
    ) -> str:
        """Create small copper helper zones at simple pad-to-track junctions."""
        payload = AddTeardropsInput(
            net_classes=net_classes,
            length_ratio=length_ratio,
            width_ratio=width_ratio,
            max_count=max_count,
        )
        if not _board_is_open():
            return (
                "Teardrop generation requires an active PCB opened through KiCad IPC. "
                "Open the board in KiCad and rerun this tool."
            )

        board = get_board()
        # Iterate (pad, ref) pairs together via the shared helper — kipy's
        # ``Pad`` has no ``parent`` back-reference, and we deliberately do
        # NOT use a dict keyed by ``pad.id`` because that's a protobuf
        # ``KIID`` Message and Messages aren't hashable.
        pad_entries = _iter_board_pads_with_refs()
        tracks = cast(list[Track], board.get_tracks())
        zones: list[Zone] = []
        created = 0

        for pad, pad_ref in pad_entries:
            net_name = str(getattr(getattr(pad, "net", None), "name", ""))
            net_class_name = str(
                getattr(getattr(pad, "net", None), "netclass_name", "")
                or getattr(getattr(pad, "net", None), "class_name", "")
                or net_name
            )
            if payload.net_classes and net_class_name not in payload.net_classes:
                continue
            pad_x_nm = _coord_nm(pad.position, "x")
            pad_y_nm = _coord_nm(pad.position, "y")
            size_vector = getattr(pad, "size", Vector2.from_xy_mm(1.0, 1.0))
            pad_radius_nm = max(_coord_nm(size_vector, "x"), _coord_nm(size_vector, "y")) / 2

            for track in tracks:
                track_net_name = str(getattr(getattr(track, "net", None), "name", ""))
                if track_net_name != net_name:
                    continue
                start_dx = _coord_nm(track.start, "x") - pad_x_nm
                start_dy = _coord_nm(track.start, "y") - pad_y_nm
                end_dx = _coord_nm(track.end, "x") - pad_x_nm
                end_dy = _coord_nm(track.end, "y") - pad_y_nm
                start_distance = math.hypot(start_dx, start_dy)
                end_distance = math.hypot(end_dx, end_dy)
                tolerance_nm = max(pad_radius_nm * 1.2, track.width * 2)

                if start_distance > tolerance_nm and end_distance > tolerance_nm:
                    continue

                near_x_nm, near_y_nm, far_x_nm, far_y_nm = (
                    (
                        _coord_nm(track.start, "x"),
                        _coord_nm(track.start, "y"),
                        _coord_nm(track.end, "x"),
                        _coord_nm(track.end, "y"),
                    )
                    if start_distance <= end_distance
                    else (
                        _coord_nm(track.end, "x"),
                        _coord_nm(track.end, "y"),
                        _coord_nm(track.start, "x"),
                        _coord_nm(track.start, "y"),
                    )
                )
                vector_x_nm = far_x_nm - pad_x_nm
                vector_y_nm = far_y_nm - pad_y_nm
                vector_length_nm = math.hypot(vector_x_nm, vector_y_nm)
                if vector_length_nm == 0:
                    continue
                unit_x = vector_x_nm / vector_length_nm
                unit_y = vector_y_nm / vector_length_nm
                perp_x = -unit_y
                perp_y = unit_x
                base_half_nm = max((track.width * payload.width_ratio) / 2, track.width / 2)
                tip_distance_nm = min(
                    pad_radius_nm * payload.length_ratio,
                    vector_length_nm * 0.9,
                )
                base_center_x_nm = pad_x_nm + int(round(unit_x * (pad_radius_nm * 0.6)))
                base_center_y_nm = pad_y_nm + int(round(unit_y * (pad_radius_nm * 0.6)))
                tip_center_x_nm = pad_x_nm + int(round(unit_x * tip_distance_nm))
                tip_center_y_nm = pad_y_nm + int(round(unit_y * tip_distance_nm))
                polygon = _polygon_from_points(
                    [
                        (
                            int(round(base_center_x_nm + (perp_x * pad_radius_nm * 0.7))),
                            int(round(base_center_y_nm + (perp_y * pad_radius_nm * 0.7))),
                        ),
                        (
                            int(round(tip_center_x_nm + (perp_x * base_half_nm))),
                            int(round(tip_center_y_nm + (perp_y * base_half_nm))),
                        ),
                        (
                            int(round(tip_center_x_nm - (perp_x * base_half_nm))),
                            int(round(tip_center_y_nm - (perp_y * base_half_nm))),
                        ),
                        (
                            int(round(base_center_x_nm - (perp_x * pad_radius_nm * 0.7))),
                            int(round(base_center_y_nm - (perp_y * pad_radius_nm * 0.7))),
                        ),
                    ]
                )
                zone = Zone()
                # ``pad_ref`` was paired with ``pad`` by the outer
                # ``_iter_board_pads_with_refs`` walk — no parent traversal.
                zone.name = f"MCP_Teardrop_{pad_ref or 'PAD'}"
                zone.layers = [track.layer]
                zone.net = track.net if hasattr(track.net, "proto") else _find_net(track_net_name)
                zone.outline = polygon
                zones.append(zone)
                created += 1
                if created >= payload.max_count:
                    break
            if created >= payload.max_count:
                break

        if not zones:
            return "No simple pad-to-track teardrop candidates were found on the active board."

        with board_transaction() as current_board:
            current_board.create_items(zones)
            current_board.refill_zones(block=True, max_poll_seconds=60.0)
        return (
            f"Added {len(zones)} teardrop helper zone(s) to the active board. {_PERSISTENCE_HINT}"
        )

    @mcp.tool()
    @headless_compatible
    def pcb_auto_place_force_directed(
        component_positions: list[dict[str, object]],
        nets: list[dict[str, object]],
        board_width_mm: float = 100.0,
        board_height_mm: float = 80.0,
        iterations: int = 300,
        k_spring: float = 0.4,
        k_repel: float = 80.0,
        seed: int = 42,
        grid_mm: float = 0.5,
        max_seconds: float = 10.0,
        keepout_regions: list[tuple[float, float, float, float]] | None = None,
    ) -> str:
        """Run a force-directed spring-embedder placement algorithm on a set of components.

        This tool computes optimised X/Y positions for components based on their net
        connectivity without requiring KiCad to be open. Same seed + same inputs
        yields identical output. Use it to get a placement suggestion, then apply
        the result with pcb_move_footprint for each component.

        Args:
            component_positions: List of component dicts with keys:
                ref (str), x (float, mm), y (float, mm),
                w (float, mm, optional default 2), h (float, mm, optional default 2),
                fixed (bool, optional default false).
            nets: List of net dicts with keys:
                name (str), refs (list[str]), weight (float, optional default 1.0).
            board_width_mm: Soft boundary width in mm (default 100).
            board_height_mm: Soft boundary height in mm (default 80).
            iterations: Number of spring-embedder iterations (default 300).
            k_spring: Spring attraction coefficient (default 0.4).
            k_repel: Coulomb repulsion coefficient (default 80.0).
            seed: Deterministic tie-break seed used for fallback searches.
            grid_mm: Final snap-to-grid spacing in mm (default 0.5).
            max_seconds: Max wall-clock budget before returning best-so-far.
            keepout_regions: Optional rectangular keepouts as
                ``[(x_min, y_min, x_max, y_max), ...]`` in mm.

        Returns:
            JSON string with optimised positions for each component.
        """
        comps = [
            PlacementComponent(
                ref=str(c["ref"]),
                x=float(cast(float | int | str, c.get("x", 10.0))),
                y=float(cast(float | int | str, c.get("y", 10.0))),
                w=float(cast(float | int | str, c.get("w", 2.0))),
                h=float(cast(float | int | str, c.get("h", 2.0))),
                fixed=bool(c.get("fixed", False)),
            )
            for c in component_positions
        ]
        placement_nets = [
            PlacementNet(
                name=str(n["name"]),
                refs=[str(ref) for ref in cast(list[object], n.get("refs", []))],
                weight=float(cast(float | int | str, n.get("weight", 1.0))),
            )
            for n in nets
        ]
        cfg = ForceDirectedConfig(
            iterations=iterations,
            k_spring=k_spring,
            k_repel=k_repel,
            board_w=board_width_mm,
            board_h=board_height_mm,
            seed=seed,
            grid_mm=grid_mm,
            max_seconds=max_seconds,
            keepout_regions=list(keepout_regions or []),
        )
        result = force_directed_placement(comps, placement_nets, cfg)
        output = [
            {"ref": c.ref, "x": round(c.x, 4), "y": round(c.y, 4), "fixed": c.fixed} for c in result
        ]
        return json.dumps(
            {
                "placements": output,
                "iterations": iterations,
                "seed": seed,
                "grid_mm": grid_mm,
                "max_seconds": max_seconds,
            },
            indent=2,
        )

    @mcp.tool()
    @headless_compatible
    def pcb_bga_fanout(
        balls: list[dict[str, object]],
        pitch_mm: float,
        via_drill_mm: float = 0.2,
        via_annular_mm: float = 0.1,
        escape_layer: str = "In1.Cu",
        strategy: str = "dog_ear",
    ) -> str:
        """Generate a BGA fanout via-placement plan (dog-ear or inline strategy).

        Returns per-ball via coordinates and suggested track widths so the agent
        can call pcb_add_via and pcb_add_track to physically fanout the BGA.
        Actual pad coordinates must come from the board footprint (use pcb_get_pads).

        Args:
            balls: List of ball dicts with keys:
                row (str, e.g. "A"), col (int, 1-based), net (str),
                x_mm (float, ball centre X), y_mm (float, ball centre Y).
            pitch_mm: Ball pitch in mm (e.g. 0.5, 0.65, 0.8, 1.0).
            via_drill_mm: Via drill diameter in mm (default 0.2).
            via_annular_mm: Via annular ring width in mm (default 0.1).
            escape_layer: Inner copper layer to fan out to (default "In1.Cu").
            strategy: "dog_ear" (diagonal escape, most common) or
                      "inline" (horizontal escape, for large pitch).

        Returns:
            JSON string with via placement plan for each ball.
        """
        ball_objs = [
            BGABall(
                row=str(b["row"]),
                col=int(cast(int | str, b["col"])),
                net=str(b["net"]),
                x_mm=float(cast(float | int | str, b.get("x_mm", 0.0))),
                y_mm=float(cast(float | int | str, b.get("y_mm", 0.0))),
            )
            for b in balls
        ]
        plan = generate_bga_fanout_plan(
            ball_objs,
            pitch_mm=pitch_mm,
            via_drill_mm=via_drill_mm,
            via_annular_mm=via_annular_mm,
            escape_layer=escape_layer,
            strategy=strategy,
        )
        summary = (
            f"BGA fanout plan: {len(plan)} vias, pitch={pitch_mm}mm, "
            f"strategy={strategy}, escape_layer={escape_layer}, "
            f"via={via_drill_mm}mm drill / {via_annular_mm}mm annular."
        )
        return json.dumps({"summary": summary, "vias": plan}, indent=2)
