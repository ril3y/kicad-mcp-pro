"""No-connect markers (list, delete) and symbol attributes, over IPC with a fake KiCad."""

from __future__ import annotations

from typing import Any

import pytest

from kicad_mcp.ipc import runtime_gate, sch_gate
from kicad_mcp.ipc.sch_edit import placed_pins
from kicad_mcp.ipc.sch_geometry import pin_on_sheet, symbol_matrix
from tests.unit.test_active_sheet import _symbol, _SymbolsClient


@pytest.mark.parametrize(
    ("degrees", "mirror_x", "mirror_y", "expected"),
    [
        (0, False, False, (1, 0)),  # a pin 1 mm to the right stays right
        (90, False, False, (0, -1)),  # counter-clockwise: right becomes up (Y down)
        (180, False, False, (-1, 0)),
        (270, False, False, (0, 1)),
        (0, False, True, (-1, 0)),  # mirror about Y flips left-right
        (0, True, False, (1, 0)),  # mirror about X leaves a pin on the X axis
        (90, True, False, (0, 1)),  # rotate first, then mirror about X
        (90, False, True, (0, -1)),
    ],
)
def test_pins_land_where_kicad_puts_them(
    degrees: int, mirror_x: bool, mirror_y: bool, expected: tuple[int, int]
) -> None:
    matrix = symbol_matrix(degrees, mirror_x, mirror_y)
    assert pin_on_sheet(matrix, (10, 20), (1, 0)) == (10 + expected[0], 20 + expected[1])
    # A pin below the origin, for the Y column of the matrix.
    below = pin_on_sheet(matrix, (0, 0), (0, 1))
    assert (
        below
        == {
            (0, False, False): (0, 1),
            (90, False, False): (1, 0),
            (180, False, False): (0, -1),
            (270, False, False): (-1, 0),
            (0, False, True): (0, 1),
            (0, True, False): (0, -1),
            (90, True, False): (1, 0),
            (90, False, True): (-1, 0),
        }[(degrees, mirror_x, mirror_y)]
    )


def _pinned(kiid: str, reference: str, unit: int = 1) -> Any:  # noqa: ANN401
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import SchematicPin

    symbol = _symbol(kiid, reference, unit=unit)
    for number, name, x, child_unit in (("1", "IN", -3_810_000, 1), ("2", "~", 3_810_000, 0)):
        pin = SchematicPin()
        pin.number, pin.name = number, name
        pin.position.x_nm, pin.position.y_nm = x, 0
        child = symbol.definition.items.add()
        child.item.Pack(pin)
        child.unit.unit = child_unit
    other = SchematicPin()
    other.number = "3"
    child = symbol.definition.items.add()
    child.item.Pack(other)
    child.unit.unit = 2  # another unit's pin: not on this one
    return symbol


def test_placed_pins_name_each_pin_of_the_placed_unit() -> None:
    pins = placed_pins([_pinned("u1", "U1")])
    x, y = 100_330_000, 99_060_000
    assert pins == {(x - 3_810_000, y): ["U1 pin 1 (IN)"], (x + 3_810_000, y): ["U1 pin 2"]}


