"""Copper checks: stacked vias, vias in pads, inner tracks through other nets' pours."""

from __future__ import annotations

from typing import Any

import pytest

from kicad_mcp.tools.copper_check import (
    Island,
    Pad,
    Track,
    Via,
    inside,
    stacked_vias,
    tracks_in_islands,
    vias_in_pads,
)
from kicad_mcp.utils.arc_geometry import arc_points
from tests.conftest import call_tool_text

_ALL = frozenset({"F.Cu", "In1.Cu", "In2.Cu", "B.Cu"})
_ORDER = ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]


def _square(x1: float, y1: float, x2: float, y2: float) -> list[tuple[float, float]]:
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]


def _via(uuid: str, net: str, x: float, y: float, size: float = 0.6, drill: float = 0.3,
         layers: frozenset[str] = _ALL) -> Via:  # fmt: skip
    return Via.plain(uuid, net, x, y, size, drill, layers)


def test_inside_counts_the_outline_as_inside() -> None:
    ring = _square(0, 0, 4, 4)
    assert inside((2, 2), ring) and inside((0, 2), ring) and not inside((5, 2), ring)


def test_touching_or_overlapping_vias_are_stacked_and_apart_ones_are_not() -> None:
    vias = [
        _via("a", "GND", 0.0, 0.0),
        _via("b", "GND", 0.45, 0.0),  # hole edge 0.3 from a's centre = a's copper
        _via("c", "3V3", 5.0, 0.0),
        _via("d", "SIG", 5.6, 0.0),  # 0.6 apart: copper touches, holes clear
    ]
    found = stacked_vias(vias, _ORDER)
    assert [(f.uuid, f.net, f.layer) for f in found] == [("a", "GND", "F.Cu,In1.Cu,In2.Cu,B.Cu")]
    assert "via b" in found[0].detail and "mm overlap" in found[0].detail


def test_large_vias_two_grid_cells_apart_are_still_compared() -> None:
    vias = [_via("a", "X", 1.95, 0.0, 3.0, 1.5), _via("b", "Y", 4.05, 0.0, 3.0, 1.5)]
    assert [f.uuid for f in stacked_vias(vias)] == ["a"]


def test_blind_vias_on_different_layers_are_not_stacked() -> None:
    top = _via("top", "A", 0.0, 0.0, layers=frozenset({"F.Cu", "In1.Cu"}))
    bottom = _via("bottom", "B", 0.0, 0.0, layers=frozenset({"In2.Cu", "B.Cu"}))
    assert stacked_vias([top, bottom], _ORDER) == []
    shared = _via("mid", "C", 0.1, 0.0, layers=frozenset({"In1.Cu", "In2.Cu"}))
    found = stacked_vias([top, shared], _ORDER)
    assert [(f.uuid, f.layer) for f in found] == [("top", "In1.Cu")]


def test_a_via_on_a_pad_is_found_with_the_pad_net() -> None:
    pad = Pad("p1", "VCC", "U1 pad 3", 10, 10, frozenset({"F.Cu"}))
    pad.shapes["F.Cu"] = _square(9, 9, 11, 11)
    vias = [_via("v1", "VCC", 10.2, 10.1), _via("v2", "GND", 10.9, 9.5), _via("v3", "GND", 12, 10)]
    found = vias_in_pads(vias, [pad], _ORDER)
    assert [(f.uuid, f.layer, f.detail) for f in found] == [
        ("v1", "F.Cu", "inside U1 pad 3 (same net)"),
        ("v2", "F.Cu", "inside U1 pad 3 (pad net VCC)"),
    ]


def test_a_buried_via_under_a_front_pad_is_not_in_it() -> None:
    pad = Pad("p1", "VCC", "U1 pad 3", 10, 10, frozenset({"F.Cu"}), {"F.Cu": _square(9, 9, 11, 11)})
    buried = _via("v", "GND", 10, 10, layers=frozenset({"In1.Cu", "In2.Cu"}))
    assert vias_in_pads([buried], [pad]) == []


def test_each_side_of_a_through_pad_is_tested() -> None:
    pad = Pad("p", "X", "J1 pad 1", 0, 0, _ALL)
    pad.shapes = {"F.Cu": _square(-0.5, -0.5, 0.5, 0.5), "B.Cu": _square(-1, -1, 1, 1)}
    found = vias_in_pads([_via("v", "Y", 0.75, 0.0)], [pad], _ORDER)
    assert [(f.uuid, f.layer) for f in found] == [("v", "B.Cu")]


