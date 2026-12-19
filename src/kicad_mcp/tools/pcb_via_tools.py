"""pcb_resize_vias: grow (or shrink) vias in place where KiCad's DRC says they fit."""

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
from ..utils.via_resize import blame, describe, new_findings, set_via_sizes

_TOLERANCE_MM = 0.0005  # sizes in the file have at most 6 decimals; a match within this
_MAX_ROUNDS = 8


def _size_mm(via: Any) -> tuple[float, float]:  # noqa: ANN401 - kipy Via
    stack = via.padstack.proto
    diameter = int(stack.copper_layers[0].size.x_nm) if stack.copper_layers else 0
    return nm_to_mm(diameter), nm_to_mm(int(stack.drill.diameter.x_nm))


def _where(via: Any) -> str:  # noqa: ANN401
    net = via.net.name or "(no net)"
    return (
        f"{net} at ({nm_to_mm(via.position.x):.4g}, {nm_to_mm(via.position.y):.4g}) {via.id.value}"
    )


def _set_size(via: Any, diameter_mm: float, drill_mm: float) -> None:  # noqa: ANN401
    stack = via.padstack.proto
    diameter = round(diameter_mm * 1_000_000)
    for layer in stack.copper_layers:
        layer.size.x_nm = layer.size.y_nm = diameter
    stack.drill.diameter.x_nm = stack.drill.diameter.y_nm = round(drill_mm * 1_000_000)


