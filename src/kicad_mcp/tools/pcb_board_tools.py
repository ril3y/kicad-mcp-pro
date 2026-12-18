"""PCB board tools: import netlist, stackup, net classes, fab rules, tidy text, save, refill."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, cast

from kipy.board_types import (
    BoardItem,
    Field,
)
from kipy.geometry import Vector2
from kipy.proto.board.board_types_pb2 import BoardLayer
from kipy.proto.common.types.enums_pb2 import HorizontalAlignment, VerticalAlignment
from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..connection import (
    PERSISTENCE_HINT as _PERSISTENCE_HINT,
)
from ..connection import (
    board_transaction,
    get_board,
    get_kicad,
)
from ..models.common import _FootprintLike
from ..utils.layers import resolve_layer
from ..utils.units import mm_to_nm, nm_to_mm
from .metadata import requires_kicad_running
from .schematic_transfer import _parse_netlist_text as _parse_netlist_text  # re-export

_STANDARD_FIELDS = ("Reference", "Value", "Datasheet", "Description")


def _footprint_fields(footprint: Any) -> list[Any]:  # noqa: ANN401 - kipy FootprintInstance
    """The footprint's four standard fields, then its user fields."""
    fields = [
        footprint.reference_field,
        footprint.value_field,
        footprint.datasheet_field,
        footprint.description_field,
    ]
    fields.extend(item for item in footprint.definition.items if isinstance(item, Field))
    return fields


def _field_name(field: Any) -> str:  # noqa: ANN401 - kipy Field
    """A field's name; KiCad leaves it empty on some standard fields."""
    name = str(field.name or "")
    if name:
        return name
    index = int(getattr(field, "field_id", 0) or 0)
    return {1: "Reference", 2: "Value", 4: "Datasheet", 5: "Description"}.get(index, "")


def _parse_justify(text: str) -> tuple[int, int | None]:
    words = text.casefold().split()
    horizontal = {
        "left": HorizontalAlignment.HA_LEFT,
        "center": HorizontalAlignment.HA_CENTER,
        "centre": HorizontalAlignment.HA_CENTER,
        "right": HorizontalAlignment.HA_RIGHT,
    }
    vertical = {
        "top": VerticalAlignment.VA_TOP,
        "center": VerticalAlignment.VA_CENTER,
        "centre": VerticalAlignment.VA_CENTER,
        "bottom": VerticalAlignment.VA_BOTTOM,
    }
    if not 1 <= len(words) <= 2 or words[0] not in horizontal:
        raise ValueError(f"justify '{text}': start with left, right or center")
    if len(words) == 2 and words[1] not in vertical:
        raise ValueError(f"justify '{text}': the second word is top, bottom or center")
    return int(horizontal[words[0]]), int(vertical[words[1]]) if len(words) == 2 else None


def _field_boxes(field: Any) -> tuple[Any, Any]:  # noqa: ANN401 - kipy Field, Box2
    """The box KiCad draws the field in, and the box its stated angle would give.

    The first is measured on the board item; the second is worked out from the
    field's own values. They differ when KiCad took a value in name only (builds
    before the footprint text angle fix do that with ``angle``).
    """
    drawn = expected = None
    try:
        drawn = get_board().get_item_bounding_box(field.text)
    except Exception:  # noqa: BLE001 - fall back to the other box
        drawn = None
    try:
        expected = get_kicad().get_text_extents(field.text.as_text())
    except Exception:  # noqa: BLE001
        expected = None
    return drawn, expected


def _angle_not_applied(drawn: Any, expected: Any) -> bool:  # noqa: ANN401 - kipy Box2
    if drawn is None or expected is None:
        return False
    return bool(
        abs(drawn.size.x - expected.size.x) > 20_000 or abs(drawn.size.y - expected.size.y) > 20_000
    )


def _describe_field(field: Any, boxes: tuple[Any, Any] | None = None) -> str:  # noqa: ANN401
    """One line for a field: text, position, angle, size, layer and drawn box."""
    text = field.text
    attributes = text.attributes
    try:
        layer = BoardLayer.Name(field.layer).removeprefix("BL_").replace("_", ".")
    except ValueError:
        layer = str(field.layer)
    drawn, expected = boxes if boxes is not None else _field_boxes(field)
    box = drawn if drawn is not None else expected
    if box is None:
        where = "box unknown"
    else:
        x1, y1 = nm_to_mm(box.pos.x), nm_to_mm(box.pos.y)
        x2, y2 = x1 + nm_to_mm(box.size.x), y1 + nm_to_mm(box.size.y)
        where = f"box {x1:.3f},{y1:.3f} - {x2:.3f},{y2:.3f}"
    return (
        f'{_field_name(field)} "{text.value}": at ({nm_to_mm(text.position.x):.3f}, '
        f"{nm_to_mm(text.position.y):.3f}) mm, angle {attributes.angle:g}, "
        f"size {nm_to_mm(attributes.size.y):g} mm, layer {layer}, {where}"
        f"{'' if field.visible else ', hidden'}"
    )


