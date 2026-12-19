"""Schematic edit tools: pins and gates, properties, moves, fields, deletes, save, clear."""

from __future__ import annotations

import json
from typing import Any, cast

from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..models.schematic import (
    DeleteSymbolInput,
    DeleteWireInput,
    MoveSymbolInput,
    UpdatePropertiesInput,
)
from ..utils.sexpr import (
    _extract_block,
)
from . import _schematic_hardening as hardening
from .metadata import headless_compatible
from .schematic import (
    _attach_snap_warning,
    _available_units_from_blocks,
    _coord_pair_key,
    _extract_wires,
    _find_placed_symbol_block,
    _find_placed_symbol_blocks,
    _fmt_mm,
    _get_schematic_file,
    _hardening_error_response,
    _hardening_tool_context,
    _load_schematic_state,
    _load_symbol_blocks,
    _parse_symbol_block,
    _parse_wire_block,
    _reload_schematic,
    _save_schematic_state,
    _shift_symbol_block,
    _snap_notice,
    _snap_point,
    _split_lib_id,
    _symbol_by_reference,
    _symbol_connection_points,
    _wire_id_matches,
    _wire_signature,
    get_pin_alias_positions,
    transactional_write,
    update_symbol_property,
)


def _ipc_outcome_text(verb: str, done: dict[str, Any], sheet: str, hint: str) -> str:
    """Describe a live edit: what KiCad confirmed, refused and left unanswered."""
    confirmed = done.get("deleted", done.get("updated", []))
    lines = []
    if confirmed:
        lines.append(f"{verb} {', '.join(confirmed)} on sheet {sheet} via IPC. {hint}")
    if done.get("request") not in (None, "", "IRS_OK"):
        lines.append(f"KiCad answered {done['request']} for the request; check the sheet.")
    if done["refused"]:
        lines.append("KiCad refused: " + "; ".join(done["refused"]))
    if done["unconfirmed"]:
        lines.append(
            "Not confirmed either way (check the sheet): " + ", ".join(done["unconfirmed"])
        )
    return "\n".join(lines)


def _file_fallback_refusal(sheet: str, ipc_reason: str) -> str | None:
    """Why the schematic file must not be edited instead of the live one, if it must not.

    The file holds the root sheet only, and editing it is safe only when no KiCad has
    the schematic open: a reachable KiCad that merely failed the live-edit checks
    (an older version, a failed probe) still has it open and would undo the change.
    """
    from kicad_mcp.ipc import sch_gate

    if sheet != "/":
        return (
            f"KiCad is not reachable ({ipc_reason}), and the schematic file can only be "
            f"edited on the root sheet, not {sheet}."
        )
    if sch_gate.schematic_may_be_open():
        return (
            f"KiCad has the schematic open, but it cannot be edited live ({ipc_reason}). "
            "Editing the file now would be undone by KiCad's next save."
        )
    return None