def _drc(board_file: Path, name: str) -> dict[str, Any]:
    from .validation_reports import _run_check_report

    flags = ["--output", "{report}", "--format", "json", "--severity-all", "--refill-zones"]
    _path, report, error = _run_check_report(
        "DRC", [["pcb", "drc", *flags, "--exit-code-violations", str(board_file)]],
        board_file.with_name(f"{name}.json"),
    )  # fmt: skip
    if report is None:
        raise RuntimeError(error or "KiCad wrote no DRC report")
    return cast(dict[str, Any], report)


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
        attached. Whether a via fits at the new size is decided by KiCad's own DRC,
        with the board's rules (net classes and custom rules) and zones refilled: a
        copy of the open board is checked with and without the new sizes, and a via
        is blocked if any new finding involves it (clearance to tracks, pads, other
        vias and zones, hole-to-hole, annular ring, connections). Vias that block
        each other are both reported blocked. With a fallback size, blocked vias are
        tried at it next. Vias with per-layer sizes and locked vias are left alone.

        dry_run=True (the default) changes nothing and lists each via as fitting
        (at which size) or blocked (by what). dry_run=False checks the same way,
        then resizes only the fitting vias. Zones on the board itself are not
        refilled: run pcb_refill_zones() afterwards, then pcb_save().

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
        sizes = [new_diameter_mm, new_drill_mm]
        fallback: tuple[float, float] | None = None
        if (fallback_diameter_mm is None) != (fallback_drill_mm is None):
            return "Give both fallback_diameter_mm and fallback_drill_mm, or neither."
        if fallback_diameter_mm is not None and fallback_drill_mm is not None:
            fallback = (float(fallback_diameter_mm), float(fallback_drill_mm))
            sizes += list(fallback)
        if not all(math.isfinite(v) and 0 < v <= 20 for v in sizes):
            return "Via sizes must be above 0 and at most 20 mm."
        target = (float(new_diameter_mm), float(new_drill_mm))
        for diameter, drill in filter(None, (target, fallback)):
            if drill >= diameter:
                return f"A drill of {drill:g} mm does not fit a {diameter:g} mm via."
        if match_drill_mm is None and match_diameter_mm is None and not nets and not uuids:
            return "Say which vias: match_drill_mm, match_diameter_mm, nets or uuids."

        board = get_board()
        wanted_nets = {n.strip() for n in nets} if nets else None
        wanted_ids = {u.strip() for u in uuids} if uuids else None
        chosen: dict[str, Any] = {}
        skipped: list[str] = []
        already = 0
        for via in cast(Iterable[Any], board.get_vias()):
            diameter, drill = _size_mm(via)
            if match_drill_mm is not None and abs(drill - match_drill_mm) > _TOLERANCE_MM:
                continue
            if match_diameter_mm is not None and abs(diameter - match_diameter_mm) > _TOLERANCE_MM:
                continue
            if wanted_nets is not None and via.net.name not in wanted_nets:
                continue
            if wanted_ids is not None and via.id.value not in wanted_ids:
                continue
            if int(via.padstack.proto.type) != PadStackType.PST_NORMAL:
                skipped.append(f"{_where(via)}: sizes per layer")
            elif via.locked:
                skipped.append(f"{_where(via)}: locked")
            elif (
                abs(diameter - target[0]) <= _TOLERANCE_MM
                and abs(drill - target[1]) <= _TOLERANCE_MM
            ):
                already += 1
            else:
                chosen[via.id.value] = via
        if not chosen:
            note = f" ({already} already at that size)" if already else ""
            extra = ("\nNot changed: " + "; ".join(skipped)) if skipped else ""
            return f"No via to resize{note}.{extra}"

        work = Path(tempfile.mkdtemp(prefix="kicad-mcp-vias-"))
        try:
            copy = work / "board.kicad_pcb"
            board.save_as(str(copy), overwrite=True, include_project=True)
            original = copy.read_text(encoding="utf-8")
            before = _drc(copy, "before")
            runs = 0

            def settle(
                fixed: dict[str, tuple[float, float]], trying: dict[str, tuple[float, float]]
            ) -> tuple[dict[str, list[str]], list[dict[str, Any]]]:
                """Shrink or drop vias of ``trying`` until no new finding names one.

                ``fixed`` vias are known to fit together and are never blamed: a
                finding between a fixed and a trying via counts against the latter.
                """
                nonlocal runs
                reasons: dict[str, list[str]] = {}
                unsure: list[dict[str, Any]] = []
                for _round in range(_MAX_ROUNDS):
                    text, written = set_via_sizes(original, {**fixed, **trying})
                    for uuid in set(trying) - written:  # not a plain via in the file
                        reasons[uuid] = ["the saved board has it with sizes per layer"]
                        del trying[uuid]
                    copy.write_text(text, encoding="utf-8")
                    runs += 1
                    found = new_findings(before, _drc(copy, f"run{runs}"))
                    hits = blame(found, set(trying))
                    unsure = [e for e in found if not blame([e], set(trying) | set(fixed))]
                    if not hits:
                        return reasons, unsure
                    for uuid, why in hits.items():
                        label = "at {:g}/{:g} mm: ".format(*trying[uuid])
                        reasons.setdefault(uuid, []).append(label + "; ".join(why))
                        if fallback is not None and trying[uuid] == target:
                            trying[uuid] = fallback
                        else:
                            del trying[uuid]
                for uuid in list(trying):  # not settled in time: not changed
                    reasons.setdefault(uuid, []).append("not settled within the check rounds")
                    del trying[uuid]
                return reasons, unsure

            # First all at once; then the ones that did not fit at the new size are
            # tried again one group at a time against the settled ones, as some were
            # only blocked by a neighbour that has since fallen back or stayed.
            first = dict.fromkeys(chosen, target)
            blocked, unsure = settle({}, first)
            settled = {u: s for u, s in first.items() if s == target}
            retry = dict.fromkeys((u for u in chosen if u not in settled), target)
            if retry and len(retry) < len(chosen):
                blocked, unsure = settle(settled, retry)
                size_of = {**settled, **retry}
            else:
                size_of = first
        finally:
            shutil.rmtree(work, ignore_errors=True)

        fit = {u: s for u, s in size_of.items() if s == target}
        fit_fallback = {u: s for u, s in size_of.items() if s != target}
        final_blocked = {u: r for u, r in blocked.items() if u not in size_of}

        def listed(title: str, lines: list[str]) -> list[str]:
            shown = [f"  - {line}" for line in lines[:max_listed]]
            more = [f"  (+{len(lines) - max_listed} more)"] if len(lines) > max_listed else []
            return [f"{title} ({len(lines)}):", *shown, *more] if lines else []

        size_text = "{:g}/{:g} mm".format(*target)
        lines: list[str] = []
        applied: list[str] = []
        unconfirmed: list[str] = []
        if not dry_run and unsure:
            lines.append(
                "Nothing was changed: with these sizes KiCad's DRC also reports new findings "
                "that name none of the resized vias (below). Narrow the set with uuids or "
                "nets, or check them with the dry run."
            )
        elif not dry_run and size_of:
            for uuid, (diameter, drill) in size_of.items():
                _set_size(chosen[uuid], diameter, drill)
            with board_transaction() as live:
                live.update_items([chosen[u] for u in size_of])
                fresh = {
                    item.id.value: item
                    for item in live.get_items_by_id([chosen[u].id for u in size_of])
                }
            for uuid, wanted in size_of.items():
                item = fresh.get(uuid)
                got = _size_mm(item) if item is not None else None
                if got is not None and all(
                    abs(a - b) <= _TOLERANCE_MM for a, b in zip(got, wanted, strict=True)
                ):
                    applied.append(uuid)
                else:
                    unconfirmed.append(_where(chosen[uuid]))
        head = "Dry run, nothing changed" if dry_run else "Resize"
        lines.insert(
            0,
            f"{head}: {len(chosen)} via(s) to {size_text}; fit {len(fit)}"
            + (f", fit at fallback {fallback[0]:g}/{fallback[1]:g} mm {len(fit_fallback)}"
               if fallback else "")
            + f", blocked {len(final_blocked)}"
            + (f", already that size {already}" if already else "")
            + (f", left alone {len(skipped)}" if skipped else "")
            + ". Checked with KiCad's DRC on a copy of the open board (board rules, zones "
            "refilled).",
        )  # fmt: skip
        if applied:
            lines.append(
                f"Resized {len(applied)} via(s). Zones were not refilled on the board: run "
                f"pcb_refill_zones(), then check. {PERSISTENCE_HINT}"
            )
        lines += listed(f"Fit at {size_text}", [_where(chosen[u]) for u in fit])
        if fallback:
            lines += listed(
                f"Fit at {fallback[0]:g}/{fallback[1]:g} mm",
                [f"{_where(chosen[u])} ({blocked[u][0]})" for u in fit_fallback],
            )
        lines += listed(
            "Blocked, not changed",
            [f"{_where(chosen[u])}: {' | '.join(r)}" for u, r in final_blocked.items()],
        )
        lines += listed("Left alone", skipped)
        lines += listed("New DRC findings naming no resized via", [describe(e, "") for e in unsure])
        lines += listed("Not confirmed by KiCad, check these", unconfirmed)
        return "\n".join(lines)
