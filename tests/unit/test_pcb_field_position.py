"""Board footprint text tools: pcb_get_footprint_text and pcb_set_field_position."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.protobuf.any_pb2 import Any as AnyProto
from kipy.board_types import FootprintInstance
from kipy.proto.board import board_types_pb2
from kipy.proto.common.commands.editor_commands_pb2 import ItemStatusCode, UpdateItemsResponse
from kipy.proto.common.types import DocumentSpecifier
from kipy.proto.common.types.base_types_pb2 import ItemRequestStatus

from tests.conftest import call_tool_text

_MM = 1_000_000


def _footprint(reference: str, x_mm: float, y_mm: float, *user: str) -> FootprintInstance:
    proto = board_types_pb2.FootprintInstance()
    proto.id.value = f"fp-{reference}-{x_mm}-{y_mm}"
    proto.position.x_nm, proto.position.y_nm = int(x_mm * _MM), int(y_mm * _MM)
    for field, value, visible in (
        (proto.reference_field, reference, True),
        (proto.value_field, "10k", False),
    ):
        field.text.text.text = value
        field.text.text.position.x_nm = proto.position.x_nm
        field.text.text.position.y_nm = proto.position.y_nm - _MM
        field.text.text.attributes.size.x_nm = field.text.text.attributes.size.y_nm = _MM
        field.text.layer = board_types_pb2.BL_F_SilkS
        field.visible = visible
    proto.reference_field.id.id, proto.value_field.id.id = 1, 2
    for name in user:
        field = board_types_pb2.Field(name=name, visible=False)
        field.text.text.text = f"{name} of {reference}"
        field.text.layer = board_types_pb2.BL_F_Fab
        packed = AnyProto()
        packed.Pack(field)
        proto.definition.items.append(packed)
    return FootprintInstance(proto)


class _Board:
    """Answers UpdateItems as KiCad does: one status per item, a refused item echoed."""

    def __init__(self, *footprints: FootprintInstance, keep_angle: bool = False) -> None:
        self.footprints = list(footprints)
        self.updates = 0
        self.keep_angle = keep_angle  # a KiCad without the text angle fix
        self.refuse: set[str] = set()  # references KiCad answers ISC_NONEXISTENT for
        self.ignore_hidden = False  # KiCad says OK but keeps the field's visibility
        self.clamp_x_nm: int | None = None  # KiCad says OK but stores this x instead
        self.drawn_angle: dict[str, float] = {}
        self.document = DocumentSpecifier()
        self.client = SimpleNamespace(send=self._send)

    def get_footprints(self) -> list[FootprintInstance]:
        return [FootprintInstance(fp.proto) for fp in self.footprints]

    def _send(self, command: Any, response_cls: type) -> Any:  # noqa: ANN401
        assert response_cls is UpdateItemsResponse
        self.updates += 1
        response = UpdateItemsResponse()
        response.status = ItemRequestStatus.IRS_OK
        for packed in command.items:
            proto = board_types_pb2.FootprintInstance()
            packed.Unpack(proto)
            item = FootprintInstance(proto)
            ref = item.reference_field.text.value
            result = response.updated_items.add()
            result.item.CopyFrom(packed)
            if ref in self.refuse:
                result.status.code = ItemStatusCode.ISC_NONEXISTENT
                continue
            result.status.code = ItemStatusCode.ISC_OK
            for index, old in enumerate(self.footprints):
                if old.proto.id.value != proto.id.value:
                    continue
                if self.ignore_hidden:
                    proto.reference_field.visible = old.proto.reference_field.visible
                if self.clamp_x_nm is not None:
                    proto.reference_field.text.text.position.x_nm = self.clamp_x_nm
                if not self.keep_angle:
                    self.drawn_angle[ref] = item.reference_field.text.attributes.angle
                self.footprints[index] = FootprintInstance(proto)
        return response

    def get_item_bounding_box(self, text: Any) -> Any:  # noqa: ANN401
        angle = self.drawn_angle.get(text.value, 0.0)
        return _box(text.position, angle)


def _box(position: Any, angle: float) -> Any:  # noqa: ANN401
    wide, high = (1 * _MM, 3 * _MM) if angle % 180 == 90 else (3 * _MM, 1 * _MM)
    return SimpleNamespace(
        pos=SimpleNamespace(x=position.x - wide // 2, y=position.y - high // 2),
        size=SimpleNamespace(x=wide, y=high),
    )


@pytest.fixture
def live(sample_project: Path, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    def use(board: _Board) -> Any:  # noqa: ANN401
        from kicad_mcp.server import build_server
        from kicad_mcp.tools import pcb_board_tools

        @contextmanager
        def transaction():  # noqa: ANN202
            yield board

        kicad = SimpleNamespace(
            get_text_extents=lambda text: _box(text.position, text.attributes.angle)
        )
        monkeypatch.setattr(pcb_board_tools, "get_board", lambda: board)
        monkeypatch.setattr(pcb_board_tools, "get_kicad", lambda: kicad)
        monkeypatch.setattr(pcb_board_tools, "board_transaction", transaction)
        return build_server("full")

    return use


@pytest.mark.anyio
async def test_get_footprint_text_lists_visible_fields_with_boxes(live: Any) -> None:  # noqa: ANN401
    server = live(_Board(_footprint("R9", 10, 20, "MPN"), _footprint("C1", 30, 40)))

    shown = await call_tool_text(server, "pcb_get_footprint_text", {})
    assert "R9 at (10.000, 20.000) mm" in shown
    assert 'Reference "R9": at (10.000, 19.000) mm, angle 0, size 1 mm, layer F.SilkS' in shown
    assert "box 8.500,18.500 - 11.500,19.500" in shown
    assert "Value" not in shown and "MPN" not in shown  # hidden

    everything = await call_tool_text(
        server, "pcb_get_footprint_text", {"references": ["R9"], "include_hidden": True}
    )
    assert 'Value "10k"' in everything and 'MPN "MPN of R9"' in everything
    assert "hidden" in everything and "C1" not in everything


@pytest.mark.anyio
async def test_set_field_position_moves_absolute_and_relative(live: Any) -> None:  # noqa: ANN401
    board = _Board(_footprint("R9", 10, 20), _footprint("C1", 30, 40))
    server = live(board)

    moved = await call_tool_text(
        server, "pcb_set_field_position", {"reference": "R9", "x_mm": 12.5, "y_mm": 18}
    )
    assert 'R9 Reference "R9": at (12.500, 18.000) mm' in moved
    assert "pcb_save()" in moved

    relative = await call_tool_text(
        server,
        "pcb_set_field_position",
        {"reference": "C1", "x_mm": 0, "y_mm": -2, "relative": True, "angle": 450},
    )
    assert 'C1 Reference "C1": at (30.000, 38.000) mm, angle 90' in relative
    assert "box 29.500,36.500 - 30.500,39.500" in relative  # the box KiCad draws, turned
    assert "still draws" not in relative
    # The footprints themselves did not move.
    assert [(fp.position.x, fp.position.y) for fp in board.footprints] == [
        (10 * _MM, 20 * _MM),
        (30 * _MM, 40 * _MM),
    ]


@pytest.mark.anyio
async def test_set_field_position_changes_a_user_field(live: Any) -> None:  # noqa: ANN401
    board = _Board(_footprint("R9", 10, 20, "MPN"))
    server = live(board)

    result = await call_tool_text(
        server,
        "pcb_set_field_position",
        {
            "reference": "R9",
            "field": "mpn",
            "x_mm": 1,
            "y_mm": 2,
            "layer": "F.SilkS",
            "hidden": False,
            "justify": "left bottom",
        },
    )
    assert 'R9 MPN "MPN of R9": at (1.000, 2.000) mm' in result
    assert "layer F.SilkS" in result and "hidden" not in result
    stored = next(
        item for item in board.footprints[0].definition.items if getattr(item, "name", "") == "MPN"
    )
    assert stored.visible
    assert stored.text.attributes.horizontal_alignment == 1  # HA_LEFT
    assert stored.text.attributes.vertical_alignment == 3  # VA_BOTTOM


@pytest.mark.anyio
async def test_set_field_position_batch_is_one_update(live: Any) -> None:  # noqa: ANN401
    board = _Board(_footprint("R9", 10, 20), _footprint("C1", 30, 40))
    server = live(board)

    result = await call_tool_text(
        server,
        "pcb_set_field_position",
        {
            "moves": [
                {"reference": "R9", "x_mm": 1, "y_mm": 1},
                {"reference": "C1", "x_mm": 2, "y_mm": 2},
                {"reference": "C1", "field": "Value", "hidden": False},
            ]
        },
    )
    assert "Updated 3 field(s) on 2 footprint(s)" in result
    assert board.updates == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("moves", "complaint"),
    [
        (
            [{"reference": "R9", "x_mm": 1, "y_mm": 1}, {"reference": "Z1", "angle": 0}],
            "no footprint 'Z1'",
        ),
        ([{"reference": "R9", "field": "Nope", "x_mm": 1, "y_mm": 1}], "has no field 'Nope'"),
        ([{"reference": "R9", "x_mm": 1}], "give x_mm and y_mm together"),
        ([{"reference": "R9", "justify": "upwards"}], "justify 'upwards'"),
        ([{"reference": "R9", "layer": "Nonsense"}], "moves[1]"),
        ([{"reference": "R9", "x": 1}], "unknown key(s) x"),
        ([{"reference": "R9", "hidden": "false"}], "hidden must be true or false"),
        ([{"reference": "R9", "relative": "false", "x_mm": 1, "y_mm": 1}], "relative must be"),
        ([{"reference": "R9", "angle": float("nan")}], "angle must be a finite number"),
        ([{"reference": "R9", "x_mm": "2", "y_mm": 1}], "x_mm must be a number"),
        ([{"reference": "R9"}], "nothing to change"),
        (
            [{"reference": "R9", "x_mm": 1, "y_mm": 1}, {"reference": "R9", "angle": 90}],
            "R9 Reference is named twice",
        ),
        ([{"reference": "D1", "x_mm": 1, "y_mm": 1}], "more than one footprint is called 'D1'"),
    ],
)
async def test_set_field_position_changes_nothing_when_an_entry_is_wrong(
    live: Any,  # noqa: ANN401
    moves: list[dict[str, Any]],
    complaint: str,
) -> None:
    board = _Board(_footprint("R9", 10, 20), _footprint("D1", 1, 1), _footprint("D1", 2, 2))
    server = live(board)

    result = await call_tool_text(server, "pcb_set_field_position", {"moves": moves})
    assert result.startswith("Nothing was changed.")
    assert complaint in result
    assert board.updates == 0
    assert all(fp.reference_field.visible for fp in board.footprints)


@pytest.mark.anyio
async def test_an_empty_moves_list_does_not_fall_back_to_the_other_arguments(
    live: Any,  # noqa: ANN401
) -> None:
    board = _Board(_footprint("R9", 10, 20))
    server = live(board)

    result = await call_tool_text(
        server, "pcb_set_field_position", {"reference": "R9", "hidden": True, "moves": []}
    )
    assert result.startswith("Nothing was changed.")
    assert board.updates == 0 and board.footprints[0].reference_field.visible


@pytest.mark.anyio
async def test_set_field_position_reports_what_kicad_refused_or_ignored(
    live: Any,  # noqa: ANN401
) -> None:
    board = _Board(_footprint("R9", 10, 20), _footprint("C1", 30, 40))
    board.refuse = {"C1"}
    server = live(board)

    result = await call_tool_text(
        server,
        "pcb_set_field_position",
        {
            "moves": [
                {"reference": "R9", "x_mm": 1, "y_mm": 1},
                {"reference": "C1", "x_mm": 2, "y_mm": 2},
            ]
        },
    )
    assert "Fully updated 1 of 2 field(s)" in result
    assert (
        "Not changed (the board shows the old values):\n- C1 Reference: refused by KiCad" in result
    )
    assert "ISC_NONEXISTENT" in result
    assert 'R9 Reference "R9": at (1.000, 1.000) mm' in result

    board.refuse = {"R9", "C1"}
    refused = await call_tool_text(
        server, "pcb_set_field_position", {"reference": "R9", "x_mm": 5, "y_mm": 5}
    )
    assert "Fully updated 0 of 1" in refused and "pcb_save()" not in refused

    board.refuse = set()
    board.ignore_hidden = True
    ignored = await call_tool_text(
        server, "pcb_set_field_position", {"reference": "R9", "hidden": True}
    )
    assert "Fully updated 0 of 1" in ignored and "R9 Reference" in ignored
    assert "Not changed" in ignored and "KiCad kept the old values: hidden" in ignored

    # Part of the change landed: it must not be reported as unchanged.
    both = await call_tool_text(
        server,
        "pcb_set_field_position",
        {"reference": "R9", "x_mm": 11, "y_mm": 22, "hidden": True},
    )
    assert "Changed, but not entirely as asked" in both
    assert "as asked: position; differs from the request: hidden" in both
    assert "Not changed" not in both and "pcb_save()" in both

    # Asking for the position it already has, plus an ignored hide: nothing changed.
    same = await call_tool_text(
        server,
        "pcb_set_field_position",
        {"reference": "R9", "x_mm": 11, "y_mm": 22, "hidden": True},
    )
    assert "Not changed" in same and "KiCad kept the old values: hidden" in same
    assert "pcb_save()" not in same


@pytest.mark.anyio
async def test_a_value_kicad_stored_differently_is_a_change(live: Any) -> None:  # noqa: ANN401
    board = _Board(_footprint("R9", 10, 20))
    board.clamp_x_nm = int(10.9 * _MM)
    server = live(board)

    result = await call_tool_text(
        server, "pcb_set_field_position", {"reference": "R9", "x_mm": 11, "y_mm": 22}
    )
    assert "Changed, but not entirely as asked" in result
    assert "at (10.900, 22.000) mm" in result
    assert "differs from the request: position" in result
    assert "Not changed" not in result and "pcb_save()" in result


@pytest.mark.anyio
async def test_a_position_kicad_cannot_hold_is_refused_before_sending(live: Any) -> None:  # noqa: ANN401
    board = _Board(_footprint("R9", 10, 20), _footprint("C1", 2000, 40))
    server = live(board)

    for moves in (
        [{"reference": "R9", "x_mm": 1, "y_mm": 1}, {"reference": "C1", "x_mm": 3000, "y_mm": 22}],
        [{"reference": "R9", "x_mm": 1, "y_mm": 1},
         {"reference": "C1", "x_mm": 200, "y_mm": 0, "relative": True}],
        [{"reference": "R9", "x_mm": 1e300, "y_mm": 1}],
    ):  # fmt: skip
        result = await call_tool_text(server, "pcb_set_field_position", {"moves": moves})
        assert result.startswith("Nothing was changed."), result
        assert "outside the area KiCad can hold" in result or "R9" in result
    assert board.updates == 0


@pytest.mark.anyio
async def test_an_unanswered_update_is_judged_by_the_board(live: Any) -> None:  # noqa: ANN401
    board = _Board(_footprint("R9", 10, 20))
    real_send = board._send

    def silent(command: Any, response_cls: type) -> Any:  # noqa: ANN401
        response = real_send(command, response_cls)
        del response.updated_items[:]
        return response

    board.client.send = silent
    server = live(board)

    applied = await call_tool_text(
        server, "pcb_set_field_position", {"reference": "R9", "x_mm": 3, "y_mm": 4}
    )
    assert "KiCad gave no answer, but the board shows the change" in applied
    assert "Not changed" not in applied


@pytest.mark.anyio
async def test_set_field_position_says_when_kicad_did_not_turn_the_text(live: Any) -> None:  # noqa: ANN401
    server = live(_Board(_footprint("R9", 10, 20), keep_angle=True))

    result = await call_tool_text(
        server, "pcb_set_field_position", {"reference": "R9", "angle": 90}
    )
    assert "angle 90" in result
    assert "does not match that angle for: R9 Reference" in result
    assert "box 8.500,18.500 - 11.500,19.500" in result  # the box as really drawn


@pytest.mark.anyio
@pytest.mark.parametrize("damage", ["no_status", "twice", "request_unknown"])
async def test_doubtful_answers_count_as_no_answer(live: Any, damage: str) -> None:  # noqa: ANN401
    board = _Board(_footprint("R9", 10, 20))
    real_send = board._send

    def doubtful(command: Any, response_cls: type) -> Any:  # noqa: ANN401
        response = real_send(command, response_cls)
        if damage == "no_status":
            response.updated_items[0].status.code = ItemStatusCode.ISC_UNKNOWN
        elif damage == "twice":
            response.updated_items.add().CopyFrom(response.updated_items[0])
        else:
            response.status = ItemRequestStatus.IRS_UNKNOWN
        return response

    board.client.send = doubtful
    server = live(board)

    result = await call_tool_text(
        server, "pcb_set_field_position", {"reference": "R9", "x_mm": 3, "y_mm": 4}
    )
    assert "refused" not in result
    assert "KiCad gave no answer, but the board shows the change" in result
    assert "KiCad said:" in result


@pytest.mark.anyio
async def test_fields_already_as_asked_are_not_sent(live: Any) -> None:  # noqa: ANN401
    board = _Board(_footprint("R9", 10, 20), _footprint("C1", 30, 40))
    server = live(board)

    nothing = await call_tool_text(
        server, "pcb_set_field_position", {"reference": "R9", "hidden": False}
    )
    assert nothing.startswith("Nothing to change.")
    assert "Already as asked (not sent):\n- R9 Reference" in nothing
    assert board.updates == 0 and "pcb_save()" not in nothing

    mixed = await call_tool_text(
        server,
        "pcb_set_field_position",
        {
            "moves": [
                {"reference": "R9", "x_mm": 10, "y_mm": 19},  # where it already is
                {"reference": "C1", "x_mm": 1, "y_mm": 2},
            ]
        },
    )
    assert "Updated 1 field(s) on 1 footprint(s)" in mixed
    assert "Already as asked (not sent):\n- R9 Reference" in mixed
    assert board.updates == 1


@pytest.mark.anyio
async def test_a_damaged_echoed_item_is_no_answer(live: Any) -> None:  # noqa: ANN401
    board = _Board(_footprint("R9", 10, 20))
    real_send = board._send

    def damaged(command: Any, response_cls: type) -> Any:  # noqa: ANN401
        response = real_send(command, response_cls)
        response.updated_items[0].item.value = b"\x80"
        return response

    board.client.send = damaged
    server = live(board)

    result = await call_tool_text(
        server, "pcb_set_field_position", {"reference": "R9", "x_mm": 3, "y_mm": 4}
    )
    assert "KiCad gave no answer, but the board shows the change" in result
    assert "an answer names no item that was sent" in result


@pytest.mark.anyio
async def test_a_field_already_as_asked_is_sent_unchanged_with_its_footprint(
    live: Any,  # noqa: ANN401
) -> None:
    board = _Board(_footprint("R9", 10, 20))
    server = live(board)

    result = await call_tool_text(
        server,
        "pcb_set_field_position",
        {
            "moves": [
                {"reference": "R9", "x_mm": 10.000001, "y_mm": 19, "angle": 0.005},
                {"reference": "R9", "field": "Value", "hidden": False},
            ]
        },
    )
    assert "Already as asked (not sent):\n- R9 Reference" in result
    stored = board.footprints[0].reference_field.text
    assert (stored.position.x, stored.position.y) == (10 * _MM, 19 * _MM)
    assert stored.attributes.angle == 0
    assert board.footprints[0].value_field.visible
