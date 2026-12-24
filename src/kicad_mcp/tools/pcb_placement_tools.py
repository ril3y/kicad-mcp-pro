"""PCB placement tools: move footprints and blocks, placement spec, footprint layer/attrs."""

from __future__ import annotations

import math
from collections.abc import Iterable
from typing import Any, cast

import structlog
from kipy.board_types import (
    BoardItem,
)
from kipy.geometry import Angle, Vector2
from mcp.server.fastmcp import FastMCP

from ..connection import (
    PERSISTENCE_HINT as _PERSISTENCE_HINT,
)
from ..connection import (
    board_transaction,
    get_board,
)
from ..models.common import _FootprintAttributesLike
from ..models.pcb import (
    ApplyPlacementSpecInput,
)
from ..utils.layers import resolve_layer, resolve_layer_name
from ..utils.units import nm_to_mm
from .board_file import (
    _normalize_board_content,
    _parse_board_footprint_blocks,
)
from .metadata import headless_compatible, requires_kicad_running
from .pcb import (
    _append_to_footprint_block,
    _current_stackup_specs,
    _find_footprint_by_reference,
    _get_pcb_file_for_sync,
    _inner_layer_graphic_block,
    _is_copper_stackup_layer,
    _replace_board_blocks,
    _track_within_mm,
    _transactional_board_write,
    delete_items_confirmed,
    net_name_matcher,
)
from .schematic_transfer import _parse_netlist_text as _parse_netlist_text  # re-export

logger = structlog.get_logger(__name__)


