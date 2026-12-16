"""Schematic tools for wiring and nets: route between pins, junctions, connectivity, trace net."""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from ..models.schematic import (
    RouteWireBetweenPinsInput,
    TraceNetInput,
)
from . import _schematic_hardening as hardening
from .metadata import headless_compatible
from .schematic import (
    _append_before_sheet_instances,
    _attach_snap_warning,
    _build_connectivity_groups,
    _get_schematic_file,
    _get_symbol_bboxes,
    _hardening_error_response,
    _hardening_tool_context,
    _iter_child_sheet_paths,
    _reload_schematic,
    _route_avoiding_obstacles,
    _split_lib_id,
    get_pin_positions,
    parse_schematic_file,
    transactional_write,
    wire_block,
)


def register(mcp: FastMCP) -> None:
    """Register the schematic routing tools."""

    @mcp.tool()
    def sch_route_wire_between_pins(
        ref1: str,
        pin1: str,
        ref2: str,
        pin2: str,
        snap_to_grid: bool = True,
    ) -> str:
        """Route deterministic Manhattan wire segments between two placed symbol pins."""
        payload = RouteWireBetweenPinsInput(
            ref1=ref1,
            pin1=pin1,
            ref2=ref2,
            pin2=pin2,
            snap_to_grid=snap_to_grid,
        )
        data = parse_schematic_file(_get_schematic_file())
        symbols = {symbol["reference"]: symbol for symbol in data["symbols"]}
        first = symbols.get(payload.ref1)
        second = symbols.get(payload.ref2)
        if first is None:
            return f"Reference '{payload.ref1}' was not found in the schematic."
        if second is None:
            return f"Reference '{payload.ref2}' was not found in the schematic."

        first_library, first_symbol = _split_lib_id(str(first["lib_id"]))
        second_library, second_symbol = _split_lib_id(str(second["lib_id"]))
        first_pins = get_pin_positions(
            first_library,
            first_symbol,
            float(first["x"]),
            float(first["y"]),
            int(first["rotation"]),
            int(first["unit"]),
        )
        second_pins = get_pin_positions(
            second_library,
            second_symbol,
            float(second["x"]),
            float(second["y"]),
            int(second["rotation"]),
            int(second["unit"]),
        )
        start = first_pins.get(payload.pin1)
        end = second_pins.get(payload.pin2)
        if start is None:
            return f"Pin {payload.pin1} was not found on {payload.ref1}."
        if end is None:
            return f"Pin {payload.pin2} was not found on {payload.ref2}."

        content = _get_schematic_file().read_text(encoding="utf-8", errors="ignore")
        obstacles = _get_symbol_bboxes(content)
        segments, routing_warning = _route_avoiding_obstacles(
            start,
            end,
            obstacles,
            payload.snap_to_grid,
        )
        if not segments:
            return (
                f"{payload.ref1}:{payload.pin1} and {payload.ref2}:{payload.pin2} already overlap."
            )

        def mutator(current: str) -> str:
            updated = current
            for segment in segments:
                updated = _append_before_sheet_instances(updated, wire_block(*segment))
            return updated

        try:
            with _hardening_tool_context("sch_route_wire_between_pins"):
                transactional_write(mutator)
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)
        result = _reload_schematic()
        combined = (
            f"{result}\nRouted {len(segments)} wire segment(s) between "
            f"{payload.ref1}:{payload.pin1} and {payload.ref2}:{payload.pin2}."
            + (f"\n{routing_warning}" if routing_warning else "")
        )
        return _attach_snap_warning(combined, payload.snap_to_grid)

    @mcp.tool()
    @headless_compatible
    def sch_add_missing_junctions() -> str:
        """Insert missing schematic junctions over IPC. Currently unimplemented.

        Detection (scanning for T-intersections) lives in
        ``run_auto_add_missing_junctions`` and operates on file-text. To
        do this over IPC we would either (a) re-implement detection on
        ``GetItems`` results, or (b) keep file-side detection and
        dispatch the discovered set as a batch ``route_schematic_create``.
        The file-edit path that previously also wrote junctions was
        removed (2026-05-22) so MCP cannot silently rewrite the .kicad_sch.
        """
        raise NotImplementedError(
            "sch_add_missing_junctions over IPC is not yet implemented. "
            "The file-edit fallback was removed by design (2026-05-22)."
        )

    @mcp.tool()
    def sch_get_connectivity_graph() -> str:
        """Summarize the active schematic as a textual net connectivity graph."""
        groups = _build_connectivity_groups(_get_schematic_file())
        if not groups:
            return "The active schematic has no connectivity to summarize."

        lines = [f"Connectivity groups ({len(groups)} total):"]
        for index, group in enumerate(groups, start=1):
            names = ", ".join(group["names"]) if group["names"] else "~unnamed"
            pins = (
                ", ".join(f"{item['reference']}:{item['pin']}" for item in group["pins"]) or "none"
            )
            lines.append(f"- Group {index}: {names} | pins={pins} | points={len(group['points'])}")
        return "\n".join(lines)

    @mcp.tool()
    def sch_trace_net(net_name: str) -> str:
        """Trace a named net through the active schematic and matching child sheets."""
        payload = TraceNetInput(net_name=net_name)
        target = payload.net_name
        local_matches = [
            group
            for group in _build_connectivity_groups(_get_schematic_file())
            if target in group["names"]
        ]

        child_matches: list[str] = []
        for display_name, child_path in _iter_child_sheet_paths(_get_schematic_file()):
            if not child_path.exists():
                continue
            child_data = parse_schematic_file(child_path)
            matched_labels = [
                label for label in child_data["labels"] if str(label["name"]) == target
            ]
            matched_power = [
                symbol for symbol in child_data["power_symbols"] if str(symbol["value"]) == target
            ]
            if matched_labels or matched_power:
                child_matches.append(
                    f"- {display_name}: labels={len(matched_labels)} "
                    f"power_symbols={len(matched_power)}"
                )

        if not local_matches and not child_matches:
            return f"Net '{target}' was not found in the active schematic or child sheets."

        lines = [f"Trace for net '{target}':"]
        if local_matches:
            for index, group in enumerate(local_matches, start=1):
                pins = (
                    ", ".join(f"{item['reference']}:{item['pin']}" for item in group["pins"])
                    or "none"
                )
                lines.append(
                    f"- Top level match {index}: pins={pins} points={len(group['points'])}"
                )
        if child_matches:
            lines.append("Child sheet matches:")
            lines.extend(child_matches)
        return "\n".join(lines)
