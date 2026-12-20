"""pcb_preview_change: what the unsaved edits change, and what they do to the DRC.

The board open in KiCad (unsaved edits included) is compared with its saved file:
tracks, arcs and vias by net, and footprint placements, all matched by UUID. Then
KiCad's DRC runs on a private copy of each, with the same saved project settings and
custom rules and with zones refilled, and only the findings that are new or gone are
listed. Nothing is saved and the board is not changed.
"""

from __future__ import annotations

import math
import shutil
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..connection import get_board
from ..utils.board_copper import CopperItem, NetChange, diff_copper, parse_copper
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
Point = tuple[float, float]

_MARGIN_MM = 1.0
_ATTEMPTS = 2


def _saved_board(board: Any) -> Path:  # noqa: ANN401 - kipy Board
    """The saved file of the open board.

    KiCad gives the board's file name and the project folder, not the board's own
    folder, so the configured board file is used when there is one; it must have the
    open board's name. (Today ``get_board`` already refuses a board kept in a
    subfolder of its project; this keeps the comparison safe if that changes.)
    """
    document = board.document
    name = str(document.board_filename)
    if not name or not document.project.path:
        raise ValueError("The open board has not been saved yet, so there is nothing to compare.")
    configured = get_config().pcb_file
    if configured:
        path = Path(configured)
        if path.name != name:
            raise ValueError(
                f"KiCad has {name} open, but the configured board is {path}; "
                "use kicad_set_project for the open board."
            )
        return path
    return Path(str(document.project.path)) / name


def _tally(items: list[CopperItem]) -> str:
    tracks = [i for i in items if i.kind != "via"]
    length = sum(i.length for i in tracks)
    return f"{len(tracks)} track(s) {length:.2f} mm, {len(items) - len(tracks)} via(s)"


def _p(point: tuple[float, float]) -> str:
    return f"({point[0]:g}, {point[1]:g})"


def _where(item: CopperItem) -> str:
    if item.kind == "via":
        extra = "".join(f", {k} {v:g}" for k, v in item.sizes)
        drills = "".join(
            f", backdrill {kind} {size:g} {a}-{b}" for kind, size, a, b in item.backdrills
        )
        return (
            f"via {item.width:g}/{item.drill:g} mm{extra}{drills} {item.layer} at {_p(item.start)}"
        )
    if item.kind == "arc" and item.mid is not None:
        return (
            f"arc {item.width:g} mm on {item.layer} {_p(item.start)} through "
            f"{_p(item.mid)} to {_p(item.end)}"
        )
    return f"{item.kind} {item.width:g} mm on {item.layer} {_p(item.start)}-{_p(item.end)}"


def _arc_box(start: Point, mid: Point, end: Point) -> Box:
    """Bounds of the arc from ``start`` through ``mid`` to ``end`` (its centre line)."""
    (sx, sy), (mx, my), (ex, ey) = start, mid, end
    d = 2 * (sx * (my - ey) + mx * (ey - sy) + ex * (sy - my))
    xs, ys = [sx, mx, ex], [sy, my, ey]
    if abs(d) > 1e-12:
        s2, m2, e2 = sx**2 + sy**2, mx**2 + my**2, ex**2 + ey**2
        ux = (s2 * (my - ey) + m2 * (ey - sy) + e2 * (sy - my)) / d
        uy = (s2 * (ex - mx) + m2 * (sx - ex) + e2 * (mx - sx)) / d
        r = math.hypot(sx - ux, sy - uy)
        a0 = math.atan2(sy - uy, sx - ux)
        turn = 2 * math.pi
        sweep = (math.atan2(ey - uy, ex - ux) - a0) % turn
        if (math.atan2(my - uy, mx - ux) - a0) % turn > sweep:
            sweep -= turn
        for k in range(4):  # the arc's extremes along x and y, where it passes them
            angle = k * math.pi / 2
            passed = (angle - a0) % turn <= sweep if sweep >= 0 else (a0 - angle) % turn <= -sweep
            if passed:
                xs.append(ux + r * math.cos(angle))
                ys.append(uy + r * math.sin(angle))
    return (min(xs), min(ys), max(xs), max(ys))


def _item_box(item: CopperItem) -> Box:
    """Bounds of a track, arc or via, its width included."""
    if item.kind == "via":
        r = max([item.width, *(v for _k, v in item.sizes)]) / 2
        x, y = item.start
        return (x - r, y - r, x + r, y + r)
    if item.kind == "arc" and item.mid is not None:
        box = _arc_box(item.start, item.mid, item.end)
    else:
        box = (
            min(item.start[0], item.end[0]),
            min(item.start[1], item.end[1]),
            max(item.start[0], item.end[0]),
            max(item.start[1], item.end[1]),
        )
    h = item.width / 2
    return (box[0] - h, box[1] - h, box[2] + h, box[3] + h)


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
    """Bounds of every changed track, arc and via (before and after) and of the
    anchors of changed footprints, plus a margin."""
    boxes: list[Box] = []
    for change in copper.values():
        for item in [*change.added, *change.removed, *(x for pair in change.changed for x in pair)]:
            boxes.append(_item_box(item))
    placements: list[Placement] = [
        *footprints.added,
        *footprints.removed,
        *(x for pair in footprints.changed for x in pair),
    ]
    boxes += [(p.x, p.y, p.x, p.y) for p in placements]
    if not boxes:
        return None
    m = _MARGIN_MM
    return (
        min(b[0] for b in boxes) - m,
        min(b[1] for b in boxes) - m,
        max(b[2] for b in boxes) + m,
        max(b[3] for b in boxes) + m,
    )


