"""PCB board tools: import netlist, stackup, net classes, fab rules, tidy text, save, refill."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, cast

from kipy.board_types import (
    BoardItem,
    BoardRectangle,
    Field,
)
from kipy.geometry import Vector2
from kipy.proto.board.board_types_pb2 import BoardLayer, PadType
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
from . import label_place
from .metadata import requires_kicad_running
from .pcb import UPDATE_REFUSED, UPDATE_UNANSWERED, update_items_confirmed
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
        label = "box" if drawn is not None else "estimated box (KiCad gave no drawn box)"
        where = f"{label} {x1:.3f},{y1:.3f} - {x2:.3f},{y2:.3f}"
    return (
        f'{_field_name(field)} "{text.value}": at ({nm_to_mm(text.position.x):.3f}, '
        f"{nm_to_mm(text.position.y):.3f}) mm, angle {attributes.angle:g}, "
        f"size {nm_to_mm(attributes.size.y):g} mm, layer {layer}, {where}"
        f"{'' if field.visible else ', hidden'}"
    )


_MOVE_KEYS = {
    "reference": str,
    "field": str,
    "x_mm": float,
    "y_mm": float,
    "angle": float,
    "relative": bool,
    "layer": str,
    "hidden": bool,
    "justify": str,
}
_CHANGE_KEYS = ("x_mm", "angle", "layer", "hidden", "justify")
_NM_LIMIT = (-(2**31) + 1, 2**31 - 1)  # KiCad holds board coordinates as int32 nm


def _mask_margin_mm(pad: Any) -> float:  # noqa: ANN401 - kipy Pad
    """The pad's own solder-mask margin in mm (the larger side), 0 when it has none."""
    margin = 0.0
    for name in ("front_outer_layers", "back_outer_layers"):
        try:
            settings = getattr(pad.padstack.proto, name).solder_mask_settings
            if settings.HasField("solder_mask_margin"):
                margin = max(margin, float(nm_to_mm(settings.solder_mask_margin.value_nm)))
        except (AttributeError, ValueError):
            continue
    return margin


def _stroke_mm(shape: Any) -> float:  # noqa: ANN401 - kipy BoardShape
    """A shape's line width in mm, 0 when it cannot be read."""
    try:
        return float(nm_to_mm(int(shape.attributes.stroke.width)))
    except (AttributeError, TypeError, ValueError):
        return 0.0


def _as_before(field: Any, want: dict[str, Any]) -> dict[str, Any]:  # noqa: ANN401
    """The field's current values for the changes in ``want``, in ``want``'s form."""
    attributes = field.text.attributes
    before: dict[str, Any] = {}
    if "position" in want:
        before["position"] = (field.text.position.x, field.text.position.y)
    if "angle" in want:
        before["angle"] = float(attributes.angle)
    if "alignment" in want:
        vertical = want["alignment"][1]
        before["alignment"] = (
            int(attributes.horizontal_alignment),
            None if vertical is None else int(attributes.vertical_alignment),
        )
    if "layer_id" in want:
        before["layer_id"] = int(field.layer)
    if "hidden" in want:
        before["hidden"] = not bool(field.visible)
    return before


_LABELS = {
    "position": "position",
    "angle": "angle",
    "alignment": "justify",
    "layer_id": "layer",
    "hidden": "hidden",
}


def _checked_move(entry: Any) -> dict[str, Any]:  # noqa: ANN401 - caller-supplied JSON
    """One move with its types checked; keys that were not given are left out."""
    if not isinstance(entry, dict):
        raise ValueError("not an object")
    extra = sorted(set(entry) - set(_MOVE_KEYS))
    if extra:
        raise ValueError(f"unknown key(s) {', '.join(map(str, extra))}")
    want: dict[str, Any] = {}
    for key, kind in _MOVE_KEYS.items():
        value = entry.get(key)
        if value is None:
            continue
        if kind is float:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key} must be a number")
            if not math.isfinite(value):
                raise ValueError(f"{key} must be a finite number")
            value = float(value)
        elif not isinstance(value, kind):
            raise ValueError(f"{key} must be {'true or false' if kind is bool else 'text'}")
        want[key] = value
    want["reference"] = str(want.get("reference", "")).strip()
    want["field"] = str(want.get("field", "")).strip() or "Reference"
    want["relative"] = bool(want.get("relative", False))
    for key in ("layer", "justify"):
        if key in want and not want[key].strip():
            del want[key]
    if not want["reference"]:
        raise ValueError("reference is missing")
    if ("x_mm" in want) != ("y_mm" in want):
        raise ValueError("give x_mm and y_mm together")
    if not any(key in want for key in _CHANGE_KEYS):
        raise ValueError(
            f"{want['reference']}: nothing to change (give x_mm/y_mm, angle, layer, hidden "
            "or justify)"
        )
    return want


