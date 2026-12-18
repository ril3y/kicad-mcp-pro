"""PCB routing tools: route track/connection/open, route map, fanout, escape, import."""

from __future__ import annotations

import math
import re
import shutil
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, cast

from kipy.board_types import (
    Track,
    Via,
)
from kipy.geometry import Vector2
from kipy.proto.board.board_types_pb2 import BoardLayer, ViaType
from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..connection import (
    PERSISTENCE_HINT as _PERSISTENCE_HINT,
)
from ..connection import (
    board_transaction,
    get_board,
)
from ..utils.layers import CANONICAL_LAYER_NAMES, resolve_layer
from ..utils.units import _coord_nm, mm_to_nm, nm_to_mm
from .pcb import (
    _find_net,
    _iter_board_pads_with_refs,
    _track_distance_mm,
    _track_points_mm,
    create_items_confirmed,
    stub_reach,
)
from .schematic_transfer import _parse_netlist_text as _parse_netlist_text  # re-export

# Used when KiCad has no track width for a net: KiCad's own default for a net class.
_FALLBACK_TRACK_WIDTH_MM = 0.2

# Grid pitch (nm) of the small clearance map asked for around one pin.
_PIN_MAP_CELL_NM = 25_000


def register(mcp: FastMCP) -> None:
    """Register the PCB routing tools."""

    @mcp.tool()
    def pcb_route_track(
        start: str,
        end: str,
        layer: str = "F_Cu",
        waypoints: list[dict[str, Any]] | None = None,
        shove: bool = False,
        width_mm: float = 0.0,
        allow_partial: bool = False,
    ) -> str:
        """Route one track with KiCad's own interactive (push-and-shove) router.

        The router obeys the board's rules and goes around, or pushes aside, what
        is in the way, as it does under the mouse. Needs a KiCad build that serves
        the RouteTrack API command. Nothing is saved until pcb_save().

        Args:
            start: Where the track begins: a pad as "R24.1" (reference, dot, pad
                number) or a point as "104.6,85.5" in mm. It must lie on a pad, via
                or track; the new track takes that item's net.
            end: Where it ends, in the same forms.
            layer: Copper layer to start on, e.g. "F_Cu", "In2_Cu", "B_Cu".
            waypoints: Points to pass through in order, each ``{"x", "y"}`` in mm
                with an optional ``"layer"``: a different layer there places a via
                and the track continues on that layer.
            shove: Push other nets' tracks and vias aside where the rules allow.
                Off, the router only goes around them.
            width_mm: Track width; 0 uses the width the board's rules give the net.
            allow_partial: Keep the part the router could lay when it cannot reach
                the end. Off, a blocked route adds nothing and the answer says how
                far the router got, which is a good place for a waypoint or a via.
        """
        hint = _PERSISTENCE_HINT
        from ..ipc.route import route_track

        def point(text: str) -> tuple[float, float]:
            text = text.strip()
            if "," in text:
                x_text, y_text = text.split(",", 1)
                return float(x_text), float(y_text)
            reference, _, number = text.partition(".")
            for pad, pad_reference in _iter_board_pads_with_refs():
                if pad_reference == reference and str(pad.number) == number:
                    return (
                        nm_to_mm(_coord_nm(pad.position, "x")),
                        nm_to_mm(_coord_nm(pad.position, "y")),
                    )
            raise ValueError(f"pad {text!r} was not found on the board")

        try:
            first, last = point(start), point(end)
            done = route_track(
                first,
                last,
                layer,
                waypoints=waypoints,
                shove=shove,
                width_mm=width_mm,
                allow_partial=allow_partial,
            )
        except Exception as exc:  # noqa: BLE001 - surface the router's own message
            return f"Not routed: {exc}"
        lines = [
            f"Routed {start} to {end}: {len(done['tracks'])} track piece(s), "
            f"{len(done['vias'])} via(s); "
            + (
                "reached the end item."
                if done["reached_end"]
                else "did NOT reach an item at the end."
            )
        ]
        for track in done["tracks"][:12]:
            lines.append(
                f"  {track['layer']} {track['width']:.2f} mm: "
                f"({track['x1']:.3f}, {track['y1']:.3f}) -> ({track['x2']:.3f}, {track['y2']:.3f})"
            )
        if any(track["width"] <= 0 for track in done["tracks"]):
            lines.append(
                "WARNING: KiCad has no track width for this net, so these pieces are 0 mm "
                "wide. Delete them (pcb_delete_net_copper) and route again with width_mm."
            )
        if len(done["tracks"]) > 12:
            lines.append(f"  ... and {len(done['tracks']) - 12} more")
        for via in done["vias"]:
            lines.append(f"  via at ({via['x']:.3f}, {via['y']:.3f})")
        lines.append(hint)
        return "\n".join(lines)

    from ..utils.route_planner import match_net_rule

    def _board_net_names() -> list[str]:
        return [str(net.name) for net in cast(Iterable[Any], get_board().get_nets())]

    def _route_point(text: str, layer: str) -> tuple[float, float, str]:
        text = text.strip()
        if "," in text:
            x_text, y_text = text.split(",", 1)
            return float(x_text), float(y_text), layer
        reference, _, number = text.partition(".")
        for pad, pad_reference in _iter_board_pads_with_refs():
            if pad_reference == reference and str(pad.number) == number:
                return (
                    nm_to_mm(_coord_nm(pad.position, "x")),
                    nm_to_mm(_coord_nm(pad.position, "y")),
                    layer,
                )
        raise ValueError(f"pad {text!r} was not found on the board")

    def _net_at(text: str) -> str:
        reference, _, number = text.strip().partition(".")
        for pad, pad_reference in _iter_board_pads_with_refs():
            if pad_reference == reference and str(pad.number) == number:
                return str(pad.net.name)
        return ""

    def _kept_copper(keep: set[str]) -> list[tuple[str, float, float, float, float, float]]:
        """Tracks and vias of the kept nets, as the planner wants them."""
        board = get_board()
        kept: list[tuple[str, float, float, float, float, float]] = []
        for track in cast(Iterable[Any], board.get_tracks()):
            if str(track.net.name) in keep:
                layer = BoardLayer.Name(track.layer).removeprefix("BL_")
                half_width = nm_to_mm(track.width) / 2
                # An arc is handed over as short straight pieces along its curve.
                points = _track_points_mm(track)
                for (ax, ay), (bx, by) in zip(points, points[1:], strict=False):
                    kept.append((layer, ax, ay, bx, by, half_width))
        for via in cast(Iterable[Any], board.get_vias()):
            if str(via.net.name) in keep:
                x, y = nm_to_mm(via.position.x), nm_to_mm(via.position.y)
                kept.append(("*", x, y, x, y, 0.3))
        return kept

    def _rip_up(
        places: list[tuple[str, float, float]], keep: set[str], reach_mm: float
    ) -> tuple[list[str], list[Any]]:
        """Delete other nets' tracks and vias on the given places.

        Returns their nets and the deleted items, so they can be put back.
        """
        board = get_board()
        doomed: list[Any] = []
        nets: set[str] = set()

        for track in cast(Iterable[Any], board.get_tracks()):
            name = str(track.net.name)
            if name in keep:
                continue
            layer = BoardLayer.Name(track.layer).removeprefix("BL_")
            limit = reach_mm + nm_to_mm(track.width) / 2
            # Measured to the real curve of an arc, not its chord.
            if any(
                place[0] == layer and _track_distance_mm(track, place[1], place[2]) < limit
                for place in places
            ):
                doomed.append(track)
                nets.add(name)
        for via in cast(Iterable[Any], board.get_vias()):
            name = str(via.net.name)
            if name in keep:
                continue
            vx, vy = nm_to_mm(via.position.x), nm_to_mm(via.position.y)
            if any(
                ((place[1] - vx) ** 2 + (place[2] - vy) ** 2) ** 0.5 < reach_mm + 0.3
                for place in places
            ):
                doomed.append(via)
                nets.add(name)
        if doomed:
            with board_transaction() as live:
                live.remove_items_by_id([item.id for item in doomed])
        return sorted(nets), doomed

    def _route_connection(
        net: str,
        first: tuple[float, float, str],
        last: tuple[float, float, str],
        *,
        layer_costs: dict[str, float],
        via_cost_mm: float,
        avoid: list[dict[str, float]] | None,
        rip_up: bool,
        keep_nets: set[str],
        width_mm: float,
        cell_mm: float,
        rule: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Plan one connection and have KiCad's router draw it; never raises."""
        from ..ipc.route import plan_connection, route_track

        outcome: dict[str, Any] = {"ok": False, "ripped": [], "reason": ""}
        rule = rule or {}
        min_width = float(rule.get("min_width_mm", 0) or 0)
        if min_width > 0:
            width_mm = max(width_mm, min_width)
        if rule.get("layers"):
            allowed = {str(name).replace(".", "_") for name in rule["layers"]}  # type: ignore[union-attr]
            layer_costs = {name: cost for name, cost in layer_costs.items() if name in allowed}
            for name in allowed:
                layer_costs.setdefault(name, 1.0)
        if rule.get("no_vias"):
            if first[2] != last[2]:
                outcome["reason"] = "its ends are on different layers and the net may not use vias"
                return outcome
            layer_costs = {first[2]: 1.0}
        removed: list[Any] = []
        try:
            kept = _kept_copper(keep_nets) if rip_up else None
            plan = plan_connection(
                net,
                first,
                last,
                layer_costs=layer_costs,
                via_cost_mm=via_cost_mm,
                avoid=avoid,
                rip_up=rip_up,
                kept_copper=kept,
                width_mm=width_mm,
                cell_mm=cell_mm,
            )
            if width_mm == 0 and "width" in plan and plan["width"] <= 0:
                # KiCad has no track width for this net (a net class without one):
                # left at 0 the router draws 0 mm tracks. Plan and draw at a real width.
                width_mm = _FALLBACK_TRACK_WIDTH_MM
                outcome["width_note"] = (
                    f"KiCad gives {net} no track width; drawn at {width_mm} mm. "
                    "Pass width_mm or set the net class's track width to choose another."
                )
                plan = plan_connection(
                    net,
                    first,
                    last,
                    layer_costs=layer_costs,
                    via_cost_mm=via_cost_mm,
                    avoid=avoid,
                    rip_up=rip_up,
                    kept_copper=kept,
                    width_mm=width_mm,
                    cell_mm=cell_mm,
                )
            if not plan["ok"] and width_mm == 0 and min_width == 0 and plan.get("width", 0) > 0.21:
                # A wide net often cannot leave a fine-pitch pad; plan it at 0.2 mm,
                # and say so: it is narrower than the net's own width.
                outcome["width_note"] = (
                    f"{net} could not be planned at its own {plan['width']} mm; drawn at "
                    "0.2 mm. Pass width_mm, or min_width_mm in net_rules, to choose another."
                )
                width_mm = 0.2
                plan = plan_connection(
                    net,
                    first,
                    last,
                    layer_costs=layer_costs,
                    via_cost_mm=via_cost_mm,
                    avoid=avoid,
                    rip_up=rip_up,
                    kept_copper=kept,
                    width_mm=width_mm,
                    cell_mm=cell_mm,
                )
            if not plan["ok"]:
                outcome["reason"] = plan["reason"]
                return outcome
            if plan["through"]:
                outcome["ripped"], removed = _rip_up(
                    plan["through"], keep_nets | {net}, plan["width"] / 2 + 0.2
                )
            last_error = ""
            for shove in (False, True):
                try:
                    done = route_track(
                        (first[0], first[1]),
                        (last[0], last[1]),
                        first[2],
                        waypoints=plan["waypoints"],
                        shove=shove,
                        # A width is stated only when the caller, a rule or the 0 mm
                        # fallback above chose one. Otherwise KiCad's router takes the
                        # net's own from the start pad; the map's figure is not put
                        # in its place (an older KiCad reports the editor's width).
                        width_mm=width_mm,
                    )
                except Exception as exc:  # noqa: BLE001 - try the next way
                    last_error = str(exc)
                    continue
                outcome.update(
                    ok=bool(done["reached_end"]),
                    tracks=len(done["tracks"]),
                    vias=len(done["vias"]),
                    length_mm=plan["length_mm"],
                    shove=shove,
                )
                if not outcome["ok"]:
                    outcome["reason"] = "the router stopped short of the end"
                removed = []
                return outcome
            outcome["reason"] = (
                f"planned ({plan['length_mm']} mm, {plan['vias']} via) but not drawn: {last_error}"
            )
        except Exception as exc:  # noqa: BLE001 - report, do not stop a batch
            outcome["reason"] = str(exc)
        if removed:
            # Nothing was drawn: put the ripped pieces back.
            with board_transaction() as live:
                live.create_items(removed)
            outcome["ripped"] = []
        return outcome

    @mcp.tool()
    def pcb_route_map(
        at: str,
        net: str = "",
        layer: str = "F_Cu",
        radius_mm: float = 1.5,
        width_mm: float = 0.0,
        cell_mm: float = 0.1,
    ) -> str:
        """Show where a track of a net may go around a point, as KiCad's rules see it.

        Prints two character maps of the area: with every other net's copper, and
        with only pads, holes, keepouts and the board edge. "#" is not allowed,
        "." allowed, "S" the point. A cell free in the second map but not the first
        is blocked only by tracks, which rip-up could clear. Draws nothing.

        Args:
            at: A pad as "U5.6" or a point "x,y" in mm.
            net: Net name; taken from the pad when ``at`` is a pad.
            layer: Copper layer to show.
            radius_mm: Half the size of the area shown.
            width_mm: Track width; 0 uses the net's own.
            cell_mm: Grid pitch.
        """
        from ..ipc.route import clearance_map

        try:
            x, y, _ = _route_point(at, layer)
        except ValueError as exc:
            return str(exc)
        net_name = net or _net_at(at)
        if not net_name:
            return "Give the net name for a point."
        maps = []
        for ignore in (False, True):
            maps.append(
                clearance_map(
                    net_name,
                    [layer],
                    cell_mm=cell_mm,
                    width_mm=width_mm,
                    include_vias=False,
                    ignore_tracks=ignore,
                )  # fmt: skip
            )
        cell = maps[0]["cell"]
        origin_x, origin_y = maps[0]["origin"]
        columns, rows = maps[0]["columns"], maps[0]["rows"]
        centre_column = int(round((x - origin_x) / cell))
        centre_row = int(round((y - origin_y) / cell))
        span = int(radius_mm / cell)
        out = [
            f"{net_name} on {layer}, track {maps[0]['track_width']:.2f} mm, cell {cell} mm, "
            f"centre ({x:.3f}, {y:.3f}); left: all copper, right: pads and holes only"
        ]
        for row in range(centre_row - span, centre_row + span + 1):
            halves = []
            for grid in maps:
                text = ""
                for column in range(centre_column - span, centre_column + span + 1):
                    if not (0 <= column < columns and 0 <= row < rows):
                        text += " "
                    elif (column, row) == (centre_column, centre_row):
                        text += "S"
                    else:
                        text += "#" if grid["blocked"][layer][row * columns + column] else "."
                halves.append(text)
            out.append("   ".join(halves))
        return "\n".join(out)

    @mcp.tool()
    def pcb_fanout_plane_nets(
        nets: list[str],
        max_distance_mm: float = 2.5,
        width_mm: float = 0.0,
        via_spacing_mm: float = 0.6,
        cell_mm: float = 0.05,
    ) -> str:
        """Give each surface-mount pad of a plane net a short track and a via into its plane.

        For nets carried by copper zones on other layers (ground, a supply): each
        top-side pad of the net gets the shortest legal stub to the nearest place
        where a via fits, lies inside one of the net's zones (and not under a
        higher-priority zone of another net on that layer), and is clear of pads.
        Legality comes from KiCad's clearance map. Pads that already have a via of
        the net within 1 mm are skipped. Nothing is saved until pcb_save().

        Args:
            nets: Plane nets to fan out, e.g. ["GND", "+3V3"].
            max_distance_mm: Longest stub to look for.
            width_mm: Stub width; 0 uses the net's own (0.2 mm is tried when the
                net's own width finds no way out of a fine-pitch pad).
            via_spacing_mm: Least distance between two new vias' centres.
            cell_mm: Grid pitch.
        """
        hint = _PERSISTENCE_HINT
        from ..ipc.route import clearance_map
        from ..utils import route_planner

        board = get_board()

        def zone_shapes(net_name: str) -> list[tuple[int, int, list[tuple[float, float]], str]]:
            shapes = []
            for zone in cast(Iterable[Any], board.get_zones()):
                zone_net = getattr(zone, "net", None)
                name = str(zone_net.name) if zone_net is not None else ""
                points = [
                    (nm_to_mm(node.point.x), nm_to_mm(node.point.y))
                    for node in zone.outline.outline.nodes
                ]
                for layer in zone.layers:
                    shapes.append((int(layer), int(zone.priority), points, name))
            return [shape for shape in shapes if shape[0] != BoardLayer.BL_F_Cu]

        def inside(x: float, y: float, polygon: list[tuple[float, float]]) -> bool:
            hit = False
            for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1], strict=False):
                if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
                    hit = not hit
            return hit

        all_zones = zone_shapes("")
        pads = list(_iter_board_pads_with_refs())
        lines: list[str] = []
        created_total = 0
        for net_name in nets:
            own = [shape for shape in all_zones if shape[3] == net_name]
            if not own:
                lines.append(f"{net_name}: no zone of this net on another layer; skipped.")
                continue

            def in_plane(x: float, y: float) -> bool:
                for layer, priority, polygon, _ in own:  # noqa: B023 - used within the same pass
                    if not inside(x, y, polygon):
                        continue
                    covered = any(
                        other[0] == layer
                        and other[3] != net_name  # noqa: B023 - used within the same pass
                        and other[1] > priority
                        and inside(x, y, other[2])
                        for other in all_zones
                    )
                    if not covered:
                        return True
                return False

            net_pads = [
                (pad, reference)
                for pad, reference in pads
                if str(pad.net.name) == net_name and int(pad.pad_type) == 2  # PT_SMD
            ]
            pad_circles = []
            for pad, _ in pads:
                size = pad.padstack.copper_layers[0].size if pad.padstack.copper_layers else None
                half = max(nm_to_mm(size.x), nm_to_mm(size.y)) / 2 if size is not None else 0.5
                pad_circles.append(
                    (
                        nm_to_mm(_coord_nm(pad.position, "x")),
                        nm_to_mm(_coord_nm(pad.position, "y")),
                        half,
                    )
                )
            taken = [
                (nm_to_mm(via.position.x), nm_to_mm(via.position.y))
                for via in cast(Iterable[Any], board.get_vias())
            ]
            done = skipped = failed = 0
            missed: list[str] = []
            for pad, reference in net_pads:
                px = nm_to_mm(_coord_nm(pad.position, "x"))
                py = nm_to_mm(_coord_nm(pad.position, "y"))
                own_vias = [
                    (nm_to_mm(via.position.x), nm_to_mm(via.position.y))
                    for via in cast(Iterable[Any], board.get_vias())
                    if str(via.net.name) == net_name
                ]
                if any(((vx - px) ** 2 + (vy - py) ** 2) ** 0.5 < 1.0 for vx, vy in own_vias):
                    skipped += 1
                    continue
                result = None
                for width in [width_mm] if width_mm > 0 else [0.0, 0.2]:
                    grid_map = clearance_map(
                        net_name, ["F_Cu"], cell_mm=cell_mm, width_mm=width, include_vias=True
                    )
                    cell = grid_map["cell"]
                    origin_x, origin_y = grid_map["origin"]
                    grid = route_planner.Grid(
                        columns=grid_map["columns"],
                        rows=grid_map["rows"],
                        blocked=[grid_map["blocked"]["F_Cu"]],
                        via_blocked=grid_map["via_blocked"],
                    )
                    via_radius = grid_map["via_diameter"] / 2

                    def accept(column: int, row: int) -> bool:
                        if grid.via_blocked[grid.index(column, row)]:  # noqa: B023 - used within the same pass
                            return False
                        x, y = origin_x + column * cell, origin_y + row * cell  # noqa: B023 - used within the same pass
                        if any(
                            ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5 < half + via_radius + 0.05  # noqa: B023 - used within the same pass
                            for cx, cy, half in pad_circles  # noqa: B023 - used within the same pass
                        ):
                            return False
                        if any(
                            ((x - tx) ** 2 + (y - ty) ** 2) ** 0.5 < via_spacing_mm
                            for tx, ty in taken  # noqa: B023 - used within the same pass
                        ):
                            return False
                        return in_plane(x, y)

                    start = (
                        int(round((px - origin_x) / cell)),
                        int(round((py - origin_y) / cell)),
                    )
                    path = route_planner.nearest_site(
                        grid, start, accept, max_steps=max_distance_mm / cell
                    )
                    if path is not None:
                        result = (path, grid_map, cell, origin_x, origin_y, grid)
                        break
                if result is None:
                    failed += 1
                    missed.append(f"{reference}.{pad.number}")
                    continue
                path, grid_map, cell, origin_x, origin_y, grid = result
                plan = route_planner.Plan(cells=[(0, c, r) for c, r in path], through_tracks=[])
                corners = route_planner.simplify(grid, plan)
                points = [(px, py)] + [
                    (round(origin_x + c * cell, 4), round(origin_y + r * cell, 4))
                    for _, c, r in corners[1:]
                ]
                net = _find_net(net_name)
                items: list[Any] = []
                for (x1, y1), (x2, y2) in zip(points, points[1:], strict=False):
                    track = Track()
                    track.start = Vector2.from_xy_mm(x1, y1)
                    track.end = Vector2.from_xy_mm(x2, y2)
                    track.layer = BoardLayer.BL_F_Cu
                    track.width = mm_to_nm(grid_map["track_width"])
                    track.net = net
                    items.append(track)
                via = Via()
                via.position = Vector2.from_xy_mm(*points[-1])
                via.diameter = mm_to_nm(grid_map["via_diameter"])
                via.drill_diameter = mm_to_nm(grid_map["via_drill"])
                via.type = ViaType.VT_THROUGH
                via.net = net
                items.append(via)
                with board_transaction() as live:
                    live.create_items(items)
                taken.append(points[-1])
                done += 1
                created_total += 1
            note = f"{net_name}: {done} pad(s) fanned out, {skipped} already had a via"
            if failed:
                note += (
                    f", {failed} found no via site within {max_distance_mm} mm: {', '.join(missed)}"
                )
            lines.append(note + ".")
        lines.append(hint)
        del created_total
        return "\n".join(lines)

    @mcp.tool()
    def pcb_escape_pins(
        references: list[str],
        length_mm: float = 0.8,
        skip_nets: list[str] | None = None,
        cell_mm: float = 0.05,
        vias: bool = False,
    ) -> str:
        """Give each signal pin of fine-pitch parts a short straight stub out of its pin row.

        Run it before routing connections: later tracks then start from the stub
        ends, and cannot wall a pin in by running along its pin row. Each stub goes
        straight away from the part's centre, as far as KiCad's clearance map for
        that pin's net allows (up to ``length_mm`` beyond the pad's outer edge);
        pins already reached by a track, pins of skipped nets and unconnected pins
        are left alone. A stub is as wide as its net's tracks but no wider than the
        pad, and is drawn on the pad's own side of the board. Nothing is saved until
        pcb_save().

        Args:
            references: Parts to escape, e.g. ["U2", "U5"].
            length_mm: Stub length beyond the pad.
            skip_nets: Nets to leave alone (plane nets already fanned out, for example).
            cell_mm: Grid pitch of the whole-board map, used only with a KiCad build
                that cannot map a part of the board. Otherwise each pin is checked
                on a 0.025 mm grid of its own, lined up with the pin.
            vias: End each stub in a through via of the net's via size, so the pin can
                be reached from the other side whatever is routed later. The vias are
                staggered in two rows (every second pin of a side one via pitch further
                out) so neighbours keep their clearance; a via blocked there is tried
                further out, up to one more via pitch. A pin with no room for a via
                gets the plain stub and is named in the answer.
        """
        hint = _PERSISTENCE_HINT
        from ..ipc.route import AreaNotSupportedError, clearance_map

        board = get_board()
        wanted = set(references)
        skip = set(skip_nets or [])
        centres = {
            str(footprint.reference_field.text.value): (
                nm_to_mm(footprint.position.x),
                nm_to_mm(footprint.position.y),
            )
            for footprint in cast(Iterable[Any], board.get_footprints())
            if str(footprint.reference_field.text.value) in wanted
        }
        ends = [
            (nm_to_mm(track.start.x), nm_to_mm(track.start.y), str(track.net.name))
            for track in cast(Iterable[Any], board.get_tracks())
        ] + [
            (nm_to_mm(track.end.x), nm_to_mm(track.end.y), str(track.net.name))
            for track in cast(Iterable[Any], board.get_tracks())
        ]
        made = skipped = with_via = vias_landed = 0
        fine_maps = True
        margin_mm = 3.0
        inexact: list[str] = []
        lone_vias: list[str] = []
        blocked: list[str] = []
        no_via: list[str] = []
        unsupported: list[str] = []
        unconfirmed: list[str] = []
        failure = ""
        # Which of the two via rows a pin gets: every second pin along its side.
        side_members: dict[tuple[str, int, int], list[tuple[float, str]]] = {}
        for pad, reference in _iter_board_pads_with_refs() if vias else []:
            if reference not in centres:
                continue
            px = nm_to_mm(_coord_nm(pad.position, "x"))
            py = nm_to_mm(_coord_nm(pad.position, "y"))
            dx, dy = px - centres[reference][0], py - centres[reference][1]
            if abs(dx) >= abs(dy):
                key, along = (reference, 1 if dx > 0 else -1, 0), py
            else:
                key, along = (reference, 0, 1 if dy > 0 else -1), px
            side_members.setdefault(key, []).append((along, str(pad.number)))
        far_row = {
            (key[0], number)
            for key, members in side_members.items()
            for index, (_, number) in enumerate(sorted(members))
            if index % 2
        }
        for pad, reference in _iter_board_pads_with_refs():
            if reference not in wanted:
                continue
            net_name = str(pad.net.name)
            if not net_name or net_name in skip or net_name.startswith("unconnected-"):
                skipped += 1
                continue
            pad_nm = (_coord_nm(pad.position, "x"), _coord_nm(pad.position, "y"))
            px, py = nm_to_mm(pad_nm[0]), nm_to_mm(pad_nm[1])
            cx, cy = centres[reference]
            dx, dy = px - cx, py - cy
            if abs(dx) < 0.6 and abs(dy) < 0.6:
                skipped += 1  # the exposed pad under the part
                continue
            if any(
                net == net_name and abs(x - px) < 0.5 and abs(y - py) < 0.5 for x, y, net in ends
            ):
                skipped += 1
                continue
            name = f"{reference}.{pad.number}"
            # The stub goes on the pad's own copper side.
            padstack = cast(Any, pad).padstack
            pad_layers = set(getattr(padstack, "layers", None) or [])
            if not pad_layers or BoardLayer.BL_F_Cu in pad_layers:
                layer_name, layer_id = "F_Cu", BoardLayer.BL_F_Cu
            elif BoardLayer.BL_B_Cu in pad_layers:
                layer_name, layer_id = "B_Cu", BoardLayer.BL_B_Cu
            else:
                unsupported.append(name)
                continue
            size = padstack.copper_layers[0].size if padstack.copper_layers else None
            sx = nm_to_mm(size.x) if size is not None else 0.3
            sy = nm_to_mm(size.y) if size is not None else 0.3
            half = max(sx, sy) / 2
            unit = ((1 if dx > 0 else -1), 0) if abs(dx) >= abs(dy) else (0, (1 if dy > 0 else -1))
            far = (reference, str(pad.number)) in far_row
            try:
                # Asked for again for each pin: it then knows the stubs and vias just
                # added. A small map lined up with the pin tests the stub's own line;
                # the whole-board map tests grid lines up to half a cell to the side.
                # The map is asked for again when it was not probed at the width the
                # stub will have, or does not reach as far as a via may go.
                # Each pad starts from the net's own width: the width chosen for one
                # pad is not carried to the next pad of the net.
                width_mm = 0.0
                for _ in range(4):
                    grid = None
                    if fine_maps:
                        span_nm = _PIN_MAP_CELL_NM * math.ceil(
                            mm_to_nm(half + length_mm + margin_mm) / _PIN_MAP_CELL_NM
                        )
                        try:
                            grid = clearance_map(
                                net_name,
                                [layer_name],
                                cell_mm=nm_to_mm(_PIN_MAP_CELL_NM),
                                width_mm=width_mm,
                                include_vias=vias,
                                area=(
                                    nm_to_mm(pad_nm[0] - span_nm),
                                    nm_to_mm(pad_nm[1] - span_nm),
                                    nm_to_mm(2 * span_nm),
                                    nm_to_mm(2 * span_nm),
                                ),
                            )
                        except AreaNotSupportedError:
                            fine_maps = False
                    if grid is None:
                        grid = clearance_map(
                            net_name,
                            [layer_name],
                            cell_mm=cell_mm,
                            width_mm=width_mm,
                            include_vias=vias,
                        )
                    probed = float(grid["track_width"])
                    # As wide as the net's tracks, no wider than the pad, never 0
                    # (KiCad may have no width for the net).
                    stub_width = min(probed, sx, sy) if probed > 0 else _FALLBACK_TRACK_WIDTH_MM
                    via_diameter = float(grid.get("via_diameter", 0) or 0)
                    via_drill = float(grid.get("via_drill", 0) or 0)
                    use_via = vias and via_diameter > 0 and via_drill > 0
                    via_pitch = via_diameter + 0.2
                    stub_limit = half + length_mm
                    via_target = stub_limit + (via_pitch if far else 0)
                    via_limit = via_target + via_pitch
                    reach_needed = via_limit if use_via else stub_limit
                    wide_enough = (
                        not fine_maps or reach_needed + 0.1 <= half + length_mm + margin_mm
                    )
                    if abs(stub_width - probed) < 1e-7 and wide_enough:
                        break
                    width_mm = stub_width
                    if not wide_enough:
                        margin_mm = reach_needed - half - length_mm + 0.5
                else:
                    raise RuntimeError("KiCad did not map the pin at the stub's width")
                reach_nm, via_fits, exact = stub_reach(
                    grid,
                    layer_name,
                    pad_nm,
                    unit,
                    mm_to_nm(stub_limit),
                    mm_to_nm(via_target) if use_via else 0,
                    mm_to_nm(via_limit) if use_via else 0,
                )
                if reach_nm < mm_to_nm(half + 0.25):
                    blocked.append(name)
                    continue
                net = _find_net(net_name)
                # The end is the very point the map tested.
                end = Vector2.from_xy(
                    pad_nm[0] + unit[0] * reach_nm, pad_nm[1] + unit[1] * reach_nm
                )
                track = Track()
                track.start = Vector2.from_xy(*pad_nm)
                track.end = end
                track.layer = layer_id
                track.width = mm_to_nm(stub_width)
                track.net = net
                items: list[Any] = [track]
                if via_fits:
                    via = Via()
                    via.position = end
                    via.diameter = mm_to_nm(via_diameter)
                    via.drill_diameter = mm_to_nm(via_drill)
                    via.type = ViaType.VT_THROUGH
                    via.net = net
                    items.append(via)
                confirmed, problems = create_items_confirmed(items, board_transaction)
            except Exception as exc:  # noqa: BLE001 - report what was done so far
                failure = (
                    f"Stopped at {name}: {exc}. If KiCad had already been asked to create "
                    "its stub, check the board for it."
                )
                break
            if problems:
                unconfirmed.append(f"{name} ({'; '.join(problems)})")
            track_made = confirmed[0]
            via_made = via_fits and confirmed[1]
            if track_made:
                made += 1
                if not exact:
                    inexact.append(name)
            if via_made:
                vias_landed += 1
                if track_made:
                    with_via += 1
                else:
                    lone_vias.append(name)
            elif vias and track_made and not via_fits:
                no_via.append(name)
        lines = [
            f"Escaped {made} pin(s); left {skipped} alone (connected, skipped nets, exposed pads)."
        ]
        if vias:
            lines.append(f"{with_via} stub(s) end in a via.")
        if lone_vias:
            lines.append(
                f"A via was created without its stub (KiCad refused the track), remove or "
                f"connect it: {', '.join(lone_vias)}."
            )
        if vias_landed:
            lines.append(
                "Run pcb_refill_zones() next: filled zones on other layers do not yet "
                "clear the new vias, and DRC reports that as clearance errors."
            )
        if no_via:
            lines.append(f"No room for a via (plain stub only): {', '.join(no_via)}.")
        if blocked:
            lines.append(f"No room straight out for: {', '.join(blocked)}.")
        if unsupported:
            lines.append(f"No pad copper on the front or back: {', '.join(unsupported)}.")
        if unconfirmed:
            lines.append(f"KiCad did not confirm every item for: {', '.join(unconfirmed)}.")
        if failure:
            lines.append(failure)
        if not fine_maps:
            lines.append(
                "This KiCad build cannot map a part of the board, so the pins were checked "
                f"on the whole-board grid ({cell_mm} mm or coarser). A stub that only just "
                "fits may have been refused."
            )
        if inexact:
            lines.append(
                "These stubs do not lie on a line of that grid: they were checked on the "
                "grid lines either side, not on their own line, and got no via. Run DRC "
                f"to confirm them: {', '.join(inexact)}."
            )
        if made or unconfirmed or vias_landed:
            lines.append(hint)
        return "\n".join(lines)

    @mcp.tool()
    def pcb_route_connection(
        start: str,
        end: str,
        net: str = "",
        start_layer: str = "F_Cu",
        end_layer: str = "",
        layer_costs: dict[str, float] | None = None,
        via_cost_mm: float = 3.0,
        avoid: list[dict[str, float]] | None = None,
        rip_up: bool = False,
        keep_nets: list[str] | None = None,
        width_mm: float = 0.0,
        cell_mm: float = 0.1,
        net_rules: dict[str, dict[str, Any]] | None = None,
    ) -> str:
        """Plan and route one connection: around parts, through vias, under on other layers.

        A planner first finds the cheapest way over grids that KiCad computes with
        its own rules (where a track or via of this net may go on each layer);
        KiCad's interactive router then draws it. Needs a KiCad build that serves
        GetRoutingClearanceMap and RouteTrack. Nothing is saved until pcb_save().

        Args:
            start: A pad as "R24.1", or a point "x,y" in mm lying on copper of the net.
            end: The same for the other end.
            net: Net name; needed only when both ends are given as points.
            start_layer: Layer of the start item. end_layer defaults to the same.
            layer_costs: Layers the route may use and how dear each is, e.g.
                {"F_Cu": 1, "B_Cu": 1.1, "In2_Cu": 4}; a layer left out or set to 0
                is not used. Default: F_Cu and B_Cu at 1.
            via_cost_mm: A via counts as this much extra track.
            avoid: Keep-away areas, each {"x", "y", "radius_mm", "cost_mm"}: the
                route bends away from them when it can.
            rip_up: When no free way exists, cross other nets' tracks and delete
                those pieces (their nets are named in the answer and then need
                routing again). Pads, holes and the board edge are never crossed.
            keep_nets: Nets whose tracks rip_up must not touch.
            width_mm: Track width; 0 uses the net's own.
            cell_mm: Grid pitch of the plan.
            net_rules: Per-net rules by name pattern, e.g.
                {"/LED Driver/SW*": {"min_width_mm": 0.8, "no_vias": true}}. A rule may
                hold min_width_mm (never planned narrower), layers (the only layers
                allowed), no_vias (stay on one layer) and protect (rip-up keeps it).
        """
        hint = _PERSISTENCE_HINT
        try:
            first = _route_point(start, start_layer)
            last = _route_point(end, end_layer or start_layer)
        except ValueError as exc:
            return f"Not routed: {exc}"
        net_name = net or _net_at(start) or _net_at(end)
        if not net_name:
            return "Not routed: give the net name when both ends are points."
        result = _route_connection(
            net_name,
            first,
            last,
            layer_costs=layer_costs or {"F_Cu": 1.0, "B_Cu": 1.0},
            via_cost_mm=via_cost_mm,
            avoid=avoid,
            rip_up=rip_up,
            keep_nets=set(keep_nets or [])
            | {
                name
                for name in _board_net_names()
                if match_net_rule(name, net_rules).get("protect")
            },
            rule=match_net_rule(net_name, net_rules),
            width_mm=width_mm,
            cell_mm=cell_mm,
        )
        ripped = f" Ripped up pieces of: {', '.join(result['ripped'])}." if result["ripped"] else ""
        if not result["ok"]:
            return f"Not routed ({net_name}): {result['reason']}.{ripped}"
        return (
            f"Routed {net_name}: {result['tracks']} track piece(s), {result['vias']} via(s), "
            f"about {result['length_mm']} mm{', with shove' if result['shove'] else ''}."
            f"{ripped}{' ' + result['width_note'] if result.get('width_note') else ''} {hint}"
        )

    @mcp.tool()
    def pcb_route_open(
        layer_costs: dict[str, float] | None = None,
        via_cost_mm: float = 3.0,
        avoid: list[dict[str, float]] | None = None,
        rip_up: bool = True,
        keep_nets: list[str] | None = None,
        only_nets: list[str] | None = None,
        max_connections: int = 40,
        passes: int = 3,
        cell_mm: float = 0.1,
        net_rules: dict[str, dict[str, Any]] | None = None,
    ) -> str:
        """Route every open connection the rule check reports, one by one.

        Saves the board, reads the open connections from KiCad's rule check, and
        runs the planner and KiCad's router on each (see pcb_route_connection for
        the arguments). A connection with no free way is tried again with rip-up
        when ``rip_up`` is set; ripped nets come back as open connections in the
        next pass. The board is saved after each pass, and the answer lists what
        was routed, what was ripped and what is still open.

        Args:
            only_nets: Route only these nets.
            max_connections: Stop a pass after this many attempts.
            passes: How many times to re-read the open connections and try again.
            net_rules: Per-net rules, as for pcb_route_connection.
        """
        hint = _PERSISTENCE_HINT
        from .validation import _entries, _item_texts, _run_drc_report

        costs = layer_costs or {"F_Cu": 1.0, "B_Cu": 1.0}
        keep = set(keep_nets or []) | {
            name for name in _board_net_names() if match_net_rule(name, net_rules).get("protect")
        }
        board_now = get_board()

        def save() -> None:
            # Pours have to be refilled around the new tracks, or the check reports
            # every pour as overlapping them.
            board_now.refill_zones(block=True, max_poll_seconds=120.0)
            cast(Callable[[], None], board_now.save)()

        lines: list[str] = []
        still: list[str] = []
        counts: list[int] = []
        save()
        pcb_file = get_config().pcb_file
        snapshot = None
        if pcb_file is not None and Path(pcb_file).exists():
            snapshot = get_config().ensure_output_dir("routing") / "before-route-open.kicad_pcb"
            shutil.copy2(pcb_file, snapshot)
        for round_number in range(1, max(1, passes) + 1):
            save()
            _, report, error = _run_drc_report("drc_report.json")
            if report is None:
                return f"Could not read the open connections: {error}"
            opens = _entries(report, "unconnected_items")
            jobs: list[tuple[str, tuple[float, float, str], tuple[float, float, str], str]] = []
            for entry in opens:
                items = [item for item in entry.get("items", []) if isinstance(item, dict)]
                if len(items) != 2:
                    continue
                ends: list[tuple[float, float, str]] = []
                net_name = ""
                for item in items:
                    text = str(item.get("description", ""))
                    found = re.search(r"\[([^\]]+)\]", text)
                    net_name = found.group(1) if found else net_name
                    on = re.search(r" on ([A-Za-z0-9]+\.Cu)", text)
                    layer = on.group(1).replace(".", "_") if on else "F_Cu"
                    spot = item.get("pos", {})
                    ends.append((float(spot.get("x", 0)), float(spot.get("y", 0)), layer))
                if only_nets and net_name not in only_nets:
                    continue
                jobs.append((net_name, ends[0], ends[1], " <-> ".join(_item_texts(entry))))
            counts.append(len(opens))
            if not jobs:
                still = []
                break
            if len(counts) > 1 and counts[-1] >= counts[-2]:
                lines.append(
                    f"Stopped: open connections went from {counts[-2]} to {counts[-1]}, no gain."
                )
                break
            routed = 0
            still = []
            for net_name, first, last, label in jobs[:max_connections]:
                result = _route_connection(
                    net_name, first, last,
                    layer_costs=costs, via_cost_mm=via_cost_mm, avoid=avoid,
                    rip_up=False, keep_nets=keep, width_mm=0.0, cell_mm=cell_mm,
                    rule=match_net_rule(net_name, net_rules),
                )  # fmt: skip
                if not result["ok"] and rip_up:
                    result = _route_connection(
                        net_name, first, last,
                        layer_costs=costs, via_cost_mm=via_cost_mm, avoid=avoid,
                        rip_up=True, keep_nets=keep, width_mm=0.0, cell_mm=cell_mm,
                        rule=match_net_rule(net_name, net_rules),
                    )  # fmt: skip
                if result["ok"]:
                    routed += 1
                    # A net routed in this run is not ripped up again by a later one.
                    keep.add(net_name)
                    note = f"{result['vias']} via(s), about {result['length_mm']} mm"
                    if result["ripped"]:
                        note += f", ripped up pieces of {', '.join(result['ripped'])}"
                    if result.get("width_note"):
                        note += f"; {result['width_note']}"
                    lines.append(f"  pass {round_number}: routed {net_name} ({note})")
                else:
                    still.append(f"  {net_name}: {result['reason']} [{label}]")
            lines.append(
                f"Pass {round_number}: {routed} of {len(jobs[:max_connections])} "
                "open connections routed."
            )
            if routed == 0:
                break
        save()
        _, report, error = _run_drc_report("drc_report.json")
        remaining = len(_entries(report, "unconnected_items")) if report else -1
        lines.append(
            f"Open connections now: {remaining if remaining >= 0 else 'unknown'}. Board saved."
        )
        if counts and remaining > counts[0] and snapshot is not None:
            lines.append(
                f"That is more than the {counts[0]} at the start. "
                f"The board as it was is at {snapshot}."
            )
        elif counts:
            lines.append(f"At the start: {counts[0]}.")
        if still:
            lines.append("Not routed in the last pass:")
            lines.extend(still[:25])
        del hint
        return "\n".join(lines)

    @mcp.tool()
    def pcb_import_routes(ses_path: str = "output/routing/board.ses") -> str:
        """Bring an autorouter's result (Specctra .ses) onto the board as tracks and vias.

        The headless replacement for the PCB editor's File > Import > Specctra
        Session. Run route_autoroute_freerouting first; it writes the file. Nets the
        board does not know are skipped and named. Nothing is saved until pcb_save().
        """
        hint = _PERSISTENCE_HINT
        from ..utils.freerouting import parse_ses

        try:
            path = get_config().resolve_within_project(Path(ses_path))
            tracks, vias = parse_ses(path.read_text(encoding="utf-8", errors="ignore"))
        except (OSError, ValueError) as exc:
            return f"Routes not imported: {exc}"
        if not tracks and not vias:
            return f"No routes found in {path.name}."
        nets: dict[str, Any] = {}
        unknown: set[str] = set()

        def net_of(name: str) -> Any:  # noqa: ANN401 - kipy Net
            if name not in nets and name not in unknown:
                try:
                    nets[name] = _find_net(name)
                except ValueError:
                    unknown.add(name)
            return nets.get(name)

        # Build everything first: a layer or via that cannot be made exactly stops the
        # import before anything reaches the board.
        created: list[Any] = []
        try:
            for entry in tracks:
                net = net_of(entry["net"])
                if net is None:
                    continue
                layer_name = str(entry["layer"])
                canonical = layer_name.replace(".", "_")
                if not (canonical in CANONICAL_LAYER_NAMES and canonical.endswith("_Cu")):
                    raise ValueError(
                        f"a track on net {entry['net']} is on {layer_name}, which is not a "
                        "copper layer"
                    )
                track = Track()
                track.start = Vector2.from_xy_mm(entry["x1"], entry["y1"])
                track.end = Vector2.from_xy_mm(entry["x2"], entry["y2"])
                track.layer = resolve_layer(canonical)
                track.width = mm_to_nm(entry["width"])
                track.net = net
                created.append(track)
            track_count = len(created)
            for entry in vias:
                net = net_of(entry["net"])
                if net is None:
                    continue
                layers = [str(layer) for layer in entry["layers"]]
                for layer in layers:
                    # "signal" is Specctra's name for every signal layer.
                    canonical = layer.replace(".", "_")
                    if layer != "signal" and not (
                        canonical in CANONICAL_LAYER_NAMES and canonical.endswith("_Cu")
                    ):
                        raise ValueError(
                            f"the via at ({entry['x']}, {entry['y']}) mm on net "
                            f"{entry['net']} has a pad on {layer}, which is not a copper layer"
                        )
                # One shape means the same pad on every layer; otherwise the shapes
                # must reach both outer layers. Blind and buried spans are refused.
                if len(layers) > 1 and not {"F.Cu", "B.Cu"} <= set(layers):
                    raise ValueError(
                        f"the via at ({entry['x']}, {entry['y']}) mm on net {entry['net']} "
                        f"spans only {', '.join(layers)}; only through vias can be imported"
                    )
                via = Via()
                via.position = Vector2.from_xy_mm(entry["x"], entry["y"])
                via.diameter = mm_to_nm(entry["diameter"])
                via.drill_diameter = mm_to_nm(entry["drill"])
                via.type = ViaType.VT_THROUGH
                via.net = net
                created.append(via)
        except ValueError as exc:
            return f"Routes not imported, nothing was added: {exc}"
        if created:
            with board_transaction() as board:
                board.create_items(created)
        skipped = f" Skipped unknown nets: {', '.join(sorted(unknown))}." if unknown else ""
        return (
            f"Imported {track_count} track piece(s) and {len(created) - track_count} via(s) "
            f"from {path.name}.{skipped} {hint}"
        )