class _Sheet(_SymbolsClient):
    """Adds no-connect markers, a netlist and deletion to the fake KiCad."""

    def __init__(self, symbols: list[Any], markers: list[tuple[str, int, int]],
                 nets: list[tuple[str, list[str]]]) -> None:  # fmt: skip
        super().__init__(symbols)
        self.markers, self.nets = markers, nets
        self.deleted: list[str] = []

    def send(self, command: object, response_cls: type) -> object:
        from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
            DeleteItemsResponse,
            GetItemsResponse,
            ItemDeletionStatus,
        )
        from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import ItemRequestStatus
        from kicad_mcp._master_proto.mp.common.types.enums_pb2 import KOT_SCH_NO_CONNECT
        from kicad_mcp._master_proto.mp.schematic.schematic_commands_pb2 import (
            SchematicNetlistResponse,
        )
        from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import NoConnectMarker
        from kicad_mcp.ipc._master_client import MasterAny

        name = type(command).__name__
        if name == "GetItems" and list(command.types) == [KOT_SCH_NO_CONNECT]:  # type: ignore[attr-defined]
            reply = GetItemsResponse()
            reply.status = ItemRequestStatus.IRS_OK
            for kiid, x, y in self.markers:
                marker = NoConnectMarker()
                marker.id.value = kiid
                marker.position.x_nm, marker.position.y_nm = x, y
                packed = MasterAny()
                packed.Pack(marker)
                reply.items.append(packed)
            return reply
        if name == "GetSchematicNetlist":
            netlist = SchematicNetlistResponse()
            for net_name, ids, *path in self.nets:
                net = netlist.nets.add()
                net.name = net_name
                contents = net.sheets.add()
                for part in path[0] if path else ["root-id"]:
                    contents.path.path.add().value = part
                for kiid in ids:
                    contents.items.add().value = kiid
            return netlist
        if name == "DeleteItems":
            reply = DeleteItemsResponse()
            reply.status = ItemRequestStatus.IRS_OK
            for kiid in command.item_ids:  # type: ignore[attr-defined]
                done = reply.deleted_items.add()
                done.id.value = kiid.value
                done.status = ItemDeletionStatus.IDS_OK
                self.deleted.append(kiid.value)
            return reply
        return super().send(command, response_cls)


def _golfcart_like() -> _Sheet:
    x, y = 100_330_000, 99_060_000
    return _Sheet(
        [_pinned("u1", "U1")],
        [
            ("ok", x + 3_810_000, y),  # alone on pin 2
            ("wired", x - 3_810_000, y),  # on pin 1, which is wired
            ("stray", 5_000_000, 5_000_000),  # on nothing
        ],
        [("unconnected-(U1-Pad2)", ["ok", "pin2"]), ("SIG", ["wired", "pin1", "w1", "lbl"])],
    )


@pytest.mark.anyio
async def test_markers_are_listed_with_their_pin_and_flagged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    client = _golfcart_like()
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))
    from tests.unit.test_active_sheet import _document

    monkeypatch.setattr(
        "kicad_mcp.ipc.sch_edit._open_schematic", lambda _factory: (client, _document())
    )
    server = build_server("full")
    everything = await call_tool_text(server, "sch_get_no_connects", {})
    lines = everything.splitlines()
    assert lines[0] == "No-connect markers on sheet /: 3, misplaced: 2"
    assert "- (104.14, 99.06) on U1 pin 2 id=ok" in lines
    assert (
        "- (96.52, 99.06) on U1 pin 1 (IN) - MISPLACED: the pin is also connected "
        "(2 other item(s), net SIG) id=wired" in lines
    )
    assert "- (5, 5) on no pin - MISPLACED: on no pin id=stray" in lines
    only = await call_tool_text(server, "sch_get_no_connects", {"only_misplaced": True})
    assert "U1 pin 2" not in only and len(only.splitlines()) == 3

    done = await call_tool_text(
        server, "sch_delete_items", {"no_connects": [[96.52, 99.06], [5, 5], [1, 1]]}
    )
    assert done.startswith("Deleted 2 no-connect marker(s) on sheet /.")
    assert "Not found: no-connect at (1, 1)" in done
    assert client.deleted == ["wired", "stray"]
    bad = await call_tool_text(server, "sch_delete_items", {"no_connects": [[1, 2, 3]]})
    assert bad == "Nothing deleted: a no-connect is [x, y] in mm, not [1.0, 2.0, 3.0]."


def _patch_sheet(monkeypatch: pytest.MonkeyPatch, client: _Sheet) -> None:
    from tests.unit.test_active_sheet import _document

    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))
    monkeypatch.setattr(
        "kicad_mcp.ipc.sch_edit._open_schematic", lambda _factory: (client, _document())
    )


@pytest.mark.anyio
async def test_a_listed_position_deletes_that_marker_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    # 123.4564 and 123.456 mm: six significant digits would show both as 123.456.
    client = _Sheet([], [("a", 123_456_400, 99_060_000), ("b", 123_456_000, 99_060_000)], [])
    _patch_sheet(monkeypatch, client)
    server = build_server("full")
    listing = await call_tool_text(server, "sch_get_no_connects", {})
    assert "- (123.4564, 99.06) on no pin" in listing and "- (123.456, 99.06)" in listing
    await call_tool_text(server, "sch_delete_items", {"no_connects": [[123.4564, 99.06]]})
    assert client.deleted == ["a"]
    await call_tool_text(server, "sch_delete_items", {"no_connect_ids": ["b"]})
    assert client.deleted == ["a", "b"]


