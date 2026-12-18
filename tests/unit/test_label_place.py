"""Reference label placement: the planner and pcb_place_reference_labels."""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from google.protobuf.any_pb2 import Any as AnyProto
from kipy.board_types import FootprintInstance
from kipy.proto.board import board_types_pb2

from kicad_mcp.tools import label_place
from kicad_mcp.tools.label_place import Label, Obstacles, overlaps, place
from tests.conftest import call_tool_text
from tests.unit.test_pcb_field_position import _MM, _Board

_BOARD = (0.0, 0.0, 50.0, 40.0)


def _label(ref: str, x: float, y: float, body: label_place.Box | None = None) -> Label:
    return Label(ref, "F", (x, y), 0.0, 2.0, 1.0, body)


def test_a_label_on_a_pad_moves_to_the_nearest_clear_spot_on_its_side() -> None:
    pads = Obstacles()
    pads.add((9.0, 9.0, 11.0, 11.0), "pad of R1")
    label = _label("R1", 10.0, 8.6, body=(9.0, 9.0, 11.0, 11.0))  # just above, touching
    label.key = pads.add(label.box(*label.centre, 0.0), "label R1")

    plan = place(label, pads, _BOARD, Obstacles(), clearance=0.1, reach=3.0)
    assert plan.new is not None and plan.reason == ""
    assert plan.new[1] < 9.0  # still above the part
    assert plan.box is not None and not overlaps(label_place.grow(plan.box, 0.1), (9, 9, 11, 11))
    assert plan.moved_mm < 0.5


def test_placed_labels_block_later_ones_and_the_edge_is_kept() -> None:
    obstacles = Obstacles()
    first = _label("R1", 1.0, 1.0)  # in the corner: must come inside the edge gap
    second = _label("R2", 1.0, 1.0)
    one = place(first, obstacles, _BOARD, Obstacles(), edge_clearance=0.5)
    two = place(second, obstacles, _BOARD, Obstacles(), edge_clearance=0.5)
    assert one.box is not None and two.box is not None
    assert one.box[0] >= 0.5 and one.box[1] >= 0.5
    assert not overlaps(one.box, two.box)


def test_a_label_with_no_room_reports_what_blocks_it() -> None:
    obstacles = Obstacles()
    obstacles.add((0.0, 0.0, 50.0, 40.0), "pad of J1")
    label = _label("R1", 10.0, 10.0)
    label.key = obstacles.add(label.box(*label.centre, 0.0), "label R1")
    plan = place(label, obstacles, _BOARD, Obstacles(), reach=1.0)
    assert plan.new is None
    assert plan.reason == "no clear spot within 1 mm"
    assert plan.blockers == ["pad of J1"]


def test_an_already_clear_label_stays() -> None:
    label = _label("R1", 10.0, 10.0)
    plan = place(label, Obstacles(), _BOARD, Obstacles())
    assert plan.reason == "already clear" and plan.new == (10.0, 10.0)


# --- the tool, on a fake board ------------------------------------------------


def _part(ref: str, x: float, y: float, label_dy: float) -> FootprintInstance:
    """A two-pad part at (x, y), with its Reference label ``label_dy`` mm below it."""
    proto = board_types_pb2.FootprintInstance()
    proto.id.value = f"fp-{ref}"
    proto.position.x_nm, proto.position.y_nm = int(x * _MM), int(y * _MM)
    field = proto.reference_field
    field.id.id = 1
    field.visible = True
    field.text.id.value = f"label-{ref}"
    field.text.text.text = ref
    field.text.text.position.x_nm = int(x * _MM)
    field.text.text.position.y_nm = int((y + label_dy) * _MM)
    field.text.layer = board_types_pb2.BL_F_SilkS
    for number, dx in (("1", -1.0), ("2", 1.0)):
        pad = board_types_pb2.Pad(number=number, type=board_types_pb2.PT_SMD)
        pad.id.value = f"pad-{ref}-{number}"
        pad.position.x_nm, pad.position.y_nm = int((x + dx) * _MM), int(y * _MM)
        pad.pad_stack.layers.append(board_types_pb2.BL_F_Cu)
        packed = AnyProto()
        packed.Pack(pad)
        proto.definition.items.append(packed)
    return FootprintInstance(proto)


