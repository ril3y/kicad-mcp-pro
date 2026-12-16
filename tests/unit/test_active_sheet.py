from __future__ import annotations

import pytest

from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import DocumentSpecifier, DocumentType
from kicad_mcp._master_proto.mp.schematic.schematic_commands_pb2 import SchematicHierarchyResponse
from kicad_mcp.ipc import runtime_gate
from kicad_mcp.ipc.runtime_gate import SchematicIPCRequiredError


class _HierarchyClient:
    """Answers GetSchematicHierarchy with a root sheet and two children."""

    def send(self, command: object, response_cls: type) -> object:
        assert response_cls is SchematicHierarchyResponse
        response = SchematicHierarchyResponse()
        root = response.top_level_sheets.add()
        root.name = "board"
        root.path.path_human_readable = "/"
        root.path.path.add().value = "root-id"
        for name, sheet_id in (("Power 3V3", "power-id"), ("RS-485", "rs485-id")):
            child = root.children.add()
            child.name = name
            child.path.path_human_readable = f"/{name}/"
            child.path.path.add().value = "root-id"
            child.path.path.add().value = sheet_id
        return response


def _document() -> DocumentSpecifier:
    doc = DocumentSpecifier()
    doc.type = DocumentType.DOCTYPE_SCHEMATIC
    doc.sheet_path.path.add().value = "root-id"
    return doc


def test_root_is_the_default_target_and_is_named_outright() -> None:
    # KiCad reports the sheet edited last; the root must be named, not assumed.
    doc = _document()
    del doc.sheet_path.path[:]
    doc.sheet_path.path.add().value = "root-id"
    doc.sheet_path.path.add().value = "power-id"
    assert runtime_gate.get_active_sheet() == ""
    target = runtime_gate._target_document(_HierarchyClient(), [doc])
    assert [part.value for part in target.sheet_path.path] == ["root-id"]


@pytest.mark.parametrize("sheet", ["RS-485", "rs-485", "/RS-485/", "/RS-485"])
def test_active_sheet_selects_child_by_name_or_path(sheet: str) -> None:
    runtime_gate.set_active_sheet(sheet)
    doc = _document()
    target = runtime_gate._target_document(_HierarchyClient(), [doc])
    assert [part.value for part in target.sheet_path.path] == ["root-id", "rs485-id"]
    assert [part.value for part in doc.sheet_path.path] == ["root-id"]


@pytest.mark.parametrize("sheet", ["", "/", "  "])
def test_empty_or_slash_means_root(sheet: str) -> None:
    runtime_gate.set_active_sheet("RS-485")
    runtime_gate.set_active_sheet(sheet)
    assert runtime_gate.get_active_sheet() == ""


def test_unknown_sheet_is_an_error() -> None:
    runtime_gate.set_active_sheet("Missing")
    with pytest.raises(SchematicIPCRequiredError, match="'Missing' was not found"):
        runtime_gate._target_document(_HierarchyClient(), [_document()])


@pytest.mark.anyio
async def test_tool_sets_root_without_kicad_and_rejects_unreachable_sheet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    def no_kicad(*_args: object, **_kwargs: object) -> object:
        raise SchematicIPCRequiredError("eeschema is not running")

    monkeypatch.setattr(runtime_gate, "_open_schematic_for_ipc", no_kicad)
    server = build_server("full")
    root = await call_tool_text(server, "sch_set_active_sheet", {"sheet": "/"})
    assert "Active sheet: / (root), not confirmed in KiCad" in root
    assert runtime_gate.get_active_sheet() == ""
    refused = await call_tool_text(server, "sch_set_active_sheet", {"sheet": "RS-485"})
    assert "Active sheet not changed" in refused
    assert runtime_gate.get_active_sheet() == ""


