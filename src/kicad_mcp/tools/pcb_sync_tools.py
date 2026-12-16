"""PCB schematic sync tools: diff from netlist, sync from schematic."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..models.pcb import (
    SyncPcbFromSchematicInput,
)
from .board_file import (
    _normalize_board_content,
    _parse_board_footprint_blocks,
)
from .metadata import headless_compatible
from .pcb import (
    _allocate_pcb_net_codes,
    _assign_pad_nets,
    _auto_place_force_directed_board_file,
    _board_file_may_be_open,
    _diff_pcb_against_netlist,
    _format_pcb_netlist_diff_report,
    _get_pcb_file_for_sync,
    _inject_pcb_net_table_entries,
    _parse_kicadsexpr_netlist,
    _parse_pcb_net_table,
    _pcb_sync_gate_failures,
    _planned_board_positions,
    _reload_board_after_file_sync,
    _render_board_footprint_block,
    _replace_board_blocks,
    _run_kicad_cli_netlist_export,
    _schematic_pad_net_summary,
    _split_footprint_assignment,
    _transactional_board_write,
)
from .schematic_transfer import (
    _collect_schematic_components,
    _export_schematic_net_map,
)
from .schematic_transfer import _parse_netlist_text as _parse_netlist_text  # re-export


def register(mcp: FastMCP) -> None:
    """Register the PCB sync tools."""

    @mcp.tool()
    @headless_compatible
    def pcb_diff_from_netlist(
        apply: bool = False,
        origin_x_mm: float = 20.0,
        origin_y_mm: float = 20.0,
        grid_mm: float = 2.54,
        backup: bool = True,
    ) -> str:
        """Report (and optionally apply) what F8 would change, headlessly.

        Drives netlist generation via ``kicad-cli sch export netlist``
        (file-based), then diffs against the .kicad_pcb on disk. Bypasses
        pcbnew's in-process eeschema loader entirely — result is the
        same whether KiCad's GUI is open or closed.

        ``apply=False`` (default): read-only diff report.
        ``apply=True``: mutate the .kicad_pcb file:
          - Adds missing footprints with pad-level net assignments from
            the netlist. New footprints are auto-placed on a grid
            starting at (origin_x_mm, origin_y_mm); move them in pcbnew
            afterwards.
          - Rewrites pad nets on existing footprints when the netlist
            disagrees with the current board (stale assignments from an
            earlier botched sync).
          - Does NOT remove orphan footprints or change footprint names
            on mismatches — those need an explicit confirmation flow.
            Use pcb_sync_from_schematic(replace_mismatched=True) for
            footprint renames; remove orphans manually.

        Returns a report listing applied additions, applied net rewrites,
        and any skipped operations (e.g. footprints whose library lookup
        failed — those need ``kicad_common.json``'s env var pointing at
        the right ``.pretty`` directory).
        """
        cfg = get_config()
        if cfg.sch_file is None or not cfg.sch_file.exists():
            return (
                "No schematic file is configured. "
                "Call kicad_set_project() or set KICAD_MCP_SCH_FILE."
            )
        pcb_path = _get_pcb_file_for_sync()
        out_dir = cfg.ensure_output_dir("netlist")
        netlist_out = out_dir / "pcb_diff.net"
        code, msg = _run_kicad_cli_netlist_export(cfg.sch_file, netlist_out)
        if code != 0:
            return (
                f"Netlist generation failed (kicad-cli exit {code}): {msg}\n"
                "This is the same parsing path F8 would use, so F8 would also fail."
            )

        netlist_text = netlist_out.read_text(encoding="utf-8")
        nl_components, nl_nets = _parse_kicadsexpr_netlist(netlist_text)
        pcb_text = pcb_path.read_text(encoding="utf-8")
        pcb_footprints = _parse_board_footprint_blocks(pcb_text)
        diff = _diff_pcb_against_netlist(nl_components, nl_nets, pcb_footprints)

        report_header = ""
        if msg:
            report_header = f"kicad-cli output: {msg}\n\n"

        if not apply:
            return (
                report_header
                + _format_pcb_netlist_diff_report(diff, nl_components)
                + ("\n\nRe-run with apply=True to write these changes into the .kicad_pcb.")
            )

        # Build (ref, pin) -> net_name map for pad rewrites
        nl_pad_nets: dict[tuple[str, str], str] = {}
        for net_name, nodes in nl_nets.items():
            for ref, pin in nodes:
                nl_pad_nets[(ref, pin)] = net_name

        # Resolve canonical integer codes for every net the netlist
        # references. Without this, new pads (and rewritten pads) emit
        # bare-name (net "...") clauses that pcbnew loads as net 0 when
        # the board carries a populated top-level net table — see the
        # kicad-pcb-expert audit on PR #20.
        existing_net_table = _parse_pcb_net_table(pcb_text)
        net_codes, new_net_entries = _allocate_pcb_net_codes(
            existing_net_table,
            set(nl_nets.keys()),
        )

        additions_to_apply: list[str] = []
        skipped_additions: list[tuple[str, str]] = []  # (ref, reason)
        replacements: dict[str, str] = {}

        # Track every footprint position (existing + newly-placed) so we
        # don't drop a new footprint on top of an existing one. The
        # naive 8-column grid the audit flagged as a P1 hazard would put
        # the first new component at (origin_x_mm, origin_y_mm) blindly,
        # colliding with whatever the user has there.
        occupied_centers: list[tuple[float, float]] = [
            (float(info["x_mm"]), float(info["y_mm"]))
            for info in pcb_footprints.values()
            if info.get("x_mm") is not None and info.get("y_mm") is not None
        ]
        collision_radius_mm = grid_mm * 4.0

        def _next_clear_grid_slot(start_index: int) -> tuple[float, float, int]:
            """Walk the 8-column grid starting at ``start_index`` until
            we find a (x, y) at least ``collision_radius_mm`` from every
            currently-occupied center. Returns ``(x, y, next_index)``."""
            slot = start_index
            for _ in range(start_index, start_index + 512):
                col = slot % 8
                row = slot // 8
                x = origin_x_mm + col * grid_mm * 8.0
                y = origin_y_mm + row * grid_mm * 8.0
                if all(
                    (x - cx) ** 2 + (y - cy) ** 2 >= collision_radius_mm**2
                    for cx, cy in occupied_centers
                ):
                    return x, y, slot + 1
                slot += 1
            # Fallback: 512 slots was enough to wrap several times; if
            # we still haven't found one, just take whatever's next.
            col = slot % 8
            row = slot // 8
            return (
                origin_x_mm + col * grid_mm * 8.0,
                origin_y_mm + row * grid_mm * 8.0,
                slot + 1,
            )

        # ---- Additions ----
        cap_additions = cast(list[str], diff["additions"])
        grid_slot = 0
        for ref in cap_additions:
            info = nl_components.get(ref, {})
            footprint_assignment = info.get("footprint", "")
            value = info.get("value", "")
            if not footprint_assignment:
                skipped_additions.append((ref, "no footprint assigned in schematic"))
                continue
            x, y, grid_slot = _next_clear_grid_slot(grid_slot)
            occupied_centers.append((x, y))
            pad_nets = {pin: net for (r, pin), net in nl_pad_nets.items() if r == ref}
            try:
                block = _render_board_footprint_block(
                    footprint_assignment,
                    reference=ref,
                    value=value,
                    x_mm=x,
                    y_mm=y,
                    rotation=0,
                    pad_nets=pad_nets,
                )
            except (FileNotFoundError, ValueError) as exc:
                skipped_additions.append((ref, f"{type(exc).__name__}: {exc}"))
                continue
            # _render_board_footprint_block emits bare-name pad clauses
            # via _assign_pad_nets without a net_codes map. Upgrade them
            # to canonical (net N "name") form in-place so pcbnew loads
            # them against the freshly-allocated top-level entries.
            block = _assign_pad_nets(block, pad_nets, net_codes=net_codes)
            additions_to_apply.append(block)

        # ---- Net changes on existing footprints ----
        # Group net changes by reference so we update each footprint once.
        changes_by_ref: dict[str, dict[str, str]] = {}
        for ref, pin, _old, new in cast(list[tuple[str, str, str, str]], diff["net_changes"]):
            changes_by_ref.setdefault(ref, {})[pin] = new
        for ref, pad_changes in changes_by_ref.items():
            existing = pcb_footprints.get(ref)
            if existing is None:
                # Shouldn't happen — net_changes are scoped to existing refs.
                continue
            new_block = _assign_pad_nets(
                str(existing["block"]),
                pad_changes,
                net_codes=net_codes,
            )
            replacements[ref] = new_block

        applied_anything = bool(additions_to_apply or replacements or new_net_entries)
        backup_path: Path | None = None
        if applied_anything and backup:
            # Take a one-shot backup before mutating. Unlike pcbnew's F8
            # (which is in-process undoable), our mutation is a direct
            # file write — without a snapshot a botched apply has no
            # recovery path. Filename uses a fixed suffix so successive
            # apply calls overwrite the same file rather than littering
            # the project dir.
            backup_path = pcb_path.with_suffix(pcb_path.suffix + ".bak-pre-sync")
            backup_path.write_bytes(pcb_path.read_bytes())
        if applied_anything:
            _transactional_board_write(
                lambda current: _replace_board_blocks(
                    _inject_pcb_net_table_entries(current, new_net_entries),
                    replacements,
                    additions_to_apply,
                )
            )

        # ---- Report ----
        out_lines = [report_header.rstrip(), "Headless F8 apply summary:"]
        if new_net_entries:
            out_lines.append(
                f"  New net-table entries injected: {len(new_net_entries)} "
                '(canonical (net N "name") form added at top of .kicad_pcb)'
            )
        out_lines.append(f"  Footprints added: {len(additions_to_apply)}")
        for ref in cap_additions:
            if ref not in {r for r, _ in skipped_additions}:
                fp = nl_components.get(ref, {}).get("footprint", "")
                out_lines.append(f"    + {ref:8s} {fp}")
        if skipped_additions:
            out_lines.append(f"  Additions skipped: {len(skipped_additions)}")
            for ref, reason in skipped_additions[:30]:
                out_lines.append(f"    ! {ref:8s} {reason}")
            if len(skipped_additions) > 30:
                out_lines.append(f"    ... and {len(skipped_additions) - 30} more")
        out_lines.append(f"  Existing footprints with pad-net rewrites: {len(replacements)}")
        for ref in sorted(replacements):
            changed_pads = changes_by_ref[ref]
            pin_summary = ", ".join(
                f"{pin}->{net}" for pin, net in sorted(changed_pads.items())[:4]
            )
            if len(changed_pads) > 4:
                pin_summary += f", +{len(changed_pads) - 4} more"
            out_lines.append(f"    ~ {ref}: {pin_summary}")
        if cast(list[str], diff["removals"]):
            out_lines.append(
                f"  Not handled: {len(cast(list[str], diff['removals']))} orphan footprint(s) "
                "on the PCB (use pcbnew to remove or call a future apply-mode flag)."
            )
        if cast(list[Any], diff["footprint_mismatches"]):
            out_lines.append(
                f"  Not handled: {len(cast(list[Any], diff['footprint_mismatches']))} "
                "footprint name mismatch(es). Use pcb_sync_from_schematic("
                "replace_mismatched=True)."
            )
        if not applied_anything:
            out_lines.append("  (no changes applied)")
        if applied_anything and backup_path is not None:
            out_lines.append(f"  Backup written to: {backup_path}")
        if applied_anything:
            # File-based mutation; any open pcbnew has stale in-memory state.
            # Mirror the schematic-side SAVED_NO_DOC wording so an agent sees
            # the same shape on either side of the sync.
            out_lines.append(
                "Reopen the .kicad_pcb in pcbnew (or File > Revert if it's "
                "already open) so the editor sees the new state."
            )
        return "\n".join(out_lines)

    @mcp.tool()
    @headless_compatible
    def pcb_sync_from_schematic(
        origin_x_mm: float = 20.0,
        origin_y_mm: float = 20.0,
        scale_x: float = 1.0,
        scale_y: float = 1.0,
        grid_mm: float = 2.54,
        allow_open_board: bool = False,
        use_net_names: bool = True,
        replace_mismatched: bool = False,
        force: bool = False,
        auto_place: bool = True,
    ) -> str:
        """Sync missing PCB footprints from schematic footprint assignments.

        This is a file-based operation intended for initial board bring-up. It adds
        missing footprint instances to the `.kicad_pcb` file using schematic
        references, values, rotations, and assigned `Library:Footprint` names.
        When `replace_mismatched=True`, existing footprints with the same
        reference but the wrong footprint name are replaced in place.
        """
        payload = SyncPcbFromSchematicInput(
            origin_x_mm=origin_x_mm,
            origin_y_mm=origin_y_mm,
            scale_x=scale_x,
            scale_y=scale_y,
            grid_mm=grid_mm,
            allow_open_board=allow_open_board,
            use_net_names=use_net_names,
            replace_mismatched=replace_mismatched,
            force=force,
            auto_place=auto_place,
        )
        if _board_file_may_be_open() and not payload.allow_open_board:
            return (
                "Refusing file-based PCB sync while a board is open in KiCad. "
                "Close the board first, or rerun with allow_open_board=True if you want "
                "KiCad to reload the updated file from disk."
            )
        force_note = ""
        if blocking_lines := _pcb_sync_gate_failures(force=payload.force):
            return "\n".join(blocking_lines)
        if payload.force:
            force_note = "Pre-sync gate was overridden by force=True."

        components, issues = _collect_schematic_components()
        if issues:
            return "PCB sync aborted:\n" + "\n".join(f"- {issue}" for issue in issues)
        if not components:
            return "No schematic symbols were found to sync."

        missing_assignments = [
            component["reference"]
            for component in components
            if not str(component["footprint"]).strip()
        ]
        if missing_assignments:
            return (
                "PCB sync aborted because some schematic symbols are missing "
                "footprint assignments:\n"
                + "\n".join(f"- {reference}" for reference in missing_assignments)
            )

        board_file = _get_pcb_file_for_sync()
        board_content = _normalize_board_content(
            board_file.read_text(encoding="utf-8", errors="ignore")
        )
        existing = _parse_board_footprint_blocks(board_content)
        components_by_reference = {
            str(component["reference"]): component for component in components
        }

        expected_names = {
            str(component["reference"]): _split_footprint_assignment(str(component["footprint"]))[1]
            for component in components
        }
        mismatched_references = [
            reference
            for reference, entry in existing.items()
            if reference in expected_names and entry["name"] != expected_names[reference]
        ]
        mismatches = [
            (
                f"{reference}: board has {existing[reference]['name']}, "
                f"schematic expects {expected_names[reference]}"
            )
            for reference in mismatched_references
        ]

        net_map: dict[tuple[str, str], str] = {}
        net_note = ""
        if payload.use_net_names:
            net_map, net_note = _export_schematic_net_map()
        pad_summary = _schematic_pad_net_summary(components, net_map)

        additions: list[str] = []
        replacements: dict[str, str] = {}
        occupied_boxes = [
            {
                "x_mm": float(entry["x_mm"]),
                "y_mm": float(entry["y_mm"]),
                "width_mm": float(entry["width_mm"]),
                "height_mm": float(entry["height_mm"]),
            }
            for entry in existing.values()
            if entry["x_mm"] is not None and entry["y_mm"] is not None
        ]
        components_to_add = [
            component for component in components if str(component["reference"]) not in existing
        ]
        placements = _planned_board_positions(components_to_add, payload, occupied_boxes)

        for component in components_to_add:
            reference = str(component["reference"])
            x_mm, y_mm = placements[reference]
            pad_nets = {
                pin: name for (ref, pin), name in net_map.items() if ref == reference and name
            }
            additions.append(
                _render_board_footprint_block(
                    str(component["footprint"]),
                    reference=reference,
                    value=str(component["value"]),
                    x_mm=x_mm,
                    y_mm=y_mm,
                    rotation=int(component["rotation"]),
                    pad_nets=pad_nets,
                )
            )

        if payload.replace_mismatched:
            for reference in mismatched_references:
                component = components_by_reference[reference]
                existing_entry = existing[reference]
                x_mm = (
                    float(existing_entry["x_mm"])
                    if existing_entry["x_mm"] is not None
                    else payload.origin_x_mm
                )
                y_mm = (
                    float(existing_entry["y_mm"])
                    if existing_entry["y_mm"] is not None
                    else payload.origin_y_mm
                )
                pad_nets = {
                    pin: name for (ref, pin), name in net_map.items() if ref == reference and name
                }
                replacements[reference] = _render_board_footprint_block(
                    str(component["footprint"]),
                    reference=reference,
                    value=str(component["value"]),
                    x_mm=x_mm,
                    y_mm=y_mm,
                    rotation=int(existing_entry["rotation"]),
                    pad_nets=pad_nets,
                )

        if not additions and not mismatches:
            return "The PCB already contains all schematic footprint assignments."

        if additions or replacements:
            _transactional_board_write(
                lambda current: _replace_board_blocks(current, replacements, additions),
                allow_open_board=payload.allow_open_board,
            )

        auto_place_note = ""
        if (additions or replacements) and payload.auto_place:
            auto_place_note = _auto_place_force_directed_board_file(
                grid_mm=1.0, max_seconds=30.0, allow_open_board=payload.allow_open_board
            )

        reload_note = (
            _reload_board_after_file_sync()
            if (additions or replacements) and payload.allow_open_board
            else "The PCB file was updated. Reload it manually in KiCad if needed."
            if additions or replacements
            else ""
        )

        lines = [
            f"Schematic components considered: {len(components)}",
            f"Existing PCB footprints kept: {len(existing) - len(replacements)}",
            f"New footprints added: {len(additions)}",
            f"Mismatched footprints replaced: {len(replacements)}",
            f"Total pads considered: {pad_summary['total_pads']}",
            f"Pads with named nets: {pad_summary['named_pads']}",
            f"Pads left as <no net>: {pad_summary['no_net_pads']}",
            "Transfer quality: "
            f"{pad_summary['quality']} ({pad_summary['coverage_pct']}% pad coverage)",
            f"Fully net-mapped refs: {pad_summary['fully_named_refs']}",
            f"Partially net-mapped refs: {pad_summary['partial_refs']}",
        ]
        unresolved_refs = cast(list[str], pad_summary["unresolved_refs"])
        lines.append(
            "Refs with unresolved pad nets: "
            + (", ".join(unresolved_refs[:12]) if unresolved_refs else "(none)")
        )
        if len(unresolved_refs) > 12:
            lines.append(f"... and {len(unresolved_refs) - 12} more")
        if mismatches:
            lines.append("Existing footprint mismatches:")
            lines.extend(f"- {mismatch}" for mismatch in mismatches[:20])
            if len(mismatches) > 20:
                lines.append(f"... and {len(mismatches) - 20} more")
            if not payload.replace_mismatched:
                lines.append(
                    "Rerun with replace_mismatched=True to replace those footprints in place."
                )
        if net_note:
            lines.append(net_note)
        if force_note:
            lines.append(force_note)
        if auto_place_note:
            lines.append(auto_place_note)
        if reload_note:
            lines.append(reload_note)
        return "\n".join(lines)