class _LabelBoard(_Board):
    """Adds pads, an outline and bounding boxes to the field-tool fake."""

    def __init__(self, *footprints: FootprintInstance) -> None:
        super().__init__(*footprints)
        self.edge = SimpleNamespace(
            id=SimpleNamespace(value="edge"), layer=board_types_pb2.BL_Edge_Cuts
        )

    def get_shapes(self) -> list[Any]:
        return [self.edge]

    def get_text(self) -> list[Any]:
        return []

    def _box(self, item: Any) -> Any:  # noqa: ANN401
        if item is self.edge:
            return _nm_box(0, 0, 40, 30)
        key = item.id.value
        for footprint in self.footprints:
            ref = footprint.reference_field.text.value
            if key == f"label-{ref}":
                text = footprint.reference_field.text
                x, y = text.position.x / _MM, text.position.y / _MM
                if round(text.attributes.angle) % 180 == 90:
                    return _nm_box(x - 0.4, y - 1.0, x + 0.4, y + 1.0)
                return _nm_box(x - 1.0, y - 0.4, x + 1.0, y + 0.4)
            for pad in footprint.definition.pads:
                if pad.id.value == key:
                    x, y = pad.position.x / _MM, pad.position.y / _MM
                    return _nm_box(x - 0.5, y - 0.5, x + 0.5, y + 0.5)
        return None

    def get_item_bounding_box(self, items: Any) -> Any:  # noqa: ANN401
        if isinstance(items, list):
            return [self._box(item) for item in items]
        return self._box(items)


def _nm_box(x1: float, y1: float, x2: float, y2: float) -> Any:  # noqa: ANN401
    return SimpleNamespace(
        pos=SimpleNamespace(x=int(x1 * _MM), y=int(y1 * _MM)),
        size=SimpleNamespace(x=int((x2 - x1) * _MM), y=int((y2 - y1) * _MM)),
    )


@pytest.fixture
def server(sample_project: object, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    def use(board: _LabelBoard) -> Any:  # noqa: ANN401
        from kicad_mcp.server import build_server
        from kicad_mcp.tools import pcb_board_tools

        @contextmanager
        def transaction():  # noqa: ANN202
            yield board

        kicad = SimpleNamespace(get_text_extents=lambda text: board._box(text))
        monkeypatch.setattr(pcb_board_tools, "get_board", lambda: board)
        monkeypatch.setattr(pcb_board_tools, "get_kicad", lambda: kicad)
        monkeypatch.setattr(pcb_board_tools, "board_transaction", transaction)
        return build_server("full")

    return use


@pytest.mark.anyio
async def test_place_reference_labels_plans_then_applies(server: Any) -> None:  # noqa: ANN401
    # R1's label sits on its own pads; R2's is clear below its part.
    board = _LabelBoard(_part("R1", 10, 10, 0.0), _part("R2", 25, 10, 2.0))
    mcp = server(board)

    plan = await call_tool_text(mcp, "pcb_place_reference_labels", {})
    assert plan.startswith("Planned 1 label(s)")
    assert "- R1: (10.000, 10.000) 0 deg -> " in plan and "R2" not in plan
    assert "Dry run: nothing was changed" in plan
    assert board.updates == 0

    applied = await call_tool_text(mcp, "pcb_place_reference_labels", {"dry_run": False})
    assert applied.startswith("Moving 1 label(s)")
    assert "Updated 1 field(s) on 1 footprint(s)" in applied
    assert board.updates == 1
    text = board.footprints[0].reference_field.text
    wide, high = (0.8, 2.0) if round(text.attributes.angle) % 180 == 90 else (2.0, 0.8)
    moved = label_place.centred(text.position.x / _MM, text.position.y / _MM, wide, high)
    assert not overlaps(moved, (8.5, 9.5, 11.5, 10.5))  # not over the part
    for pad in ((8.5, 9.5, 9.5, 10.5), (10.5, 9.5, 11.5, 10.5)):
        assert not overlaps(moved, pad)

    again = await call_tool_text(mcp, "pcb_place_reference_labels", {})
    assert again.startswith("All 2 chosen label(s) are already clear")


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
