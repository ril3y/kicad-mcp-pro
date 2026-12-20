"""pcb_preview_change: what the unsaved edits change, and what they do to the DRC.

The board open in KiCad (unsaved edits included) is compared with its saved file:
tracks, arcs and vias by net, and footprint placements, all matched by UUID. Then
KiCad's DRC runs on a private copy of each, with the same saved project settings and
custom rules and with zones refilled, and only the findings that are new or gone are
listed. Nothing is saved and the board is not changed.
"""

from __future__ import annotations

import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from ..connection import get_board
from ..utils.board_copper import CopperItem, NetChange, diff_copper, duplicates, parse_copper
from ..utils.board_footprints import (
    FootprintChanges,
    Placement,
    describe_change,
    diff_footprints,
    parse_footprints,
)
from ..utils.via_resize import new_findings
from .board_snapshot import SAVED_SETTINGS_NOTE, run_drc, snapshot, write_copy

Box = tuple[float, float, float, float]

_MARGIN_MM = 1.0


def _saved_board(board: Any) -> Path:  # noqa: ANN401 - kipy Board
    document = board.document
    if not document.board_filename or not document.project.path:
        raise ValueError("The open board has not been saved yet, so there is nothing to compare.")
    return Path(str(document.project.path)) / str(document.board_filename)


def _tally(items: list[CopperItem]) -> str:
    tracks = [i for i in items if i.kind != "via"]
    length = sum(i.length for i in tracks)
    return f"{len(tracks)} track(s) {length:.2f} mm, {len(items) - len(tracks)} via(s)"


def _where(item: CopperItem) -> str:
    if item.kind == "via":
        extra = "" if not item.sizes else " " + ",".join(f"{k} {v:g}" for k, v in item.sizes)
        return (
            f"via {item.width:g}/{item.drill:g} mm{extra} {item.layer} "
            f"at ({item.start[0]:g}, {item.start[1]:g})"
        )
    return (
        f"{item.kind} {item.width:g} mm on {item.layer} ({item.start[0]:g}, {item.start[1]:g})"
        f"-({item.end[0]:g}, {item.end[1]:g})"
    )


def _net_lines(net: str, change: NetChange, max_listed: int) -> list[str]:
    lines = [
        f"{net or '(no net)'}: added {_tally(change.added)}; removed {_tally(change.removed)}; "
        f"changed {len(change.changed)}"
    ]
    entries = (
        [f"    + {_where(i)} {i.uuid}" for i in change.added]
        + [f"    - {_where(i)} {i.uuid}" for i in change.removed]
        + [f"    ~ {_where(old)} -> {_where(new)} {new.uuid}" for old, new in change.changed]
    )
    lines += entries[:max_listed]
    if len(entries) > max_listed:
        lines.append(f"    (+{len(entries) - max_listed} more)")
    return lines


def _finding(entry: dict[str, Any]) -> str:
    items = [i for i in entry.get("items") or [] if isinstance(i, dict)]
    where = ""
    pos = items[0].get("pos") if items else None
    if isinstance(pos, dict) and isinstance(pos.get("x"), int | float):
        where = f" at ({pos['x']:g}, {pos.get('y', 0):g})"
    names = "; ".join(str(i.get("description", "?")) for i in items)
    what = entry.get("description") or entry.get("type") or "DRC finding"
    return f"[{entry.get('type', '?')}, {entry.get('severity', '?')}] {what}{where}: {names}"


def _changed_area(copper: dict[str, NetChange], footprints: FootprintChanges) -> Box | None:
    points: list[tuple[float, float]] = []
    for change in copper.values():
        for item in [*change.added, *change.removed, *(x for pair in change.changed for x in pair)]:
            points += [item.start, item.end]
    placements: list[Placement] = [
        *footprints.added,
        *footprints.removed,
        *(x for pair in footprints.changed for x in pair),
    ]
    points += [(p.x, p.y) for p in placements]
    if not points:
        return None
    m = _MARGIN_MM
    return (
        min(p[0] for p in points) - m,
        min(p[1] for p in points) - m,
        max(p[0] for p in points) + m,
        max(p[1] for p in points) + m,
    )


def _listed(title: str, lines: list[str], max_listed: int) -> list[str]:
    if not lines:
        return []
    more = [f"  (+{len(lines) - max_listed} more)"] if len(lines) > max_listed else []
    return [f"{title} ({len(lines)}):", *[f"  {line}" for line in lines[:max_listed]], *more]