def _repeated(copper: list[CopperItem], placements: list[Placement]) -> list[str]:
    counts = Counter([c.uuid for c in copper] + [p.uuid for p in placements])
    return sorted(uuid for uuid, n in counts.items() if n > 1)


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
        or gone are listed, with the unconnected counts before and after. Findings
        are matched by type, message (rule and gap) and items, not by position, so
        one that is only moved is not listed. Use it to accept or reject a batch of
        edits before saving. Reads only: nothing is saved and the board is not
        changed. Zones, graphics and text are not listed as changes, but their
        effect shows in the DRC. A result is marked STALE when the board or its
        files changed while it was checked.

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
            # The pair compared must be one state: the saved file is read before and
            # after the board in memory is taken, and taken again if a save fell between.
            for attempt in range(_ATTEMPTS):
                saved_bytes = saved_path.read_bytes()
                memory_copy, memory_text, identity = snapshot(board, work / f"memory{attempt}")
                if saved_path.read_bytes() == saved_bytes:
                    break
            else:
                return (
                    f"The saved file {saved_path} kept changing while the board was read; "
                    "nothing was compared. Run pcb_preview_change again."
                )
            saved_text = saved_bytes.decode("utf-8")
            saved_copy = write_copy(work / "saved", saved_text, identity[2], identity[3])

            try:
                old, old_bad = parse_copper(saved_text, "the saved file")
                new, new_bad = parse_copper(memory_text, "the board in memory")
                old_fp, old_fp_bad = parse_footprints(saved_text, "the saved file")
                new_fp, new_fp_bad = parse_footprints(memory_text, "the board in memory")
            except ValueError as exc:
                return f"Could not read the boards: {exc}"
            for where, repeated in (
                ("the saved file", _repeated(old, old_fp)),
                ("the board in memory", _repeated(new, new_fp)),
            ):
                if repeated:
                    return (
                        f"Cannot compare by UUID: in {where} more than one item has the same "
                        f"UUID ({', '.join(repeated[:10])}). Nothing was compared."
                    )
            copper = diff_copper(old, new)
            footprints = diff_footprints(old_fp, new_fp)

            before: dict[str, Any] = {}
            after: dict[str, Any] = {}
            drc_ok = False
            drc_error = ""
            if drc and identity[2] is None:
                drc_error = (
                    "the project file (.kicad_pro) is missing, so a DRC would not use the "
                    "board's net classes and rules. Save the board once (pcb_save)."
                )
            elif drc:
                try:
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        saved_job = pool.submit(run_drc, saved_copy, "saved-drc")
                        memory_job = pool.submit(run_drc, memory_copy, "memory-drc")
                        before, after = saved_job.result(), memory_job.result()
                    drc_ok = True
                except Exception as exc:  # noqa: BLE001 - any failure: no verdict
                    drc_error = str(exc) or type(exc).__name__

            # Still the same pair? A change during the check makes the result stale.
            stale = ""
            try:
                recheck = snapshot(board, work / "recheck")[2]
                if recheck != identity or saved_path.read_bytes() != saved_bytes:
                    stale = (
                        "STALE: the board, its saved file, project settings or rules changed "
                        "while it was checked. This result is not for the board as it is now; "
                        "run pcb_preview_change again before saving."
                    )
            except Exception as exc:  # noqa: BLE001
                stale = f"STALE: the board could not be read again to confirm the result ({exc})."
        finally:
            shutil.rmtree(work, ignore_errors=True)

        shown = copper
        if nets is not None:
            wanted = set(nets)
            shown = {net: change for net, change in copper.items() if net in wanted}

        lines = [f"Unsaved edits: the board open in KiCad compared with {saved_path}."]
        if stale:
            lines.append(stale)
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
            anchors = " and footprint anchors" if footprints.added or footprints.changed else ""
            lines.append(
                f"Changed area (x1,y1,x2,y2 mm; copper{anchors}): {text}. See it with "
                f'pcb_render_focus(area="{text}").'
            )
        refs = sorted(
            {p.reference for p in footprints.added if p.reference}
            | {new_p.reference for _old_p, new_p in footprints.changed if new_p.reference}
        )
        if refs:
            shown_refs = ", ".join(f'"{r}"' for r in refs[:20])
            lines.append(
                f"Footprints as they are now: pcb_render_focus(references=[{shown_refs}])."
            )

        if drc_error:
            lines.append(f"DRC not compared: {drc_error}")
        elif drc_ok:
            appeared = new_findings(before, after)
            went = new_findings(after, before)
            open_before = len(before.get("unconnected_items") or [])
            open_after = len(after.get("unconnected_items") or [])
            if stale:
                verdict = f"{len(appeared)} new DRC finding(s), not trusted (stale)."
            elif appeared:
                verdict = f"{len(appeared)} NEW DRC finding(s): look before saving."
            else:
                verdict = "No new DRC findings."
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
