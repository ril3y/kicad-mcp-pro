"""Copper checks: stacked vias, vias in pads, inner tracks through other nets' islands."""

from __future__ import annotations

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


def _square(x1: float, y1: float, x2: float, y2: float) -> list[tuple[float, float]]:
    return [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]


def test_inside_counts_the_outline_as_inside() -> None:
    ring = _square(0, 0, 4, 4)
    assert inside((2, 2), ring) and inside((0, 2), ring) and not inside((5, 2), ring)


def test_touching_or_overlapping_vias_are_stacked_and_apart_ones_are_not() -> None:
    vias = [
        Via("a", "GND", 0.0, 0.0, 0.6, 0.3),
        Via("b", "GND", 0.45, 0.0, 0.6, 0.3),  # hole edge 0.3 from a's centre = a's copper
        Via("c", "3V3", 5.0, 0.0, 0.6, 0.3),
        Via("d", "SIG", 5.6, 0.0, 0.6, 0.3),  # 0.6 apart: copper touches, holes clear
    ]
    found = stacked_vias(vias)
    assert [(f.uuid, f.net) for f in found] == [("a", "GND")]
    assert "via b" in found[0].detail and "overlap" in found[0].detail


def test_a_via_on_a_pad_is_found_with_the_pad_net() -> None:
    pads = [Pad("p1", "VCC", "U1 pad 3", 10, 10, frozenset({"F.Cu"}), _square(9, 9, 11, 11))]
    vias = [Via("v1", "VCC", 10.2, 10.1, 0.6, 0.3), Via("v2", "GND", 10.9, 9.5, 0.6, 0.3)]
    vias.append(Via("v3", "GND", 12.0, 10.0, 0.6, 0.3))
    found = vias_in_pads(vias, pads)
    assert [(f.uuid, f.detail) for f in found] == [
        ("v1", "inside U1 pad 3 (same net)"),
        ("v2", "inside U1 pad 3 (pad net VCC)"),
    ]


def _plane(net: str = "3V3") -> Island:
    # A pour with a slot cleared from its left edge to x=6 around y=5,
    # as wide as KiCad clears for a 0.2 mm track.
    outline = [(0, 0), (10, 0), (10, 10), (0, 10), (0, 5.3), (6, 5.3), (6, 4.7), (0, 4.7)]
    return Island("IN2_3V3", net, "In2.Cu", outline, [], 0.2)


def test_a_track_cutting_through_a_pour_from_its_edge_is_found() -> None:
    # The fill outline goes round the slot, so the track is outside the outline;
    # the copper on both sides still shows it runs through.
    track = Track("t1", "SIG", "In2.Cu", (-1.0, 5.0), (5.8, 5.0), 0.2)
    found = tracks_in_islands([track], [_plane()], [])
    assert [(f.uuid, f.net, f.layer) for f in found] == [("t1", "SIG", "In2.Cu")]
    assert "zone IN2_3V3 (net 3V3)" in found[0].detail


def test_a_track_in_a_hole_of_a_pour_is_found() -> None:
    island = Island("GND", "GND", "In1.Cu", _square(0, 0, 10, 10), [_square(2, 4.7, 8, 5.3)])
    track = Track("t2", "SIG", "In1.Cu", (2.5, 5.0), (7.5, 5.0), 0.2)
    assert len(tracks_in_islands([track], [island], [])) == 1


def test_same_net_outer_layer_edge_and_pad_cases_are_left_out() -> None:
    plane = _plane()
    cases = [
        Track("same", "3V3", "In2.Cu", (-1.0, 5.0), (5.8, 5.0)),
        Track("outer", "SIG", "F.Cu", (-1.0, 5.0), (5.8, 5.0)),
        Track("elsewhere", "SIG", "In2.Cu", (12.0, 2.0), (12.0, 8.0)),
        Track("other-layer", "SIG", "In1.Cu", (-1.0, 5.0), (5.8, 5.0)),
    ]
    assert tracks_in_islands(cases, [plane], []) == []
    pad = Pad("p", "SIG", "J1 pad 1", 5.0, 2.0, frozenset({"In2.Cu"}), _square(4.5, 1.5, 5.5, 2.5))
    track = Track("served", "SIG", "In2.Cu", (-1.0, 5.0), (5.8, 5.0))
    assert tracks_in_islands([track], [plane], [pad]) == []