def register(mcp: FastMCP) -> None:
    """Register the change preview tool."""

    @mcp.tool()
    def pcb_preview_change(  # noqa: C901, PLR0912, PLR0915
        drc: bool = True,
        nets: list[str] | None = None,
        max_listed: int = 30,
    ) -> str:
        """Before pcb_save: what the unsaved edits change, and what they do to the DRC.

        Compares the board open in KiCad (unsaved edits included) with its saved
        file: tracks, arcs and vias added, removed or changed, per net, and
        footprints added, removed, moved, turned or flipped, all matched by UUID.
        With drc=True, KiCad's DRC runs on a copy of each (zones refilled, the same
        saved project settings and custom rules) and only the findings that are new
        or gone are listed, with the unconnected counts before and after. Use it to
        accept or reject a batch of edits before saving. Reads only: nothing is
        saved and the board is not changed. Zones, graphics and text are not listed
        as changes, but their effect shows in the DRC.

        Args:
            drc: Run the DRC on both (about twice the time of one DRC).
            nets: Only list copper changes on these nets (exact names). The DRC
                comparison always covers the whole board.
            max_listed: Lines listed per group; counts are always complete.
        """
        if max_listed < 0:
            return "max_listed must be 0 or more."
        board = get_board()
        saved_path = _saved_board(board)
        if not saved_path.is_file():
            return f"The saved board file {saved_path} is missing; there is nothing to compare."

        work = Path(tempfile.mkdtemp(prefix="kicad-mcp-preview-"))
        try:
            memory_copy, memory_text, identity = snapshot(board, work / "memory")
            saved_text = saved_path.read_text(encoding="utf-8")
            saved_copy = write_copy(work / "saved", saved_text, identity[2], identity[3])

            try:
                old, old_bad = parse_copper(saved_text, "the saved file")
                new, new_bad = parse_copper(memory_text, "the board in memory")
                old_fp, old_fp_bad = parse_footprints(saved_text, "the saved file")
                new_fp, new_fp_bad = parse_footprints(memory_text, "the board in memory")
            except ValueError as exc:
                return f"Could not read the boards: {exc}"
            repeated = duplicates(old) + duplicates(new)
            if repeated:
                return (
                    "Cannot compare by UUID: more than one item has the same UUID "
                    f"({', '.join(repeated[:10])}). Nothing was compared."
                )
            copper = diff_copper(old, new)
            footprints = diff_footprints(old_fp, new_fp)

            before: dict[str, Any] = {}
            after: dict[str, Any] = {}
            drc_error = ""
            if drc:
                try:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        saved_job = pool.submit(run_drc, saved_copy, "saved-drc")
                        memory_job = pool.submit(run_drc, memory_copy, "memory-drc")
                        before, after = saved_job.result(), memory_job.result()
                except (RuntimeError, ValueError, OSError) as exc:
                    drc_error = str(exc)
        finally:
            shutil.rmtree(work, ignore_errors=True)

        shown = copper
        if nets is not None:
            wanted = set(nets)
            shown = {net: change for net, change in copper.items() if net in wanted}

        lines = ["Unsaved edits: the board open in KiCad compared with " + saved_path.name + "."]
        if old_bad or new_bad or old_fp_bad or new_fp_bad:
            lines.append(
                f"INCOMPLETE: {old_bad + old_fp_bad} item(s) of the saved file and "
                f"{new_bad + new_fp_bad} of the board in memory could not be read and are "
                "not compared."
            )
        added = sum(len(c.added) for c in copper.values())
        removed = sum(len(c.removed) for c in copper.values())
        changed = sum(len(c.changed) for c in copper.values())
        lines.append(
            f"Copper: {added} added, {removed} removed, {changed} changed, on {len(copper)} "
            f"net(s). Footprints: {len(footprints.added)} added, {len(footprints.removed)} "
            f"removed, {len(footprints.changed)} moved or changed."
        )
        area = _changed_area(copper, footprints)
        if area is not None:
            text = ",".join(f"{v:.2f}" for v in area)
            lines.append(
                f"Changed area (x1,y1,x2,y2 mm): {text}. See it with "
                f'pcb_render_focus(area="{text}").'
            )

        if drc_error:
            lines.append(f"DRC could not be compared: {drc_error}")
        elif drc:
            appeared = new_findings(before, after)
            went = new_findings(after, before)
            open_before = len(before.get("unconnected_items") or [])
            open_after = len(after.get("unconnected_items") or [])
            verdict = (
                "No new DRC findings."
                if not appeared
                else f"{len(appeared)} NEW DRC finding(s): look before saving."
            )
            lines.append(
                f"DRC (zones refilled on both copies): {verdict} {len(went)} gone. "
                f"Unconnected: {open_before} saved, {open_after} with the edits. "
                f"{len(before.get('violations') or [])} violations saved, "
                f"{len(after.get('violations') or [])} with the edits. {SAVED_SETTINGS_NOTE}"
            )
            lines += _listed("New with the edits", [_finding(e) for e in appeared], max_listed)
            lines += _listed("Gone with the edits", [_finding(e) for e in went], max_listed)

        if shown:
            lines.append("Copper by net:")
            for net in sorted(shown):
                lines.extend(_net_lines(net, shown[net], max_listed))
        elif nets is not None and copper:
            lines.append("No copper changes on those nets.")
        lines += _listed(
            "Footprints added",
            [f"{p.reference} ({p.uuid}) at ({p.x:g}, {p.y:g}) {p.layer}" for p in footprints.added],
            max_listed,
        )
        lines += _listed(
            "Footprints removed",
            [f"{p.reference} ({p.uuid}) at ({p.x:g}, {p.y:g})" for p in footprints.removed],
            max_listed,
        )
        lines += _listed(
            "Footprints moved or changed",
            [describe_change(old_p, new_p) for old_p, new_p in footprints.changed],
            max_listed,
        )
        return "\n".join(lines)