@pytest.mark.anyio
async def test_a_bad_point_stops_everything_before_any_deletion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    calls: list[str] = []
    monkeypatch.setattr(
        runtime_gate, "route_schematic_delete_items", lambda *a: calls.append("wires") or {}
    )
    server = build_server("full")
    for point in ([float("nan"), 1], [1e308, 1]):
        answer = await call_tool_text(
            server, "sch_delete_items", {"wires": [[0, 0, 1, 0]], "no_connects": [point]}
        )
        assert answer.startswith("Nothing deleted:") and "not a position on a sheet" in answer
    assert calls == []


def test_another_instance_of_the_sheet_does_not_lend_its_net(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    x, y = 100_330_000, 99_060_000
    client = _Sheet(
        [_pinned("u1", "U1")],
        [("m", x + 3_810_000, y)],
        [
            ("unconnected-(U1-Pad2)", ["m", "pin2"], ["root-id"]),
            ("OTHER", ["m", "pin2", "w9"], ["root-id", "copy-id"]),  # the same screen, elsewhere
        ],
    )
    _patch_sheet(monkeypatch, client)
    (marker,) = runtime_gate.route_schematic_list_no_connects()
    assert (marker["net"], marker["others"]) == ("unconnected-(U1-Pad2)", 1)


def test_an_attribute_request_that_changes_nothing_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SymbolsClient([_symbol("r1", "R1")])
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))
    done = runtime_gate.route_schematic_set_symbol_attributes(
        "R1", {"dnp": False}, ["absent"], kicad_factory=lambda: client
    )
    assert client.updated == []
    assert done["unchanged"] == ["R1"] and done["no_field"] == ["absent"]
    assert done["updated"] == []


def test_an_ok_item_in_a_refused_request_is_not_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import ItemRequestStatus

    class Refusing(_SymbolsClient):
        def send(self, command: object, response_cls: type) -> object:
            reply = super().send(command, response_cls)
            if type(command).__name__ == "UpdateItems":
                reply.status = ItemRequestStatus.IRS_DOCUMENT_NOT_FOUND  # type: ignore[attr-defined]
            return reply

    client = Refusing([_symbol("r1", "R1")])
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))
    done = runtime_gate.route_schematic_set_symbol_attributes(
        "R1", {"dnp": True}, None, kicad_factory=lambda: client
    )
    assert done["updated"] == [] and done["unconfirmed"] == ["R1"]


def test_attributes_are_set_and_a_user_field_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    symbol = _symbol("r72", "R72")
    stray = symbol.user_fields.add()
    stray.name, stray.text.text = "dnp", "yes"
    client = _SymbolsClient([symbol, _symbol("r73", "R73")])
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

    done = runtime_gate.route_schematic_set_symbol_attributes(
        "R72",
        {"dnp": True, "exclude_from_bom": True},
        ["dnp", "nope"],
        kicad_factory=lambda: client,
    )
    assert done["updated"] == ["R72"] and done["no_field"] == ["nope"]
    (sent,) = client.updated
    assert sent.attributes.do_not_populate and sent.attributes.exclude_from_bill_of_materials
    assert not sent.attributes.exclude_from_board  # not asked: kept as it was
    assert [f.name for f in sent.user_fields] == ["LCSC Part"]  # "dnp" gone, the rest kept
    assert sent.value_field.text.text == "10k"
    assert not sent.HasField("definition")

    with pytest.raises(ValueError, match="Only user fields"):
        runtime_gate.route_schematic_set_symbol_attributes(
            "R72", {}, ["Value"], kicad_factory=lambda: client
        )


