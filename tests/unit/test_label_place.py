"""Reference label placement: the planner, the board reader and pcb_place_reference_labels."""

from __future__ import annotations

import math
import time
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from google.protobuf.any_pb2 import Any as AnyProto
from kipy.board_types import BoardRectangle, BoardSegment, BoardText, FootprintInstance, Pad
from kipy.common_types import Text
from kipy.geometry import Vector2
from kipy.proto.board import board_types_pb2

from kicad_mcp.tools import label_place, label_scene
from kicad_mcp.tools.label_place import Label, Obstacles, Outline, close_rings, overlaps, place
from kicad_mcp.tools.pcb_board_tools import _recheck
from tests.conftest import call_tool_text
from tests.unit.test_pcb_field_position import _MM, _Board

_SQUARE = [(0.0, 0.0), (50.0, 0.0), (50.0, 40.0), (0.0, 40.0)]


def _label(ref: str, x: float, y: float, body: label_place.Box | None = None) -> Label:
    shapes = {0.0: (-1.0, -0.5, 1.0, 0.5), 90.0: (-0.5, -1.0, 0.5, 1.0)}
    drawn = label_place.shifted(shapes[0.0], x, y)
    return Label(ref, "F", (x, y), 0.0, drawn, body, shapes)


# --- the planner ----------------------------------------------------------------


def test_a_label_on_a_pad_moves_to_the_nearest_clear_spot_on_its_side() -> None:
    pads = Obstacles()
    pads.add((9.0, 9.0, 11.0, 11.0), "pad of R1")
    label = _label("R1", 10.0, 8.6, body=(9.0, 9.0, 11.0, 11.0))  # just above, touching
    label.key = pads.add(label.drawn, "label R1")

    plan = place(label, pads, Outline([_SQUARE]), clearance=0.1, reach=3.0)
    assert plan.new is not None and plan.reason == ""
    assert plan.new[1] < 9.0  # still above the part
    assert plan.box is not None and not overlaps(label_place.grow(plan.box, 0.1), (9, 9, 11, 11))
    assert plan.moved_mm < 0.5


def test_placed_labels_block_later_ones_and_the_edge_is_kept() -> None:
    obstacles = Obstacles()
    outline = Outline([_SQUARE])
    one = place(_label("R1", 1.0, 1.0), obstacles, outline, edge_clearance=0.5)
    two = place(_label("R2", 1.0, 1.0), obstacles, outline, edge_clearance=0.5)
    assert one.box is not None and two.box is not None
    assert one.box[0] >= 0.5 and one.box[1] >= 0.5
    assert not overlaps(one.box, two.box)


def test_a_label_with_no_room_reports_what_blocks_it() -> None:
    obstacles = Obstacles()
    obstacles.add((0.0, 0.0, 50.0, 40.0), "pad of J1")
    label = _label("R1", 10.0, 10.0)
    label.key = obstacles.add(label.drawn, "label R1")
    plan = place(label, obstacles, Outline([_SQUARE]), reach=1.0)
    assert plan.new is None
    assert plan.reason == "no clear spot within 1 mm"
    assert plan.blockers == ["pad of J1"]


def test_an_already_clear_label_stays() -> None:
    plan = place(_label("R1", 10.0, 10.0), Obstacles(), Outline([_SQUARE]))
    assert plan.reason == "already clear" and plan.new == (10.0, 10.0)


def test_a_cut_out_is_not_board() -> None:
    hole = [(8.0, 5.0), (12.0, 5.0), (12.0, 9.45), (8.0, 9.45)]
    outline = Outline([_SQUARE, hole])
    assert not outline.material((10.0, 7.0))
    assert outline.material((10.0, 20.0))
    assert not outline.fits((9.0, 7.0, 11.0, 7.8), 0.0)  # wholly in the hole
    assert not outline.fits((7.0, 4.0, 9.0, 4.8), 0.5)  # near its corner
    assert outline.fits((20.0, 20.0, 22.0, 20.8), 0.3)


def test_a_concave_outline_is_followed() -> None:
    ell = [(0.0, 0.0), (20.0, 0.0), (20.0, 5.0), (5.0, 5.0), (5.0, 20.0), (0.0, 20.0)]
    outline = Outline([ell])
    assert outline.box == (0.0, 0.0, 20.0, 20.0)
    assert not outline.fits((10.0, 10.0, 12.0, 10.8), 0.0)  # in the notch
    assert outline.fits((10.0, 2.0, 12.0, 2.8), 0.3)


