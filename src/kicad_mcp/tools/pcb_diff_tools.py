"""Compare the board's copper with a git revision: pcb_diff_copper."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

from kipy.board_types import ArcTrack
from kipy.proto.board.board_types_pb2 import BoardLayer, PadStackType
from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..connection import get_board
from ..utils.board_copper import CopperItem, NetChange, diff_copper, duplicates, parse_copper
from ..utils.units import nm_to_mm

_GIT_TIMEOUT_S = 30


def _layer_name(layer: int) -> str:
    try:
        return str(BoardLayer.Name(layer)).removeprefix("BL_").replace("_", ".")
    except ValueError:
        return f"layer {layer}"


def _xy(point: Any) -> tuple[float, float]:  # noqa: ANN401 - kipy Vector2
    return (float(nm_to_mm(int(point.x))), float(nm_to_mm(int(point.y))))


def _net(item: Any) -> str:  # noqa: ANN401
    net = getattr(item, "net", None)
    return str(getattr(net, "name", "") or "")


def _size(entry: Any) -> float:  # noqa: ANN401 - kipy PadStackLayer
    return float(nm_to_mm(int(entry.size.x)))


def _ipc_sizes(padstack: Any, copper: set[str]) -> tuple[float, tuple[tuple[str, float], ...]]:  # noqa: ANN401
    """Front size, and the other sizes as the board file writes them."""
    by_layer = {_layer_name(int(e.layer)): _size(e) for e in padstack.copper_layers}
    front = by_layer.get("F.Cu", next(iter(by_layer.values()), 0.0))
    mode = int(padstack.type)
    if mode == PadStackType.PST_FRONT_INNER_BACK:
        others = [("B.Cu", by_layer.get("B.Cu", front)), ("inner", by_layer.get("In1.Cu", front))]
    elif mode == PadStackType.PST_CUSTOM:
        others = [(n, v) for n, v in by_layer.items() if n != "F.Cu" and n in copper]
    else:
        others = []
    return front, tuple(sorted(others))


def _ipc_backdrills(padstack: Any) -> tuple[tuple[str, float, str, str], ...]:  # noqa: ANN401
    out: list[tuple[str, float, str, str]] = []
    for kind, drill in (("backdrill", padstack.proto.secondary_drill),
                        ("tertiary_drill", padstack.proto.tertiary_drill)):  # fmt: skip
        size = int(drill.diameter.x_nm)
        if size > 0 and int(drill.start_layer) != BoardLayer.BL_UNDEFINED:
            out.append((kind, float(nm_to_mm(size)), _layer_name(int(drill.start_layer)),
                        _layer_name(int(drill.end_layer))))  # fmt: skip
    return tuple(out)


def open_board_copper(board: Any) -> tuple[list[CopperItem], int]:  # noqa: ANN401 - kipy Board
    """Tracks, arcs and vias of the board open in KiCad, as the saved file has them,
    and how many had no UUID."""
    copper = {_layer_name(int(x)) for x in board.get_enabled_layers()}
    items: list[CopperItem] = []
    missing = 0
    for track in cast(Iterable[Any], board.get_tracks()):
        if not str(track.id.value):
            missing += 1
            continue
        kind = "arc" if isinstance(track, ArcTrack) else "track"
        items.append(
            CopperItem(
                kind,
                str(track.id.value),
                _net(track),
                _layer_name(int(track.layer)),
                _xy(track.start),
                _xy(track.end),
                _xy(track.mid) if kind == "arc" else None,
                float(nm_to_mm(int(track.width))),
            )  # fmt: skip
        )
    for via in cast(Iterable[Any], board.get_vias()):
        if not str(via.id.value):
            missing += 1
            continue
        padstack = via.padstack
        drill = padstack.drill
        layers = f"{_layer_name(int(drill.start_layer))},{_layer_name(int(drill.end_layer))}"
        at = _xy(via.position)
        front, others = _ipc_sizes(padstack, copper)
        items.append(
            CopperItem(
                "via",
                str(via.id.value),
                _net(via),
                layers,
                at,
                at,
                None,
                front,
                float(nm_to_mm(int(via.drill_diameter))),
                others,
                _ipc_backdrills(padstack),
            )  # fmt: skip
        )
    return items, missing


def _git(root: Path, *args: str, quiet_missing: bool = False) -> tuple[str, str]:
    """Run a read-only git command in ``root``: (stdout, stderr).

    Missing objects are never fetched (``--no-lazy-fetch``). Raises ValueError with
    git's own message on failure; with ``quiet_missing``, rev-parse's "no such
    revision" raises LookupError instead.
    """
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, list arguments, no shell
            # Fixed settings and messages, whatever the user's git config and language.
            ["git", "--no-lazy-fetch", "-c", "core.warnAmbiguousRefs=true", "-C", str(root), *args],  # noqa: S607 - git from PATH
            env={**os.environ, "LC_ALL": "C", "LANGUAGE": "C"},
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"git could not be run: {exc}") from exc
    if done.returncode != 0:
        message = (done.stderr or done.stdout).strip().splitlines()
        if quiet_missing and message and message[-1].endswith("Needed a single revision"):
            raise LookupError(args[-1])
        raise ValueError(message[-1] if message else f"git {args[0]} failed")
    return done.stdout, done.stderr


def _ref_exists(root: Path, ref: str) -> bool:
    try:
        _git(root, "show-ref", "--verify", "--quiet", ref)
    except ValueError:
        return False
    return True


def revision_text(pcb_file: Path, revision: str) -> tuple[str, str]:
    """The board file as it was at ``revision``, and that commit's short id."""
    if not revision or revision.startswith("-") or any(c.isspace() or c == "\0" for c in revision):
        raise ValueError(f"'{revision}' is not a revision name.")
    folder = pcb_file.resolve().parent
    top, _ = _git(folder, "rev-parse", "--show-toplevel")
    root = Path(top.removesuffix("\n"))
    # A name that is both a branch and a tag is refused by checking both refs, before
    # resolving, so a git that does not warn cannot pick one silently. The name ends
    # at the first revision operator (~ ^ : @{); "@" alone is allowed inside a name.
    match = re.match(r"(.*?)(?=[~^:]|@\{|$)", revision)
    base = match.group(1) if match else revision
    suffix = revision[len(base) :]
    if (
        base
        and not base.startswith("refs/")
        and all(_ref_exists(root, f"refs/{kind}/{base}") for kind in ("heads", "tags"))
    ):
        raise ValueError(
            f"'{base}' is both a branch and a tag; "
            f"use refs/heads/{base}{suffix} or refs/tags/{base}{suffix}"
        )
    try:
        out, warnings = _git(
            root, "rev-parse", "--verify", "--end-of-options",
            f"{revision}^{{commit}}", quiet_missing=True,
        )  # fmt: skip
    except LookupError:
        raise ValueError(f"the repository has no commit '{revision}'") from None
    if "ambiguous" in warnings:
        raise ValueError(
            f"'{revision}' names more than one thing; give the full ref name, "
            "such as refs/heads/<branch> or refs/tags/<tag>"
        )
    commit = out.strip()
    try:
        relative = pcb_file.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        raise ValueError(f"{pcb_file} is not inside the repository at {root}") from None
    text, _ = _git(root, "cat-file", "blob", f"{commit}:{relative}")
    return text, commit[:10]


