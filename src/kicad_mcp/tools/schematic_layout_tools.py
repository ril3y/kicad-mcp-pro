"""Schematic layout tools: auto place, bounding boxes, free placement, sheet size."""

from __future__ import annotations

import math
import re

import structlog
from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..models.schematic import (
    AutoPlaceSymbolsInput,
)
from . import _schematic_hardening as hardening
from .metadata import headless_compatible
from .schematic import (
    _FUNCTIONAL_ZONES,
    _SHEET_MARGIN_MM,
    _SYMBOL_HALF_H_MM,
    _SYMBOL_HALF_W_MM,
    _ZONE_MAX_COLS,
    AUTO_LAYOUT_COLUMN_SPACING_MM,
    AUTO_LAYOUT_ORIGIN_X_MM,
    AUTO_LAYOUT_ORIGIN_Y_MM,
    AUTO_LAYOUT_ROW_SPACING_MM,
    PAPER_SIZES_MM,
    _classify_symbol,
    _estimate_occupied_cells,
    _functional_zone_origin,
    _get_schematic_file,
    _hardening_error_response,
    _hardening_tool_context,
    _keepout_occupied_cells,
    _load_kicad_schematic,
    _next_free_cell,
    _normalize_anchor_refs,
    _post_write_validation_failure_response,
    _read_sheet_paper,
    _reload_schematic,
    _sheet_usable_cols,
    _sheet_usable_rows,
    _snap_point,
    _symbol_bbox_bounds,
    parse_schematic_file,
    transactional_write,
)

logger = structlog.get_logger(__name__)