def test_close_rings_joins_segments_in_any_order_and_reports_open_ones() -> None:
    pieces = [[(0.0, 0.0), (4.0, 0.0)], [(4.0, 4.0), (4.0, 0.0)], [(0.0, 4.0), (0.0, 0.0)]]
    pieces.append([(4.0, 4.0), (0.0, 4.0)])
    rings, unclosed = close_rings(pieces)
    assert unclosed == 0 and len(rings) == 1 and len(rings[0]) == 4
    rings, unclosed = close_rings(pieces[:3])
    assert unclosed == 1 and rings == []


def test_a_huge_part_does_not_explode_the_search() -> None:
    obstacles = Obstacles()
    body = (0.0, 0.0, 400.0, 300.0)
    obstacles.add(body, "silkscreen of J9")
    label = _label("J9", 200.0, 150.0, body=body)
    label.key = obstacles.add(label.drawn, "label J9")
    started = time.monotonic()
    plan = place(label, obstacles, Outline([[(-10, -10), (410, -10), (410, 310), (-10, 310)]]))
    assert time.monotonic() - started < 3.0
    assert plan.new is not None and plan.box is not None
    assert not overlaps(plan.box, body)


# --- the tool, on a fake board ------------------------------------------------


def _part(
    ref: str, x: float, y: float, label_dy: float, *, angle: float = 0.0, uid: str = ""
) -> FootprintInstance:
    """A two-pad part at (x, y), with its Reference label ``label_dy`` mm below it."""
    proto = board_types_pb2.FootprintInstance()
    proto.id.value = uid or f"fp-{ref}"
    proto.position.x_nm, proto.position.y_nm = int(x * _MM), int(y * _MM)
    field = proto.reference_field
    field.id.id = 1
    field.visible = True
    field.text.id.value = f"label-{proto.id.value}"
    field.text.text.text = ref
    field.text.text.position.x_nm = int(x * _MM)
    field.text.text.position.y_nm = int((y + label_dy) * _MM)
    field.text.text.attributes.angle.value_degrees = angle
    field.text.layer = board_types_pb2.BL_F_SilkS
    proto.value_field.visible = False
    for number, dx in (("1", -1.0), ("2", 1.0)):
        pad = board_types_pb2.Pad(number=number, type=board_types_pb2.PT_SMD)
        pad.id.value = f"pad-{proto.id.value}-{number}"
        pad.position.x_nm, pad.position.y_nm = int((x + dx) * _MM), int(y * _MM)
        pad.pad_stack.layers.append(board_types_pb2.BL_F_Cu)
        packed = AnyProto()
        packed.Pack(pad)
        proto.definition.items.append(packed)
    return FootprintInstance(proto)


def _add_text(footprint: FootprintInstance, value: str, x: float, y: float) -> FootprintInstance:
    text = board_types_pb2.BoardText()
    text.id.value = f"text-{value}"
    text.text.text = value
    text.text.position.x_nm, text.text.position.y_nm = int(x * _MM), int(y * _MM)
    text.layer = board_types_pb2.BL_F_SilkS
    packed = AnyProto()
    packed.Pack(text)
    proto = footprint.proto  # reading .proto repacks the items, so read it once
    proto.definition.items.append(packed)
    return FootprintInstance(proto)


def _segment(a: tuple[float, float], b: tuple[float, float], name: str) -> BoardSegment:
    segment = BoardSegment()
    segment.proto.id.value = name
    segment.start = Vector2.from_xy(int(a[0] * _MM), int(a[1] * _MM))
    segment.end = Vector2.from_xy(int(b[0] * _MM), int(b[1] * _MM))
    segment.layer = board_types_pb2.BL_Edge_Cuts
    return segment


def _rectangle_edges(x1: float, y1: float, x2: float, y2: float, name: str) -> list[BoardSegment]:
    corners = [(x1, y1), (x2, y1), (x2, y2), (x1, y2)]
    return [_segment(corners[i], corners[(i + 1) % 4], f"{name}-{i}") for i in range(4)]