def _plane(net: str = "3V3") -> Island:
    # A pour with a slot cleared from its left edge to x=6 around y=5,
    # as wide as KiCad clears for a 0.2 mm track.
    outline = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 5.3), (6, 5.3), (6, 4.7), (0, 4.7)]
    return Island("IN2_3V3", net, "In2.Cu", outline, [], 0.2)


def _track(
    uuid: str, net: str, layer: str, a: tuple[float, float], b: tuple[float, float]
) -> Track:
    return Track(uuid, net, layer, [a, b], 0.2)


def test_a_track_cutting_through_a_pour_from_its_edge_is_found_with_its_length() -> None:
    # The fill outline goes round the slot, so the track is outside the outline;
    # the copper on both sides still shows it runs through.
    found = tracks_in_islands([_track("t1", "SIG", "In2.Cu", (-1, 5), (5.8, 5))], [_plane()], [])
    assert [(f.uuid, f.net, f.layer) for f in found] == [("t1", "SIG", "In2.Cu")]
    assert "zone IN2_3V3 (net 3V3) has copper on both sides for about" in found[0].detail
    length = float(found[0].detail.split("about ")[1].split(" mm")[0])
    assert 5.0 < length < 6.5


def test_a_track_in_a_hole_of_a_pour_is_found() -> None:
    island = Island("GND", "GND", "In1.Cu", _square(0, 0, 10, 10), [_square(2, 4.7, 8, 5.3)])
    track = _track("t2", "SIG", "In1.Cu", (2.5, 5.0), (7.5, 5.0))
    assert len(tracks_in_islands([track], [island], [])) == 1


def test_same_net_outer_layer_elsewhere_and_pad_cases_are_left_out() -> None:
    plane = _plane()
    cases = [
        _track("same", "3V3", "In2.Cu", (-1, 5), (5.8, 5)),
        _track("outer", "SIG", "F.Cu", (-1, 5), (5.8, 5)),
        _track("elsewhere", "SIG", "In2.Cu", (12, 2), (12, 8)),
        _track("other-layer", "SIG", "In1.Cu", (-1, 5), (5.8, 5)),
    ]
    assert tracks_in_islands(cases, [plane], []) == []
    pad = Pad("p", "SIG", "J1 pad 1", 5.0, 2.0, frozenset({"In2.Cu"}))
    track = _track("served", "SIG", "In2.Cu", (-1, 5), (5.8, 5))
    assert tracks_in_islands([track], [plane], [pad]) == []


def test_an_arc_track_is_judged_on_its_curve_not_a_chord() -> None:
    island = Island("Z", "GND", "In1.Cu", _square(4, 4, 6, 6))
    path = arc_points((-10.0, 0.0), (0.0, 10.0), (10.0, 0.0), 0.1)
    assert tracks_in_islands([Track("arc", "SIG", "In1.Cu", path, 0.2)], [island], []) == []
    near = Island("Z", "GND", "In1.Cu", _square(6.0, 6.0, 8.2, 8.2), [])
    found = tracks_in_islands([Track("arc", "SIG", "In1.Cu", path, 0.2)], [near], [])
    assert len(found) == 1
    x, y = found[0].x, found[0].y
    assert abs((x * x + y * y) ** 0.5 - 10.0) < 0.01  # the point is on the arc


def test_a_long_track_is_sampled_all_the_way_to_its_end() -> None:
    outline = [(98.5, -1), (101, -1), (101, 1), (98.5, 1), (98.5, 0.3), (100.4, 0.3),
               (100.4, -0.3), (98.5, -0.3)]  # fmt: skip
    island = Island("Z", "GND", "In1.Cu", outline, [], 0.2)
    track = _track("long", "SIG", "In1.Cu", (0.0, 0.0), (100.0, 0.0))
    assert len(tracks_in_islands([track], [island], [])) == 1


