"""pcb_resize_vias: change via sizes in place where KiCad's DRC says they fit."""

from __future__ import annotations

import math
import shutil
import tempfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

from kipy.proto.board.board_types_pb2 import PadStackType
from mcp.server.fastmcp import FastMCP

from ..connection import PERSISTENCE_HINT, board_transaction, get_board
from ..utils.units import nm_to_mm
from ..utils.via_resize import blame, check_report, describe, new_findings, set_via_sizes

_TOLERANCE_NM = 500  # a size filter matches within 0.0005 mm
_MAX_ROUNDS = 8

Size = tuple[int, int]  # (diameter, drill) in nm


class _DriftError(RuntimeError):
    """The board changed while it was being checked."""


def _size_nm(via: Any) -> Size:  # noqa: ANN401 - kipy Via
    stack = via.padstack.proto
    diameter = int(stack.copper_layers[0].size.x_nm) if stack.copper_layers else 0
    return diameter, int(stack.drill.diameter.x_nm)


def _exact(via: Any, size: Size) -> bool:  # noqa: ANN401
    """Every copper layer and the drill are exactly ``size``, on both axes."""
    stack = via.padstack.proto
    layers_ok = bool(stack.copper_layers) and all(
        (int(layer.size.x_nm), int(layer.size.y_nm)) == (size[0], size[0])
        for layer in stack.copper_layers
    )
    drill = (int(stack.drill.diameter.x_nm), int(stack.drill.diameter.y_nm))
    return layers_ok and drill == (size[1], size[1])


def _set_size(via: Any, size: Size) -> None:  # noqa: ANN401
    stack = via.padstack.proto
    for layer in stack.copper_layers:
        layer.size.x_nm = layer.size.y_nm = size[0]
    stack.drill.diameter.x_nm = stack.drill.diameter.y_nm = size[1]


def _text(size: Size) -> str:
    return f"{nm_to_mm(size[0]):g}/{nm_to_mm(size[1]):g} mm"


def _where(via: Any) -> str:  # noqa: ANN401
    net = via.net.name or "(no net)"
    return (
        f"{net} at ({nm_to_mm(via.position.x):.4g}, {nm_to_mm(via.position.y):.4g}) {via.id.value}"
    )


def _drc(board_file: Path, name: str) -> dict[str, Any]:
    from .validation_reports import _run_check_report

    flags = ["--output", "{report}", "--format", "json", "--severity-all", "--refill-zones"]
    _path, report, error = _run_check_report(
        "DRC", [["pcb", "drc", *flags, "--exit-code-violations", str(board_file)]],
        board_file.with_name(f"{name}.json"),
    )  # fmt: skip
    if report is None:
        raise RuntimeError(error or "KiCad wrote no DRC report")
    return check_report(cast(dict[str, Any], report))


def _rules_file(board: Any) -> Path | None:  # noqa: ANN401
    """The open board's custom rules file (.kicad_dru), as KiCad finds it."""
    document = board.document
    if not document.board_filename or not document.project.path:
        return None
    name = Path(document.board_filename).with_suffix(".kicad_dru").name
    return Path(document.project.path) / name


def _snapshot(board: Any, folder: Path) -> tuple[str, tuple[Any, ...]]:  # noqa: ANN401
    """Save a copy of the open board with its project and rules.

    Returns the board text, and everything the check depends on: which document
    it is, the board, the project settings and the custom rules (as copied, and
    the source file). Two snapshots with the same second part were checked alike.
    """
    folder.mkdir()
    copy = folder / "board.kicad_pcb"
    document = board.document
    board.save_as(str(copy), overwrite=True, include_project=True)
    project = folder / "board.kicad_pro"
    if not copy.is_file() or not project.is_file():
        raise RuntimeError("KiCad did not save a copy of the board with its project")
    source = _rules_file(board)
    source_rules = source.read_bytes() if source is not None and source.is_file() else None
    copied = folder / "board.kicad_dru"
    copied_rules = copied.read_bytes() if copied.is_file() else None
    if source_rules is not None and copied_rules != source_rules:
        raise RuntimeError(
            f"KiCad's copy of the board lacks its custom rules ({source.name if source else ''}"
            "), so the check could not use them"
        )
    text = copy.read_text(encoding="utf-8")
    identity = (
        document.SerializeToString(deterministic=True),
        text,
        project.read_bytes(),
        copied_rules,
        source_rules,
    )
    return text, identity