def register(mcp: FastMCP) -> None:
    """Register the PCB placement tools."""

    @mcp.tool()
    @requires_kicad_running
    def pcb_move_footprint(
        reference: str, x_mm: float, y_mm: float, rotation_deg: float | None = None
    ) -> str:
        """Move a footprint to an absolute location.

        The footprint keeps its current rotation unless ``rotation_deg`` is given;
        pass it only to turn the footprint as well (0 sets it to 0 degrees).
        """
        footprint = _find_footprint_by_reference(reference)
        if footprint is None:
            return f"Footprint '{reference}' was not found on the active board."

        footprint.position = Vector2.from_xy_mm(x_mm, y_mm)
        if rotation_deg is not None:
            # kipy's orientation setter calls ``.normalize180()`` on its argument
            # (board_types.py:1769), so it must be an Angle, not a raw float.
            name = "angle" if hasattr(footprint, "angle") else "orientation"
            try:
                if not hasattr(footprint, name):
                    raise AttributeError(f"the footprint has no {name}")
                setattr(footprint, name, Angle.from_degrees(rotation_deg))
            except (AttributeError, TypeError) as exc:
                # Nothing has been sent to KiCad yet, so the board is unchanged.
                logger.debug("footprint_rotation_not_supported", error=str(exc))
                return (
                    f"Footprint '{reference}' was not moved: its rotation could not be set "
                    f"to {rotation_deg} deg ({exc}). Try again without rotation_deg to move it "
                    "and keep its rotation."
                )
        with board_transaction() as board:
            board.update_items([cast(BoardItem, footprint)])
        turned = (
            "rotation unchanged" if rotation_deg is None else f"rotation set to {rotation_deg} deg"
        )
        return (
            f"Moved footprint '{reference}' to ({x_mm}, {y_mm}) mm, {turned}. {_PERSISTENCE_HINT}"
        )

    @mcp.tool()
    @requires_kicad_running
    def pcb_apply_placement_spec(placements: list[dict[str, object]]) -> str:
        """Apply a batched footprint placement spec in one IPC transaction.

        Each entry is a record with ``reference`` / ``x_mm`` / ``y_mm`` and
        an optional ``rotation_deg`` (default 0.0). The tool walks the
        list, resolves each footprint, applies position + orientation
        with the same Angle-wrapping that ``pcb_move_footprint`` uses,
        and ships the whole batch via a single ``board.update_items()``
        call. Missing references are reported in the response without
        aborting the rest — partial application is fine because the
        common use case is laying out a fresh board from a spec where
        a typo'd ref shouldn't undo the other 9 footprints.

        Returns a summary listing successful placements, failed ones,
        and the persistence-hint reminder. Pre-fix, callers had to
        issue N round-trips of ``pcb_move_footprint``; this is the
        thin spec-driven version we needed for the junction-passive
        board build.
        """
        payload = ApplyPlacementSpecInput.model_validate({"placements": placements})

        applied: list[str] = []
        missing: list[str] = []
        updated: list[BoardItem] = []

        for item in payload.placements:
            footprint = _find_footprint_by_reference(item.reference)
            if footprint is None:
                missing.append(item.reference)
                continue
            footprint.position = Vector2.from_xy_mm(item.x_mm, item.y_mm)
            if hasattr(footprint, "angle"):
                try:
                    footprint.angle = Angle.from_degrees(item.rotation_deg)
                except (AttributeError, TypeError) as exc:
                    logger.debug(
                        "footprint_angle_not_supported",
                        reference=item.reference,
                        error=str(exc),
                    )
            elif hasattr(footprint, "orientation"):
                try:
                    footprint.orientation = Angle.from_degrees(item.rotation_deg)
                except (AttributeError, TypeError) as exc:
                    logger.debug(
                        "footprint_orientation_not_supported",
                        reference=item.reference,
                        error=str(exc),
                    )
            updated.append(cast(BoardItem, footprint))
            applied.append(f"{item.reference} → ({item.x_mm}, {item.y_mm}) rot={item.rotation_deg}")

        if updated:
            with board_transaction() as board:
                board.update_items(updated)

        lines = [f"Applied {len(applied)} placement(s) in one transaction."]
        for entry in applied:
            lines.append(f"  - {entry}")
        if missing:
            lines.append(f"Skipped {len(missing)} missing reference(s): {', '.join(missing)}")
        lines.append(_PERSISTENCE_HINT)
        return "\n".join(lines)

    @mcp.tool()
    def pcb_move_block(
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
        dx_mm: float,
        dy_mm: float,
    ) -> str:
        """Move a finished block of layout as one piece: parts, tracks, vias and zones.

        Everything that lies wholly inside the rectangle (x1, y1)-(x2, y2) is shifted
        by (dx, dy): footprints by their position, tracks by both ends, vias by their
        position, zones by their whole outline. Use it to carry a placed and routed
        block to another part of the board without redoing it. Refill the zones
        afterwards (pcb_refill_zones). Nothing is saved until pcb_save().
        """
        hint = _PERSISTENCE_HINT
        left, right = sorted((x1_mm, x2_mm))
        top, bottom = sorted((y1_mm, y2_mm))

        def inside(point: Any) -> bool:  # noqa: ANN401 - kipy Vector2
            x, y = nm_to_mm(point.x), nm_to_mm(point.y)
            return left <= x <= right and top <= y <= bottom

        delta = Vector2.from_xy_mm(dx_mm, dy_mm)

        def shifted(point: Any) -> Vector2:  # noqa: ANN401
            return Vector2.from_xy(point.x + delta.x, point.y + delta.y)

        def track_inside(track: Any) -> bool:  # noqa: ANN401
            # An arc counts only if its bulge is inside, not just its ends.
            return _track_within_mm(track, left, top, right, bottom)

        board = get_board()
        moved: list[Any] = []
        counts = {"footprints": 0, "tracks": 0, "vias": 0, "zones": 0}
        for footprint in cast(Iterable[Any], board.get_footprints()):
            if inside(footprint.position):
                footprint.position = shifted(footprint.position)
                moved.append(footprint)
                counts["footprints"] += 1
        for track in cast(Iterable[Any], board.get_tracks()):
            if track_inside(track):
                track.start = shifted(track.start)
                track.end = shifted(track.end)
                if getattr(track, "mid", None) is not None:
                    track.mid = shifted(track.mid)
                moved.append(track)
                counts["tracks"] += 1
        for via in cast(Iterable[Any], board.get_vias()):
            if inside(via.position):
                via.position = shifted(via.position)
                moved.append(via)
                counts["vias"] += 1
        for zone in cast(Iterable[Any], board.get_zones()):
            box = zone.bounding_box()
            corner = Vector2.from_xy(box.pos.x + box.size.x, box.pos.y + box.size.y)
            if inside(box.pos) and inside(corner):
                zone.move(delta)
                moved.append(zone)
                counts["zones"] += 1
        if not moved:
            return "Nothing lies wholly inside that rectangle; nothing moved."
        with board_transaction() as live:
            live.update_items(cast(list[BoardItem], moved))
        summary = ", ".join(f"{count} {kind}" for kind, count in counts.items())
        return f"Moved {summary} by ({dx_mm}, {dy_mm}) mm. {hint}"

    @mcp.tool()
    def pcb_delete_block_copper(
        x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float, zones: bool = True
    ) -> str:
        """Delete the routing of a block: tracks, vias and zones wholly inside a rectangle.

        Footprints are kept. Use it before laying a block out again somewhere else.
        Pass ``zones=False`` to keep the zones and delete only tracks and vias.
        Nothing is saved until pcb_save().
        """
        hint = _PERSISTENCE_HINT
        left, right = sorted((x1_mm, x2_mm))
        top, bottom = sorted((y1_mm, y2_mm))

        def inside(point: Any) -> bool:  # noqa: ANN401 - kipy Vector2
            x, y = nm_to_mm(point.x), nm_to_mm(point.y)
            return left <= x <= right and top <= y <= bottom

        def track_inside(track: Any) -> bool:  # noqa: ANN401
            # An arc counts only if its bulge is inside, not just its ends.
            return _track_within_mm(track, left, top, right, bottom)

        board = get_board()
        doomed: list[Any] = []
        counts = {"tracks": 0, "vias": 0, "zones": 0}
        for track in cast(Iterable[Any], board.get_tracks()):
            if track_inside(track):
                doomed.append(track.id)
                counts["tracks"] += 1
        for via in cast(Iterable[Any], board.get_vias()):
            if inside(via.position):
                doomed.append(via.id)
                counts["vias"] += 1
        for zone in cast(Iterable[Any], board.get_zones()) if zones else []:
            box = zone.bounding_box()
            corner = Vector2.from_xy(box.pos.x + box.size.x, box.pos.y + box.size.y)
            if inside(box.pos) and inside(corner):
                doomed.append(zone.id)
                counts["zones"] += 1
        if not doomed:
            return "No tracks, vias or zones lie wholly inside that rectangle."
        with board_transaction() as live:
            live.remove_items_by_id(doomed)
        summary = ", ".join(f"{count} {kind}" for kind, count in counts.items())
        return f"Deleted {summary}. {hint}"

    @mcp.tool()
    def pcb_delete_net_copper(
        nets: list[str],
        x1_mm: float | None = None,
        y1_mm: float | None = None,
        x2_mm: float | None = None,
        y2_mm: float | None = None,
        tracks: bool = True,
        vias: bool = True,
        dry_run: bool = False,
        keep_x1_mm: float | None = None,
        keep_y1_mm: float | None = None,
        keep_x2_mm: float | None = None,
        keep_y2_mm: float | None = None,
    ) -> str:
        """Delete the tracks and vias of the named nets, to route them again.

        Footprints, pads and zones are kept. Nothing is saved until pcb_save().
        Run it with ``dry_run=True`` first: it lists the nets that would lose copper.

        Args:
            nets: Net names exactly as pcb_get_nets gives them (upper and lower case
                count). Only "*" (any run of characters) and "?" (one character)
                are wildcards, e.g. "/LED Driver/SW*"; every other character,
                brackets included, stands for itself. A name that is exactly a net
                of the board means that net alone, even with a "*" or "?" in it.
            x1_mm, y1_mm, x2_mm, y2_mm: Give all four to delete only what lies inside
                that rectangle: a track when its centre line is wholly inside (one
                that crosses the edge is kept), a via when its centre is inside.
            tracks: Delete tracks (arcs included).
            vias: Delete vias.
            dry_run: Report what would be deleted and delete nothing.
            keep_x1_mm, keep_y1_mm, keep_x2_mm, keep_y2_mm: Give all four to keep what
                lies wholly inside this box: a track when its centre line is wholly
                inside, a via when its centre is inside. Everything else of those nets
                is deleted (within the rectangle above, if one is given). Use it to
                keep a finished escape and rip up the rest.
        """
        hint = _PERSISTENCE_HINT
        patterns = list(dict.fromkeys(name.strip() for name in nets if name.strip()))
        if not patterns:
            return "No net names were supplied."
        corners = (x1_mm, y1_mm, x2_mm, y2_mm)
        if any(value is None for value in corners) and any(value is not None for value in corners):
            return "Give all four of x1_mm, y1_mm, x2_mm, y2_mm for a rectangle, or none of them."
        box: tuple[float, float, float, float] | None = None
        if x1_mm is not None and y1_mm is not None and x2_mm is not None and y2_mm is not None:
            box = (min(x1_mm, x2_mm), min(y1_mm, y2_mm), max(x1_mm, x2_mm), max(y1_mm, y2_mm))
        keeps = (keep_x1_mm, keep_y1_mm, keep_x2_mm, keep_y2_mm)
        if any(value is None for value in keeps) and any(value is not None for value in keeps):
            return (
                "Give all four of keep_x1_mm, keep_y1_mm, keep_x2_mm, keep_y2_mm for a keep "
                "box, or none of them."
            )
        if any(value is not None and not math.isfinite(value) for value in (*corners, *keeps)):
            return "Box corners must be finite numbers."
        keep: tuple[float, float, float, float] | None = None
        if (
            keep_x1_mm is not None
            and keep_y1_mm is not None
            and keep_x2_mm is not None
            and keep_y2_mm is not None
        ):
            keep = (
                min(keep_x1_mm, keep_x2_mm),
                min(keep_y1_mm, keep_y2_mm),
                max(keep_x1_mm, keep_x2_mm),
                max(keep_y1_mm, keep_y2_mm),
            )
        board = get_board()
        pattern_of = net_name_matcher(
            patterns, (str(net.name) for net in cast(Iterable[Any], board.get_nets()))
        )

        def via_inside(via: Any, area: tuple[float, float, float, float] | None) -> bool:  # noqa: ANN401
            if area is None:
                return True
            x, y = nm_to_mm(via.position.x), nm_to_mm(via.position.y)
            return area[0] <= x <= area[2] and area[1] <= y <= area[3]

        def within(item: Any, kind: int, area: tuple[float, float, float, float]) -> bool:  # noqa: ANN401
            return _track_within_mm(item, *area) if kind == 0 else via_inside(item, area)

        doomed: dict[str, tuple[str, int]] = {}  # id -> (net, 0 track / 1 via)
        matched: set[str] = set()
        kept_outside = 0
        kept_in_keep = 0
        for kind, wanted, items in (
            (0, tracks, board.get_tracks()),
            (1, vias, board.get_vias()),
        ):
            for item in cast(Iterable[Any], items) if wanted else []:
                net_name = str(getattr(getattr(item, "net", None), "name", "") or "")
                pattern = pattern_of(net_name) if net_name else None
                if pattern is None:
                    continue
                matched.add(pattern)
                if box is not None and not within(item, kind, box):
                    kept_outside += 1
                    continue
                if keep is not None and within(item, kind, keep):
                    kept_in_keep += 1
                    continue
                doomed[str(item.id.value)] = (net_name, kind)

        def tally(ids: Iterable[str]) -> dict[str, list[int]]:
            counts: dict[str, list[int]] = {}
            for item_id in ids:
                net_name, kind = doomed[item_id]
                counts.setdefault(net_name, [0, 0])[kind] += 1
            return counts

        missing = [pattern for pattern in patterns if pattern not in matched]
        lines: list[str] = []
        changed = False
        if not doomed:
            lines.append("Nothing to delete: no track or via of those nets matches.")
        else:
            refused: list[str] = []
            unconfirmed: list[str] = []
            request = ""
            done = list(doomed)
            if not dry_run:
                done, refused, unconfirmed, request = delete_items_confirmed(
                    list(doomed), board_transaction
                )
                changed = bool(done or unconfirmed)
            counts = tally(done)
            total_tracks = sum(count[0] for count in counts.values())
            total_vias = sum(count[1] for count in counts.values())
            verb = "Would delete" if dry_run else "Deleted"
            lines.append(
                f"{verb} {total_tracks} track(s) and {total_vias} via(s) of {len(counts)} net(s):"
            )
            lines.extend(
                f"- {name}: {count[0]} track(s), {count[1]} via(s)"
                for name, count in sorted(counts.items())
            )
            if request:
                lines.append(f"KiCad answered {request} for the request.")
            if refused:
                lines.append(f"Refused by KiCad ({len(refused)}): {', '.join(refused[:20])}.")
            if unconfirmed:
                lines.append(
                    f"Not confirmed either way, check the board ({len(unconfirmed)}): "
                    f"{', '.join(unconfirmed[:20])}."
                )
        if kept_outside:
            lines.append(
                f"Kept {kept_outside} piece(s) of those nets not wholly inside the rectangle."
            )
        if kept_in_keep:
            lines.append(f"Kept {kept_in_keep} piece(s) of those nets wholly inside the keep box.")
        if missing:
            lines.append(f"No tracks or vias found for: {', '.join(missing)}.")
        if changed:
            lines.append(hint)
        return "\n".join(lines)

    @mcp.tool()
    @requires_kicad_running
    def pcb_set_footprint_layer(reference: str, layer: str) -> str:
        """Set the footprint copper side."""
        footprint = _find_footprint_by_reference(reference)
        if footprint is None:
            return f"Footprint '{reference}' was not found on the active board."
        footprint.layer = resolve_layer(layer)
        with board_transaction() as board:
            board.update_items([cast(BoardItem, footprint)])
        return f"Updated footprint '{reference}' to layer '{layer}'. {_PERSISTENCE_HINT}"

    @mcp.tool()
    @requires_kicad_running
    def pcb_set_footprint_attributes(
        reference: str,
        do_not_populate: bool | None = None,
        exclude_from_bom: bool | None = None,
        exclude_from_position_files: bool | None = None,
        not_in_schematic: bool | None = None,
    ) -> str:
        """Set DNP / BOM / position-file / schematic-presence flags on a footprint.

        Each flag is independent. Pass ``True`` to enable, ``False`` to clear,
        or omit (the default) to leave that flag untouched. Useful for marking
        DNP parts (e.g. an unpopulated TVS that's still on the BOM for v2),
        or excluding test points from pick-and-place output.

        IMPORTANT: this tool mutates the in-memory board held by pcbnew. The
        change is NOT persisted to the ``.kicad_pcb`` file until ``pcb_save``
        runs. KiCad's autosave timer writes to ``_autosave-*.kicad_pcb``
        siblings, not the canonical file, so closing pcbnew without an
        explicit save silently loses the flags. Always follow this tool with
        ``pcb_save()`` when the change must survive a close-without-save.
        ``not_in_schematic`` is NOT a substitute for
        ``exclude_from_position_files`` — the next ``pcb_sync_from_schematic``
        run will treat ``not_in_schematic=True`` footprints as orphans.
        """
        footprint = _find_footprint_by_reference(reference)
        if footprint is None:
            return f"Footprint '{reference}' was not found on the active board."

        attrs = cast(_FootprintAttributesLike, footprint.attributes)
        changes: list[str] = []
        if do_not_populate is not None:
            attrs.do_not_populate = do_not_populate
            changes.append(f"do_not_populate={do_not_populate}")
        if exclude_from_bom is not None:
            attrs.exclude_from_bill_of_materials = exclude_from_bom
            changes.append(f"exclude_from_bom={exclude_from_bom}")
        if exclude_from_position_files is not None:
            attrs.exclude_from_position_files = exclude_from_position_files
            changes.append(f"exclude_from_position_files={exclude_from_position_files}")
        if not_in_schematic is not None:
            attrs.not_in_schematic = not_in_schematic
            changes.append(f"not_in_schematic={not_in_schematic}")

        if not changes:
            return (
                f"No attribute flags were provided for '{reference}' — nothing "
                f"to update. Pass any of do_not_populate, exclude_from_bom, "
                f"exclude_from_position_files, not_in_schematic."
            )

        with board_transaction() as board:
            board.update_items([cast(BoardItem, footprint)])

        return f"Updated footprint '{reference}': {', '.join(changes)}. {_PERSISTENCE_HINT}"

    @mcp.tool()
    @headless_compatible
    def add_footprint_inner_layer_graphic(
        reference: str,
        layer: str,
        shape_type: str,
        x1_mm: float = 0.0,
        y1_mm: float = 0.0,
        x2_mm: float = 2.0,
        y2_mm: float = 2.0,
        text: str = "",
        stroke_width_mm: float = 0.15,
    ) -> str:
        """Inject an inner-layer graphic primitive into a footprint block."""
        canonical_layer = resolve_layer_name(layer)
        if not canonical_layer.startswith("In") or not canonical_layer.endswith("_Cu"):
            return "Inner-layer footprint graphics must target In1_Cu through In30_Cu."
        try:
            stackup_specs = _current_stackup_specs()
        except ValueError as exc:
            return str(exc)
        copper_layers = [entry for entry in stackup_specs if _is_copper_stackup_layer(entry)]
        if len(copper_layers) < 4:
            return (
                "Inner-layer footprint graphics require a board stackup with at least "
                "four copper layers."
            )
        if canonical_layer not in {layer.name.replace(".", "_") for layer in copper_layers}:
            return (
                f"Layer '{canonical_layer}' is not present in the current stackup. "
                "Update the board stackup before writing inner-layer graphics."
            )

        board_content = _normalize_board_content(
            _get_pcb_file_for_sync().read_text(encoding="utf-8")
        )
        footprints = _parse_board_footprint_blocks(board_content)
        entry = footprints.get(reference)
        if entry is None:
            return f"Footprint '{reference}' was not found in the board file."

        graphic = _inner_layer_graphic_block(
            shape_type=shape_type.casefold(),
            layer=canonical_layer,
            x1_mm=x1_mm,
            y1_mm=y1_mm,
            x2_mm=x2_mm,
            y2_mm=y2_mm,
            text=text,
            stroke_width_mm=stroke_width_mm,
        )
        updated_block = _append_to_footprint_block(str(entry["block"]), graphic)
        _transactional_board_write(
            lambda current: _replace_board_blocks(current, {reference: updated_block}, [])
        )
        return (
            f"Added {shape_type} inner-layer graphic to footprint '{reference}' "
            f"on {canonical_layer}."
        )