def _differences(field: Any, want: dict[str, Any]) -> list[str]:  # noqa: ANN401 - kipy Field
    """What KiCad's field does not show of the change asked for."""
    differs: list[str] = []
    attributes = field.text.attributes
    if "position" in want:
        px, py = want["position"]
        if abs(field.text.position.x - px) > 1 or abs(field.text.position.y - py) > 1:
            differs.append("position")
    if "angle" in want:
        off = abs(attributes.angle - want["angle"] % 360) % 360
        if min(off, 360 - off) > 0.01:
            differs.append("angle")
    if "alignment" in want:
        horizontal, vertical = want["alignment"]
        if int(attributes.horizontal_alignment) != horizontal or (
            vertical is not None and int(attributes.vertical_alignment) != vertical
        ):
            differs.append("justify")
    if "layer_id" in want and int(field.layer) != want["layer_id"]:
        differs.append("layer")
    if "hidden" in want and bool(field.visible) == want["hidden"]:
        differs.append("hidden")
    return differs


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
        if moves is not None and not moves:
            return "Nothing was changed. moves is empty."
        entries: list[Any] = (
            list(moves)
            if moves is not None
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
        footprints: dict[str, Any] = {}
        repeated: set[str] = set()
        for footprint in cast(Iterable[Any], get_board().get_footprints()):
            ref = str(footprint.reference_field.text.value)
            if ref in footprints:
                repeated.add(ref)
            footprints[ref] = footprint
        problems: list[str] = []
        touched: dict[str, Any] = {}
        # (reference, field name) -> what was asked of it, to check against the read-back
        asked: dict[tuple[str, str], dict[str, Any]] = {}
        already: dict[tuple[str, str], str] = {}  # fields that already had every value
        for number, entry in enumerate(entries, start=1):
            where = f"moves[{number}]" if moves is not None else "the request"
            try:
                want = _checked_move(entry)
            except ValueError as exc:
                problems.append(f"{where}: {exc}")
                continue
            ref = want["reference"]
            if ref in repeated:
                problems.append(f"{where}: more than one footprint is called '{ref}'")
                continue
            footprint = footprints.get(ref)
            if footprint is None:
                problems.append(f"{where}: no footprint '{ref}'")
                continue
            candidates = _footprint_fields(footprint)
            exact = [item for item in candidates if _field_name(item) == want["field"]]
            loose = [
                item
                for item in candidates
                if _field_name(item).casefold() == want["field"].casefold()
            ]
            matches = exact or loose
            if len(matches) != 1:
                names = ", ".join(_field_name(item) for item in candidates)
                problems.append(
                    f"{where}: {ref} has no field '{want['field']}' (it has {names})"
                    if not matches
                    else f"{where}: {ref} has {len(matches)} fields matching '{want['field']}'"
                )
                continue
            target = matches[0]
            key = (ref, _field_name(target))
            if key in asked or key in already:
                problems.append(f"{where}: {ref} {key[1]} is named twice")
                continue
            # The field as it was, to tell "KiCad ignored it" from "KiCad changed it
            # differently" afterwards. Taken from a copy so the edits below do not touch it.
            original = Field(type(target.proto)())
            original.proto.CopyFrom(target.proto)
            try:
                if "x_mm" in want:
                    px, py = mm_to_nm(want["x_mm"]), mm_to_nm(want["y_mm"])
                    if want["relative"]:
                        px, py = px + footprint.position.x, py + footprint.position.y
                    if not (
                        _NM_LIMIT[0] <= px <= _NM_LIMIT[1] and _NM_LIMIT[0] <= py <= _NM_LIMIT[1]
                    ):
                        raise ValueError(
                            f"({nm_to_mm(px):g}, {nm_to_mm(py):g}) mm is outside the area "
                            "KiCad can hold (about +-2147 mm)"
                        )
                    target.text.position = Vector2.from_xy(px, py)
                    want["position"] = (px, py)
                attributes = target.text.attributes
                if "angle" in want:
                    attributes.angle = want["angle"] % 360
                if "justify" in want:
                    horizontal, vertical = _parse_justify(want["justify"])
                    attributes.horizontal_alignment = horizontal
                    if vertical is not None:
                        attributes.vertical_alignment = vertical
                    want["alignment"] = (horizontal, vertical)
                if "layer" in want:
                    target.layer = resolve_layer(want["layer"])
                    target.text.layer = target.layer
                    want["layer_id"] = int(target.layer)
                if "hidden" in want:
                    target.visible = not want["hidden"]
            except (TypeError, ValueError, OverflowError) as exc:
                problems.append(f"{where}: {exc}")
                continue
            asked_now = {k: v for k, v in want.items() if k in _LABELS}
            want["before"] = _as_before(original, asked_now)
            want["noop"] = {
                key for key in asked_now if not _differences(original, {key: asked_now[key]})
            }
            if want["noop"] == set(asked_now):
                # Put back what was written, so a footprint sent for another of its
                # fields carries this one exactly as it was.
                target.proto.CopyFrom(original.proto)
                already[key] = f"- {ref} {_describe_field(original)}"
                continue
            touched[ref] = footprint
            asked[key] = want
        if problems:
            return "Nothing was changed. " + "; ".join(problems) + "."
        already_lines = ["Already as asked (not sent):", *already.values()] if already else []
        if not touched:
            return "\n".join(["Nothing to change.", *already_lines])
        order = list(touched)
        states, said = update_items_confirmed([touched[ref] for ref in order], board_transaction)
        state = dict(zip(order, states, strict=True))
        refused = [key for key in asked if state[key[0]] == UPDATE_REFUSED]
        said_line = f"KiCad said: {'; '.join(said)}." if said else ""
        # Read the fields back by footprint id: KiCad may clamp or skip a value.
        ids = {str(touched[ref].id.value): ref for ref in order}
        after: dict[str, Any] = {}
        try:
            for footprint in cast(Iterable[Any], get_board().get_footprints()):
                ref = ids.get(str(footprint.id.value), "")
                if ref:
                    after[ref] = footprint
        except Exception as exc:  # noqa: BLE001 - the update itself was already answered
            lines = [f"The board could not be read back after the update ({exc})."]
            if refused:
                lines.append(
                    "KiCad refused (unchanged): "
                    + ", ".join(f"{ref} {name}" for ref, name in refused)
                )
            if len(refused) < len(asked):
                lines.append(
                    "The other fields may have changed; look at the board before saving or "
                    "trying again."
                )
            if said_line:
                lines.append(said_line)
            return "\n".join(lines)
        done: list[str] = []
        partly: list[str] = []
        unchanged: list[str] = []
        unknown: list[str] = []
        unverified: list[str] = []
        for (ref, name), want in asked.items():
            now = next(
                (item for item in _footprint_fields(after[ref]) if _field_name(item) == name),
                None,
            ) if ref in after else None  # fmt: skip
            if state[ref] == UPDATE_REFUSED:
                unchanged.append(f"- {ref} {name}: refused by KiCad")
                continue
            if now is None:
                unknown.append(f"- {ref} {name}: not found on the board afterwards")
                continue
            boxes = _field_boxes(now)
            line = f"- {ref} {_describe_field(now, boxes)}"
            differs = _differences(now, want)
            before = want["before"]
            noop = want["noop"]  # asked-for values the field already had
            unchanged_now = not _differences(now, before)
            landed = [
                _LABELS[key] for key in before if key not in noop and _LABELS[key] not in differs
            ]
            if differs and state[ref] == UPDATE_UNANSWERED and not unchanged_now:
                unknown.append(
                    f"{line} -- KiCad gave no answer; differs from the request: "
                    f"{', '.join(differs)}"
                )
                continue
            if differs and unchanged_now:
                why = "KiCad gave no answer" if state[ref] == UPDATE_UNANSWERED else "KiCad kept"
                unchanged.append(f"{line} -- {why} the old values: {', '.join(differs)}")
                continue
            if differs:
                as_asked = f"as asked: {', '.join(landed)}; " if landed else ""
                partly.append(f"{line} -- {as_asked}differs from the request: {', '.join(differs)}")
                continue
            if state[ref] == UPDATE_UNANSWERED:
                line += " (KiCad gave no answer, but the board shows the change)"
            done.append(line)
            if "angle" in want and _angle_not_applied(*boxes):
                unverified.append(f"{ref} {name}")
        total = len(asked)
        if len(done) == total:
            lines = [f"Updated {total} field(s) on {len(order)} footprint(s):"]
        else:
            lines = [f"Fully updated {len(done)} of {total} field(s)."]
        lines.extend(done)
        lines.extend(already_lines)
        if partly:
            lines.append("Changed, but not entirely as asked (look before saving or retrying):")
            lines.extend(partly)
        if unknown:
            lines.append("Not known whether changed (look before saving or retrying):")
            lines.extend(unknown)
        if unchanged:
            lines.append("Not changed (the board shows the old values):")
            lines.extend(unchanged)
        if said_line:
            lines.append(said_line)
        if unverified:
            lines.append(
                "KiCad reports the new angle, but the box it draws does not match that angle "
                f"for: {', '.join(unverified)}. The text may still be drawn and saved at its "
                "old angle (KiCad builds without the footprint text angle fix do this); "
                "check after pcb_save() and a reload."
            )
        if done or partly or unknown:
            lines.append(_PERSISTENCE_HINT)
        return "\n".join(lines)

    @mcp.tool()
    @requires_kicad_running
    def pcb_place_reference_labels(
        references: list[str] | None = None,
        only_overlapping: bool = True,
        dry_run: bool = True,
        clearance_mm: float = 0.1,
        edge_clearance_mm: float = 0.3,
        reach_mm: float = 5.0,
        allow_90: bool = True,
    ) -> str:
        """Move footprint Reference labels to the nearest clear spot on the silkscreen.

        A clear spot keeps the label's box ``clearance_mm`` away from every pad on its
        side of the board (its own included), from silkscreen graphics and other labels,
        and ``edge_clearance_mm`` inside the board edge. The label stays near where it
        is, on the same side of its part when possible, at 0 or 90 degrees, centred on
        its position. Labels are placed one at a time, each clearing the ones before.

        Start with dry_run=True (the default) to see the planned moves and the labels
        that found no spot; then call again with dry_run=False to apply them through
        pcb_set_field_position. Nothing is saved until pcb_save().

        Args:
            references: Only these references. Default: every visible Reference label
                on the silkscreen.
            only_overlapping: Move only labels that now overlap a pad, silkscreen,
                another label or the board edge (the silk_overlap and
                silk_over_copper cases of DRC). False moves every chosen label that is
                not already clear with ``clearance_mm``.
            dry_run: Plan only.
            clearance_mm: Gap kept around each label.
            edge_clearance_mm: Gap kept to the board edge.
            reach_mm: How far a label may move from its part.
            allow_90: Allow labels turned 90 degrees.
        """
        for name, value in (
            ("clearance_mm", clearance_mm),
            ("edge_clearance_mm", edge_clearance_mm),
            ("reach_mm", reach_mm),
        ):
            if not math.isfinite(value) or value < 0 or value > 50:
                return f"{name} must be between 0 and 50 mm."
        board = get_board()
        footprints = list(cast(Iterable[Any], board.get_footprints()))
        silk = {int(BoardLayer.BL_F_SilkS): "F", int(BoardLayer.BL_B_SilkS): "B"}
        copper = {int(BoardLayer.BL_F_Cu): "F", int(BoardLayer.BL_B_Cu): "B"}
        # (item, kind, sides, owner reference) for one batched bounding-box request
        items: list[tuple[Any, str, tuple[str, ...], str]] = []
        labels_at: dict[str, int] = {}
        margins: dict[int, float] = {}  # pad item -> its solder-mask opening margin
        for footprint in footprints:
            ref = str(footprint.reference_field.text.value)
            for pad in footprint.definition.pads:
                if int(pad.pad_type) in (int(PadType.PT_PTH), int(PadType.PT_NPTH)):
                    sides: tuple[str, ...] = ("F", "B")
                else:
                    sides = tuple(
                        sorted(
                            {
                                copper[int(layer)]
                                for layer in pad.padstack.layers
                                if int(layer) in copper
                            }
                        )
                    )
                if sides:
                    margins[len(items)] = _mask_margin_mm(pad)
                    items.append((pad, "pad", sides, ref))
            for shape in footprint.definition.shapes:
                if int(shape.layer) in silk:
                    items.append((shape, "silk", (silk[int(shape.layer)],), ref))
            for text_field in _footprint_fields(footprint):
                if text_field.visible and int(text_field.layer) in silk:
                    kind = "label" if _field_name(text_field) == "Reference" else "text"
                    if kind == "label":
                        labels_at[ref] = len(items)
                    items.append((text_field, kind, (silk[int(text_field.layer)],), ref))
        edge_shapes: list[Any] = []
        for shape in cast(Iterable[Any], board.get_shapes()):
            if int(shape.layer) in silk:
                items.append((shape, "silk", (silk[int(shape.layer)],), ""))
            elif int(shape.layer) == int(BoardLayer.BL_Edge_Cuts):
                edge_shapes.append(shape)
        for text in cast(Iterable[Any], board.get_text()):
            if int(getattr(text, "layer", -1)) in silk:
                items.append((text, "text", (silk[int(text.layer)],), ""))
        wanted = {ref.strip() for ref in references} if references else None
        if wanted is not None:
            missing = sorted(wanted - set(labels_at))
            if missing:
                return (
                    "Nothing was changed. No visible Reference label on the silkscreen for: "
                    + ", ".join(missing)
                    + "."
                )
        targets = [ref for ref in labels_at if wanted is None or ref in wanted]
        if not targets:
            return "No Reference labels on the silkscreen to place."

        def mm_box(box: Any) -> label_place.Box:  # noqa: ANN401 - kipy Box2
            x, y = nm_to_mm(box.pos.x), nm_to_mm(box.pos.y)
            return (x, y, x + nm_to_mm(box.size.x), y + nm_to_mm(box.size.y))

        queried = [item.text if kind in ("label", "text") and isinstance(item, Field) else item
                   for item, kind, _s, _r in items]  # fmt: skip
        boxes = list(board.get_item_bounding_box(queried)) if queried else []
        edge_boxes = [
            mm_box(b) for b in (board.get_item_bounding_box(edge_shapes) if edge_shapes else [])
            if b is not None
        ]  # fmt: skip
        outline = label_place.union(edge_boxes)
        if outline is None:
            return "The board has no Edge.Cuts outline to keep labels inside."
        holes = label_place.Obstacles()
        for edge in edge_boxes:
            # Shapes wholly inside the outline are cut-outs.
            if (
                edge[0] > outline[0]
                and edge[1] > outline[1]
                and edge[2] < outline[2]
                and edge[3] < outline[3]
            ):
                holes.add(edge, "a board cut-out")
        obstacles = {"F": label_place.Obstacles(), "B": label_place.Obstacles()}
        body: dict[str, list[label_place.Box]] = {}
        found: dict[int, label_place.Box] = {}
        for index, ((item, kind, sides, ref), box) in enumerate(zip(items, boxes, strict=True)):
            if box is None:
                continue
            found[index] = mm_box(box)
            if index in margins:
                # The silkscreen has to clear the mask opening, not just the copper.
                found[index] = label_place.grow(found[index], margins[index])
            pieces = [found[index]]
            if kind == "silk" and isinstance(item, BoardRectangle):
                # An outline: its four sides, not the area it frames.
                x1, y1, x2, y2 = found[index]
                w = max(_stroke_mm(item), 0.12)
                pieces = [
                    (x1, y1, x2, y1 + w),
                    (x1, y2 - w, x2, y2),
                    (x1, y1, x1 + w, y2),
                    (x2 - w, y1, x2, y2),
                ]
            if kind in ("pad", "silk") and ref:
                body.setdefault(ref, []).extend(pieces)
            if kind == "label":
                continue  # added below, as labels
            owner = {
                "pad": f"pad of {ref}",
                "silk": f"silkscreen of {ref}" if ref else "board silkscreen",
                "text": f"text of {ref}" if ref else "board text",
            }[kind]
            for side in sides:
                for piece in pieces:
                    obstacles[side].add(piece, owner)
        labels: dict[str, label_place.Label] = {}
        for ref, index in labels_at.items():
            if index not in found:
                continue
            text_field = items[index][0]
            side = items[index][2][0]
            drawn_box = found[index]
            drawn = float(text_field.text.attributes.angle) % 180
            upright = 90.0 if abs(drawn - 90) < 1 else 0.0
            wide, high = drawn_box[2] - drawn_box[0], drawn_box[3] - drawn_box[1]
            length, height = (high, wide) if upright == 90.0 else (wide, high)
            centre = ((drawn_box[0] + drawn_box[2]) / 2, (drawn_box[1] + drawn_box[3]) / 2)
            label = label_place.Label(
                ref, side, centre, upright, length, height, label_place.union(body.get(ref, []))
            )
            label.key = obstacles[side].add(drawn_box, f"label {ref}")
            labels[ref] = label
        inside = label_place.grow(outline, -edge_clearance_mm)
        chosen: list[str] = []
        for ref in targets:
            if ref not in labels:
                continue
            label = labels[ref]
            if only_overlapping and label.key is not None:
                obstacles[label.side].remove(label.key)
                why = label_place.is_clear(
                    label, label.box(*label.centre, label.angle), obstacles[label.side],
                    inside, holes, 0.0,
                )  # fmt: skip
                label.key = obstacles[label.side].add(
                    label.box(*label.centre, label.angle), f"label {ref}"
                )
                if why is None:
                    continue
            chosen.append(ref)
        if not chosen:
            return f"All {len(targets)} chosen label(s) are already clear; nothing to move."
        angles = (0.0, 90.0) if allow_90 else (0.0,)
        plans = [
            label_place.place(
                labels[ref], obstacles[labels[ref].side], outline, holes,
                clearance=clearance_mm, edge_clearance=edge_clearance_mm, reach=reach_mm,
                angles=angles,
            )
            for ref in chosen
        ]  # fmt: skip
        moving = [p for p in plans if p.new is not None and p.reason != "already clear"]
        stuck = [p for p in plans if p.new is None]
        clear = [p for p in plans if p.reason == "already clear"]
        lines = [
            f"{'Planned' if dry_run else 'Moving'} {len(moving)} label(s); "
            f"{len(clear)} already clear; {len(stuck)} without a clear spot."
        ]
        for plan in moving:
            if plan.new is None:
                continue
            lines.append(
                f"- {plan.reference}: ({plan.old[0]:.3f}, {plan.old[1]:.3f}) {plan.old_angle:g} deg"
                f" -> ({plan.new[0]:.3f}, {plan.new[1]:.3f}) {plan.angle:g} deg,"
                f" {plan.moved_mm:.2f} mm{f' -- {plan.reason}' if plan.reason else ''}"
            )
        if stuck:
            lines.append("No clear spot (move these by hand, or allow a longer reach):")
            for plan in stuck:
                blockers = (
                    f"; blocked mostly by {', '.join(plan.blockers)}" if plan.blockers else ""
                )
                lines.append(f"- {plan.reference}: {plan.reason}{blockers}")
        if dry_run or not moving:
            if dry_run and moving:
                lines.append(
                    "Dry run: nothing was changed. Call again with dry_run=False to apply."
                )
            return "\n".join(lines)
        moves: list[dict[str, Any]] = []
        for plan in moving:
            if plan.new is None:
                continue
            moves.append(
                {
                    "reference": plan.reference,
                    "x_mm": round(plan.new[0], 4),
                    "y_mm": round(plan.new[1], 4),
                    "angle": plan.angle,
                    "justify": "center center",
                }
            )
        applied = pcb_set_field_position(moves=moves)
        return "\n".join([*lines, "", applied])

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