def _label_size(attributes: Any, length: float) -> tuple[float, float]:  # noqa: ANN401
    """The drawn box size of a text of this length at its angle."""
    angle = math.radians(float(attributes.angle))
    cos, sin = abs(math.cos(angle)), abs(math.sin(angle))
    return (length * cos + 0.8 * sin, length * sin + 0.8 * cos)


class _LabelBoard(_Board):
    """Adds pads, an outline, texts and bounding boxes to the field-tool fake."""

    def __init__(self, *footprints: FootprintInstance) -> None:
        super().__init__(*footprints)
        self.shapes: list[Any] = _rectangle_edges(0, 0, 40, 30, "edge")
        self.unmeasured: set[str] = set()
        self.lengths: dict[str, float] = {}

    def get_shapes(self) -> list[Any]:
        return self.shapes

    def get_text(self) -> list[Any]:
        return []

    def length_of(self, value: str) -> float:
        return self.lengths.get(value, 2.0)

    def _box(self, item: Any) -> Any:  # noqa: ANN401
        if item.id.value in self.unmeasured:
            return None
        if isinstance(item, BoardSegment):
            xs = sorted((item.start.x / _MM, item.end.x / _MM))
            ys = sorted((item.start.y / _MM, item.end.y / _MM))
            return _nm_box(xs[0], ys[0], xs[1], ys[1])
        if isinstance(item, BoardRectangle):
            tl, br = item.top_left, item.bottom_right
            return _nm_box(tl.x / _MM, tl.y / _MM, br.x / _MM, br.y / _MM)
        if isinstance(item, Pad):
            x, y = item.position.x / _MM, item.position.y / _MM
            return _nm_box(x - 0.5, y - 0.5, x + 0.5, y + 0.5)
        if isinstance(item, BoardText):
            x, y = item.position.x / _MM, item.position.y / _MM
            wide, high = _label_size(item.attributes, self.length_of(item.value))
            return _nm_box(x - wide / 2, y - high / 2, x + wide / 2, y + high / 2)
        return None

    def get_item_bounding_box(self, items: Any) -> Any:  # noqa: ANN401
        if isinstance(items, list):
            return [self._box(item) for item in items]
        return self._box(items)

    def extents(self, text: Text) -> Any:  # noqa: ANN401
        """get_text_extents: the text's box around its (centre-centre) anchor."""
        wide, high = _label_size(text.attributes, self.length_of(text.value))
        x, y = text.position.x / _MM, text.position.y / _MM
        return _nm_box(x - wide / 2, y - high / 2, x + wide / 2, y + high / 2)


def _nm_box(x1: float, y1: float, x2: float, y2: float) -> Any:  # noqa: ANN401
    return SimpleNamespace(
        pos=SimpleNamespace(x=round(x1 * _MM), y=round(y1 * _MM)),
        size=SimpleNamespace(x=round((x2 - x1) * _MM), y=round((y2 - y1) * _MM)),
    )