def register(mcp: FastMCP) -> None:
    """Register the schematic layout tools."""

    @mcp.tool()
    def sch_auto_place_symbols(
        symbol_list: list[str] | None = None,
        strategy: str = "cluster",
    ) -> str:
        """Auto-place selected references using deterministic cluster, linear, or star layouts.

        Unlike the legacy behaviour, this version reads all already-placed symbols
        first and avoids placing new symbols on top of them.  Fixed/already-placed
        symbols that are not in ``symbol_list`` are treated as immovable obstacles.
        """
        payload = AutoPlaceSymbolsInput(symbol_list=symbol_list or [], strategy=strategy)
        sch_file = _get_schematic_file()
        cfg = get_config()
        try:
            hardening.raise_if_locked(sch_file, getattr(cfg, "project_file", None))
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)
        try:
            schematic = _load_kicad_schematic(sch_file)
        except Exception as exc:
            logger.warning(
                "schematic_auto_place_load_failed",
                schematic_file=str(sch_file),
                error=str(exc),
            )
            return f"Could not load the active schematic for auto-placement: {exc}"

        sch_data = parse_schematic_file(sch_file)
        all_syms = sch_data["symbols"] + sch_data["power_symbols"]

        requested = payload.symbol_list or [str(sym["reference"]) for sym in sch_data["symbols"]]
        if not requested:
            return "The active schematic contains no symbols to auto-place."

        requested_set = set(requested)

        # Symbols NOT being moved are fixed obstacles.
        fixed_syms = [s for s in all_syms if str(s.get("reference", "")) not in requested_set]
        occupied = _estimate_occupied_cells(fixed_syms)

        placed = 0
        missing: list[str] = []
        radius_mm = AUTO_LAYOUT_COLUMN_SPACING_MM * 2
        center_x = AUTO_LAYOUT_ORIGIN_X_MM + AUTO_LAYOUT_COLUMN_SPACING_MM
        center_y = AUTO_LAYOUT_ORIGIN_Y_MM + AUTO_LAYOUT_ROW_SPACING_MM

        for index, reference in enumerate(requested):
            component = schematic.components.get(reference)
            if component is None:
                missing.append(reference)
                continue

            if payload.strategy == "linear":
                # Find next free cell along a single row
                x, y = _next_free_cell(
                    occupied,
                    start_col=index,
                    start_row=0,
                    max_cols=24,
                )
            elif payload.strategy == "star":
                if index == 0:
                    x = center_x
                    y = center_y
                    # Mark centre cell occupied
                    col = int(round((x - AUTO_LAYOUT_ORIGIN_X_MM) / AUTO_LAYOUT_COLUMN_SPACING_MM))
                    row = int(round((y - AUTO_LAYOUT_ORIGIN_Y_MM) / AUTO_LAYOUT_ROW_SPACING_MM))
                    occupied.add((col, row))
                else:
                    angle = ((index - 1) / max(len(requested) - 1, 1)) * (2 * math.pi)
                    raw_x = center_x + (radius_mm * math.cos(angle))
                    raw_y = center_y + (radius_mm * math.sin(angle))
                    # Snap to nearest free cell
                    col = int(
                        round((raw_x - AUTO_LAYOUT_ORIGIN_X_MM) / AUTO_LAYOUT_COLUMN_SPACING_MM)
                    )
                    row = int(round((raw_y - AUTO_LAYOUT_ORIGIN_Y_MM) / AUTO_LAYOUT_ROW_SPACING_MM))
                    x, y = _next_free_cell(occupied, start_col=col, start_row=row)
            else:
                # cluster: row-major grid, skip occupied cells
                x, y = _next_free_cell(occupied)

            snapped_x, snapped_y = _snap_point(x, y, True)
            component.move(snapped_x, snapped_y)
            placed += 1

        try:
            backup_path = hardening.create_backup(sch_file, "sch_auto_place_symbols")
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)
        try:
            schematic.save(sch_file, preserve_format=True)
        except Exception as exc:
            logger.warning(
                "schematic_auto_place_save_failed",
                schematic_file=str(sch_file),
                error=str(exc),
            )
            hardening.restore_backup(backup_path, sch_file)
            return f"Could not save auto-placement changes: {exc}"

        cli_path = getattr(cfg, "kicad_cli", None)
        if cli_path is not None:
            ok, message = hardening.parse_validate_schematic(sch_file, cli_path)
            if not ok:
                hardening.restore_backup(backup_path, sch_file)
                return _post_write_validation_failure_response(backup_path, message)

        result = _reload_schematic()
        missing_suffix = f" Missing: {', '.join(missing)}." if missing else ""
        return (
            f"{result}\n"
            f"Auto-placed {placed} symbol(s) using the {payload.strategy} strategy. "
            f"Overlap-aware placement respected {len(fixed_syms)} fixed obstacle(s)."
            f"{missing_suffix}"
        )

    @mcp.tool()
    @headless_compatible
    def sch_get_bounding_boxes() -> str:
        """Return the estimated bounding box of every symbol in the active schematic.

        Use this before calling sch_add_symbol or sch_build_circuit to understand
        which areas of the schematic sheet are already occupied.  The bounding boxes
        are heuristic estimates (KiCad does not expose exact extents via the file API)
        but are conservative enough to avoid overlap in practice.

        Returns:
            A table of all symbols with their centre position and estimated
            bounding-box corners (x_min, y_min, x_max, y_max) in mm, plus an
            occupied-area summary.
        """
        sch_file = _get_schematic_file()
        sch_data = parse_schematic_file(sch_file)
        all_syms = sch_data["symbols"] + sch_data["power_symbols"]

        if not all_syms:
            return "The active schematic contains no symbols."

        lines = [
            f"Schematic bounding boxes ({len(all_syms)} symbols):",
            (
                f"{'Ref':<10} {'Value':<16} {'X':>8} {'Y':>8} "
                f"{'X_min':>8} {'Y_min':>8} {'X_max':>8} {'Y_max':>8}"
            ),
            "-" * 76,
        ]
        extents: list[tuple[float, float, float, float]] = []
        for sym in all_syms:
            ref = str(sym.get("reference", "?"))
            val = str(sym.get("value", ""))[:16]
            x = float(sym.get("x", sym.get("x_mm", 0.0)) or 0.0)
            y = float(sym.get("y", sym.get("y_mm", 0.0)) or 0.0)
            x_min, y_min, x_max, y_max = _symbol_bbox_bounds(sym)
            extents.append((x_min, y_min, x_max, y_max))
            lines.append(
                f"{ref:<10} {val:<16} {x:>8.2f} {y:>8.2f} "
                f"{x_min:>8.2f} {y_min:>8.2f} {x_max:>8.2f} {y_max:>8.2f}"
            )

        if extents:
            lines += [
                "",
                f"Sheet occupied region: X=[{min(item[0] for item in extents):.1f}, "
                f"{max(item[2] for item in extents):.1f}] "
                f"Y=[{min(item[1] for item in extents):.1f}, "
                f"{max(item[3] for item in extents):.1f}] mm",
                "Tip: use sch_find_free_placement to get safe coordinates for new symbols.",
            ]

        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def sch_find_free_placement(
        count: int = 1,
        cell_width_mm: float = AUTO_LAYOUT_COLUMN_SPACING_MM,
        cell_height_mm: float = AUTO_LAYOUT_ROW_SPACING_MM,
        keepout_regions: list[tuple[float, float, float, float]] | None = None,
    ) -> str:
        """Find N collision-free placement coordinates for new symbols.

        Reads the current schematic, builds an occupancy grid from all existing
        symbols, and returns ``count`` coordinate pairs that do not overlap with
        any placed symbol.  Call this before sch_add_symbol to get safe (x, y)
        values.

        Args:
            count: Number of free coordinate slots to return (default 1, max 64).
            cell_width_mm: Grid cell width in mm (default 25.4 — one 10-mil grid unit).
            cell_height_mm: Grid cell height in mm (default 17.78).
            keepout_regions: Optional rectangular keepouts as
                ``[(x_min, y_min, x_max, y_max), ...]`` in mm.

        Returns:
            A list of (x_mm, y_mm) coordinate pairs, one per requested slot.
        """
        count = max(1, min(count, 64))
        sch_file = _get_schematic_file()
        sch_data = parse_schematic_file(sch_file)
        all_syms = sch_data["symbols"] + sch_data["power_symbols"]

        occupied = _estimate_occupied_cells(all_syms, cell_w=cell_width_mm, cell_h=cell_height_mm)
        keepouts = keepout_regions or []
        if keepouts:
            occupied.update(
                _keepout_occupied_cells(
                    keepouts,
                    cell_w=cell_width_mm,
                    cell_h=cell_height_mm,
                )
            )

        coords: list[tuple[float, float]] = []
        for _ in range(count):
            x, y = _next_free_cell(
                occupied,
                cell_w=cell_width_mm,
                cell_h=cell_height_mm,
            )
            coords.append((round(x, 4), round(y, 4)))

        lines = [
            f"Free placement coordinates ({count} slot(s) requested, "
            f"{len(all_syms)} existing symbol(s) avoided, "
            f"{len(keepouts)} keepout region(s) respected):",
        ]
        for i, (x, y) in enumerate(coords, start=1):
            lines.append(f"  Slot {i}: x_mm={x}, y_mm={y}")
        lines.append("\nPass these coordinates directly to sch_add_symbol(x_mm=..., y_mm=...).")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def sch_set_sheet_size(
        paper: str = "A3",
    ) -> str:
        """Change the schematic sheet (paper) size.

        Use this when the current sheet is too small to fit all symbols — for
        example after ``sch_auto_place_functional`` warns that symbols were
        placed outside the sheet boundary, or when you receive a screenshot
        showing components outside the red sheet border.

        Supported sizes (landscape): A4, A3, A2, A1, A0, A (letter), B, C, D, E,
        USLetter, USLegal.

        After resizing you should call ``sch_auto_place_functional`` again so
        that symbols are re-distributed across the larger sheet.

        Args:
            paper: Target paper size keyword (default "A3").

        Returns:
            Confirmation with old and new dimensions.
        """
        paper = paper.strip()
        if paper not in PAPER_SIZES_MM:
            available = ", ".join(sorted(PAPER_SIZES_MM))
            return f"Unknown paper size '{paper}'. Available sizes: {available}."

        sch_file = _get_schematic_file()
        try:
            text = sch_file.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            return f"Could not read schematic file: {exc}"

        # Find existing paper declaration
        old_paper = _read_sheet_paper(sch_file)
        old_w, old_h = PAPER_SIZES_MM.get(old_paper, (0.0, 0.0))
        new_w, new_h = PAPER_SIZES_MM[paper]

        # Replace or insert paper line
        if re.search(r'\(paper\s+"[^"]*"', text):
            new_text = re.sub(
                r'\(paper\s+"[^"]*"\)',
                f'(paper "{paper}")',
                text,
            )
        else:
            # Insert after the kicad_sch opening tag
            new_text = re.sub(
                r"(\(kicad_sch[^\n]*\n)",
                rf'\1  (paper "{paper}")\n',
                text,
                count=1,
            )

        if new_text == text:
            return f"Sheet is already '{paper}' ({new_w:.0f} x {new_h:.0f} mm). No change made."

        try:
            with _hardening_tool_context("sch_set_sheet_size"):
                transactional_write(lambda _current: new_text)
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)
        except Exception as exc:
            return f"Could not write schematic file: {exc}"

        result = _reload_schematic()
        usable_cols = _sheet_usable_cols(paper)
        usable_rows = _sheet_usable_rows(paper)
        return (
            f"{result}\n"
            f"Sheet resized: {old_paper} ({old_w:.0f}x{old_h:.0f} mm) "
            f"-> {paper} ({new_w:.0f}x{new_h:.0f} mm).\n"
            f"Usable grid: {usable_cols} columns x {usable_rows} rows "
            f"(origin {AUTO_LAYOUT_ORIGIN_X_MM} mm, margin {_SHEET_MARGIN_MM} mm).\n"
            f"Tip: run sch_auto_place_functional to redistribute symbols on the new sheet."
        )

    @mcp.tool()
    @headless_compatible
    def sch_auto_resize_sheet() -> str:
        """Automatically grow the sheet to fit all currently placed symbols.

        Reads the bounding box of all placed symbols and selects the smallest
        standard paper size (A4 → A3 → A2 → A1) that contains them with the
        configured margin.  If the current sheet already fits, reports that no
        change is needed.

        Returns:
            The chosen paper size and new dimensions, or a message if the
            current size is already sufficient.
        """
        sch_file = _get_schematic_file()
        sch_data = parse_schematic_file(sch_file)
        all_syms = sch_data["symbols"] + sch_data["power_symbols"]

        if not all_syms:
            return "No symbols found — sheet size unchanged."

        xs = [float(s.get("x", s.get("x_mm", 0.0)) or 0.0) for s in all_syms]
        ys = [float(s.get("y", s.get("y_mm", 0.0)) or 0.0) for s in all_syms]

        required_w = max(xs) + _SYMBOL_HALF_W_MM + _SHEET_MARGIN_MM
        required_h = max(ys) + _SYMBOL_HALF_H_MM + _SHEET_MARGIN_MM

        # Pick smallest standard size (in landscape) that fits
        candidates = ["A4", "A3", "A2", "A1", "A0", "B", "C", "D", "E"]
        chosen = None
        for size in candidates:
            w, h = PAPER_SIZES_MM[size]
            if w >= required_w and h >= required_h:
                chosen = size
                break

        current_paper = _read_sheet_paper(sch_file)
        cur_w, cur_h = PAPER_SIZES_MM.get(current_paper, PAPER_SIZES_MM["A4"])

        if chosen is None:
            return (
                f"Symbols span {required_w:.0f} x {required_h:.0f} mm — "
                "no standard size is large enough.  Consider splitting into "
                "hierarchical sheets (sch_create_sheet)."
            )

        if chosen == current_paper:
            return (
                f"Current sheet '{current_paper}' ({cur_w:.0f}x{cur_h:.0f} mm) "
                f"already fits all symbols (required {required_w:.0f}x{required_h:.0f} mm)."
            )

        # Delegate to sch_set_sheet_size logic
        return str(sch_set_sheet_size(paper=chosen))

    @mcp.tool()
    @headless_compatible
    def sch_auto_place_functional(
        symbol_list: list[str] | None = None,
        anchor_ref: str | list[str] | None = None,
    ) -> str:
        """Place schematic symbols into semantically meaningful zones on the sheet.

        Unlike the basic ``sch_auto_place_symbols`` which uses a plain grid,
        this tool categorises each symbol by its **function** (MCU, connector,
        power IC, sensor, passive, protection …) and places it in the
        corresponding region of the schematic sheet.  The result is a readable,
        professionally structured schematic with logical signal flow
        (connectors on the left, processing in the centre, power/decoupling at
        the bottom).

        Zone layout (column × row, each cell = 25.4 × 17.78 mm)::

            Col →    0-2          3-5          6-8
            Row 0:   connectors   MCU          UI/LED/SW
            Row 3:   power IC     sensors/IC   protection
            Row 5:   power_pass   passives     transistors/filter
            Row 7:   test points  ---          misc

        The actual sheet size is read from the schematic file.  If the symbol
        count would overflow the current sheet, a warning is appended
        recommending ``sch_auto_resize_sheet`` to switch to a larger format
        (A3, A2, …) before re-running this tool.

        Symbols already placed (not in ``symbol_list``) are treated as fixed
        obstacles and will not be overwritten.  Within each zone, symbols are
        arranged in a compact row-major sub-grid.

        Args:
            symbol_list: Optional list of reference designators to place.  If
                omitted, all symbols in the schematic are placed.
            anchor_ref: Optional single reference or list of references to keep
                fixed while re-placing the remaining symbols around them.

        Returns:
            A summary showing how many symbols were placed per functional zone,
            plus an overflow warning if the sheet is too small.
        """
        sch_file = _get_schematic_file()
        try:
            schematic = _load_kicad_schematic(sch_file)
        except Exception as exc:
            return f"Could not load the active schematic for functional placement: {exc}"

        sch_data = parse_schematic_file(sch_file)
        all_syms = sch_data["symbols"] + sch_data["power_symbols"]

        requested: list[str] = symbol_list or [str(s["reference"]) for s in sch_data["symbols"]]
        if not requested:
            return "The active schematic contains no symbols to place."

        from .project import load_design_intent

        design_intent = load_design_intent()
        functional_spacing_mm = design_intent.functional_spacing_mm
        anchor_refs = _normalize_anchor_refs(anchor_ref)
        anchor_set = set(anchor_refs)

        requested_set = set(requested)
        paper = _read_sheet_paper(sch_file)
        max_cols = _sheet_usable_cols(paper)
        max_rows = _sheet_usable_rows(paper)
        sheet_w, sheet_h = PAPER_SIZES_MM.get(paper, PAPER_SIZES_MM["A4"])

        # Fixed obstacles — symbols we are NOT moving
        fixed_syms = [
            s
            for s in all_syms
            if str(s.get("reference", "")) not in requested_set
            or str(s.get("reference", "")) in anchor_set
        ]
        global_occupied = _estimate_occupied_cells(fixed_syms)

        # Per-zone occupancy
        zone_occupied: dict[str, set[tuple[int, int]]] = {z: set() for z in _FUNCTIONAL_ZONES}

        # Build symbol metadata lookup
        sym_meta: dict[str, dict[str, str]] = {}
        for s in sch_data["symbols"]:
            ref = str(s.get("reference", ""))
            sym_meta[ref] = {
                "value": str(s.get("value", "")),
                "lib_id": str(s.get("lib_id", "")),
            }

        anchored_preserved = [
            ref for ref in anchor_refs if ref in requested_set and schematic.components.get(ref)
        ]
        for symbol in fixed_syms:
            reference = str(symbol.get("reference", ""))
            category = _classify_symbol(
                ref=reference,
                value=sym_meta.get(reference, {}).get("value", ""),
                lib_id=sym_meta.get(reference, {}).get("lib_id", ""),
            )
            x = float(symbol.get("x", symbol.get("x_mm", 0.0)) or 0.0)
            y = float(symbol.get("y", symbol.get("y_mm", 0.0)) or 0.0)
            col = int(round((x - AUTO_LAYOUT_ORIGIN_X_MM) / AUTO_LAYOUT_COLUMN_SPACING_MM))
            row = int(round((y - AUTO_LAYOUT_ORIGIN_Y_MM) / AUTO_LAYOUT_ROW_SPACING_MM))
            zone_occupied.setdefault(category, set()).add((col, row))

        placed = 0
        overflow_count = 0
        missing: list[str] = []
        zone_counts: dict[str, int] = {}

        for reference in requested:
            if reference in anchor_set:
                continue
            component = schematic.components.get(reference)
            if component is None:
                missing.append(reference)
                continue

            meta = sym_meta.get(reference, {})
            category = _classify_symbol(
                ref=reference,
                value=meta.get("value", ""),
                lib_id=meta.get("lib_id", ""),
            )

            zone_col, zone_row = _functional_zone_origin(
                category,
                max_cols=max_cols,
                max_rows=max_rows,
                spacing_mm=functional_spacing_mm,
            )

            # Find next free cell within this zone's sub-grid
            placed_in_zone = zone_occupied[category]
            found = False
            for sub_row in range(0, max_rows):
                for sub_col in range(0, _ZONE_MAX_COLS):
                    cand_col = zone_col + sub_col
                    cand_row = zone_row + sub_row
                    if cand_col >= max_cols or cand_row >= max_rows:
                        continue
                    cell = (cand_col, cand_row)
                    if cell not in global_occupied and cell not in placed_in_zone:
                        col, row = cell
                        found = True
                        break
                if found:
                    break

            if not found:
                # Fall back to any remaining free cell within sheet bounds
                col_f, row_f = _next_free_cell(global_occupied, paper=paper)
                col = int(round((col_f - AUTO_LAYOUT_ORIGIN_X_MM) / AUTO_LAYOUT_COLUMN_SPACING_MM))
                row = int(round((row_f - AUTO_LAYOUT_ORIGIN_Y_MM) / AUTO_LAYOUT_ROW_SPACING_MM))
                # If still outside sheet bounds, flag overflow
                if col >= max_cols or row >= max_rows:
                    overflow_count += 1

            x = AUTO_LAYOUT_ORIGIN_X_MM + col * AUTO_LAYOUT_COLUMN_SPACING_MM
            y = AUTO_LAYOUT_ORIGIN_Y_MM + row * AUTO_LAYOUT_ROW_SPACING_MM
            snapped_x, snapped_y = _snap_point(x, y, True)

            component.move(snapped_x, snapped_y)
            placed += 1

            # Mark this cell occupied globally and within its zone
            for dc in (-1, 0, 1):
                for dr in (-1, 0, 1):
                    global_occupied.add((col + dc, row + dr))
            zone_occupied[category].add((col, row))
            zone_counts[category] = zone_counts.get(category, 0) + 1

        cfg = get_config()
        try:
            hardening.raise_if_locked(sch_file, getattr(cfg, "project_file", None))
            backup_path = hardening.create_backup(sch_file, "sch_auto_place_functional")
        except hardening.HardeningError as exc:
            return _hardening_error_response(exc)

        try:
            schematic.save(sch_file, preserve_format=True)
        except Exception as exc:
            hardening.restore_backup(backup_path, sch_file)
            return f"Could not save functional placement changes: {exc}"

        cli_path = getattr(cfg, "kicad_cli", None)
        if cli_path is not None:
            ok, message = hardening.parse_validate_schematic(sch_file, cli_path)
            if not ok:
                hardening.restore_backup(backup_path, sch_file)
                return _post_write_validation_failure_response(backup_path, message)

        result = _reload_schematic()
        missing_suffix = f" Missing refs: {', '.join(missing)}." if missing else ""
        anchor_suffix = (
            f"\nAnchored refs preserved: {', '.join(anchored_preserved)}."
            if anchored_preserved
            else ""
        )

        zone_lines = [f"  {cat}: {n}" for cat, n in sorted(zone_counts.items())]
        summary = "\n".join(zone_lines) if zone_lines else "  (none)"

        overflow_note = ""
        if overflow_count:
            overflow_note = (
                f"\nWARNING: {overflow_count} symbol(s) could not fit within the "
                f"'{paper}' sheet ({sheet_w:.0f}x{sheet_h:.0f} mm).  "
                "Call sch_auto_resize_sheet to switch to a larger format, "
                "then run sch_auto_place_functional again."
            )

        return (
            f"{result}\n"
            f"Functional auto-placement complete on '{paper}' sheet — "
            f"{placed} symbol(s) placed in {len(zone_counts)} zone(s):\n{summary}"
            f"\nFunctional spacing target: {functional_spacing_mm:.2f} mm."
            f"{anchor_suffix}{missing_suffix}{overflow_note}"
        )
