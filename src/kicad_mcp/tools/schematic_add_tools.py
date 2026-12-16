"""Schematic tools that read items and add symbols, wires, labels, power, buses and junctions."""

from __future__ import annotations

import re
from typing import Any

from mcp.server.fastmcp import FastMCP

from ..ipc.runtime_gate import (
    build_bus_proto,
    build_bus_wire_entry_proto,
    build_hierarchical_label_proto,
    build_junction_proto,
    build_local_label_proto,
    build_no_connect_proto,
    build_wire_proto,
    route_schematic_create,
    route_schematic_place_symbol,
)
from ..models.schematic import (
    AddBusInput,
    AddBusWireEntryInput,
    AddLabelInput,
    AddNoConnectInput,
    AddWireInput,
)
from ..utils.cache import ttl_cache
from .schematic import (
    _attach_snap_warning,
    _get_schematic_file,
    _snap_connection_point,
    _snap_line,
    _snap_notice,
    _snap_point,
    _snap_wire_coord,
    parse_schematic_file,
)


def register(mcp: FastMCP) -> None:
    """Register the schematic read and add tools."""

    @mcp.tool()
    @ttl_cache(ttl_seconds=5)
    def sch_get_symbols() -> str:
        """List all schematic symbols."""
        data = parse_schematic_file(_get_schematic_file())
        symbols = data["symbols"] + data["power_symbols"]
        if not symbols:
            return "The active schematic contains no symbols."

        lines = [f"Symbols ({len(symbols)} total):"]
        for symbol in data["symbols"]:
            suffix = f" footprint={symbol['footprint']}" if symbol["footprint"] else ""
            lines.append(
                f"- {symbol['reference']} {symbol['value']} {symbol['lib_id']} @ "
                f"({symbol['x']:.2f}, {symbol['y']:.2f}) rot={symbol['rotation']} "
                f"unit={symbol['unit']}{suffix}"
            )
        if data["power_symbols"]:
            lines.append("Power symbols:")
            for symbol in data["power_symbols"]:
                lines.append(
                    f"- {symbol['reference']} {symbol['value']} @ "
                    f"({symbol['x']:.2f}, {symbol['y']:.2f}) unit={symbol['unit']}"
                )
        return "\n".join(lines)

    @mcp.tool()
    def sch_get_wires() -> str:
        """List all wires in the schematic."""
        wires = parse_schematic_file(_get_schematic_file())["wires"]
        if not wires:
            return "The active schematic contains no wires."
        lines = [f"Wires ({len(wires)} total):"]
        for wire in wires:
            identifier = f"{wire['uuid']} " if wire.get("uuid") else ""
            lines.append(
                f"- {identifier}({wire['x1']}, {wire['y1']}) -> ({wire['x2']}, {wire['y2']})"
            )
        return "\n".join(lines)

    @mcp.tool()
    def sch_get_labels() -> str:
        """List all labels in the schematic."""
        labels = parse_schematic_file(_get_schematic_file())["labels"]
        if not labels:
            return "The active schematic contains no labels."
        lines = [f"Labels ({len(labels)} total):"]
        lines.extend(
            f"- {label['name']} @ ({label['x']}, {label['y']}) rot={label['rotation']}"
            for label in labels
        )
        return "\n".join(lines)

    @mcp.tool()
    def sch_get_net_names() -> str:
        """List unique net names derived from labels."""
        labels = parse_schematic_file(_get_schematic_file())["labels"]
        names = sorted({label["name"] for label in labels})
        if not names:
            return "No named nets were found in the schematic."
        return "Named nets:\n" + "\n".join(f"- {name}" for name in names)

    @mcp.tool()
    def sch_add_symbol(
        library: str,
        symbol_name: str,
        x_mm: float,
        y_mm: float,
        reference: str,
        value: str,
        footprint: str = "",
        rotation: int = 0,
        snap_to_grid: bool = True,
        unit: int = 1,
    ) -> str:
        """Place a library symbol via eeschema IPC.

        Uses KiCad's ``PlaceSymbolFromLibrary`` IPC command, which builds
        the symbol the same way the GUI symbol chooser does (pin
        transforms, default field positions, attribute inheritance).
        ``value`` and ``footprint`` are applied afterwards when they
        differ from the library defaults. When the IPC gate is closed the
        tool raises :class:`SchematicIPCRequiredError`.
        """
        target_x, target_y = _snap_point(x_mm, y_mm, snap_to_grid)
        snap_note = _snap_notice((x_mm, y_mm), (target_x, target_y))

        outcome = route_schematic_place_symbol(
            library=library,
            symbol_name=symbol_name,
            x_mm=target_x,
            y_mm=target_y,
            reference=reference,
            value=value,
            footprint=footprint,
            unit=unit if unit and unit > 0 else 1,
            orientation_degrees=rotation,
        )
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_add_wire(
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
        snap_to_grid: bool = True,
    ) -> str:
        """Add a schematic wire over IPC; raises if eeschema IPC is unavailable."""
        payload = AddWireInput(
            x1_mm=x1_mm,
            y1_mm=y1_mm,
            x2_mm=x2_mm,
            y2_mm=y2_mm,
            snap_to_grid=snap_to_grid,
        )
        wire_coords = _snap_line(
            payload.x1_mm,
            payload.y1_mm,
            payload.x2_mm,
            payload.y2_mm,
            payload.snap_to_grid,
        )
        snap_note = _snap_notice(
            (payload.x1_mm, payload.y1_mm, payload.x2_mm, payload.y2_mm),
            wire_coords,
        )
        proto = build_wire_proto(*wire_coords)
        outcome = route_schematic_create([proto])
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_add_label(
        name: str,
        x_mm: float,
        y_mm: float,
        rotation: int = 0,
        snap_to_grid: bool = True,
    ) -> str:
        """Add a schematic label over IPC; raises if eeschema IPC is unavailable.

        Rotation is accepted for API parity but the master ``LocalLabel``
        proto does not yet expose a rotation field — the IPC-placed label
        is always horizontal. If non-zero rotation is required, this
        tool will need a master-proto extension first.
        """
        payload = AddLabelInput(
            name=name,
            x_mm=x_mm,
            y_mm=y_mm,
            rotation=rotation,
            snap_to_grid=snap_to_grid,
        )
        label_x, label_y = _snap_connection_point(payload.x_mm, payload.y_mm, payload.snap_to_grid)
        snap_note = _snap_notice((payload.x_mm, payload.y_mm), (label_x, label_y))
        proto = build_local_label_proto(label_x, label_y, payload.name)
        outcome = route_schematic_create([proto])
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_add_power_symbol(
        name: str,
        x_mm: float,
        y_mm: float,
        rotation: int = 0,
        snap_to_grid: bool = True,
    ) -> str:
        """Place a power symbol (+12V, GND, +3V3, etc.) via eeschema IPC.

        Power symbols in KiCad live in the ``power`` library; this tool
        is a thin wrapper around ``sch_add_symbol`` that dispatches to
        the ``PlaceSymbolFromLibrary`` IPC command.
        """
        target_x, target_y = _snap_connection_point(x_mm, y_mm, snap_to_grid)
        snap_note = _snap_notice((x_mm, y_mm), (target_x, target_y))

        outcome = route_schematic_place_symbol(
            library="power",
            symbol_name=name,
            x_mm=target_x,
            y_mm=target_y,
            value=name,
            unit=1,
            orientation_degrees=rotation,
        )
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_draw(
        symbols: list[dict[str, Any]] | None = None,
        power: list[dict[str, Any]] | None = None,
        wires: list[list[float]] | None = None,
        junctions: list[list[float]] | None = None,
        labels: list[dict[str, Any]] | None = None,
        hier_labels: list[dict[str, Any]] | None = None,
        no_connects: list[list[float]] | None = None,
        power_ref_start: int = 1,
    ) -> str:
        """Draw many schematic items on the active sheet in one call, over IPC.

        The batch form of sch_add_symbol / sch_add_power_symbol / sch_add_wire /
        sch_add_junction / sch_add_label / sch_add_hierarchical_label /
        sch_add_no_connect. Every coordinate is in mm and snaps to the 1.27 mm
        connection grid. Nothing is saved until sch_save().

        Args:
            symbols: ``{"library", "symbol", "ref", "x", "y", "rotation"?, "unit"?}`` each.
                Parts are placed exactly as their library defines them; make parts with
                value and footprint built in using lib_derive_part first.
            power: ``{"name", "x", "y", "rotation"?}`` each, from the ``power`` library
                (GND, +3V3, PWR_FLAG ...). The pin is at the given point.
            wires: ``[x1, y1, x2, y2]`` each.
            junctions: ``[x, y]`` each; needed where a wire end meets the middle of another.
            labels: ``{"name", "x", "y"}`` each (local net labels).
            hier_labels: ``{"name", "x", "y"}`` each (connections to the parent sheet).
            no_connects: ``[x, y]`` each.
            power_ref_start: First number for the power symbols' ``#PWR`` references;
                give each sheet its own range.

        Returns:
            Counts of what was placed, and the first error if a symbol could not be placed.
        """

        def point(x: Any, y: Any) -> tuple[float, float]:  # noqa: ANN401
            return _snap_wire_coord(float(x)), _snap_wire_coord(float(y))

        def numbers(value: Any, count: int) -> list[Any]:  # noqa: ANN401
            if not isinstance(value, (list, tuple)) or len(value) != count:
                raise ValueError(f"needs {count} numbers, got {value!r}")
            return list(value)

        def rotation(entry: dict[str, Any]) -> int:
            angle = int(entry.get("rotation", 0))
            if angle not in (0, 90, 180, 270):
                raise ValueError(f"rotation must be 0, 90, 180 or 270, got {angle}")
            return angle

        # Check and build the whole batch before anything is sent, so a bad entry
        # anywhere leaves the sheet untouched.
        symbol_jobs: list[dict[str, Any]] = []
        power_jobs: list[dict[str, Any]] = []
        protos: list[Any] = []
        where = ""
        try:
            for index, entry in enumerate(symbols or []):
                where = f"symbols[{index}]"
                x, y = point(entry["x"], entry["y"])
                unit = int(entry.get("unit", 1))
                if unit < 1:
                    raise ValueError(f"unit must be 1 or more, got {unit}")
                symbol_jobs.append(
                    {
                        "library": str(entry["library"]),
                        "symbol_name": str(entry["symbol"]),
                        "x_mm": x,
                        "y_mm": y,
                        "reference": str(entry.get("ref", "")),
                        "unit": unit,
                        "orientation_degrees": rotation(entry),
                    }
                )
            for index, entry in enumerate(power or []):
                where = f"power[{index}]"
                x, y = point(entry["x"], entry["y"])
                name = str(entry["name"])
                prefix = "#FLG" if name == "PWR_FLAG" else "#PWR"
                power_jobs.append(
                    {
                        "library": "power",
                        "symbol_name": name,
                        "x_mm": x,
                        "y_mm": y,
                        "reference": f"{prefix}{power_ref_start + index:03d}",
                        "unit": 1,
                        "orientation_degrees": rotation(entry),
                    }
                )
            for index, wire in enumerate(wires or []):
                where = f"wires[{index}]"
                x1, y1, x2, y2 = numbers(wire, 4)
                protos.append(build_wire_proto(*point(x1, y1), *point(x2, y2)))
            for index, junction in enumerate(junctions or []):
                where = f"junctions[{index}]"
                protos.append(build_junction_proto(*point(*numbers(junction, 2))))
            for index, entry in enumerate(labels or []):
                where = f"labels[{index}]"
                protos.append(
                    build_local_label_proto(*point(entry["x"], entry["y"]), str(entry["name"]))
                )
            for index, entry in enumerate(hier_labels or []):
                where = f"hier_labels[{index}]"
                protos.append(
                    build_hierarchical_label_proto(
                        *point(entry["x"], entry["y"]), str(entry["name"])
                    )
                )
            for index, marker in enumerate(no_connects or []):
                where = f"no_connects[{index}]"
                protos.append(build_no_connect_proto(*point(*numbers(marker, 2))))
        except KeyError as exc:
            return f"Nothing was drawn: {where} is missing {exc}."
        except (TypeError, ValueError) as exc:
            return f"Nothing was drawn: {where}: {exc}."

        from kicad_mcp.ipc._master_client import ApiError
        from kicad_mcp.ipc.runtime_gate import (
            SchematicIPCRequiredError,
            SymbolPlacedButNotUpdatedError,
            SymbolPlacementUnconfirmedError,
        )
        from kicad_mcp.ipc.schematic import SchematicCreateIncompleteError

        placed: list[str] = []  # "REF (KIID)" of each symbol placed so far
        retry = (
            "Do not run the whole batch again: send only what was not drawn, after "
            "checking the sheet."
        )
        not_drawn = "No wires, junctions, labels or no-connects were drawn."

        def stopped(what: str, exc: Exception, others: str, *, changed: bool = False) -> str:
            done = ", ".join(placed) if placed else "no symbols"
            again = f" {retry}" if placed or changed else ""
            return f"Stopped: could not {what}: {exc}\nAlready placed: {done}. {others}{again}"

        for job in [*symbol_jobs, *power_jobs]:
            label = job["reference"] or "?"
            what = (
                f"place power symbol {job['symbol_name']}"
                if job["library"] == "power"
                else f"place {job['library']}:{job['symbol_name']} as {label}"
            )
            try:
                outcome = route_schematic_place_symbol(**job)
            except SymbolPlacedButNotUpdatedError as exc:
                placed.append(f"{exc.reference} ({exc.placed_id})")
                return stopped(what, exc, not_drawn)
            except SymbolPlacementUnconfirmedError as exc:
                return stopped(
                    what,
                    exc,
                    f"{label} may or may not have been placed; check the sheet for it. "
                    + not_drawn,
                    changed=True,
                )
            except (SchematicIPCRequiredError, ApiError, ValueError) as exc:
                # KiCad refused it, or it was never sent.
                return stopped(what, exc, not_drawn)
            except Exception as exc:  # noqa: BLE001 - no answer: it may have been placed
                return stopped(
                    what,
                    exc,
                    f"{label} may or may not have been placed; check the sheet for it. "
                    + not_drawn,
                    changed=True,
                )
            kiid = re.search(r"KIID=([^\s.]+)", outcome)
            placed.append(f"{label} ({kiid.group(1) if kiid else 'id unknown'})")

        warning = ""
        if protos:
            what = "draw the wires, junctions, labels and no-connects"
            try:
                outcome = route_schematic_create(protos)
            except SchematicCreateIncompleteError as exc:
                # KiCad keeps the items it accepted even when it refuses others, and
                # an item it gave no result for may or may not be on the sheet.
                ids = ", ".join(i or "id unknown" for i in exc.created_ids) or "none"
                summary = (
                    f"Of {exc.requested} wire/junction/label/no-connect item(s), KiCad "
                    f"confirmed {len(exc.created_ids)} (ids: {ids}), refused "
                    f"{len(exc.failures)}"
                )
                if exc.unanswered:
                    summary += (
                        f", and gave no answer for {exc.unanswered}; check the sheet before "
                        "sending them again"
                    )
                summary += "."
                if exc.failures:
                    summary += f" Refused: {'; '.join(exc.failures)}."
                return stopped(
                    what,
                    exc,
                    summary,
                    changed=bool(exc.created_ids) or bool(exc.unanswered),
                )
            except SchematicIPCRequiredError as exc:
                return stopped(what, exc, not_drawn)
            except Exception as exc:  # noqa: BLE001 - no clear answer: outcome unknown
                return stopped(
                    what,
                    exc,
                    "The wires, junctions, labels and no-connects may or may not have been "
                    "drawn; check the sheet before sending them again.",
                    changed=True,
                )
            if "verification failed" in str(outcome):
                warning = f"\nWarning: {outcome}"

        from kicad_mcp.ipc.runtime_gate import _open_schematic_for_ipc

        try:
            target = _open_schematic_for_ipc().document.sheet_path.path_human_readable or "?"
        except Exception as exc:  # noqa: BLE001 - the drawing itself succeeded
            target = f"unknown ({exc})"
        return (
            f"Drew {len(symbol_jobs)} symbol(s), {len(power_jobs)} power symbol(s), "
            f"{len(wires or [])} wire(s), {len(junctions or [])} junction(s), "
            f"{len(labels or [])} label(s), {len(hier_labels or [])} hierarchical label(s), "
            f"{len(no_connects or [])} no-connect(s) on sheet {target}, over IPC. "
            f"Call sch_save() to keep them.{warning}"
        )

    @mcp.tool()
    def sch_add_sheet_pins(sheet: str, pins: list[dict[str, Any]]) -> str:
        """Add pins to a sub-sheet's block on the root sheet, over IPC.

        A sheet pin joins the hierarchical label of the same name inside the sub-sheet
        to whatever is wired to the pin on the root sheet. Returns each pin's position
        so wires or labels can be attached with sch_draw (set the active sheet to the
        root first). Pins that already exist are kept and their positions returned.

        Args:
            sheet: Sub-sheet name as in sch_list_sheets(), e.g. "Power 3V3".
            pins: ``{"name", "side"?, "shape"?, "offset_mm"?}`` each. ``name`` must match
                the hierarchical label in the sub-sheet exactly. ``side`` is "left"
                (default) or "right". ``shape`` is "input", "output", "bidirectional" or
                "passive" (default). ``offset_mm`` is the distance below the block's top
                edge; left out, pins are spaced 2.54 mm apart down the chosen side.

        The block is made taller when a side has more pins than fit; blocks drawn below
        it are not moved, so leave room when placing sheets.
        """
        from kicad_mcp.ipc.runtime_gate import (
            SchematicIPCRequiredError,
            route_schematic_add_sheet_pins,
        )

        try:
            results = route_schematic_add_sheet_pins(sheet, pins)
        except SchematicIPCRequiredError as exc:
            return f"sch_add_sheet_pins requires live IPC: {exc}"
        except (ValueError, KeyError) as exc:
            return f"Sheet pins not added: {exc}"
        lines = [f"Sheet '{sheet}' pins (call sch_save() to keep new ones):"]
        for name, x_mm, y_mm, added in results:
            state = "added" if added else "already there"
            lines.append(f"- {name} at ({x_mm:.2f}, {y_mm:.2f}) mm, {state}")
        return "\n".join(lines)

    @mcp.tool()
    def sch_add_bus(
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
        snap_to_grid: bool = True,
    ) -> str:
        """Add a schematic bus over IPC; raises if eeschema IPC is unavailable."""
        payload = AddBusInput(
            x1_mm=x1_mm,
            y1_mm=y1_mm,
            x2_mm=x2_mm,
            y2_mm=y2_mm,
            snap_to_grid=snap_to_grid,
        )
        bus_coords = _snap_line(
            payload.x1_mm,
            payload.y1_mm,
            payload.x2_mm,
            payload.y2_mm,
            payload.snap_to_grid,
        )
        snap_note = _snap_notice(
            (payload.x1_mm, payload.y1_mm, payload.x2_mm, payload.y2_mm),
            bus_coords,
        )
        proto = build_bus_proto(*bus_coords)
        outcome = route_schematic_create([proto])
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_add_bus_wire_entry(
        x_mm: float,
        y_mm: float,
        direction: str = "up_right",
        snap_to_grid: bool = True,
    ) -> str:
        """Add a bus wire entry marker over IPC; raises if eeschema IPC is unavailable."""
        payload = AddBusWireEntryInput(
            x_mm=x_mm,
            y_mm=y_mm,
            direction=direction,
            snap_to_grid=snap_to_grid,
        )
        entry_x, entry_y = _snap_point(payload.x_mm, payload.y_mm, payload.snap_to_grid)
        snap_note = _snap_notice((payload.x_mm, payload.y_mm), (entry_x, entry_y))
        proto = build_bus_wire_entry_proto(entry_x, entry_y, payload.direction)
        outcome = route_schematic_create([proto])
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_add_no_connect(x_mm: float, y_mm: float, snap_to_grid: bool = True) -> str:
        """Add a no-connect marker over IPC; raises if eeschema IPC is unavailable."""
        payload = AddNoConnectInput(x_mm=x_mm, y_mm=y_mm, snap_to_grid=snap_to_grid)
        marker_x, marker_y = _snap_connection_point(
            payload.x_mm, payload.y_mm, payload.snap_to_grid
        )
        snap_note = _snap_notice((payload.x_mm, payload.y_mm), (marker_x, marker_y))
        proto = build_no_connect_proto(marker_x, marker_y)
        outcome = route_schematic_create([proto])
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_add_junction(x_mm: float, y_mm: float, snap_to_grid: bool = True) -> str:
        """Add a junction (the green dot) at a wire T-intersection via IPC.

        Use when a power symbol pin or a wire endpoint sits at a midpoint
        of another wire — KiCad doesn't auto-junction in that case and
        ERC flags "wire not connected to anything" or "pin not connected".

        Junctions snap to the **1.27mm fine grid** (same as wire endpoints
        and passive pins) — NOT the 2.54mm symbol grid — so a junction at
        a passive's pin coord (e.g. 57.15mm) lands cleanly instead of
        being shifted off the wire.
        """
        if snap_to_grid:
            jx, jy = _snap_wire_coord(x_mm), _snap_wire_coord(y_mm)
        else:
            jx, jy = x_mm, y_mm
        snap_note = _snap_notice((x_mm, y_mm), (jx, jy))
        proto = build_junction_proto(jx, jy)
        outcome = route_schematic_create([proto])
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)
