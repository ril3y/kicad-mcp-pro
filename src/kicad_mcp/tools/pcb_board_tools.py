"""PCB board tools: import netlist, stackup, net classes, fab rules, tidy text, save, refill."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, cast

from kipy.board_types import (
    BoardItem,
)
from kipy.geometry import Vector2
from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..connection import (
    PERSISTENCE_HINT as _PERSISTENCE_HINT,
)
from ..connection import (
    board_transaction,
    get_board,
)
from ..models.common import _FootprintLike
from .schematic_transfer import _parse_netlist_text as _parse_netlist_text  # re-export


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
