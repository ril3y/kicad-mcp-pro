"""Schematic hierarchy and text tools: sheets, hierarchical and global labels, text."""

from __future__ import annotations

import structlog
from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..ipc.runtime_gate import (
    build_global_label_proto,
    build_hierarchical_label_proto,
    build_text_proto,
    build_textbox_proto,
    route_schematic_create,
)
from ..models.schematic import (
    CreateSheetInput,
    GetSheetInfoInput,
    GlobalLabelInput,
    HierarchicalLabelInput,
)
from . import _schematic_hardening as hardening
from .schematic import (
    DEFAULT_SHEET_HEIGHT_MM,
    DEFAULT_SHEET_WIDTH_MM,
    _attach_snap_warning,
    _get_schematic_file,
    _hardening_error_response,
    _load_kicad_schematic,
    _post_write_validation_failure_response,
    _project_name,
    _reload_schematic,
    _snap_connection_point,
    _snap_line,
    _snap_notice,
    _snap_point,
)

logger = structlog.get_logger(__name__)


def register(mcp: FastMCP) -> None:
    """Register the schematic sheet and text tools."""

    @mcp.tool()
    def sch_create_sheet(
        name: str,
        filename: str,
        x_mm: float,
        y_mm: float,
        snap_to_grid: bool = True,
    ) -> str:
        """Create a child schematic sheet and add it to the active top-level schematic."""
        payload = CreateSheetInput(
            name=name,
            filename=filename,
            x_mm=x_mm,
            y_mm=y_mm,
            snap_to_grid=snap_to_grid,
        )
        try:
            from kicad_sch_api import create_schematic
        except Exception as exc:
            logger.warning("schematic_create_sheet_dependency_missing", error=str(exc))
            return "kicad-sch-api is unavailable, so child sheet creation could not run."

        top_schematic_path = _get_schematic_file()
        sheet_x, sheet_y = _snap_point(payload.x_mm, payload.y_mm, payload.snap_to_grid)
        snap_note = _snap_notice((payload.x_mm, payload.y_mm), (sheet_x, sheet_y))
        child_name = payload.filename
        if not child_name.endswith(".kicad_sch"):
            child_name = f"{child_name}.kicad_sch"
        child_path = top_schematic_path.parent / child_name
        child_path.parent.mkdir(parents=True, exist_ok=True)

        cfg = get_config()
        try:
            hardening.raise_if_locked(top_schematic_path, getattr(cfg, "project_file", None))
            backup_path = hardening.create_backup(top_schematic_path, "sch_create_sheet")
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)

        try:
            schematic = _load_kicad_schematic(top_schematic_path)
            if schematic.sheets.get_sheet_by_name(payload.name) is not None:
                return f"Sheet '{payload.name}' already exists."
            if not child_path.exists():
                child_schematic = create_schematic(payload.name)
                child_schematic.save(child_path, preserve_format=True)
            schematic.add_sheet(
                payload.name,
                str(child_path.relative_to(top_schematic_path.parent)).replace("\\", "/"),
                (sheet_x, sheet_y),
                (DEFAULT_SHEET_WIDTH_MM, DEFAULT_SHEET_HEIGHT_MM),
                project_name=_project_name(),
            )
            schematic.save(top_schematic_path, preserve_format=True)
        except Exception as exc:
            logger.warning(
                "schematic_create_sheet_failed",
                name=payload.name,
                filename=str(child_path),
                error=str(exc),
            )
            hardening.restore_backup(backup_path, top_schematic_path)
            return f"Could not create child sheet '{payload.name}': {exc}"

        cli_path = getattr(cfg, "kicad_cli", None)
        if cli_path is not None:
            ok, message = hardening.parse_validate_schematic(top_schematic_path, cli_path)
            if not ok:
                hardening.restore_backup(backup_path, top_schematic_path)
                return _post_write_validation_failure_response(backup_path, message)

        result = _reload_schematic()
        detail = f"Created child sheet '{payload.name}' -> {child_path.name}."
        if snap_note:
            detail = f"{detail}\n{snap_note}"
        return _attach_snap_warning(f"{result}\n{detail}", payload.snap_to_grid)

    @mcp.tool()
    def sch_add_hierarchical_label(
        text: str,
        x_mm: float,
        y_mm: float,
        shape: str = "input",
        rotation: int = 0,
        snap_to_grid: bool = True,
    ) -> str:
        """Add a hierarchical label over IPC; raises if eeschema IPC is unavailable.

        ``shape`` and ``rotation`` are accepted for API parity but the
        master ``HierarchicalLabel`` proto does not yet expose those
        fields — the IPC-placed label is always a horizontal input.
        """
        payload = HierarchicalLabelInput(
            text=text,
            x_mm=x_mm,
            y_mm=y_mm,
            shape=shape,
            rotation=rotation,
            snap_to_grid=snap_to_grid,
        )
        label_x, label_y = _snap_connection_point(payload.x_mm, payload.y_mm, payload.snap_to_grid)
        snap_note = _snap_notice((payload.x_mm, payload.y_mm), (label_x, label_y))
        proto = build_hierarchical_label_proto(label_x, label_y, payload.text)
        outcome = route_schematic_create([proto])
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_add_global_label(
        text: str,
        x_mm: float,
        y_mm: float,
        shape: str = "bidirectional",
        rotation: int = 0,
        snap_to_grid: bool = True,
    ) -> str:
        """Add a global label over IPC; raises if eeschema IPC is unavailable.

        ``shape`` and ``rotation`` are accepted for API parity but the
        master ``GlobalLabel`` proto does not yet expose those fields —
        the IPC-placed label is always horizontal/bidirectional.
        """
        payload = GlobalLabelInput(
            text=text,
            x_mm=x_mm,
            y_mm=y_mm,
            shape=shape,
            rotation=rotation,
            snap_to_grid=snap_to_grid,
        )
        label_x, label_y = _snap_connection_point(payload.x_mm, payload.y_mm, payload.snap_to_grid)
        snap_note = _snap_notice((payload.x_mm, payload.y_mm), (label_x, label_y))
        proto = build_global_label_proto(label_x, label_y, payload.text)
        outcome = route_schematic_create([proto])
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_add_text(
        text: str,
        x_mm: float,
        y_mm: float,
        size_mm: float = 1.27,
        snap_to_grid: bool = True,
    ) -> str:
        """Add a free-floating schematic text note via IPC.

        For multi-line notes use ``\\n`` in ``text``. For a bordered box,
        use ``sch_add_textbox``. Anchor point is left-aligned, vertically
        centered on ``(x_mm, y_mm)``.
        """
        tx, ty = _snap_point(x_mm, y_mm, snap_to_grid)
        snap_note = _snap_notice((x_mm, y_mm), (tx, ty))
        proto = build_text_proto(tx, ty, text, size_mm=size_mm)
        outcome = route_schematic_create([proto])
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_add_textbox(
        text: str,
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
        size_mm: float = 1.27,
        snap_to_grid: bool = True,
    ) -> str:
        """Add a bordered schematic text box (annotated note) via IPC.

        Top-left and bottom-right corners define the box. Text is
        left-aligned, top-anchored, with a small interior margin so it
        doesn't crash into the border. Good for design notes like
        "R_PROG=10k → 100mA charge" or "V_in max 6V".
        """
        box_x1, box_y1, box_x2, box_y2 = _snap_line(x1_mm, y1_mm, x2_mm, y2_mm, snap_to_grid)
        snap_note = _snap_notice((x1_mm, y1_mm, x2_mm, y2_mm), (box_x1, box_y1, box_x2, box_y2))
        proto = build_textbox_proto(box_x1, box_y1, box_x2, box_y2, text, size_mm=size_mm)
        outcome = route_schematic_create([proto])
        combined = f"{outcome}\n{snap_note}" if snap_note else outcome
        return _attach_snap_warning(combined, snap_to_grid)

    @mcp.tool()
    def sch_set_active_sheet(sheet: str = "") -> str:
        """Choose which sheet later schematic edits go to.

        Symbols, wires, labels and other items added over IPC land on this sheet until it is
        changed. The choice lasts for the server session.

        Args:
            sheet: A child sheet name ("Power 3V3") or path ("/Power 3V3/"). Leave empty or pass
                "/" for the root sheet.
        """
        from kicad_mcp.ipc.runtime_gate import (
            _open_schematic_for_ipc,
            get_active_sheet,
            set_active_sheet,
        )

        previous = get_active_sheet()
        set_active_sheet(sheet)
        if not get_active_sheet():
            # Root is the default, so it is always selected; say whether KiCad confirmed it.
            try:
                _open_schematic_for_ipc()
            except Exception as exc:
                return (
                    "Active sheet: / (root), not confirmed in KiCad, so schematic edits "
                    f"will be refused until it is: {exc}"
                )
            return "Active sheet: / (root). Schematic edits go to the root sheet."
        try:
            _open_schematic_for_ipc()
        except Exception as exc:
            set_active_sheet(previous)
            return f"Active sheet not changed: {exc}"
        return (
            f"Active sheet: {get_active_sheet()}. Schematic edits over IPC go to this sheet "
            "until sch_set_active_sheet() is called again."
        )

    @mcp.tool()
    def sch_list_sheets() -> str:
        """List child sheets from the active top-level schematic."""
        sch_file = _get_schematic_file()
        try:
            schematic = _load_kicad_schematic(sch_file)
            hierarchy = schematic.sheets.get_sheet_hierarchy()
        except Exception as exc:
            logger.warning(
                "schematic_list_sheets_failed",
                schematic_file=str(sch_file),
                error=str(exc),
            )
            return f"Could not inspect sheet hierarchy: {exc}"

        children = hierarchy.get("root", {}).get("children", [])
        if not children:
            return "The active schematic has no child sheets."

        lines = [f"Child sheets ({len(children)} total):"]
        for child in children:
            position = child.get("position")
            size = child.get("size")
            lines.append(
                f"- {child.get('name')} -> {child.get('filename')} "
                f"@ ({float(position.x):.2f}, {float(position.y):.2f}) "
                f"size=({float(size.x):.2f}, {float(size.y):.2f})"
            )
        return "\n".join(lines)

    @mcp.tool()
    def sch_get_sheet_info(sheet_name: str) -> str:
        """Return metadata for a specific child sheet."""
        payload = GetSheetInfoInput(sheet_name=sheet_name)
        sch_file = _get_schematic_file()
        try:
            schematic = _load_kicad_schematic(sch_file)
            info = schematic.sheets.get_sheet_by_name(payload.sheet_name)
        except Exception as exc:
            logger.warning(
                "schematic_get_sheet_info_failed",
                schematic_file=str(sch_file),
                sheet_name=payload.sheet_name,
                error=str(exc),
            )
            return f"Could not inspect sheet '{payload.sheet_name}': {exc}"

        if info is None:
            return f"Sheet '{payload.sheet_name}' was not found."

        pins = info.get("pins", [])
        position = info.get("position", {})
        size = info.get("size", {})
        lines = [f"Sheet '{payload.sheet_name}'"]
        lines.append(f"- File: {info.get('filename')}")
        lines.append(
            "- Position: "
            f"({float(position.get('x', 0.0)):.2f}, {float(position.get('y', 0.0)):.2f}) mm"
        )
        lines.append(
            "- Size: "
            f"({float(size.get('width', 0.0)):.2f}, {float(size.get('height', 0.0)):.2f}) mm"
        )
        lines.append(f"- Page: {info.get('page_number', '?')}")
        lines.append(f"- Pins: {len(pins)}")
        return "\n".join(lines)
