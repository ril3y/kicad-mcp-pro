"""Schematic circuit tools: net compilation, build circuit, pin positions, power flags, annotate."""

from __future__ import annotations

import re
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..models.schematic import (
    AnnotateInput,
)
from . import _schematic_hardening as hardening
from .schematic import (
    _attach_snap_warning,
    _format_available_units,
    _get_schematic_file,
    _hardening_error_response,
    _hardening_tool_context,
    _prepare_build_circuit_inputs,
    _reload_schematic,
    _render_net_compilation_report,
    _snap_line,
    _snap_point,
    get_pin_positions,
    get_symbol_available_units,
    label_block,
    load_lib_symbol,
    new_uuid,
    parse_schematic_file,
    place_symbol_block,
    transactional_write,
    wire_block,
)

logger = structlog.get_logger(__name__)


def register(mcp: FastMCP) -> None:
    """Register the schematic circuit tools."""

    @mcp.tool()
    def sch_analyze_net_compilation(
        symbols: list[dict[str, Any]] | None = None,
        wires: list[dict[str, Any]] | None = None,
        labels: list[dict[str, Any]] | None = None,
        power_symbols: list[dict[str, Any]] | None = None,
        nets: list[dict[str, Any]] | None = None,
        snap_to_grid: bool = True,
        auto_layout: bool = False,
    ) -> str:
        """Preview how netlist-aware schematic compilation will resolve endpoints and wires."""
        (
            validated_symbols,
            validated_powers,
            validated_labels,
            validated_wires,
            raw_nets,
            generated_wires,
            unresolved_nets,
            resolution_stats,
        ) = _prepare_build_circuit_inputs(
            symbols=symbols,
            wires=wires,
            labels=labels,
            power_symbols=power_symbols,
            nets=nets,
            snap_to_grid=snap_to_grid,
            auto_layout=auto_layout,
        )
        return _render_net_compilation_report(
            symbols=validated_symbols,
            powers=validated_powers,
            labels=validated_labels,
            explicit_wires=len(validated_wires) - len(generated_wires),
            nets=raw_nets,
            generated_wires=generated_wires,
            unresolved_nets=unresolved_nets,
            resolution_stats=resolution_stats,
            auto_layout=auto_layout,
        )

    @mcp.tool()
    def sch_build_circuit(
        symbols: list[dict[str, Any]] | None = None,
        wires: list[dict[str, Any]] | None = None,
        labels: list[dict[str, Any]] | None = None,
        power_symbols: list[dict[str, Any]] | None = None,
        nets: list[dict[str, Any]] | None = None,
        snap_to_grid: bool = True,
        auto_layout: bool = False,
    ) -> str:
        """Build (overwrite) the active schematic from structured symbol, wire, and label inputs.

        IMPORTANT: This tool **replaces** the entire schematic content.  Any symbols
        already placed in the schematic will be lost.  To add symbols to an existing
        schematic without erasing it use ``sch_add_symbol`` / ``sch_add_wire`` /
        ``sch_add_label`` instead.

        Coordinates are snapped to the 2.54 mm grid by default.  When no coordinates
        are provided for a symbol, set ``auto_layout=True`` so the placement engine
        assigns non-overlapping positions automatically.  If nets are also provided
        the layout is connection-aware and generates Manhattan wire segments from
        symbol pins.  Nets that cannot resolve to at least two routable endpoints
        raise a clear error instead of silently producing a disconnected schematic.

        Recommended workflow:
          1. Call ``sch_find_free_placement(count=N)`` to obtain safe coordinates.
          2. Pass those coordinates in the ``symbols`` list.
          3. OR set ``auto_layout=True`` and omit coordinates entirely.
        """
        (
            validated_symbols,
            validated_powers,
            validated_labels,
            validated_wires,
            raw_nets,
            generated_wires,
            unresolved_nets,
            resolution_stats,
        ) = _prepare_build_circuit_inputs(
            symbols=symbols,
            wires=wires,
            labels=labels,
            power_symbols=power_symbols,
            nets=nets,
            snap_to_grid=snap_to_grid,
            auto_layout=auto_layout,
        )
        if unresolved_nets:
            logger.warning(
                "schematic_netlist_routing_incomplete",
                generated_wire_count=len(generated_wires),
                unresolved_net_count=len(unresolved_nets),
                unresolved_nets=unresolved_nets[:10],
            )
        if raw_nets and not generated_wires and not validated_wires:
            examples = "; ".join(
                (
                    f"{item['name']} "
                    f"(resolved {item['resolved_count']}/{item['endpoint_count']}, "
                    f"missing: {', '.join(item['unresolved_endpoints']) or 'all'})"
                )
                for item in unresolved_nets[:5]
            )
            raise ValueError(
                "Netlist-aware auto-layout could not generate any wire segments. "
                "The provided nets did not resolve to at least two routable endpoints. "
                "Use `sch_analyze_net_compilation()` to inspect unresolved nets, or "
                "provide explicit reference+pin endpoints / explicit wires. "
                f"Examples: {examples or 'no endpoints were routable'}. "
                f"Alias matches: {resolution_stats['pin_alias_resolutions']}."
            )

        root_uuid = new_uuid()
        cfg = get_config()
        project_name = cfg.project_file.stem if cfg.project_file is not None else "KiCadMCP"
        lib_defs_added: set[str] = set()
        lib_symbols_content: list[str] = []
        elements: list[str] = []

        # Load lib_symbols for regular symbols
        for sym in validated_symbols:
            key = f"{sym.library}:{sym.symbol_name}"
            if key not in lib_defs_added:
                lib_def = load_lib_symbol(sym.library, sym.symbol_name)
                if lib_def is not None:
                    lib_symbols_content.append(lib_def)
                lib_defs_added.add(key)

        # Load lib_symbols for power symbols
        for pwr in validated_powers:
            key = f"power:{pwr.name}"
            if key not in lib_defs_added:
                lib_def = load_lib_symbol("power", pwr.name)
                if lib_def is not None:
                    lib_symbols_content.append(lib_def)
                lib_defs_added.add(key)

        for sym in validated_symbols:
            symbol_x, symbol_y = _snap_point(
                sym.x_mm,
                sym.y_mm,
                snap_to_grid and sym.snap_to_grid,
            )
            elements.append(
                place_symbol_block(
                    lib_id=f"{sym.library}:{sym.symbol_name}",
                    x=symbol_x,
                    y=symbol_y,
                    reference=sym.reference,
                    value=sym.value,
                    footprint=sym.footprint,
                    rotation=sym.rotation,
                    unit=sym.unit,
                    project_name=project_name,
                    root_uuid=root_uuid,
                )
            )

        for index, pwr in enumerate(validated_powers, start=1):
            power_x, power_y = _snap_point(
                pwr.x_mm,
                pwr.y_mm,
                snap_to_grid and pwr.snap_to_grid,
            )
            elements.append(
                place_symbol_block(
                    lib_id=f"power:{pwr.name}",
                    x=power_x,
                    y=power_y,
                    reference=f"#PWR{index:03d}",
                    value=pwr.name,
                    rotation=pwr.rotation,
                    project_name=project_name,
                    root_uuid=root_uuid,
                )
            )

        for wire in validated_wires:
            elements.append(
                wire_block(
                    *_snap_line(
                        wire.x1_mm,
                        wire.y1_mm,
                        wire.x2_mm,
                        wire.y2_mm,
                        snap_to_grid and wire.snap_to_grid,
                    )
                )
            )

        for lbl in validated_labels:
            label_x, label_y = _snap_point(
                lbl.x_mm,
                lbl.y_mm,
                snap_to_grid and lbl.snap_to_grid,
            )
            elements.append(label_block(lbl.name, label_x, label_y, lbl.rotation))

        lib_section = "\t(lib_symbols\n"
        for lib_symbol in lib_symbols_content:
            lib_section += "\n".join("\t" + line for line in lib_symbol.splitlines()) + "\n"
        lib_section += "\t)"
        content = (
            "(kicad_sch\n"
            "\t(version 20250316)\n"
            '\t(generator "kicad-mcp-pro")\n'
            f'\t(uuid "{root_uuid}")\n'
            '\t(paper "A4")\n'
            f"{lib_section}\n"
            + "\n".join(elements)
            + (
                "\n\t(sheet_instances\n"
                '\t\t(path "/"\n'
                '\t\t\t(page "1")\n'
                "\t\t)\n"
                "\t)\n"
                "\t(embedded_fonts no)\n"
                ")\n"
            )
        )
        # Route through `transactional_write` so the lock-check, backup,
        # and post-write parse validation run alongside the overwrite.
        # `_normalize_schematic_wire_connectivity` and
        # `_validate_schematic_text` are invoked again inside
        # `_transactional_write_to_schematic` — that's intentional and
        # idempotent.
        new_content = content
        try:
            with _hardening_tool_context("sch_build_circuit"):
                transactional_write(lambda _current: new_content)
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)
        result = _reload_schematic()
        if auto_layout and raw_nets:
            combined = (
                f"{result}\nApplied netlist-aware auto-layout and generated "
                f"{len(generated_wires)} wire segment(s)."
            )
        elif auto_layout:
            combined = f"{result}\nApplied basic auto-layout to schematic symbols."
        else:
            combined = result
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_get_pin_positions(
        library: str,
        symbol_name: str,
        x_mm: float,
        y_mm: float,
        rotation: int = 0,
        unit: int = 1,
    ) -> str:
        """Calculate absolute pin positions for a given symbol placement."""
        available_units = get_symbol_available_units(library, symbol_name)
        if available_units and unit not in available_units:
            return (
                f"{library}:{symbol_name} does not support unit {unit}. "
                f"Available units: {_format_available_units(available_units)}."
            )

        positions = get_pin_positions(library, symbol_name, x_mm, y_mm, rotation, unit)
        if not positions:
            return f"Could not calculate pin positions for {library}:{symbol_name}."
        lines = [f"{library}:{symbol_name} @ ({x_mm}, {y_mm}) rot={rotation} unit={unit}:"]
        for pin, coords in sorted(positions.items()):
            lines.append(f"- Pin {pin}: ({coords[0]:.4f}, {coords[1]:.4f}) mm")
        return "\n".join(lines)

    @mcp.tool()
    def sch_check_power_flags() -> str:
        """Check whether common power nets appear to be flagged."""
        data = parse_schematic_file(_get_schematic_file())
        named_power = {
            label["name"]
            for label in data["labels"]
            if label["name"].upper() in {"GND", "VCC", "+3V3", "+5V", "+12V"}
        }
        power_symbols = {symbol["value"].upper() for symbol in data["power_symbols"]}
        missing = sorted(name for name in named_power if name.upper() not in power_symbols)
        if not missing:
            return "No obvious missing power flags were detected."
        return "Potential missing power flags:\n" + "\n".join(f"- {name}" for name in missing)

    @mcp.tool()
    def sch_annotate(start_number: int = 1, order: str = "alpha") -> str:
        """Renumber schematic references sequentially."""
        payload = AnnotateInput(start_number=start_number, order=order)
        data = parse_schematic_file(_get_schematic_file())
        symbols = list(data["symbols"])
        if payload.order == "sheet":
            symbols.sort(key=lambda item: (item["y"], item["x"]))
        else:
            symbols.sort(key=lambda item: item["reference"])

        counters: dict[str, int] = {}
        updates: list[tuple[str, str]] = []
        for symbol in symbols:
            prefix_match = re.match(r"([A-Za-z#]+)", symbol["reference"])
            prefix = prefix_match.group(1) if prefix_match else "U"
            counters.setdefault(prefix, payload.start_number)
            new_reference = f"{prefix}{counters[prefix]}"
            counters[prefix] += 1
            updates.append((symbol["reference"], new_reference))

        def mutator(current: str) -> str:
            updated = current
            for old_reference, new_reference in updates:
                updated = updated.replace(
                    f'(property "Reference" "{old_reference}"',
                    f'(property "Reference" "{new_reference}"',
                    1,
                )
            return updated

        try:
            with _hardening_tool_context("sch_annotate"):
                transactional_write(mutator)
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)
        return f"Annotated {len(updates)} symbol(s).\n{_reload_schematic()}"

    @mcp.tool()
    def sch_reload() -> str:
        """Ask KiCad to reload the active schematic."""
        return _reload_schematic()