def test_a_single_point_is_reported_as_such() -> None:
    # One island whose two spokes face each other across the track at x=5 only:
    # 0.1 mm wide fingers reaching in from a frame on the right.
    ring = [(4.95, 0.35), (5.05, 0.35), (5.05, 2), (20, 2), (20, -2), (5.05, -2), (5.05, -0.35),
            (4.95, -0.35), (4.95, -3), (21, -3), (21, 3), (4.95, 3)]  # fmt: skip
    island = Island("Z", "GND", "In1.Cu", ring, [], 0.2)
    found = tracks_in_islands([_track("t", "SIG", "In1.Cu", (0, 0), (5.2, 0))], [island], [])
    assert len(found) == 1 and "at 1 separate point(s) only" in found[0].detail


# --- the tool, on a fake board ------------------------------------------------

_MM = 1_000_000


class _CopperBoard:
    def __init__(self, vias: list[Any], zones: list[Any]) -> None:
        self.vias, self.zones = vias, zones

    def get_enabled_layers(self) -> list[int]:
        from kipy.proto.board import board_types_pb2 as b

        return [b.BL_F_Cu, b.BL_In1_Cu, b.BL_In2_Cu, b.BL_B_Cu, b.BL_F_SilkS]

    def get_vias(self) -> list[Any]:
        return self.vias

    def get_footprints(self) -> list[Any]:
        return []

    def get_zones(self) -> list[Any]:
        return self.zones

    def get_tracks(self) -> list[Any]:
        return []


def _kipy_via(name: str, x: float, start: int, end: int) -> Any:  # noqa: ANN401
    from kipy.board_types import Via as KipyVia
    from kipy.geometry import Vector2

    via = KipyVia()
    via.proto.id.value = name
    via.position = Vector2.from_xy(int(x * _MM), 0)
    via.padstack.drill.start_layer, via.padstack.drill.end_layer = start, end
    via.padstack.drill.diameter = Vector2.from_xy(300_000, 300_000)
    via.padstack.copper_layers[0].size = Vector2.from_xy(600_000, 600_000)
    return via


