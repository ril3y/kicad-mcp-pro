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


def _deleting_board(answer: dict[str, int], *, ok: bool = True) -> tuple[Board, list[list[str]]]:
    """A kipy Board whose KiCad answers each UUID in ``answer`` (in reverse order)."""
    sent: list[list[str]] = []

    class Client:
        def send(self, command: Any, response_cls: type) -> DeleteItemsResponse:  # noqa: ANN401
            assert response_cls is DeleteItemsResponse
            sent.append([kiid.value for kiid in command.item_ids])
            reply = DeleteItemsResponse()
            reply.status = (
                ItemRequestStatus.IRS_OK if ok else ItemRequestStatus.IRS_DOCUMENT_NOT_FOUND
            )
            for kiid, status in reversed(answer.items()):  # KiCad may reorder results
                result = reply.deleted_items.add()
                result.id.value = kiid
                result.status = status
            return reply

    return Board(Client(), DocumentSpecifier()), sent  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_delete_items_reports_deleted_refused_and_unconfirmed(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    board, sent = _deleting_board(
        {
            "gnd-in1": ItemDeletionStatus.IDS_OK,
            "3v3-in2": ItemDeletionStatus.IDS_OK,
            "gone": ItemDeletionStatus.IDS_NONEXISTENT,
        }
    )
    monkeypatch.setattr("kicad_mcp.connection.get_board", lambda: board)

    text = await call_tool_text(
        build_server("pcb"),
        "pcb_delete_items",
        {"item_ids": ["gnd-in1", "3v3-in2", "gnd-in1", "gone", "silent"]},
    )

    assert sent == [["gnd-in1", "3v3-in2", "gone", "silent"]]  # each id sent once
    assert "Deleted 2 of 4 item(s)." in text
    assert "Refused by KiCad: gone (IDS_NONEXISTENT)." in text
    assert "Not confirmed either way (check the board): silent." in text
    assert "pcb_save()" in text


@pytest.mark.anyio
async def test_delete_items_never_claims_nothing_was_deleted_on_a_failed_request(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    board, _sent = _deleting_board({}, ok=False)
    monkeypatch.setattr("kicad_mcp.connection.get_board", lambda: board)

    text = await call_tool_text(build_server("pcb"), "pcb_delete_items", {"item_ids": ["z1"]})

    assert "Deleted 0 of 1 item(s)." in text
    assert "KiCad answered IRS_DOCUMENT_NOT_FOUND" in text
    assert "Not confirmed either way (check the board): z1." in text
    assert "nothing was deleted" not in text.casefold()


def _arc_zone(kiid: str) -> Zone:
    """Codex's case: a semicircle through (0,0) (5,5) (10,0) mm, closed by its diameter,
    filled the same, plus a second outline polygon (a 2 x 2 mm square at x=20)."""
    proto = board_types.Zone()
    proto.id.value = kiid
    proto.type = board_types.ZoneType.ZT_COPPER
    proto.layers.append(BoardLayer.BL_In1_Cu)
    proto.filled = True
    proto.copper_settings.net.name = "GND"

    def semicircle(polyline: Any) -> None:  # noqa: ANN401
        node = polyline.nodes.add()
        for name, (x, y) in (("start", (10, 0)), ("mid", (5, 5)), ("end", (0, 0))):
            point = getattr(node.arc, name)
            point.x_nm, point.y_nm = int(x * MM), int(y * MM)
        polyline.closed = True  # back along the diameter

    semicircle(proto.outline.polygons.add().outline)
    _ring(proto.outline.polygons.add().outline, [(20, 0), (22, 0), (22, 2), (20, 2)])
    fill = proto.filled_polygons.add()
    fill.layer = BoardLayer.BL_In1_Cu
    semicircle(fill.shapes.polygons.add().outline)
    return Zone(proto)


@pytest.mark.anyio
async def test_zone_arcs_count_with_their_real_area_and_bounds(
    sample_project: object,
    mock_board: Any,  # noqa: ANN401
) -> None:
    mock_board.get_zones.return_value = [_arc_zone("arc-1")]
    text = await call_tool_text(build_server("pcb"), "pcb_get_zones", {"include_outline": True})

    import math
    import re

    area = float(re.search(r"area_mm2=In1_Cu:([\d.]+)", text).group(1))  # type: ignore[union-attr]
    assert area == pytest.approx(12.5 * math.pi, abs=0.1)  # 39.27, not the 25 of a triangle
    # The arc's top is at y=5 and the second polygon reaches x=22.
    assert "bbox_mm=(0, 0)-(22, 5) outline_points=5 holes=0 polygons=2" in text
    assert "outline1_mm=arc((10, 0) (5, 5) (0, 0))" in text
    assert "outline2_mm=(20, 0) (22, 0) (22, 2) (20, 2)" in text


@pytest.mark.anyio
async def test_an_oblique_arc_extends_the_bounds_past_its_three_points(
    sample_project: object,
    mock_board: Any,  # noqa: ANN401
) -> None:
    proto = board_types.Zone()
    proto.id.value = "oblique"
    proto.type = board_types.ZoneType.ZT_COPPER
    proto.layers.append(BoardLayer.BL_F_Cu)
    node = proto.outline.polygons.add().outline.nodes.add()
    # A quarter circle of radius 10 around (0,0) from 0 to 90 degrees, mid at 45: its
    # three points have no x below 0 and no y above 10, but going the other way round
    # (start 90, mid 225, end 0) sweeps through x=-10 and y=-10.
    for name, (x, y) in (("start", (0, 10)), ("mid", (-7.0710678, -7.0710678)), ("end", (10, 0))):
        point = getattr(node.arc, name)
        point.x_nm, point.y_nm = int(x * MM), int(y * MM)
    mock_board.get_zones.return_value = [Zone(proto)]

    text = await call_tool_text(build_server("pcb"), "pcb_get_zones", {})

    assert "bbox_mm=(-10, -10)-(10, 10)" in text


@pytest.mark.parametrize(
    ("value", "text"),
    [(-0.5, "-0.5"), (-0.00001, "0"), (12.34567, "12.3457"), (100.0, "100"), (-10.0, "-10")],
)
def test_mm_text_keeps_signs_and_drops_noise(value: float, text: str) -> None:
    from kicad_mcp.tools.pcb_read_tools import _mm_text

    assert _mm_text(value) == text