def register(mcp: FastMCP) -> None:
    """Register the via resize tool."""

    @mcp.tool()
    def pcb_resize_vias(
        new_diameter_mm: float,
        new_drill_mm: float,
        match_drill_mm: float | None = None,
        match_diameter_mm: float | None = None,
        nets: list[str] | None = None,
        uuids: list[str] | None = None,
        fallback_diameter_mm: float | None = None,
        fallback_drill_mm: float | None = None,
        dry_run: bool = True,
        max_listed: int = 300,
    ) -> str:
        """Change the size of vias in place where KiCad's design rules allow it.

        Each matching via keeps its UUID, position, net and layers, so tracks stay
        attached. Whether a via fits at the new size is decided by KiCad's own DRC
        with the board's rules (net classes and custom rules) on a copy of the open
        board, with zones refilled, so pours of other nets recede around a grown via
        rather than block it. A via is blocked when, at the new size, a DRC finding
        names it that was not there before, or one that was there changed (a smaller
        gap, another rule). With a fallback size, blocked vias are tried at it next.
        When two resized vias block each other, the later one in board order gives
        way. Vias with per-layer sizes and locked vias are left alone.

        dry_run=True (the default) changes nothing and lists each via as fitting
        (at which size) or blocked (by what). dry_run=False checks the same way,
        makes sure the board did not change during the check, then resizes only the
        fitting vias and reads each back. Zones on the board are not refilled: run
        pcb_refill_zones() and a DRC afterwards, then pcb_save().

        Args:
            new_diameter_mm: Via pad diameter to set.
            new_drill_mm: Via drill to set.
            match_drill_mm: Only vias with this drill.
            match_diameter_mm: Only vias with this diameter.
            nets: Only vias on these nets.
            uuids: Only these vias.
            fallback_diameter_mm: Diameter to try for vias blocked at the new size.
            fallback_drill_mm: Drill to go with fallback_diameter_mm.
            dry_run: Report only (default). False resizes the fitting vias.
            max_listed: Most vias listed per group.
        """

        # Everything is checked before the board is read.
        def nm(value: float | None, what: str) -> int | None:
            if value is None:
                return None
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError(f"{what} must be a number of mm")
            if not 0.001 <= float(value) <= 20:
                raise ValueError(f"{what} must be from 0.001 to 20 mm")
            return round(float(value) * 1_000_000)  # whole nm, as KiCad stores sizes

        try:
            target = cast(Size, (nm(new_diameter_mm, "new_diameter_mm"),
                                 nm(new_drill_mm, "new_drill_mm")))  # fmt: skip
            if (fallback_diameter_mm is None) != (fallback_drill_mm is None):
                raise ValueError("give both fallback_diameter_mm and fallback_drill_mm, or neither")
            fallback = (
                cast(
                    Size,
                    (
                        nm(fallback_diameter_mm, "fallback_diameter_mm"),
                        nm(fallback_drill_mm, "fallback_drill_mm"),
                    ),
                )  # fmt: skip
                if fallback_diameter_mm is not None
                else None
            )
            match_drill = nm(match_drill_mm, "match_drill_mm")
            match_diameter = nm(match_diameter_mm, "match_diameter_mm")
        except ValueError as exc:
            return f"Nothing changed: {exc}."
        for size in filter(None, (target, fallback)):
            if size[1] >= size[0]:
                return f"Nothing changed: a {_text(size)} via has no copper ring."
        if fallback == target:
            return "Nothing changed: the fallback size is the new size."
        if match_drill is None and match_diameter is None and not nets and not uuids:
            return "Say which vias: match_drill_mm, match_diameter_mm, nets or uuids."

        board = get_board()
        wanted_nets = {n.strip() for n in nets} if nets else None
        wanted_ids = {u.strip() for u in uuids} if uuids else None
        chosen: dict[str, Any] = {}
        original_size: dict[str, Size] = {}
        skipped: list[str] = []
        already = 0
        for via in cast(Iterable[Any], board.get_vias()):
            diameter, drill = _size_nm(via)
            if match_drill is not None and abs(drill - match_drill) > _TOLERANCE_NM:
                continue
            if match_diameter is not None and abs(diameter - match_diameter) > _TOLERANCE_NM:
                continue
            if wanted_nets is not None and via.net.name not in wanted_nets:
                continue
            if wanted_ids is not None and via.id.value not in wanted_ids:
                continue
            if int(via.padstack.proto.type) != PadStackType.PST_NORMAL:
                skipped.append(f"{_where(via)}: sizes per layer")
            elif via.locked:
                skipped.append(f"{_where(via)}: locked")
            elif _exact(via, target):
                already += 1
            else:
                chosen[via.id.value] = via
                original_size[via.id.value] = (diameter, drill)
        if not chosen:
            note = f" ({already} already at that size)" if already else ""
            extra = ("\nNot changed: " + "; ".join(skipped)) if skipped else ""
            return f"No via to resize{note}.{extra}"
        order = list(chosen)  # board order: the later via gives way

        work = Path(tempfile.mkdtemp(prefix="kicad-mcp-vias-"))
        reasons: dict[str, list[str]] = {}
        unsure: list[dict[str, Any]] = []
        after: dict[str, Any] = {}
        try:
            original, checked = _snapshot(board, work / "a")
            copy = work / "a" / "board.kicad_pcb"
            before = _drc(copy, "before")
            size_of: dict[str, Size] = dict.fromkeys(chosen, target)
            for run in range(_MAX_ROUNDS + 1):
                text, written = set_via_sizes(original, size_of)
                for uuid in set(size_of) - written:  # not a plain via in the file
                    reasons[uuid] = ["the saved board has it with sizes per layer"]
                    del size_of[uuid]
                copy.write_text(text, encoding="utf-8")
                after = _drc(copy, f"run{run}")
                found = new_findings(before, after)
                hits = blame(found, set(size_of), order)
                unsure = [e for e in found if not blame([e], set(size_of), order)]
                if not hits or run == _MAX_ROUNDS:
                    break
                for uuid, why in hits.items():
                    reasons.setdefault(uuid, []).append(
                        f"at {_text(size_of[uuid])}: " + "; ".join(why)
                    )
                    if fallback is not None and size_of[uuid] == target:
                        size_of[uuid] = fallback
                    else:
                        del size_of[uuid]
            if hits:  # not settled: nothing of this is trusted
                for uuid in hits:
                    reasons.setdefault(uuid, []).append("not settled within the check rounds")
                    del size_of[uuid]
                unsure = unsure or [{"description": "the check did not settle", "items": []}]
            # A fallback that is the via's own size changes nothing: it stays blocked.
            for uuid in [u for u, s in size_of.items() if s == original_size[u]]:
                del size_of[uuid]

            confirmed: list[str] = []
            unchanged: list[str] = []
            divergent: list[str] = []
            unknown: list[str] = []
            stopped = ""
            if not dry_run and size_of and not unsure:
                try:
                    with board_transaction() as live:
                        # The board must be as it was checked: same copy, same vias.
                        # The board, its document, project settings and rules must be
                        # exactly as checked.
                        if _snapshot(live, work / "b")[1] != checked:
                            raise _DriftError(
                                "the board, its project settings or its rules changed while it "
                                "was being checked"
                            )
                        fresh: dict[str, Any] = {
                            item.id.value: item
                            for item in live.get_items_by_id([chosen[u].id for u in size_of])
                        }
                        for uuid in size_of:
                            item = fresh.get(uuid)
                            if item is None or (
                                item.proto.SerializeToString(deterministic=True)
                                != chosen[uuid].proto.SerializeToString(deterministic=True)
                            ):
                                raise _DriftError(f"via {uuid} changed while the board was checked")
                        for uuid, size in size_of.items():
                            _set_size(fresh[uuid], size)
                        try:
                            live.update_items([fresh[u] for u in size_of])
                        except Exception as exc:  # noqa: BLE001 - outcome checked below
                            stopped = f"KiCad's answer to the update was lost ({exc})"
                        try:
                            read: dict[str, Any] = {}
                            repeated: set[str] = set()
                            for item in live.get_items_by_id([chosen[u].id for u in size_of]):
                                if item.id.value in read:
                                    repeated.add(item.id.value)
                                read[item.id.value] = item
                            for uuid in repeated:  # two answers for one via: trust neither
                                read.pop(uuid)
                            back: dict[str, Any] | None = read
                        except Exception as exc:  # noqa: BLE001
                            stopped = (stopped + "; " if stopped else "") + (
                                f"the vias could not be read back ({exc})"
                            )
                            back = None
                except _DriftError as exc:
                    return (
                        f"Nothing changed: {exc}. Run pcb_resize_vias again on the board as "
                        "it is now."
                    )
                for uuid, size in size_of.items():
                    label = f"{_where(chosen[uuid])} (to {_text(size)})"
                    item = back.get(uuid) if back is not None else None
                    if item is None:  # not read back (or read back twice)
                        unknown.append(label)
                    elif item is not None and _exact(item, size):
                        confirmed.append(uuid)
                    elif item is not None and _exact(item, original_size[uuid]):
                        unchanged.append(label)
                    else:
                        size_now = _text(_size_nm(item))
                        divergent.append(f"{label}: has {size_now}")
        finally:
            shutil.rmtree(work, ignore_errors=True)

        fit = [u for u, s in size_of.items() if s == target]
        fit_fallback = [u for u, s in size_of.items() if s != target]
        blocked = {u: r for u, r in reasons.items() if u not in size_of}

        def listed(title: str, lines: list[str]) -> list[str]:
            shown = [f"  - {line}" for line in lines[:max_listed]]
            more = [f"  (+{len(lines) - max_listed} more)"] if len(lines) > max_listed else []
            return [f"{title} ({len(lines)}):", *shown, *more] if lines else []

        head = "Dry run, nothing changed" if dry_run else "Resize"
        lines = [
            f"{head}: {len(chosen)} via(s) to {_text(target)}; fit {len(fit)}"
            + (f", fit at fallback {_text(fallback)} {len(fit_fallback)}" if fallback else "")
            + f", blocked {len(blocked)}"
            + (f", already that size {already}" if already else "")
            + (f", left alone {len(skipped)}" if skipped else "")
            + ". Checked with KiCad's DRC on a copy of the open board (its rules; zones "
            "refilled, so other nets' pours recede around a grown via)."
        ]
        if not dry_run:
            if unsure:
                lines.append(
                    "Nothing was changed: with these sizes KiCad's DRC also reports new or "
                    "changed findings that name none of the resized vias (below). Narrow the "
                    "set with uuids or nets."
                )
            elif unchanged or divergent or unknown:
                lines.append(
                    f"Stopped: {stopped or 'KiCad did not apply every size'}. Resized and "
                    f"confirmed {len(confirmed)} of {len(size_of)}; the checked combination "
                    "was not confirmed. Look at the vias below (pcb_get_vias) before trying "
                    "again, then run pcb_refill_zones() and a DRC before saving."
                )
            elif confirmed:
                lost = f" ({stopped}, but every via read back as asked)" if stopped else ""
                lines.append(
                    f"Resized {len(confirmed)} via(s), each read back{lost}. Zones were not "
                    f"refilled on the board: run pcb_refill_zones() and a DRC. {PERSISTENCE_HINT}"
                )
        lines += listed(f"Fit at {_text(target)}", [_where(chosen[u]) for u in fit])
        if fallback:
            lines += listed(
                f"Fit at {_text(fallback)}",
                [f"{_where(chosen[u])} ({reasons[u][0]})" for u in fit_fallback],
            )
        lines += listed(
            "Blocked, not changed",
            [f"{_where(chosen[u])}: {' | '.join(r)}" for u, r in blocked.items()],
        )
        still = blame(new_findings({}, after), set(size_of), [])
        lines += listed(
            "Fit, but still named in a DRC finding that was there before",
            [f"{_where(chosen[u])}: {'; '.join(r)}" for u, r in still.items()],
        )
        lines += listed("Left alone", skipped)
        lines += listed(
            "New or changed DRC findings naming no resized via", [describe(e, "") for e in unsure]
        )
        lines += listed("Read back unchanged", unchanged)
        lines += listed("Read back with another size", divergent)
        lines += listed("Not known whether changed", unknown)
        return "\n".join(lines)