@pytest.mark.anyio
async def test_pcb_check_copper_reports_spans_and_unfilled_zones(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kipy.board_types import Zone
    from kipy.proto.board import board_types_pb2 as b

    from kicad_mcp.server import build_server
    from kicad_mcp.tools import pcb_check_tools

    zone = Zone()
    zone.proto.name = "IN1_GND"
    zone.layers = [b.BL_In1_Cu]
    board = _CopperBoard(
        [
            _kipy_via("top", 0.0, b.BL_F_Cu, b.BL_In1_Cu),
            _kipy_via("bottom", 0.0, b.BL_In2_Cu, b.BL_B_Cu),  # same spot, no shared layer
            _kipy_via("through", 0.1, b.BL_F_Cu, b.BL_B_Cu),  # meets both
        ],
        [zone],
    )
    monkeypatch.setattr(pcb_check_tools, "get_board", lambda: board)
    answer = await call_tool_text(build_server("full"), "pcb_check_copper", {})
    assert answer.splitlines()[0] == "Stacked vias: 2"
    assert "stacked via: net (none), F.Cu,In1.Cu, (0.000, 0.000) mm, top" in answer
    assert "stacked via: net (none), In2.Cu,B.Cu, (0.000, 0.000) mm, bottom" in answer
    assert "Inner tracks through other nets' pours (candidates): 0" in answer
    assert "Not fully checked: 1 inner zone(s) are not filled (IN1_GND)" in answer
    assert answer.endswith("Vias on the board: 3")
    bad = await call_tool_text(build_server("full"), "pcb_check_copper", {"checks": ["nope"]})
    assert bad.startswith("Unknown check(s): nope.")


def test_vias_meet_only_where_their_copper_is_on_a_shared_layer() -> None:
    # Front 1.2 mm, inner and back 0.6 mm; a buried In1-In2 via 0.6 mm away.
    sizes = {"F.Cu": 1.2, "In1.Cu": 0.6, "In2.Cu": 0.6, "B.Cu": 0.6}
    big = Via("a", "X", 0.0, 0.0, 0.3, _ALL, sizes)
    buried = Via.plain("b", "Y", 0.6, 0.0, 0.6, 0.3, frozenset({"In1.Cu", "In2.Cu"}))
    assert stacked_vias([big, buried], _ORDER) == []
    top = Via.plain("c", "Y", 0.6, 0.0, 0.6, 0.3, frozenset({"F.Cu", "In1.Cu"}))
    assert [(f.uuid, f.layer) for f in stacked_vias([big, top], _ORDER)] == [("a", "F.Cu")]
    # Unused inner annuli removed: only the holes can meet there.
    bare = Via("d", "X", 0.0, 0.0, 0.3, _ALL, {"F.Cu": 0.6, "B.Cu": 0.6})
    near = Via.plain("e", "Y", 0.4, 0.0, 0.6, 0.3, frozenset({"In1.Cu", "In2.Cu"}))
    assert [(f.uuid, f.layer) for f in stacked_vias([bare, near], _ORDER)] == [
        ("d", "In1.Cu,In2.Cu")
    ]


def _spokes() -> Island:
    # One island whose two 0.1 mm spokes face each other across y=0 at x=5 only.
    ring = [(4.95, 0.35), (5.05, 0.35), (5.05, 2), (20, 2), (20, -2), (5.05, -2), (5.05, -0.35),
            (4.95, -0.35), (4.95, -3), (21, -3), (21, 3), (4.95, 3)]  # fmt: skip
    return Island("Z", "GND", "In1.Cu", ring, [], 0.2)


def test_a_vertex_shared_by_two_pieces_is_one_place_not_a_run() -> None:
    path = [(4.91, 0.000405), (5.0, 0.0), (5.09, 0.000405)]
    found = tracks_in_islands([Track("v", "SIG", "In1.Cu", path, 0.2)], [_spokes()], [])
    assert len(found) == 1 and "at 1 separate point(s) only" in found[0].detail


def test_separate_hits_are_not_joined_into_a_run() -> None:
    # A pour whose holes leave two 0.02 mm strips of copper across the track, 10 mm apart.
    holes = [_square(-0.9, -4, -0.01, 4), _square(0.01, -4, 9.99, 4), _square(10.01, -4, 11.9, 4)]
    island = Island("Z", "GND", "In1.Cu", _square(-1, -5, 12, 5), holes, 0.2)
    track = _track("t", "SIG", "In1.Cu", (-0.6, 0.0), (10.5, 0.0))
    found = tracks_in_islands([track], [island], [], spacing=0.05)
    assert len(found) == 1 and "at 2 separate point(s) only" in found[0].detail


def test_a_run_after_a_miss_counts_from_its_first_hit() -> None:
    found = tracks_in_islands([_track("t1", "SIG", "In2.Cu", (-3, 5), (5.8, 5))], [_plane()], [])
    length = float(found[0].detail.split("about ")[1].split(" mm")[0])
    assert 5.0 < length < 6.3  # the slot is about 6 mm long; the first 3 mm are outside


def test_a_pad_with_unconfirmed_copper_does_not_hide_a_candidate() -> None:
    track = _track("t1", "SIG", "In2.Cu", (-1, 5), (5.8, 5))
    pad = Pad("p", "SIG", "J1 pad 1", 5.0, 2.0, frozenset({"In2.Cu"}))
    assert tracks_in_islands([track], [_plane()], [pad]) == []
    pad.unsure = frozenset({"In2.Cu"})
    found = tracks_in_islands([track], [_plane()], [pad])
    assert len(found) == 1 and "J1 pad 1 of this net is there, but KiCad did not confirm" in (
        found[0].detail
    )


class _UnknownClient:
    """Answers every presence question with "unknown", as an older KiCad may."""

    def send(self, command: Any, response_type: Any) -> Any:  # noqa: ANN401
        from kipy.proto.board import board_commands_pb2 as c

        response = response_type()
        for item in command.items:
            for layer in command.layers:
                entry = response.entries.add()
                entry.item.value, entry.layer, entry.presence = item.value, layer, c.PSP_UNKNOWN
        return response


@pytest.mark.anyio
async def test_unknown_presence_is_disclosed(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kipy.proto.board import board_types_pb2 as b
    from kipy.proto.common.types import DocumentSpecifier

    from kicad_mcp.server import build_server
    from kicad_mcp.tools import pcb_check_tools

    board = _CopperBoard([_kipy_via("v", 0.0, b.BL_F_Cu, b.BL_B_Cu)], [])
    board.document = DocumentSpecifier()  # type: ignore[attr-defined]
    board.client = _UnknownClient()  # type: ignore[attr-defined]
    monkeypatch.setattr(pcb_check_tools, "get_board", lambda: board)
    answer = await call_tool_text(build_server("full"), "pcb_check_copper", {})
    assert "copper presence was unknown on 4 via layer(s); copper was assumed" in answer
