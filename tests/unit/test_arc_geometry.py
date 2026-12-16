"""Arc geometry used by block moves, block deletes and rip-up."""

from __future__ import annotations

import math

import pytest

from kicad_mcp.utils.arc_geometry import arc_bounds, arc_points, distance_to_arc

# A half circle of radius 5 centred on (5, 0), bulging towards -y: (0,0) -> (5,-5) -> (10,0).
UP = ((0.0, 0.0), (5.0, -5.0), (10.0, 0.0))
# The same ends bulging the other way.
DOWN = ((0.0, 0.0), (5.0, 5.0), (10.0, 0.0))


def test_bounds_include_the_bulge_not_just_the_ends() -> None:
    assert arc_bounds(*UP) == pytest.approx((0.0, -5.0, 10.0, 0.0))
    assert arc_bounds(*DOWN) == pytest.approx((0.0, 0.0, 10.0, 5.0))


def test_bounds_of_a_minor_arc_stay_between_its_ends() -> None:
    # A quarter circle centred on the origin from (5,0) to (0,5): no axis extreme inside it.
    r = 5.0
    mid = (r * math.cos(math.pi / 4), r * math.sin(math.pi / 4))
    assert arc_bounds((r, 0.0), mid, (0.0, r)) == pytest.approx((0.0, 0.0, r, r))


def test_bounds_of_a_major_arc_reach_three_extremes() -> None:
    # Three quarters of a circle centred on the origin, from (5,0) clockwise to (0,5).
    assert arc_bounds((5.0, 0.0), (-5.0, 0.0), (0.0, 5.0)) == pytest.approx((-5.0, -5.0, 5.0, 5.0))


def test_collinear_points_are_a_straight_segment() -> None:
    assert arc_bounds((0.0, 0.0), (5.0, 0.0), (10.0, 0.0)) == pytest.approx((0.0, 0.0, 10.0, 0.0))
    assert distance_to_arc(5.0, 3.0, (0.0, 0.0), (5.0, 0.0), (10.0, 0.0)) == pytest.approx(3.0)


def test_distance_is_to_the_curve_not_the_chord() -> None:
    # (5, 0.5) is 0.5 from the chord but 4.5 from the arc's bulge at (5, 5).
    assert distance_to_arc(5.0, 0.5, *DOWN) == pytest.approx(4.5)
    # On the bulge itself the distance is zero.
    assert distance_to_arc(5.0, 5.0, *DOWN) == pytest.approx(0.0)
    # Outside the sweep the nearest point is an end.
    assert distance_to_arc(-3.0, -4.0, *DOWN) == pytest.approx(5.0)


def test_arc_points_follow_the_curve_and_keep_the_ends() -> None:
    points = arc_points(*DOWN, max_step_mm=1.0)
    assert points[0] == pytest.approx((0.0, 0.0))
    assert points[-1] == pytest.approx((10.0, 0.0))
    assert len(points) > 8
    for x, y in points:
        assert math.hypot(x - 5.0, y) == pytest.approx(5.0)
        assert y >= -1e-9