def _summary(net: str, change: NetChange, max_uuids: int) -> list[str]:
    def tally(items: list[CopperItem]) -> str:
        tracks = [i for i in items if i.kind != "via"]
        vias = len(items) - len(tracks)
        length = sum(i.length for i in tracks)
        return f"{len(tracks)} track(s) {length:.2f} mm, {vias} via(s)"

    def ids(items: Iterable[str]) -> str:
        items = list(items)
        shown = ", ".join(items[:max_uuids])
        more = f" (+{len(items) - max_uuids} more)" if len(items) > max_uuids else ""
        return shown + more

    lines = [
        f"{net or '(no net)'}: added {tally(change.added)}; removed {tally(change.removed)}; "
        f"changed {len(change.changed)}"
    ]
    if change.added:
        lines.append(f"  added: {ids(i.uuid for i in change.added)}")
    if change.removed:
        lines.append(f"  removed: {ids(i.uuid for i in change.removed)}")
    if change.changed:
        lines.append(f"  changed: {ids(new.uuid for _old, new in change.changed)}")
    return lines


def register(mcp: FastMCP) -> None:
    """Register the copper diff tool."""

    @mcp.tool()
    def pcb_diff_copper(
        revision: str = "HEAD",
        source: str = "open",
        nets: list[str] | None = None,
        max_uuids: int = 20,
    ) -> str:
        """Compare the board's tracks and vias with the board file at a git revision.

        Lists, per net, the tracks (with their length) and vias added and removed,
        and items that changed (same UUID, moved, resized on any layer, back-drilled
        differently, or on another layer or net), with their UUIDs. Items are matched
        by UUID. The board file is the one now configured; a rename in history is
        not followed. Reads only; changes nothing, and fetches nothing.

        Args:
            revision: Any git revision: HEAD, a branch, a tag, a commit id, HEAD~3. A
                name that is both a branch and a tag is refused; use refs/heads/NAME
                or refs/tags/NAME.
            source: "open" compares the board open in KiCad (unsaved changes
                included); "file" compares the board file as saved on disk.
            nets: Only these nets (exact names). Default: every net that changed.
            max_uuids: UUIDs listed per group; counts and lengths are always complete.
        """
        if source not in ("open", "file"):
            return "source must be 'open' or 'file'."
        if max_uuids < 0:
            return "max_uuids must be 0 or more."
        pcb_file = get_config().pcb_file
        if pcb_file is None:
            return "No board file is set; use kicad_set_project first."
        try:
            old_text, commit = revision_text(Path(pcb_file), revision)
            old, old_bad = parse_copper(old_text, f"the board at {revision}")
        except ValueError as exc:
            return f"Could not read the board at {revision}: {exc}"
        if source == "open":
            new, new_bad = open_board_copper(get_board())
            label = "the board open in KiCad"
        else:
            try:
                new, new_bad = parse_copper(Path(pcb_file).read_text(encoding="utf-8"), "the file")
            except (OSError, ValueError) as exc:
                return f"Could not read {pcb_file}: {exc}"
            label = "the saved file"
        repeated = {f"{revision}": duplicates(old), label: duplicates(new)}
        if any(repeated.values()):
            where = "; ".join(f"{k}: {', '.join(v[:10])}" for k, v in repeated.items() if v)
            return (
                "Cannot compare by UUID: more than one item has the same UUID "
                f"({where}). Nothing was compared."
            )
        changes = diff_copper(old, new)
        if nets is not None:
            wanted = set(nets)
            changes = {net: change for net, change in changes.items() if net in wanted}
        lines = [f"Copper changes from {revision} ({commit}) to {label}:"]
        if old_bad or new_bad:
            lines.append(
                f"INCOMPLETE: {old_bad} item(s) at {revision} and {new_bad} in {label} could "
                "not be read (no UUID or position) and are not compared. An item listed as "
                "added or removed below may be one of them."
            )
        if not changes:
            among = " among the items read" if old_bad or new_bad else ""
            lines.append(
                ("No changes" if nets is None else "No changes on those nets") + among + "."
            )
        for net in sorted(changes):
            lines.extend(_summary(net, changes[net], max_uuids))
        added = sum(len(c.added) for c in changes.values())
        removed = sum(len(c.removed) for c in changes.values())
        changed = sum(len(c.changed) for c in changes.values())
        lines.append(
            f"Total: {added} added, {removed} removed, {changed} changed, on {len(changes)} net(s)."
        )
        return "\n".join(lines)