@pytest.fixture
def server(sample_project: object, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    def use(board: _LabelBoard) -> Any:  # noqa: ANN401
        from kicad_mcp.server import build_server
        from kicad_mcp.tools import pcb_board_tools

        @contextmanager
        def transaction():  # noqa: ANN202
            yield board

        kicad = SimpleNamespace(get_text_extents=board.extents)
        monkeypatch.setattr(pcb_board_tools, "get_board", lambda: board)
        monkeypatch.setattr(pcb_board_tools, "get_kicad", lambda: kicad)
        monkeypatch.setattr(pcb_board_tools, "board_transaction", transaction)
        return build_server("full")

    return use


def _drawn(board: _LabelBoard, index: int = 0) -> label_place.Box:
    text = board.footprints[index].reference_field.text
    x, y = text.position.x / _MM, text.position.y / _MM
    wide, high = _label_size(text.attributes, board.length_of(text.value))
    return label_place.centred(x, y, wide, high)


_R1_PADS = [(8.5, 9.5, 9.5, 10.5), (10.5, 9.5, 11.5, 10.5)]


@pytest.mark.anyio
async def test_place_reference_labels_plans_then_applies_and_checks(server: Any) -> None:  # noqa: ANN401
    # R1's label sits on its own pads; R2's is clear below its part.
    board = _LabelBoard(_part("R1", 10, 10, 0.0), _part("R2", 25, 10, 2.0))
    mcp = server(board)

    plan = await call_tool_text(mcp, "pcb_place_reference_labels", {})
    assert plan.startswith("Plan: move 1 label(s)")
    assert "- R1: (10.000, 10.000) 0 deg -> " in plan and "R2" not in plan
    assert "Dry run: nothing was changed" in plan
    assert board.updates == 0

    applied = await call_tool_text(mcp, "pcb_place_reference_labels", {"dry_run": False})
    assert "Updated 1 field(s) on 1 footprint(s)" in applied
    assert "Checked after applying: all 1 moved label(s) are clear." in applied
    assert board.updates == 1
    moved = _drawn(board)
    assert not overlaps(moved, (8.5, 9.5, 11.5, 10.5))

    again = await call_tool_text(mcp, "pcb_place_reference_labels", {})
    assert again.startswith("All 2 chosen label(s) are already clear")


@pytest.mark.anyio
async def test_an_empty_reference_list_changes_nothing(server: Any) -> None:  # noqa: ANN401
    board = _LabelBoard(_part("R1", 10, 10, 0.0))
    answer = await call_tool_text(
        server(board), "pcb_place_reference_labels", {"references": [], "dry_run": False}
    )
    assert answer == "No references given; nothing was changed."
    assert board.updates == 0


@pytest.mark.anyio
async def test_a_cut_out_made_of_segments_is_avoided(server: Any) -> None:  # noqa: ANN401
    board = _LabelBoard(_part("R1", 10, 10, 0.0))
    board.shapes += _rectangle_edges(8, 5, 12, 9.45, "hole")
    await call_tool_text(
        server(board), "pcb_place_reference_labels", {"dry_run": False, "clearance_mm": 0.25}
    )
    moved = _drawn(board)
    assert not overlaps(moved, (8.0 - 0.3, 5.0 - 0.3, 12.0 + 0.3, 9.45 + 0.3))
    for pad in _R1_PADS:
        assert not overlaps(moved, pad)


@pytest.mark.anyio
async def test_an_open_outline_is_refused(server: Any) -> None:  # noqa: ANN401
    board = _LabelBoard(_part("R1", 10, 10, 0.0))
    board.shapes = board.shapes[:3]
    answer = await call_tool_text(server(board), "pcb_place_reference_labels", {"dry_run": False})
    assert answer.startswith("Nothing was changed: the Edge.Cuts outline has 1 open run")
    assert board.updates == 0


@pytest.mark.anyio
async def test_filled_silkscreen_and_free_text_block_their_area(server: Any) -> None:  # noqa: ANN401
    part = _add_text(
        _part("R1", 10, 10, 0.0), "+", 10.0, 8.75
    )  # a polarity mark right where R1 would go
    board = _LabelBoard(part)
    filled = BoardRectangle()
    filled.proto.id.value = "filled"
    filled.top_left = Vector2.from_xy(6 * _MM, 11 * _MM)
    filled.bottom_right = Vector2.from_xy(14 * _MM, 14 * _MM)
    filled.layer = board_types_pb2.BL_F_SilkS
    filled.attributes.fill.filled = True
    board.shapes.append(filled)
    await call_tool_text(server(board), "pcb_place_reference_labels", {"dry_run": False})
    moved = _drawn(board)
    assert not overlaps(moved, (6.0, 11.0, 14.0, 14.0))
    assert not overlaps(moved, (9.0, 8.35, 11.0, 9.15))


@pytest.mark.anyio
async def test_an_oblique_label_is_planned_at_its_real_size(server: Any) -> None:  # noqa: ANN401
    board = _LabelBoard(_part("LONG", 20, 15, 0.0, angle=45.0))
    board.lengths["LONG"] = 10.0
    mcp = server(board)
    plan = await call_tool_text(mcp, "pcb_place_reference_labels", {})
    assert "- LONG: (20.000, 15.000) 45 deg -> " in plan
    await call_tool_text(mcp, "pcb_place_reference_labels", {"dry_run": False})
    moved = _drawn(board)
    assert max(moved[2] - moved[0], moved[3] - moved[1]) == pytest.approx(10.0)
    for pad in ((18.5, 14.5, 19.5, 15.5), (20.5, 14.5, 21.5, 15.5)):
        assert not overlaps(moved, pad)


@pytest.mark.anyio
async def test_unmeasured_and_ambiguous_labels_are_skipped(server: Any) -> None:  # noqa: ANN401
    board = _LabelBoard(
        _part("R1", 10, 10, 0.0),
        _part("R?", 25, 10, 0.0, uid="a"),
        _part("R?", 25, 20, 0.0, uid="b"),
    )
    board.unmeasured.add("label-fp-R1")
    answer = await call_tool_text(server(board), "pcb_place_reference_labels", {"dry_run": False})
    assert "- R1: KiCad gave no box for this label" in answer
    assert "- R?: used by 2 footprints, so it is ambiguous" in answer
    assert board.updates == 0


@pytest.mark.anyio
async def test_a_refused_move_is_reported_by_the_check_after(server: Any) -> None:  # noqa: ANN401
    board = _LabelBoard(_part("R1", 10, 10, 0.0))
    board.refuse.add("R1")
    answer = await call_tool_text(server(board), "pcb_place_reference_labels", {"dry_run": False})
    assert answer.startswith("Plan: move 1 label(s)")
    assert "Checked after applying (look before saving):\nStill overlapping:" in answer
    assert "- R1: overlaps pad of R1" in answer


@pytest.mark.anyio
async def test_place_reference_labels_refuses_unknown_references_and_bad_numbers(
    server: Any,  # noqa: ANN401
) -> None:
    board = _LabelBoard(_part("R1", 10, 10, 0.0))
    mcp = server(board)

    missing = await call_tool_text(mcp, "pcb_place_reference_labels", {"references": ["Q7"]})
    assert missing.startswith("Nothing was changed.") and "Q7" in missing
    bad = await call_tool_text(mcp, "pcb_place_reference_labels", {"reach_mm": -1})
    assert bad == "reach_mm must be between 0 and 50 mm."
    assert board.updates == 0


@pytest.mark.anyio
async def test_an_unmeasured_label_elsewhere_stops_moves_on_its_side(server: Any) -> None:  # noqa: ANN401
    board = _LabelBoard(_part("R1", 10, 10, 0.0), _part("R2", 10, 6, 3.0))
    board.unmeasured.add("label-fp-R2")  # R2's label sits right where R1 would go
    answer = await call_tool_text(
        server(board), "pcb_place_reference_labels", {"references": ["R1"], "dry_run": False}
    )
    assert "KiCad gave no box for 1 item(s) on the F side (e.g. label R2)" in answer
    assert "- R1: something on its side has no box (see below)" in answer
    assert board.updates == 0


@pytest.mark.anyio
async def test_a_footprint_mask_margin_is_kept_clear(server: Any) -> None:  # noqa: ANN401
    part = _part("R1", 10, 10, 0.0)
    proto = part.proto
    proto.overrides.solder_mask.solder_mask_margin.value_nm = 250_000
    board = _LabelBoard(FootprintInstance(proto))
    await call_tool_text(server(board), "pcb_place_reference_labels", {"dry_run": False})
    moved = _drawn(board)
    for x1, y1, x2, y2 in _R1_PADS:
        assert not overlaps(moved, (x1 - 0.25, y1 - 0.25, x2 + 0.25, y2 + 0.25))


def test_a_pad_override_wins_per_side_then_the_footprint_then_the_board() -> None:
    pad = board_types_pb2.Pad()
    pad.pad_stack.front_outer_layers.solder_mask_settings.solder_mask_margin.value_nm = 100_000
    wrapped = Pad(pad)
    assert label_scene.mask_margin_mm(wrapped, "F", 0.25, 0.05) == pytest.approx(0.1)
    assert label_scene.mask_margin_mm(wrapped, "B", 0.25, 0.05) == pytest.approx(0.25)
    assert label_scene.mask_margin_mm(wrapped, "B", None, 0.05) == pytest.approx(0.05)


def test_a_curved_cut_out_keeps_its_true_edge() -> None:
    half = label_scene._arc_points((150.0, 0.0), (0.0, 150.0), (-150.0, 0.0))
    for x, y in half:
        assert math.hypot(x, y) == pytest.approx(150.0, abs=1e-9)
    for (ax, ay), (bx, by) in zip(half, half[1:], strict=False):
        mx, my = (ax + bx) / 2, (ay + by) / 2
        assert 150.0 - math.hypot(mx, my) <= label_scene.CURVE_TOLERANCE_MM + 1e-9
    outer = [(-200.0, -200.0), (200.0, -200.0), (200.0, 200.0), (-200.0, 200.0)]
    outline = Outline([outer, half], label_scene.CURVE_TOLERANCE_MM)
    assert not outline.fits((14.7, 149.2, 16.7, 150.0), 0.3)  # the review's case
    assert outline.fits((14.7, 152.0, 16.7, 152.8), 0.3)


def test_bezier_and_circle_edges_are_flattened_within_the_tolerance() -> None:
    from kipy.board_types import BoardBezier, BoardCircle

    circle = BoardCircle()
    circle.center = Vector2.from_xy(0, 0)
    circle.radius_point = Vector2.from_xy(100 * _MM, 0)
    ring = label_scene.edge_pieces(circle)[0]  # type: ignore[index]
    for (ax, ay), (bx, by) in zip(ring, ring[1:], strict=False):
        assert 100.0 - math.hypot((ax + bx) / 2, (ay + by) / 2) <= label_scene.CURVE_TOLERANCE_MM
    curve = BoardBezier()
    curve.start, curve.end = Vector2.from_xy(0, 0), Vector2.from_xy(100 * _MM, 0)
    curve.control1 = Vector2.from_xy(0, 100 * _MM)
    curve.control2 = Vector2.from_xy(100 * _MM, 100 * _MM)
    run = label_scene.edge_pieces(curve)[0]  # type: ignore[index]
    assert run[0] == (0.0, 0.0) and run[-1] == (100.0, 0.0)
    top = max(y for _x, y in run)
    assert 75.0 - top <= label_scene.CURVE_TOLERANCE_MM  # the curve peaks at 75 mm


def test_a_rectangle_of_unknown_fill_counts_as_filled() -> None:
    rectangle = BoardRectangle()
    assert not label_scene._unfilled(rectangle)
    rectangle.attributes.fill.filled = False
    assert label_scene._unfilled(rectangle)


def test_the_check_after_applying_reports_what_it_could_not_see() -> None:
    board = _LabelBoard(_part("R1", 10, 10, 0.0))
    lines = _recheck(board, 0.0, {"R2": "fp-R2"}, 0.1, 0.3)
    assert lines == [
        "Checked after applying (look before saving):",
        "Not checked:",
        "- R2: its label was not found on the board",
    ]
    board.unmeasured.add("pad-fp-R1-1")
    lines = _recheck(board, 0.0, {"R1": "fp-R1"}, 0.1, 0.3)
    assert "- R1: 1 item(s) on its side have no box" in lines
    board.unmeasured.clear()
    board.footprints[0].reference_field.text.position = Vector2.from_xy(10 * _MM, int(9.05 * _MM))
    lines = _recheck(board, 0.0, {"R1": "fp-R1"}, 0.1, 0.3)
    assert lines[1:] == ["Clear, but closer than asked:", "- R1: closer than asked to pad of R1"]


def test_bezier_controls_beyond_the_chord_end_are_still_followed() -> None:
    run = [(0.0, 0.0)]
    label_scene._flatten_bezier((0.0, 0.0), (40.0, 0.004), (40.0, 0.004), (10.0, 0.0), run, 0)
    # x(t) = 120 t (1 - t) + 10 t^3 peaks at t = (240 - sqrt(43200)) / 60
    t = (240 - math.sqrt(43200)) / 60
    peak = 120 * t * (1 - t) + 10 * t**3
    assert max(x for x, _y in run) == pytest.approx(peak, abs=label_scene.CURVE_TOLERANCE_MM)


def test_the_check_after_applying_reports_both_labels_of_an_overlapping_pair() -> None:
    board = _LabelBoard(_part("R1", 10, 5, 5.0), _part("R2", 10, 15, -5.0))  # both at (10, 10)
    lines = _recheck(board, 0.0, {"R1": "fp-R1", "R2": "fp-R2"}, 0.1, 0.3)
    assert "- R1: overlaps label R2" in lines and "- R2: overlaps label R1" in lines