def test_delete_items_matches_wires_and_labels_by_position(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sch_delete_items: wires match in either direction; misses are reported."""
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        GetItemsResponse,
        GetOpenDocumentsResponse,
    )
    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import KOT_SCH_LABEL, KOT_SCH_LINE
    from kicad_mcp._master_proto.mp.schematic import schematic_types_pb2 as sch_types
    from kicad_mcp.ipc._master_client import MasterAny

    wire = sch_types.SchematicLine()
    wire.id.value = "wire-1"
    wire.type = sch_types.SchematicLineType.SLT_WIRE
    wire.start.x_nm, wire.start.y_nm = 10_160_000, 20_320_000
    wire.end.x_nm, wire.end.y_nm = 30_480_000, 20_320_000
    label = sch_types.LocalLabel()
    label.id.value = "label-1"
    label.text.text = "LED_EN"
    label.position.x_nm, label.position.y_nm = 10_160_000, 20_320_000
    deleted: list[str] = []

    class Client(_HierarchyClient):
        def send(self, command: object, response_cls: type) -> object:
            name = type(command).__name__
            if name == "GetSchematicHierarchy":
                return super().send(command, response_cls)
            if name == "GetOpenDocuments":
                reply = GetOpenDocumentsResponse()
                reply.documents.add().CopyFrom(_document())
                return reply
            if name == "GetItems":
                reply = GetItemsResponse()
                kinds = list(command.types)  # type: ignore[attr-defined]
                for kind, item in ((KOT_SCH_LINE, wire), (KOT_SCH_LABEL, label)):
                    if kind in kinds:
                        packed = MasterAny()
                        packed.Pack(item)
                        reply.items.append(packed)
                return reply
            deleted.extend(item.value for item in command.item_ids)  # type: ignore[attr-defined]
            return _confirm_all(command)

    monkeypatch.setattr(runtime_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))
    done = runtime_gate.route_schematic_delete_items(
        wires=[[30.48, 20.32, 10.16, 20.32], [1.27, 1.27, 2.54, 1.27]],
        labels=[{"name": "LED_EN", "x": 10.16, "y": 20.32}, {"name": "LED_EN", "x": 0, "y": 0}],
        kicad_factory=Client,  # type: ignore[arg-type]
    )

    assert (done["wires"], done["labels"]) == (1, 1)
    assert sorted(deleted) == ["label-1", "wire-1"]
    assert done["missing"] == ["wire (1.27, 1.27) - (2.54, 1.27)", "label 'LED_EN' at (0, 0)"]


@pytest.mark.anyio
async def test_set_field_position_tool_reports_result_and_refusals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_route(*args: object, **kwargs: object) -> dict[str, object]:
        calls.append((args, kwargs))
        if args[0] == "R99":
            raise ValueError("Symbol 'R99' is not on sheet /.")
        return {
            "reference": "R71",
            "field": "Value",
            "sheet": "MCU-CAN",
            "x_mm": 100.0,
            "y_mm": 53.81,
            "angle": 0.0,
            "visible": True,
        }

    monkeypatch.setattr(runtime_gate, "route_schematic_set_field_position", fake_route)
    server = build_server("full")

    moved = await call_tool_text(
        server,
        "sch_set_field_position",
        {"reference": "R71", "field": "Value", "x_mm": 0, "y_mm": 3.81, "relative": True},
    )
    assert "R71.Value on sheet MCU-CAN is now at (100.00, 53.81) mm" in moved
    assert "sch_save()" in moved
    assert calls[0][0] == ("R71", "Value")
    assert calls[0][1]["relative"] is True

    refused = await call_tool_text(
        server, "sch_set_field_position", {"reference": "R99", "field": "Value", "hidden": True}
    )
    assert refused.startswith("Field not changed: Symbol 'R99'")


class _NestedClient:
    """Root sheet with /A/Power/ and /B/Power/ (two sheets both named Power) and /A/."""

    def __init__(self, *, fail: bool = False, root: bool = True) -> None:
        self.fail = fail
        self.root = root

    def send(self, command: object, response_cls: type) -> object:
        if self.fail:
            raise RuntimeError("hierarchy unavailable")
        response = SchematicHierarchyResponse()
        top = response.top_level_sheets.add()
        top.name = "board"
        top.path.path_human_readable = "/" if self.root else "/board/"
        top.path.path.add().value = "root-id"
        for parent in ("A", "B"):
            sheet = top.children.add()
            sheet.name = parent
            sheet.path.path_human_readable = f"/{parent}/"
            sheet.path.path.add().value = "root-id"
            sheet.path.path.add().value = f"{parent}-id"
            power = sheet.children.add()
            power.name = "Power"
            power.path.path_human_readable = f"/{parent}/Power/"
            power.path.path.add().value = "root-id"
            power.path.path.add().value = f"{parent}-id"
            power.path.path.add().value = f"{parent}-power-id"
        return response


def _child_document() -> DocumentSpecifier:
    doc = _document()
    doc.sheet_path.path.add().value = "A-id"
    return doc


@pytest.mark.parametrize(
    "client",
    [_NestedClient(fail=True), _NestedClient(root=False)],
    ids=["hierarchy-fails", "no-root-reported"],
)
def test_root_target_refuses_when_root_cannot_be_verified(client: object) -> None:
    # The editor's document points at the sheet edited last; never fall back to it.
    with pytest.raises(SchematicIPCRequiredError, match="root sheet"):
        runtime_gate._target_document(client, [_child_document()])


def test_child_target_refuses_when_hierarchy_fails() -> None:
    runtime_gate.set_active_sheet("A")
    with pytest.raises(SchematicIPCRequiredError):
        runtime_gate._target_document(_NestedClient(fail=True), [_child_document()])


def test_path_resolves_exactly_and_not_by_leaf_name() -> None:
    runtime_gate.set_active_sheet("/Power/")
    with pytest.raises(SchematicIPCRequiredError, match="was not found"):
        runtime_gate._target_document(_NestedClient(), [_document()])
    runtime_gate.set_active_sheet("/B/Power/")
    target = runtime_gate._target_document(_NestedClient(), [_document()])
    assert [p.value for p in target.sheet_path.path] == ["root-id", "B-id", "B-power-id"]
    runtime_gate.set_active_sheet("A/Power")
    target = runtime_gate._target_document(_NestedClient(), [_document()])
    assert [p.value for p in target.sheet_path.path] == ["root-id", "A-id", "A-power-id"]


def test_short_name_shared_by_two_sheets_is_ambiguous() -> None:
    runtime_gate.set_active_sheet("power")
    with pytest.raises(SchematicIPCRequiredError, match="/A/Power/.*/B/Power/"):
        runtime_gate._target_document(_NestedClient(), [_document()])


def test_unique_short_name_still_selects_nested_sheet() -> None:
    runtime_gate.set_active_sheet("b")
    target = runtime_gate._target_document(_NestedClient(), [_document()])
    assert [p.value for p in target.sheet_path.path] == ["root-id", "B-id"]


def _confirm_all(command: object) -> object:
    """A DeleteItemsResponse confirming every requested id, as KiCad answers."""
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        DeleteItemsResponse,
        ItemDeletionStatus,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import ItemRequestStatus

    reply = DeleteItemsResponse()
    reply.status = ItemRequestStatus.IRS_OK
    for item_id in command.item_ids:  # type: ignore[attr-defined]
        result = reply.deleted_items.add()
        result.id.value = item_id.value
        result.status = ItemDeletionStatus.IDS_OK
    return reply


def _line(kiid: str, kind: int, x1: float, y1: float, x2: float, y2: float) -> object:
    from kicad_mcp._master_proto.mp.schematic import schematic_types_pb2 as sch_types

    line = sch_types.SchematicLine()
    line.id.value = kiid
    line.type = kind  # type: ignore[assignment]
    line.start.x_nm, line.start.y_nm = int(x1 * 1e6), int(y1 * 1e6)
    line.end.x_nm, line.end.y_nm = int(x2 * 1e6), int(y2 * 1e6)
    return line


class _LinesClient(_HierarchyClient):
    """Answers GetItems for lines with the given items; DeleteItems via ``reply``."""

    def __init__(self, lines: list[object], reply: object = None) -> None:
        self.lines = lines
        self.reply = reply or _confirm_all
        self.deleted: list[str] = []

    def send(self, command: object, response_cls: type) -> object:
        from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
            GetItemsResponse,
            GetOpenDocumentsResponse,
        )
        from kicad_mcp.ipc._master_client import MasterAny

        name = type(command).__name__
        if name == "GetSchematicHierarchy":
            return super().send(command, response_cls)
        if name == "GetOpenDocuments":
            reply = GetOpenDocumentsResponse()
            reply.documents.add().CopyFrom(_document())
            return reply
        if name == "GetItems":
            reply = GetItemsResponse()
            for item in self.lines:
                packed = MasterAny()
                packed.Pack(item)
                reply.items.append(packed)
            return reply
        self.deleted.extend(item.value for item in command.item_ids)  # type: ignore[attr-defined]
        return self.reply(command)  # type: ignore[operator]


def test_delete_items_never_deletes_a_bus_or_graphic_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import SchematicLineType

    bus = _line("bus-1", SchematicLineType.SLT_BUS, 1, 2, 3, 4)
    graphic = _line("gfx-1", SchematicLineType.SLT_GRAPHIC, 1, 2, 3, 4)
    client = _LinesClient([bus, graphic])
    monkeypatch.setattr(runtime_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

    done = runtime_gate.route_schematic_delete_items(
        wires=[[1, 2, 3, 4], [3, 4, 1, 2]], kicad_factory=lambda: client
    )

    assert client.deleted == []
    assert done["wires"] == 0
    assert len(done["missing"]) == 2


def test_delete_items_sends_and_counts_a_wire_once_when_named_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import SchematicLineType

    client = _LinesClient([_line("w-1", SchematicLineType.SLT_WIRE, 1, 2, 3, 4)])
    monkeypatch.setattr(runtime_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

    done = runtime_gate.route_schematic_delete_items(
        wires=[[1, 2, 3, 4], [3, 4, 1, 2]], kicad_factory=lambda: client
    )

    assert client.deleted == ["w-1"]
    assert done["wires"] == 1


def test_delete_items_counts_only_what_kicad_confirms(monkeypatch: pytest.MonkeyPatch) -> None:
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        DeleteItemsResponse,
        ItemDeletionStatus,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import ItemRequestStatus
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import SchematicLineType

    def stale_second(command: object) -> object:
        reply = DeleteItemsResponse()
        reply.status = ItemRequestStatus.IRS_OK
        for index, item_id in enumerate(command.item_ids):  # type: ignore[attr-defined]
            result = reply.deleted_items.add()
            result.id.value = item_id.value
            result.status = (
                ItemDeletionStatus.IDS_OK if index == 0 else ItemDeletionStatus.IDS_NONEXISTENT
            )
        return reply

    wires = [
        _line("w-1", SchematicLineType.SLT_WIRE, 1, 2, 3, 4),
        _line("w-2", SchematicLineType.SLT_WIRE, 5, 6, 7, 8),
    ]
    monkeypatch.setattr(runtime_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

    done = runtime_gate.route_schematic_delete_items(
        wires=[[1, 2, 3, 4], [5, 6, 7, 8]], kicad_factory=lambda: _LinesClient(wires, stale_second)
    )
    assert done["wires"] == 1
    assert done["failed"] == ["wire (5, 6) - (7, 8): IDS_NONEXISTENT"]

    empty = runtime_gate.route_schematic_delete_items(
        wires=[[1, 2, 3, 4]],
        kicad_factory=lambda: _LinesClient(wires, lambda command: DeleteItemsResponse()),
    )
    assert empty["wires"] == 0
    assert empty["failed"] == ["wire (1, 2) - (3, 4): not confirmed by KiCad"]


class _NestedWithTopPower(_NestedClient):
    """_NestedClient plus a /Power/ sheet directly under the root."""

    def send(self, command: object, response_cls: type) -> object:
        response = super().send(command, response_cls)
        power = response.top_level_sheets[0].children.add()  # type: ignore[attr-defined]
        power.name = "Power"
        power.path.path_human_readable = "/Power/"
        power.path.path.add().value = "root-id"
        power.path.path.add().value = "top-power-id"
        return response


def test_bare_name_is_matched_by_name_only_and_must_be_unique() -> None:
    # A bare "Power" must not quietly pick /Power/ over /A/Power/ and /B/Power/.
    runtime_gate.set_active_sheet("Power")
    with pytest.raises(SchematicIPCRequiredError, match="names 3 sheets"):
        runtime_gate._target_document(_NestedWithTopPower(), [_document()])
    runtime_gate.set_active_sheet("/Power/")
    target = runtime_gate._target_document(_NestedWithTopPower(), [_document()])
    assert [p.value for p in target.sheet_path.path] == ["root-id", "top-power-id"]


def test_sheet_pins_refuse_before_reading_when_no_root_is_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []

    class Client(_NestedClient):
        def send(self, command: object, response_cls: type) -> object:
            from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
                GetOpenDocumentsResponse,
            )

            name = type(command).__name__
            sent.append(name)
            if name == "GetOpenDocuments":
                reply = GetOpenDocumentsResponse()
                reply.documents.add().CopyFrom(_child_document())
                return reply
            return super().send(command, response_cls)

    monkeypatch.setattr(runtime_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))
    with pytest.raises(SchematicIPCRequiredError, match="root sheet"):
        runtime_gate.route_schematic_add_sheet_pins(
            "A", [{"name": "X"}], kicad_factory=lambda: Client(root=False)
        )
    assert "GetItems" not in sent
    assert "UpdateItems" not in sent


@pytest.mark.anyio
async def test_tool_confirms_root_only_when_kicad_reports_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    monkeypatch.setattr(runtime_gate, "_open_schematic_for_ipc", lambda *a, **k: object())
    server = build_server("full")
    root = await call_tool_text(server, "sch_set_active_sheet", {"sheet": "/"})
    assert root == "Active sheet: / (root). Schematic edits go to the root sheet."
