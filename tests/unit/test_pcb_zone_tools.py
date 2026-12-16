"""pcb_get_zones gives what is needed to target a zone; pcb_delete_items confirms deletes."""

from __future__ import annotations

from typing import Any

import pytest
from kipy.board import Board
from kipy.board_types import Zone
from kipy.proto.board import board_types_pb2 as board_types
from kipy.proto.board.board_types_pb2 import BoardLayer
from kipy.proto.common.commands.editor_commands_pb2 import (
    DeleteItemsResponse,
    ItemDeletionStatus,
)
from kipy.proto.common.types.base_types_pb2 import DocumentSpecifier, ItemRequestStatus

from kicad_mcp.server import build_server
from tests.conftest import call_tool_text

MM = 1_000_000


def _ring(polyline: Any, corners: list[tuple[float, float]]) -> None:  # noqa: ANN401
    for x, y in corners:
        node = polyline.nodes.add()
        node.point.x_nm, node.point.y_nm = int(x * MM), int(y * MM)
    polyline.closed = True


def _copper_zone(kiid: str, net: str, layer: int, *, filled: bool) -> Zone:
    proto = board_types.Zone()
    proto.id.value = kiid
    proto.type = board_types.ZoneType.ZT_COPPER
    proto.layers.append(layer)
    proto.name = ""
    proto.priority = 2
    proto.filled = filled
    proto.copper_settings.net.name = net
    _ring(proto.outline.polygons.add().outline, [(0, 0), (100, 0), (100, 50), (0, 50)])
    if filled:
        fill = proto.filled_polygons.add()
        fill.layer = layer
        polygon = fill.shapes.polygons.add()
        _ring(polygon.outline, [(1, 1), (99, 1), (99, 49), (1, 49)])  # 98 x 48 mm
        _ring(polygon.holes.add(), [(10, 10), (20, 10), (20, 20), (10, 20)])  # less 10 x 10
    return Zone(proto)


def _keepout(kiid: str) -> Zone:
    proto = board_types.Zone()
    proto.id.value = kiid
    proto.type = board_types.ZoneType.ZT_RULE_AREA
    proto.layers.append(BoardLayer.BL_F_Cu)
    proto.name = "antenna"
    proto.rule_area_settings.keepout_copper = True
    proto.rule_area_settings.keepout_vias = True
    _ring(proto.outline.polygons.add().outline, [(5, 5), (15, 5), (15, 25)])
    return Zone(proto)


@pytest.fixture
def zones(mock_board: Any) -> list[Zone]:  # noqa: ANN401
    found = [
        _copper_zone("gnd-in1", "GND", BoardLayer.BL_In1_Cu, filled=True),
        _copper_zone("3v3-in2", "+3V3", BoardLayer.BL_In2_Cu, filled=False),
        _keepout("keep-1"),
    ]
    mock_board.get_zones.return_value = found
    return found


@pytest.mark.anyio
async def test_zones_list_uuid_net_priority_fill_and_outline(
    sample_project: object, zones: list[Zone]
) -> None:
    text = await call_tool_text(build_server("pcb"), "pcb_get_zones", {})

    gnd, _, three_v3, _, keepout, _ = text.splitlines()[1:]
    assert gnd.startswith("1. id=gnd-in1 name=(unnamed) net=GND layers=In1_Cu priority=2")
    assert "filled area_mm2=In1_Cu:4604.0" in gnd  # 98 * 48 - 10 * 10
    assert "net=+3V3 layers=In2_Cu priority=2 unfilled" in three_v3
    assert "rule_area keepout=copper,vias layers=F_Cu" in keepout
    assert "   bbox_mm=(0, 0)-(100, 50) outline_points=4 holes=0" in text
    assert "outline_mm=" not in text


@pytest.mark.anyio
async def test_zones_filter_by_layer_and_net_and_give_outline_points(
    sample_project: object, zones: list[Zone]
) -> None:
    server = build_server("pcb")
    in1 = await call_tool_text(
        server, "pcb_get_zones", {"layer": "In1_Cu", "include_outline": True}
    )
    assert "Zones (1 total)" in in1 and "id=gnd-in1" in in1
    assert "   outline_mm=(0, 0) (100, 0) (100, 50) (0, 50)" in in1

    by_net = await call_tool_text(server, "pcb_get_zones", {"net": "+3V3"})
    assert "Zones (1 total)" in by_net and "id=3v3-in2" in by_net
    assert await call_tool_text(server, "pcb_get_zones", {"net": "VBUS"}) == (
        "No zones match on the active board."
    )


@pytest.mark.anyio
async def test_delete_items_reports_what_kicad_confirmed(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[list[str]] = []

    class Client:
        def send(self, command: Any, response_cls: type) -> DeleteItemsResponse:  # noqa: ANN401
            assert response_cls is DeleteItemsResponse
            sent.append([kiid.value for kiid in command.item_ids])
            reply = DeleteItemsResponse()
            reply.status = ItemRequestStatus.IRS_OK
            for kiid in command.item_ids:
                result = reply.deleted_items.add()
                result.id.value = kiid.value
                result.status = (
                    ItemDeletionStatus.IDS_OK
                    if kiid.value != "gone"
                    else ItemDeletionStatus.IDS_NONEXISTENT
                )
            return reply

    board = Board(Client(), DocumentSpecifier())  # type: ignore[arg-type]
    monkeypatch.setattr("kicad_mcp.connection.get_board", lambda: board)

    text = await call_tool_text(
        build_server("pcb"),
        "pcb_delete_items",
        {"item_ids": ["gnd-in1", "3v3-in2", "gnd-in1", "gone"]},
    )

    assert sent == [["gnd-in1", "3v3-in2", "gone"]]  # each id sent once
    assert "Deleted 2 of 3 item(s). Not deleted: gone (IDS_NONEXISTENT)." in text
    assert "pcb_save()" in text
