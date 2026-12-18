"""Compare the board's copper with a git revision: pcb_diff_copper."""

from __future__ import annotations

import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any, cast

from kipy.board_types import ArcTrack
from kipy.proto.board.board_types_pb2 import BoardLayer
from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..connection import get_board
from ..utils.board_copper import CopperItem, NetChange, diff_copper, parse_copper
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


def open_board_copper(board: Any) -> list[CopperItem]:  # noqa: ANN401 - kipy Board
    """Tracks, arcs and vias of the board open in KiCad, as in the saved file."""
    items: list[CopperItem] = []
    for track in cast(Iterable[Any], board.get_tracks()):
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
        drill = via.padstack.drill
        layers = f"{_layer_name(int(drill.start_layer))},{_layer_name(int(drill.end_layer))}"
        at = _xy(via.position)
        items.append(
            CopperItem(
                "via",
                str(via.id.value),
                _net(via),
                layers,
                at,
                at,
                None,
                float(nm_to_mm(int(via.diameter))),
                float(nm_to_mm(int(via.drill_diameter))),
            )  # fmt: skip
        )
    return items


def _git(root: Path, *args: str) -> str:
    """Run git in ``root``; raise ValueError with git's own message on failure."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, list arguments, no shell
            ["git", "-C", str(root), *args],  # noqa: S607 - git from PATH, as elsewhere
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"git could not be run: {exc}") from exc
    if done.returncode != 0:
        message = (done.stderr or done.stdout).strip().splitlines()
        raise ValueError(message[-1] if message else f"git {args[0]} failed")
    return done.stdout


def revision_text(pcb_file: Path, revision: str) -> tuple[str, str]:
    """The board file as it was at ``revision``, and that commit's short id."""
    if not revision or revision.startswith("-") or any(c.isspace() or c == "\0" for c in revision):
        raise ValueError(f"'{revision}' is not a revision name.")
    folder = pcb_file.resolve().parent
    root = Path(_git(folder, "rev-parse", "--show-toplevel").strip())
    try:
        commit = _git(
            root, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{revision}^{{commit}}"
        ).strip()
    except ValueError:
        raise ValueError(f"the repository has no commit '{revision}'") from None
    try:
        relative = pcb_file.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        raise ValueError(f"{pcb_file} is not inside the repository at {root}") from None
    return _git(root, "show", f"{commit}:{relative}"), commit[:10]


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
        and items that changed (same UUID, moved, resized or on another layer or
        net), with their UUIDs. Items are matched by UUID. Reads only; changes
        nothing.

        Args:
            revision: Any git revision: HEAD, a branch, a tag, a commit id, HEAD~3.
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
            new = open_board_copper(get_board())
            new_bad = 0
            label = "the board open in KiCad"
        else:
            try:
                new, new_bad = parse_copper(Path(pcb_file).read_text(encoding="utf-8"), "the file")
            except (OSError, ValueError) as exc:
                return f"Could not read {pcb_file}: {exc}"
            label = "the saved file"
        changes = diff_copper(old, new)
        if nets is not None:
            wanted = set(nets)
            changes = {net: change for net, change in changes.items() if net in wanted}
        lines = [f"Copper changes from {revision} ({commit}) to {label}:"]
        if not changes:
            lines.append("No changes." if nets is None else "No changes on those nets.")
        for net in sorted(changes):
            lines.extend(_summary(net, changes[net], max_uuids))
        added = sum(len(c.added) for c in changes.values())
        removed = sum(len(c.removed) for c in changes.values())
        changed = sum(len(c.changed) for c in changes.values())
        lines.append(
            f"Total: {added} added, {removed} removed, {changed} changed, on {len(changes)} net(s)."
        )
        if old_bad or new_bad:
            lines.append(
                f"Not read: {old_bad} item(s) at {revision} and {new_bad} in {label} "
                "(missing a UUID or position); they are not in the counts."
            )
        return "\n".join(lines)