def register(mcp: FastMCP) -> None:
    """Register the schematic edit tools."""

    @mcp.tool()
    @headless_compatible
    def sch_set_hop_over(enabled: bool = True) -> str:
        """Toggle KiCad 10 hop-over display in the active project settings."""
        cfg = get_config()
        if cfg.project_file is None or not cfg.project_file.exists():
            raise ValueError(
                "No project file is configured. Call kicad_set_project() before changing "
                "schematic display settings."
            )
        try:
            project_payload = json.loads(cfg.project_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Project file '{cfg.project_file}' does not contain valid JSON."
            ) from exc
        if not isinstance(project_payload, dict):
            raise ValueError("The active project file must contain a JSON object.")

        schematic_settings = cast(
            dict[str, object],
            project_payload.setdefault("schematic", {}),
        )
        schematic_settings["hop_over_display"] = bool(enabled)
        cfg.project_file.write_text(json.dumps(project_payload, indent=2), encoding="utf-8")
        return (
            f"Hop-over display set to {'enabled' if enabled else 'disabled'} in {cfg.project_file}."
        )

    @mcp.tool()
    @headless_compatible
    def sch_list_swappable_pins(component_ref: str) -> str:
        """List candidate pins and units that can participate in a swap workflow."""
        symbol = _symbol_by_reference(component_ref)
        library, symbol_name = _split_lib_id(str(symbol.get("lib_id", "")))
        pins = sorted(
            {
                alias
                for alias in get_pin_alias_positions(
                    library,
                    symbol_name,
                    float(symbol.get("x", 0.0)),
                    float(symbol.get("y", 0.0)),
                    int(symbol.get("rotation", 0)),
                    int(symbol.get("unit", 1)),
                )
                if alias and alias.isdigit()
            },
            key=int,
        )

        symbol_blocks = _load_symbol_blocks(library, symbol_name)
        units = sorted(_available_units_from_blocks(symbol_blocks)) if symbol_blocks else []

        return json.dumps(
            {
                "reference": component_ref,
                "pins": pins,
                "gates": units,
                "note": "Recorded swaps are stored as back-annotation intents in .kicad-mcp.",
            },
            indent=2,
        )

    @mcp.tool()
    @headless_compatible
    def sch_swap_pins(component_ref: str, pin_a: str, pin_b: str) -> str:
        """Record a pin-swap back-annotation intent for a component."""
        swappable = json.loads(sch_list_swappable_pins(component_ref))
        pins = cast(list[str], swappable.get("pins", []))
        if pin_a not in pins or pin_b not in pins:
            return (
                f"Pins '{pin_a}' and/or '{pin_b}' are not swappable candidates "
                f"for '{component_ref}'."
            )

        state = _load_schematic_state("pin_swaps.json", {"swaps": []})
        swaps = cast(list[dict[str, str]], state.setdefault("swaps", []))
        swaps.append(
            {
                "reference": component_ref,
                "pin_a": pin_a,
                "pin_b": pin_b,
            }
        )
        path = _save_schematic_state("pin_swaps.json", state)
        return f"Recorded pin swap {component_ref}:{pin_a}<->{pin_b} in {path}."

    @mcp.tool()
    @headless_compatible
    def sch_swap_gates(component_ref: str, gate_a: int, gate_b: int) -> str:
        """Record a gate-swap back-annotation intent for a multi-unit component."""
        swappable = json.loads(sch_list_swappable_pins(component_ref))
        gates = cast(list[int], swappable.get("gates", []))
        if gate_a not in gates or gate_b not in gates:
            return f"Gates '{gate_a}' and/or '{gate_b}' are not available on '{component_ref}'."

        state = _load_schematic_state("gate_swaps.json", {"swaps": []})
        swaps = cast(list[dict[str, object]], state.setdefault("swaps", []))
        swaps.append(
            {
                "reference": component_ref,
                "gate_a": gate_a,
                "gate_b": gate_b,
            }
        )
        path = _save_schematic_state("gate_swaps.json", state)
        return f"Recorded gate swap {component_ref}:{gate_a}<->{gate_b} in {path}."

    @mcp.tool()
    def sch_add_jumper(
        x_mm: float,
        y_mm: float,
        pins: int = 2,
        open_by_default: bool = True,
        snap_to_grid: bool = True,
    ) -> str:
        """Add a jumper symbol over IPC. Currently unimplemented (depends on
        the symbol-IPC work that gates ``sch_add_symbol``)."""
        del x_mm, y_mm, pins, open_by_default, snap_to_grid
        raise NotImplementedError(
            "sch_add_jumper places a Jumper:* symbol, which depends on the "
            "same SchematicSymbolInstance IPC work as sch_add_symbol. The "
            "file-edit fallback was removed by design (2026-05-22)."
        )

    @mcp.tool()
    def sch_update_properties(reference: str, field: str, value: str) -> str:
        """Update a property on a placed symbol.

        With eeschema open the change is made live over IPC on the active sheet, on
        every unit of the reference there, and is kept by sch_save(). If the reference
        is not on the active sheet, nothing changes: call sch_set_active_sheet() first.
        Only when KiCad is not running is the root schematic file edited instead.
        Reference itself cannot be changed here.
        """
        payload = UpdatePropertiesInput(reference=reference, field=field, value=value)
        from kicad_mcp.ipc.runtime_gate import (
            SCH_IPC_PERSISTENCE_HINT,
            SchematicIPCRequiredError,
            SchematicTargetError,
            get_active_sheet,
            route_schematic_update_property,
        )

        builtin = {"value": "Value", "footprint": "Footprint", "datasheet": "Datasheet"}
        builtin["description"] = "Description"
        field_name = builtin.get(payload.field.strip().casefold(), payload.field.strip())
        sheet = get_active_sheet() or "/"
        try:
            done = route_schematic_update_property(payload.reference, field_name, payload.value)
        except (SchematicTargetError, ValueError) as exc:
            return f"Nothing was changed: {exc}"
        except SchematicIPCRequiredError as exc:
            ipc_unavailable = str(exc)
        else:
            if not (done["updated"] or done["refused"] or done["unconfirmed"]):
                return (
                    f"{payload.reference} is not on sheet {sheet}, so nothing was changed. "
                    "Call sch_set_active_sheet() with the sheet it is on."
                )
            return _ipc_outcome_text(
                f"Updated {field_name} on", done, sheet, SCH_IPC_PERSISTENCE_HINT
            )

        if refusal := _file_fallback_refusal(sheet, ipc_unavailable):
            return f"Nothing was changed: {refusal}"
        try:
            with _hardening_tool_context("sch_update_properties"):
                result = update_symbol_property(payload.reference, field_name, payload.value)
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)
        except ValueError as exc:
            return f"Nothing was changed: {exc}"
        return f"{result}\n{_reload_schematic()}"

    @mcp.tool()
    def sch_move_symbol(
        reference: str,
        x_mm: float,
        y_mm: float,
        snap_to_grid: bool = True,
    ) -> str:
        """Move an existing symbol instance to a new absolute coordinate."""
        payload = MoveSymbolInput(
            reference=reference,
            x_mm=x_mm,
            y_mm=y_mm,
            snap_to_grid=snap_to_grid,
        )
        target_x, target_y = _snap_point(payload.x_mm, payload.y_mm, payload.snap_to_grid)
        snap_note = _snap_notice((payload.x_mm, payload.y_mm), (target_x, target_y))

        def mutator(current: str) -> str:
            match = _find_placed_symbol_block(current, payload.reference)
            if match is None:
                raise ValueError(f"Reference '{payload.reference}' was not found in the schematic.")
            block, start, end, parsed = match
            shifted = _shift_symbol_block(
                block,
                dx_mm=target_x - float(parsed["x"]),
                dy_mm=target_y - float(parsed["y"]),
            )
            return current[:start] + shifted + current[end:]

        try:
            with _hardening_tool_context("sch_move_symbol"):
                transactional_write(mutator)
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)
        except ValueError as exc:
            return str(exc)

        result = _reload_schematic()
        lines = [
            result,
            f"Moved symbol '{payload.reference}' to ({target_x:.2f}, {target_y:.2f}) mm.",
        ]
        if snap_note:
            lines.append(snap_note)
        return _attach_snap_warning("\n".join(lines), payload.snap_to_grid)

    @mcp.tool()
    def sch_set_field_position(
        reference: str,
        field: str,
        x_mm: float | None = None,
        y_mm: float | None = None,
        angle: int | None = None,
        justify: str | None = None,
        hidden: bool | None = None,
        relative: bool = False,
        unit: int | None = None,
    ) -> str:
        """Move, rotate, justify or hide one text field of a placed symbol, over IPC.

        Only the field's text moves: the symbol, its pins and its wires stay where they
        are. Works on the active sheet (see sch_set_active_sheet). Nothing is saved until
        sch_save().

        Args:
            reference: Reference designator of the placed symbol, e.g. "R71".
            field: "Reference", "Value", "Footprint", "Datasheet", "Description" or a
                user property name; case is ignored.
            x_mm: Where the text is drawn, in sheet coordinates (mm). Give with y_mm.
            y_mm: See x_mm.
            angle: 0 or 90, in the symbol's own frame: on a symbol turned 90 degrees,
                0 draws vertically.
            justify: "left", "right" or "center", optionally followed by "top",
                "bottom" or "center", e.g. "left bottom".
            hidden: True hides the field, False shows it.
            relative: x_mm/y_mm are offsets from the symbol's origin instead.
            unit: For a multi-unit part whose units share the reference, which unit's
                field to change (each unit has its own fields).
        """
        from kicad_mcp.ipc.runtime_gate import (
            SCH_IPC_PERSISTENCE_HINT,
            SchematicIPCRequiredError,
            route_schematic_set_field_position,
        )

        try:
            done = route_schematic_set_field_position(
                reference,
                field,
                x_mm=x_mm,
                y_mm=y_mm,
                angle=angle,
                justify=justify,
                hidden=hidden,
                relative=relative,
                unit=unit,
            )
        except (SchematicIPCRequiredError, ValueError) as exc:
            return f"Field not changed: {exc}"
        state = "shown" if done["visible"] else "hidden"
        return (
            f"{done['reference']}.{done['field']} on sheet {done['sheet']} is now at "
            f"({done['x_mm']:.2f}, {done['y_mm']:.2f}) mm, angle {done['angle']:g} "
            f"(symbol frame), {state}. "
            f"{SCH_IPC_PERSISTENCE_HINT}"
        )

    @mcp.tool()
    def sch_delete_wire(wire_id: str) -> str:
        """Remove a specific wire segment using its UUID or unique UUID prefix."""
        payload = DeleteWireInput(wire_id=wire_id)
        sch_file = _get_schematic_file()
        current = sch_file.read_text(encoding="utf-8", errors="ignore")
        wire_records = _extract_wires(current)
        matches = [
            wire
            for wire in wire_records
            if wire.get("uuid") and _wire_id_matches(str(wire["uuid"]), payload.wire_id)
        ]
        if not matches:
            return f"Wire '{payload.wire_id}' was not found in the active schematic."
        if len(matches) > 1:
            matching_ids = ", ".join(str(wire["uuid"]) for wire in matches[:5])
            return (
                f"Wire identifier '{payload.wire_id}' is ambiguous. Matching UUIDs: {matching_ids}"
            )

        target = matches[0]
        target_signature = _wire_signature(
            target["x1"],
            target["y1"],
            target["x2"],
            target["y2"],
        )

        def mutator(current_text: str) -> str:
            pieces: list[str] = []
            cursor = 0
            last = 0
            removed = False
            while cursor < len(current_text):
                if current_text[cursor:].startswith("(wire"):
                    block, length = _extract_block(current_text, cursor)
                    parsed = _parse_wire_block(block) if block else None
                    if parsed is not None:
                        signature = _wire_signature(
                            parsed["x1"],
                            parsed["y1"],
                            parsed["x2"],
                            parsed["y2"],
                        )
                        parsed_uuid = str(parsed.get("uuid", ""))
                        if (
                            signature == target_signature
                            and parsed_uuid
                            and _wire_id_matches(parsed_uuid, str(target["uuid"]))
                        ):
                            pieces.append(current_text[last:cursor])
                            cursor += length
                            last = cursor
                            removed = True
                            continue
                cursor += 1
            pieces.append(current_text[last:])
            if not removed:
                raise ValueError(f"Wire '{payload.wire_id}' could not be removed.")
            return "".join(pieces)

        try:
            with _hardening_tool_context("sch_delete_wire"):
                transactional_write(mutator)
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)
        except ValueError as exc:
            return str(exc)
        return (
            f"{_reload_schematic()}\n"
            f"Deleted wire '{target['uuid']}' from "
            f"({_fmt_mm(target['x1'])}, {_fmt_mm(target['y1'])}) to "
            f"({_fmt_mm(target['x2'])}, {_fmt_mm(target['y2'])})."
        )

    @mcp.tool()
    def sch_save() -> str:
        """Save the active schematic to disk via IPC SaveDocument.

        Persists everything placed via sch_add_* tools (the live IPC
        session) to the .kicad_sch file. Without this, changes are lost
        when eeschema closes.
        """
        from kicad_mcp.ipc.runtime_gate import (
            SchematicIPCRequiredError,
            route_schematic_save,
        )

        try:
            return route_schematic_save()
        except SchematicIPCRequiredError as exc:
            return f"sch_save requires live IPC: {exc}"

    @mcp.tool()
    def sch_clear_all() -> str:
        """Delete every schematic item in the active session via IPC.

        Wipes symbols, wires, labels, junctions, no-connects, textboxes,
        and text. Useful for "nuke and rebuild" workflows. Operates on
        the live eeschema session; unsaved until ``sch_save()``.
        """
        from kicad_mcp.ipc.runtime_gate import (
            SCH_IPC_PERSISTENCE_HINT,
            SchematicIPCRequiredError,
            route_schematic_clear_all,
        )

        try:
            counts = route_schematic_clear_all()
        except SchematicIPCRequiredError as exc:
            return f"sch_clear_all requires live IPC: {exc}"

        total = counts.pop("_total", 0)
        if total == 0:
            return "Schematic is already empty (nothing to delete)."
        breakdown = ", ".join(f"{v} {k}" for k, v in counts.items() if v)
        return f"Cleared {total} items via IPC ({breakdown}). {SCH_IPC_PERSISTENCE_HINT}"

    @mcp.tool()
    def sch_delete_items(
        wires: list[list[float]] | None = None,
        labels: list[dict[str, Any]] | None = None,
        global_labels: list[dict[str, Any]] | None = None,
        no_connects: list[list[float]] | None = None,
        no_connect_ids: list[str] | None = None,
    ) -> str:
        """Delete wires, labels and no-connect markers on the active sheet, over IPC.

        Each item is named by where it is, as it was given to sch_draw. Every matching
        label at a point is deleted, including copies stacked on each other. Only the
        active sheet is touched. Nothing is saved until sch_save().

        Args:
            wires: ``[x1, y1, x2, y2]`` each, in mm; either direction matches.
            labels: ``{"name", "x", "y"}`` each; local and hierarchical labels match.
            global_labels: ``{"name", "x", "y"}`` each; only global labels match.
            no_connects: ``[x, y]`` each, in mm, exactly as sch_get_no_connects lists
                them; every marker at that point is deleted.
            no_connect_ids: Marker ids from sch_get_no_connects, to delete one of
                several markers at the same point.
        """
        from kicad_mcp.ipc.runtime_gate import (
            SCH_IPC_PERSISTENCE_HINT,
            SchematicIPCRequiredError,
            SchematicTargetError,
            get_active_sheet,
            route_schematic_delete_items,
            route_schematic_delete_no_connects,
        )
        from kicad_mcp.ipc.sch_edit import no_connect_point_nm

        # Check everything before anything is deleted: the same range and scale for
        # every position, so nothing can fail once a deletion has been sent.
        try:
            points = [no_connect_point_nm(point) for point in no_connects or []]
            for wire in wires or []:
                if not isinstance(wire, (list, tuple)) or len(wire) != 4:
                    raise ValueError(f"a wire is [x1, y1, x2, y2] in mm, not {wire!r}")
                no_connect_point_nm(wire[:2])
                no_connect_point_nm(wire[2:])
            for label in [*(labels or []), *(global_labels or [])]:
                if not isinstance(label, dict) or not {"name", "x", "y"} <= set(label):
                    raise ValueError(f"a label is {{'name', 'x', 'y'}}, not {label!r}")
                no_connect_point_nm([label["x"], label["y"]])
        except (TypeError, ValueError) as exc:
            return f"Nothing deleted: {exc}."
        ids = [str(i).strip() for i in no_connect_ids or [] if str(i).strip()]
        if not (wires or labels or global_labels or points or ids):
            return "Nothing to delete: give wires, labels, global_labels or no_connects."
        missing: list[str] = []
        failed: list[str] = []
        unconfirmed: list[str] = []
        parts: list[str] = []
        stopped = ""

        def run(what: str, call: Any) -> dict[str, Any] | None:  # noqa: ANN401
            """One deletion step; on failure, say what may have changed and stop."""
            nonlocal stopped
            try:
                answer: dict[str, Any] = call()
                return answer
            except (SchematicIPCRequiredError, SchematicTargetError) as exc:
                stopped = f"Stopped before deleting the {what}: {exc}"
            except Exception as exc:  # noqa: BLE001 - lost connection, bad reply
                stopped = (
                    f"Stopped: KiCad did not answer the request to delete the {what} ({exc}). "
                    f"The {what} may or may not have been deleted; look at the sheet "
                    "(sch_get_no_connects, sch_get_wires, sch_get_labels) before trying again."
                )
            return None

        if wires or labels or global_labels:
            done = run(
                "wires and labels",
                lambda: route_schematic_delete_items(wires, labels, global_labels),
            )
            if done is not None:
                parts.append(
                    f"{done['wires']} wire(s), {done['labels']} label(s), "
                    f"{done['global_labels']} global label(s)"
                )
                missing += done["missing"]
                for entry in done.get("failed", []):
                    if entry.endswith("not confirmed by KiCad"):
                        unconfirmed.append(entry)
                    else:
                        failed.append(entry)
        if (points or ids) and not stopped:
            marks = run(
                "no-connect markers", lambda: route_schematic_delete_no_connects(points, ids)
            )
            if marks is not None:
                parts.append(f"{marks['deleted']} no-connect marker(s)")
                missing += marks["missing"]
                failed += marks["failed"]
                unconfirmed += marks["unconfirmed"]
        sheet = get_active_sheet() or "/"
        lines = []
        if parts:
            lines.append(
                f"Deleted {' and '.join(parts)} on sheet {sheet}. {SCH_IPC_PERSISTENCE_HINT}"
            )
        else:
            lines.append(f"Nothing was confirmed deleted on sheet {sheet}.")
        if stopped:
            lines.append(stopped)
        if missing:
            lines.append("Not found: " + "; ".join(missing))
        if failed:
            lines.append("Refused by KiCad: " + "; ".join(failed))
        if unconfirmed:
            lines.append("Not confirmed either way, check the sheet: " + "; ".join(unconfirmed))
        return "\n".join(lines)

    @mcp.tool()
    def sch_get_no_connects(only_misplaced: bool = False) -> str:
        """List the no-connect (X) markers on the active sheet, over IPC.

        One line per marker: its exact position, the pin(s) it sits on, what else is
        attached there on this sheet instance (KiCad's own connectivity) and its id.
        A marker belongs on exactly one pin with nothing else attached; the others
        are flagged.

        Args:
            only_misplaced: List only markers that sit on no pin, on more than one
                pin, or on a pin that is also wired or labelled.
        """
        from kicad_mcp.ipc.runtime_gate import (
            SchematicIPCRequiredError,
            SchematicTargetError,
            get_active_sheet,
            route_schematic_list_no_connects,
        )

        try:
            markers = route_schematic_list_no_connects()
        except (SchematicIPCRequiredError, SchematicTargetError) as exc:
            return f"Could not list no-connect markers: {exc}"
        sheet = get_active_sheet() or "/"
        lines: list[str] = []
        misplaced = 0
        for marker in markers:
            pins, others = marker["pins"], marker["others"]
            if not pins:
                problem = "on no pin"
            elif len(pins) > 1:
                problem = "on more than one pin"
            elif others is not None and others > 1:
                problem = (
                    f"the pin is also connected ({others - 1} other item(s), net {marker['net']})"
                )
            else:
                problem = ""
            unknown = " (KiCad gave no connectivity for it)" if pins and others is None else ""
            misplaced += bool(problem)
            if only_misplaced and not problem:
                continue
            where = ", ".join(pins) if pins else "no pin"
            note = f" - MISPLACED: {problem}" if problem else ""
            lines.append(
                f"- ({marker['x']}, {marker['y']}) on {where}{note}{unknown} id={marker['id']}"
            )
        head = f"No-connect markers on sheet {sheet}: {len(markers)}, misplaced: {misplaced}"
        return "\n".join([head, *lines])

    @mcp.tool()
    def sch_set_symbol_attributes(
        reference: str,
        dnp: bool | None = None,
        in_bom: bool | None = None,
        on_board: bool | None = None,
        exclude_from_sim: bool | None = None,
        in_pos_files: bool | None = None,
        remove_fields: list[str] | None = None,
    ) -> str:
        """Set a placed symbol's attributes and remove user fields, over IPC.

        Changes every unit of the reference on the active sheet; what is not given
        is kept. Nothing is saved until sch_save().

        Args:
            reference: The symbol, e.g. "R72".
            dnp: Do not populate.
            in_bom: Include in the bill of materials.
            on_board: Include on the board (and in the netlist to it).
            exclude_from_sim: Leave out of simulation.
            in_pos_files: Include in position (pick and place) files.
            remove_fields: User fields to delete by exact name, e.g. ["dnp"]. The
                built-in fields cannot be removed.
        """
        from kicad_mcp.ipc.runtime_gate import (
            SCH_IPC_PERSISTENCE_HINT,
            SchematicIPCRequiredError,
            SchematicTargetError,
            get_active_sheet,
            route_schematic_set_symbol_attributes,
        )

        wanted: dict[str, bool] = {}
        for key, value, invert in (
            ("dnp", dnp, False),
            ("exclude_from_bom", in_bom, True),
            ("exclude_from_board", on_board, True),
            ("exclude_from_sim", exclude_from_sim, False),
            ("exclude_from_pos_files", in_pos_files, True),
        ):
            if value is not None:
                wanted[key] = (not value) if invert else value
        if not wanted and not remove_fields:
            return "Nothing to change: give an attribute or remove_fields."
        sheet = get_active_sheet() or "/"
        try:
            done = route_schematic_set_symbol_attributes(reference, wanted, remove_fields)
        except (SchematicIPCRequiredError, SchematicTargetError, ValueError) as exc:
            return f"Nothing was changed: {exc}"
        if not (done["updated"] or done["refused"] or done["unconfirmed"]):
            if done.get("unchanged"):
                missing = (
                    f" No field named: {', '.join(done['no_field'])}." if done["no_field"] else ""
                )
                return (
                    f"Nothing was changed: {', '.join(done['unchanged'])} already "
                    f"{'has' if len(done['unchanged']) == 1 else 'have'} those attributes.{missing}"
                )
            return (
                f"{reference} is not on sheet {sheet}, so nothing was changed. "
                "Call sch_set_active_sheet() with the sheet it is on."
            )
        text = _ipc_outcome_text("Updated attributes of", done, sheet, SCH_IPC_PERSISTENCE_HINT)
        if done.get("unchanged"):
            text += f"\nAlready as asked: {', '.join(done['unchanged'])}"
        if done["no_field"]:
            text += f"\nNo field named: {', '.join(done['no_field'])}"
        return text

    @mcp.tool()
    def sch_delete_symbol(reference: str) -> str:
        """Remove a placed symbol and any directly attached wire segments."""
        payload = DeleteSymbolInput(reference=reference)

        # Try the live IPC delete path first. This is the only way to see
        # items that were placed via sch_add_* but never saved to disk —
        # the file-based fallback below sees only persisted items.
        from kicad_mcp.ipc.runtime_gate import (
            SCH_IPC_PERSISTENCE_HINT,
            SchematicIPCRequiredError,
            SchematicTargetError,
            get_active_sheet,
            route_schematic_delete_by_reference,
        )

        ipc_unavailable_reason: str | None = None
        sheet = get_active_sheet() or "/"
        try:
            done = route_schematic_delete_by_reference(payload.reference)
        except SchematicTargetError as exc:
            # KiCad is up but the target is wrong, ambiguous or unconfirmed: editing the
            # file instead could delete a symbol on a sheet nobody asked for.
            return f"Nothing deleted: {exc}"
        except SchematicIPCRequiredError as exc:
            ipc_unavailable_reason = str(exc)
        else:
            if not (done["deleted"] or done["refused"] or done["unconfirmed"]):
                return (
                    f"{payload.reference} is not on sheet {sheet}, so nothing was deleted. "
                    "Call sch_set_active_sheet() with the sheet it is on."
                )
            return _ipc_outcome_text("Deleted", done, sheet, SCH_IPC_PERSISTENCE_HINT)
        if refusal := _file_fallback_refusal(sheet, ipc_unavailable_reason or ""):
            return f"Nothing deleted: {refusal}"

        removed_wire_count = 0
        removed_symbol_count = 0

        def mutator(current: str) -> str:
            nonlocal removed_symbol_count, removed_wire_count

            matches = _find_placed_symbol_blocks(current, payload.reference)
            if not matches:
                raise ValueError(f"Reference '{payload.reference}' was not found in the schematic.")
            removed_symbol_count = len(matches)
            connection_points = {
                point for _, _, _, parsed in matches for point in _symbol_connection_points(parsed)
            }

            pieces: list[str] = []
            cursor = 0
            last = 0
            while cursor < len(current):
                if current[cursor:].startswith("(symbol"):
                    block, length = _extract_block(current, cursor)
                    parsed = _parse_symbol_block(block) if block else None
                    if parsed is not None and parsed["reference"] == payload.reference:
                        pieces.append(current[last:cursor])
                        cursor += length
                        last = cursor
                        continue
                if current[cursor:].startswith("(wire"):
                    block, length = _extract_block(current, cursor)
                    parsed_wire = _parse_wire_block(block) if block else None
                    if parsed_wire is not None:
                        start = _coord_pair_key(parsed_wire["x1"], parsed_wire["y1"])
                        end = _coord_pair_key(parsed_wire["x2"], parsed_wire["y2"])
                        if start in connection_points or end in connection_points:
                            removed_wire_count += 1
                            pieces.append(current[last:cursor])
                            cursor += length
                            last = cursor
                            continue
                cursor += 1
            pieces.append(current[last:])
            return "".join(pieces)

        try:
            with _hardening_tool_context("sch_delete_symbol"):
                transactional_write(mutator)
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)
        except ValueError as exc:
            msg = str(exc)
            if ipc_unavailable_reason is not None:
                # IPC was tried first and failed (gate closed); surface
                # both so the caller knows neither path saw the symbol.
                msg = f"{msg} (IPC delete also unavailable: {ipc_unavailable_reason})"
            return msg

        return (
            f"{_reload_schematic()}\n"
            f"Deleted {removed_symbol_count} symbol block(s) for '{payload.reference}' "
            f"and {removed_wire_count} directly connected wire(s)."
        )