@pytest.mark.anyio
async def test_set_symbol_attributes_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    seen: list[tuple[str, dict[str, bool], Any]] = []

    def route(reference: str, wanted: dict[str, bool], remove: Any) -> dict[str, Any]:  # noqa: ANN401
        seen.append((reference, wanted, remove))
        return {"updated": [reference], "refused": [], "unconfirmed": [], "request": "IRS_OK",
                "no_field": []}  # fmt: skip

    monkeypatch.setattr(runtime_gate, "route_schematic_set_symbol_attributes", route)
    server = build_server("full")
    text = await call_tool_text(
        server,
        "sch_set_symbol_attributes",
        {"reference": "R72", "dnp": True, "in_bom": False, "remove_fields": ["dnp"]},
    )
    assert text.startswith("Updated attributes of R72 on sheet /")
    assert seen == [("R72", {"dnp": True, "exclude_from_bom": True}, ["dnp"])]
    nothing = await call_tool_text(server, "sch_set_symbol_attributes", {"reference": "R72"})
    assert nothing == "Nothing to change: give an attribute or remove_fields."


@pytest.mark.anyio
async def test_a_lost_answer_keeps_what_was_confirmed_and_says_what_is_unsure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    def wires_ok(*_args: Any) -> dict[str, Any]:  # noqa: ANN401
        return {"wires": 1, "labels": 0, "global_labels": 0, "missing": ["label 'X' at (1, 1)"],
                "failed": []}  # fmt: skip

    def timeout(*_args: Any) -> dict[str, Any]:  # noqa: ANN401
        raise ConnectionError("IPC exchange failed: timeout")

    monkeypatch.setattr(runtime_gate, "route_schematic_delete_items", wires_ok)
    monkeypatch.setattr(runtime_gate, "route_schematic_delete_no_connects", timeout)
    server = build_server("full")
    text = await call_tool_text(
        server, "sch_delete_items", {"wires": [[0, 0, 1, 0]], "no_connects": [[5, 5]]}
    )
    assert text.startswith("Deleted 1 wire(s), 0 label(s), 0 global label(s) on sheet /.")
    assert "may or may not have been deleted" in text and "no-connect markers" in text
    assert "Not found: label 'X' at (1, 1)" in text

    monkeypatch.setattr(runtime_gate, "route_schematic_delete_items", timeout)
    first = await call_tool_text(
        server, "sch_delete_items", {"wires": [[0, 0, 1, 0]], "no_connects": [[5, 5]]}
    )
    assert first.startswith("Nothing was confirmed deleted on sheet /.")
    assert "wires and labels may or may not have been deleted" in first
    huge = await call_tool_text(server, "sch_delete_items", {"wires": [[0, 0, 1e308, 0]]})
    assert huge.startswith("Nothing deleted:") and "not a position on a sheet" in huge


def test_a_damaged_or_repeated_answer_confirms_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        DeleteItemsResponse,
        ItemDeletionStatus,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import ItemRequestStatus

    class Damaged(_SymbolsClient):
        def send(self, command: object, response_cls: type) -> object:
            reply = super().send(command, response_cls)
            if type(command).__name__ == "UpdateItems":
                reply.updated_items[0].item.value = b"\xff"  # type: ignore[attr-defined]
            return reply

    client = Damaged([_symbol("r1", "R1")])
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))
    done = runtime_gate.route_schematic_set_symbol_attributes(
        "R1", {"dnp": True}, None, kicad_factory=lambda: client
    )
    assert done["updated"] == [] and done["unconfirmed"] == ["R1"]

    class Twice(_Sheet):
        def send(self, command: object, response_cls: type) -> object:
            if type(command).__name__ != "DeleteItems":
                return super().send(command, response_cls)
            reply = DeleteItemsResponse()
            reply.status = ItemRequestStatus.IRS_OK
            for status in (ItemDeletionStatus.IDS_IMMUTABLE, ItemDeletionStatus.IDS_OK):
                answer = reply.deleted_items.add()
                answer.id.value = "m"
                answer.status = status
            return reply

    sheet = Twice([], [("m", 1_000_000, 2_000_000)], [])
    _patch_sheet(monkeypatch, sheet)
    marks = runtime_gate.route_schematic_delete_no_connects([(1_000_000, 2_000_000)])
    assert marks["deleted"] == 0 and marks["unconfirmed"] == ["no-connect at (1, 2)"]