def register(mcp: FastMCP) -> None:
    """Register the PCB board tools."""

    @mcp.tool()
    def pcb_import_netlist(
        dry_run: bool = False,
        delete_extra_footprints: bool = False,
        update_footprints: bool = True,
        full_report: bool = False,
    ) -> str:
        """Bring the schematic into the open board with KiCad's own netlist import.

        The API form of "Update PCB from Schematic" (F8): KiCad itself loads each
        footprint from its libraries and assigns the pad nets, so the board is exactly
        what the GUI would produce. Use this instead of the file-writing
        pcb_sync_from_schematic / pcb_diff_from_netlist. The board must be open in
        KiCad's PCB editor, and the schematic saved (sch_save). New footprints arrive
        in a cluster; place them afterwards. Nothing is saved until pcb_save().

        Args:
            dry_run: Report what would change without changing the board.
            delete_extra_footprints: Remove board footprints that are no longer in the
                schematic.
            update_footprints: Replace board footprints whose assigned footprint changed.
            full_report: Return every line of KiCad's report. By default only the
                lines about added or removed footprints, problems and missing nets
                are returned, since the full report runs to a dozen lines per part.

        Returns:
            KiCad's import report with error, warning and new-footprint counts.
        """
        import subprocess  # noqa: S404 - runs the configured kicad-cli only

        from ..ipc.runtime_gate import SchematicIPCRequiredError, route_board_import_netlist

        cfg = get_config()
        if cfg.sch_file is None or not cfg.sch_file.exists():
            return "No schematic is configured. Call kicad_set_project() first."
        if cfg.kicad_cli is None or not Path(cfg.kicad_cli).exists():
            return "kicad-cli is not available, so the netlist cannot be exported."
        out_dir = cfg.output_dir or cfg.sch_file.parent / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        netlist = out_dir / "netlist.net"
        run = subprocess.run(  # noqa: S603 - fixed argv
            [
                str(cfg.kicad_cli),
                "sch",
                "export",
                "netlist",
                "--format",
                "kicadsexpr",
                "--output",
                str(netlist),
                str(cfg.sch_file),
            ],  # fmt: skip
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if run.returncode != 0 or not netlist.exists():
            detail = (run.stderr or run.stdout).strip()
            return f"Netlist export failed: {detail or 'unknown error'}"
        try:
            errors, warnings, added, report = route_board_import_netlist(
                netlist,
                dry_run=dry_run,
                delete_extra_footprints=delete_extra_footprints,
                update_footprints=update_footprints,
            )
        except SchematicIPCRequiredError as exc:
            return f"Netlist not imported: {exc}"
        except Exception as exc:  # noqa: BLE001 - surface KiCad's own message
            return f"KiCad refused the netlist import: {exc}"
        head = (
            f"{'Dry run: ' if dry_run else ''}KiCad netlist import: {added} new footprint(s), "
            f"{errors} error(s), {warnings} warning(s)."
        )
        tail = "" if dry_run else "\nCall pcb_save() to keep the result."
        lines = [line for line in report.strip().splitlines() if line.strip()]
        if not full_report:
            keep = ("Added ", "Add ", "Removed ", "Remove ", "Delet", "No net", "Error", "Warning")
            lines = [
                line for line in lines if line.startswith(keep) and not line.startswith("Add net ")
            ]
            added_refs = [line.split()[1] for line in lines if line.startswith("Added ")]
            lines = [line for line in lines if not line.startswith("Added ")]
            if added_refs:
                lines.insert(0, "Added: " + ", ".join(added_refs))
        return "\n".join([head, *lines]) + tail

    @mcp.tool()
    def pcb_set_layer_stackup(preset: str = "jlcpcb-4-7628") -> str:
        """Set the board's copper layer count and stackup from a fabricator preset.

        Uses KiCad's own commands on the open board: it enables the inner copper
        layers and writes each layer's thickness and material. Use this instead of
        pcb_set_stackup, which edits the board file as text. Nothing is saved until
        pcb_save().

        Args:
            preset: "jlcpcb-4-7628" (JLCPCB JLC04161H-7628: 4 layers, 1.6 mm, 1 oz
                outer and 0.5 oz inner copper, 7628 prepreg over a 1.065 mm core) or
                "jlcpcb-2" (2 layers, 1.6 mm).

        Returns:
            The stackup as KiCad reports it afterwards.
        """
        from ..ipc import board_setup

        try:
            lines = board_setup.set_stackup(preset)
        except (ValueError, RuntimeError) as exc:
            return f"Stackup not set: {exc}"
        description = board_setup.STACKUP_PRESETS[preset]["description"]
        return "\n".join([f"Stackup set: {description}", *lines, _PERSISTENCE_HINT])

    @mcp.tool()
    def pcb_set_net_classes(classes: list[dict[str, Any]]) -> str:
        """Create or change net classes and say which nets belong to them.

        Uses KiCad's own project commands, so the result is what Board Setup >
        Net Classes would hold. Use it instead of route_set_net_class_rules, which
        writes a custom-rules file. Saved with the project by pcb_save().

        Args:
            classes: One entry per class: ``name`` and any of ``clearance_mm``,
                ``track_width_mm``, ``via_diameter_mm``, ``via_drill_mm`` and
                ``patterns`` (net names with ``*`` wildcards, e.g. "/+24V*"). A new
                class starts as a copy of "Default".
        """
        hint = _PERSISTENCE_HINT
        from ..ipc.board_setup import set_net_classes

        try:
            done = set_net_classes(classes)
        except Exception as exc:  # noqa: BLE001 - surface KiCad's own message
            return f"Net classes not changed: {exc}"
        return "\n".join(["Net classes set:", *[f"- {line}" for line in done], hint])

    @mcp.tool()
    def pcb_set_fab_rules(preset: str = "jlcpcb-multilayer") -> str:
        """Write a fabricator's minimum constraints into the board setup.

        Sets the limits KiCad's design rule check tests against (clearance, track
        width, via size and drill, annular ring, hole spacing, copper to edge,
        silkscreen text) through KiCad's own command on the open board. The values
        are conservative ones inside the fabricator's published limits; a design that
        needs tighter ones should be checked against the fabricator's current table.
        Nothing is saved until pcb_save().

        Args:
            preset: "jlcpcb-multilayer" (4-6 layers) or "jlcpcb-2-layer".

        Returns:
            Each constraint as KiCad reports it afterwards.
        """
        from ..ipc import board_setup

        try:
            lines = board_setup.set_rules(preset)
        except (ValueError, RuntimeError) as exc:
            return f"Rules not set: {exc}"
        description = board_setup.RULE_PRESETS[preset]["description"]
        return "\n".join([f"Board constraints set: {description}", *lines, _PERSISTENCE_HINT])

    @mcp.tool()
    def pcb_tidy_text(
        show_values: bool = False,
        reference_size_mm: float = 0.8,
        reference_thickness_mm: float = 0.15,
        references: list[str] | None = None,
    ) -> str:
        """Make footprint text readable: hide the values and shrink the references.

        Library footprints arrive with 1 mm reference and value text, which on small
        parts placed close together piles up into an unreadable layer. This applies
        one rule to every footprint (or to the listed ones): the value text is hidden
        (it stays in the footprint and the BOM), and the reference text is set to one
        size. Run it after pcb_import_netlist. Nothing is saved until pcb_save().

        Args:
            show_values: Keep the value text visible.
            reference_size_mm: Height and width of the reference text. 0.8 mm with a
                0.15 mm line is about the smallest JLCPCB prints legibly.
            reference_thickness_mm: Line width of the reference text.
            references: Limit the change to these reference designators.
        """
        if not 0.3 <= reference_size_mm <= 5 or not 0.05 <= reference_thickness_mm <= 1:
            return "reference_size_mm must be 0.3-5 and reference_thickness_mm 0.05-1."
        wanted = {ref.strip() for ref in references} if references else None
        changed: list[BoardItem] = []
        for footprint in cast(Iterable[_FootprintLike], get_board().get_footprints()):
            reference_field = footprint.reference_field
            if wanted is not None and reference_field.text.value not in wanted:
                continue
            value_field = cast(Any, footprint).value_field
            value_field.visible = show_values
            attributes = reference_field.text.attributes
            attributes.size = Vector2.from_xy_mm(reference_size_mm, reference_size_mm)
            attributes.stroke_width = int(round(reference_thickness_mm * 1_000_000))
            changed.append(cast(BoardItem, footprint))
        if not changed:
            return "No footprints matched."
        with board_transaction() as board:
            board.update_items(changed)
        return (
            f"Tidied text on {len(changed)} footprint(s): values "
            f"{'shown' if show_values else 'hidden'}, references {reference_size_mm:g} mm "
            f"with a {reference_thickness_mm:g} mm line. {_PERSISTENCE_HINT}"
        )

    @mcp.tool()
    @requires_kicad_running
    def pcb_get_footprint_text(
        references: list[str] | None = None, include_hidden: bool = False
    ) -> str:
        """List the text fields of footprints: where each is drawn and the box it covers.

        One line per field: its text, position (mm, board coordinates), angle, size,
        layer, and the bounding box of the drawn text as x1,y1 - x2,y2. Use the boxes
        to find references that sit on pads or on each other, then move them with
        pcb_set_field_position.

        Args:
            references: Limit the list to these reference designators.
            include_hidden: Also list hidden fields (Value is hidden on most boards).
        """
        wanted = {ref.strip() for ref in references} if references else None
        lines: list[str] = []
        shown = 0
        for footprint in cast(Iterable[Any], get_board().get_footprints()):
            reference = str(footprint.reference_field.text.value)
            if wanted is not None and reference not in wanted:
                continue
            fields = [
                field for field in _footprint_fields(footprint) if include_hidden or field.visible
            ]
            if not fields:
                continue
            shown += 1
            lines.append(
                f"{reference} at ({nm_to_mm(footprint.position.x):.3f}, "
                f"{nm_to_mm(footprint.position.y):.3f}) mm, "
                f"rotation {footprint.orientation.degrees:g}:"
            )
            lines.extend(f"  {_describe_field(field)}" for field in fields)
        if not shown:
            return "No footprints with text to list."
        return "\n".join(lines)

    @mcp.tool()
    @requires_kicad_running
    def pcb_set_field_position(
        reference: str = "",
        field: str = "Reference",
        x_mm: float | None = None,
        y_mm: float | None = None,
        angle: float | None = None,
        relative: bool = False,
        layer: str | None = None,
        hidden: bool | None = None,
        justify: str | None = None,
        moves: list[dict[str, Any]] | None = None,
    ) -> str:
        """Move, rotate, justify, hide or re-layer a text field of a footprint, over IPC.

        Only the text moves: the footprint and its pads stay where they are. Answers
        with each field's new position and the box its text covers (x1,y1 - x2,y2, mm),
        so overlaps can be checked without a DRC run. Nothing is saved until pcb_save().

        Args:
            reference: Reference designator of the footprint, e.g. "R9".
            field: "Reference", "Value", "Datasheet", "Description" or a user field
                name; case is ignored.
            x_mm: Where the text is drawn, in board coordinates (mm). Give with y_mm.
            y_mm: See x_mm.
            angle: Angle of the text in degrees, in the board's frame (0 reads left to
                right whatever the footprint's rotation). KiCad draws text that would
                be upside down the right way up, unless the field has that turned off.
            relative: x_mm/y_mm are offsets from the footprint's origin instead, along
                the board's axes (not turned with the footprint).
            layer: Layer for the text, e.g. "F.SilkS", "F.Fab", "B.SilkS".
            hidden: True hides the field, False shows it.
            justify: "left", "right" or "center", optionally followed by "top",
                "bottom" or "center", e.g. "left bottom".
            moves: Change many fields in one call: a list of objects with the same
                keys as the arguments above ("reference" is required in each). When
                given, the other arguments are not used. Nothing is changed if any
                entry is wrong.
        """
        entries = (
            moves
            if moves
            else [
                {
                    "reference": reference,
                    "field": field,
                    "x_mm": x_mm,
                    "y_mm": y_mm,
                    "angle": angle,
                    "relative": relative,
                    "layer": layer,
                    "hidden": hidden,
                    "justify": justify,
                }
            ]
        )
        known = {
            "reference", "field", "x_mm", "y_mm", "angle", "relative", "layer", "hidden", "justify"
        }  # fmt: skip
        footprints: dict[str, Any] = {}
        repeated: set[str] = set()
        for footprint in cast(Iterable[Any], get_board().get_footprints()):
            ref = str(footprint.reference_field.text.value)
            if ref in footprints:
                repeated.add(ref)
            footprints[ref] = footprint
        problems: list[str] = []
        touched: dict[str, Any] = {}
        changed: list[tuple[str, str]] = []
        turned: set[tuple[str, str]] = set()
        stale: list[str] = []
        for number, entry in enumerate(entries, start=1):
            where = f"moves[{number}]" if moves else "the request"
            if not isinstance(entry, dict) or set(entry) - known:
                extra = ", ".join(sorted(set(entry) - known)) if isinstance(entry, dict) else ""
                problems.append(
                    f"{where}: unknown key(s) {extra}" if extra else f"{where}: not an object"
                )
                continue
            ref = str(entry.get("reference") or "").strip()
            name = str(entry.get("field") or "Reference").strip()
            if ref in repeated:
                problems.append(f"{where}: more than one footprint is called '{ref}'")
                continue
            footprint = footprints.get(ref)
            if footprint is None:
                problems.append(f"{where}: no footprint '{ref}'")
                continue
            target = next(
                (
                    candidate
                    for candidate in _footprint_fields(footprint)
                    if _field_name(candidate).casefold() == name.casefold()
                ),
                None,
            )
            if target is None:
                names = ", ".join(_field_name(item) for item in _footprint_fields(footprint))
                problems.append(f"{where}: {ref} has no field '{name}' (it has {names})")
                continue
            x, y = entry.get("x_mm"), entry.get("y_mm")
            if (x is None) != (y is None):
                problems.append(f"{where}: give x_mm and y_mm together")
                continue
            try:
                if x is not None and y is not None:
                    px, py = mm_to_nm(float(x)), mm_to_nm(float(y))
                    if entry.get("relative"):
                        px, py = px + footprint.position.x, py + footprint.position.y
                    target.text.position = Vector2.from_xy(px, py)
                attributes = target.text.attributes
                if entry.get("angle") is not None:
                    attributes.angle = float(entry["angle"]) % 360
                    turned.add((ref, _field_name(target)))
                if entry.get("justify"):
                    horizontal, vertical = _parse_justify(str(entry["justify"]))
                    attributes.horizontal_alignment = horizontal
                    if vertical is not None:
                        attributes.vertical_alignment = vertical
                if entry.get("layer"):
                    target.layer = resolve_layer(str(entry["layer"]))
                    target.text.layer = target.layer
                if entry.get("hidden") is not None:
                    target.visible = not bool(entry["hidden"])
            except (TypeError, ValueError) as exc:
                problems.append(f"{where}: {exc}")
                continue
            touched[ref] = footprint
            changed.append((ref, _field_name(target)))
        if problems:
            return "Nothing was changed. " + "; ".join(problems) + "."
        if not changed:
            return "No fields were named."
        with board_transaction() as board:
            board.update_items(list(touched.values()))
        # Read the fields back: KiCad may clamp or refuse a value.
        after = {
            str(footprint.reference_field.text.value): footprint
            for footprint in cast(Iterable[Any], get_board().get_footprints())
            if str(footprint.reference_field.text.value) in touched
        }
        lines = [f"Updated {len(changed)} field(s) on {len(touched)} footprint(s):"]
        for ref, name in changed:
            now = (
                next(
                    (
                        candidate
                        for candidate in _footprint_fields(after[ref])
                        if _field_name(candidate) == name
                    ),
                    None,
                )
                if ref in after
                else None
            )
            if now is None:
                lines.append(f"- {ref} {name}: not found afterwards")
                continue
            boxes = _field_boxes(now)
            lines.append(f"- {ref} {_describe_field(now, boxes)}")
            if (ref, name) in turned and _angle_not_applied(*boxes):
                stale.append(f"{ref} {name}")
        if stale:
            lines.append(
                "KiCad reports the new angle but still draws and saves the old one for: "
                f"{', '.join(stale)}. This KiCad build lacks the footprint text angle fix; "
                "the positions were applied."
            )
        lines.append(_PERSISTENCE_HINT)
        return "\n".join(lines)

    @mcp.tool()
    def pcb_save() -> str:
        """Save the active board."""
        save = cast(Callable[[], None], get_board().save)
        save()
        return "Board saved."

    @mcp.tool()
    def pcb_refill_zones() -> str:
        """Refill all copper zones."""
        get_board().refill_zones(block=True, max_poll_seconds=60.0)
        return f"Zones refilled. {_PERSISTENCE_HINT}"

    @mcp.tool()
    def pcb_highlight_net(net_name: str) -> str:
        """Attempt to highlight a net in the GUI when supported."""
        if not get_config().enable_experimental_tools:
            return "Net highlighting is experimental. Enable experimental tools to try it."
        return (
            "Net highlighting is not exposed as a stable KiCad 10.x IPC operation. "
            "Use `pcb_get_nets()` to confirm "
            f"the net '{net_name}' exists and highlight it in the GUI."
        )

    @mcp.tool()
    def pcb_set_net_class(net_name: str, class_name: str) -> str:
        """Assign a net class when the runtime supports it."""
        if not get_config().enable_experimental_tools:
            return "Net class assignment is experimental. Enable experimental tools to try it."
        return (
            "Direct net class assignment is not exposed as a stable KiCad 10.x IPC operation. "
            f"Update the project rules for net '{net_name}' to use class '{class_name}'."
        )
