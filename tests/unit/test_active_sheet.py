from __future__ import annotations

from typing import Any

import pytest

from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import DocumentSpecifier, DocumentType
from kicad_mcp._master_proto.mp.schematic.schematic_commands_pb2 import SchematicHierarchyResponse
from kicad_mcp.ipc import runtime_gate, sch_gate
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

    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))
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
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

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
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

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
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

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

    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))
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


def test_delete_items_removes_stacked_global_labels_only_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """golfcart's case: 42 VIN and 21 VOUT global labels stacked on the root sheet.

    Global labels go only through ``global_labels``; ``labels`` never touches them,
    and a local label or a global label elsewhere with the same name survives.
    """
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        GetItemsResponse,
        GetOpenDocumentsResponse,
    )
    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import (
        KOT_SCH_GLOBAL_LABEL,
        KOT_SCH_LABEL,
    )
    from kicad_mcp._master_proto.mp.schematic import schematic_types_pb2 as sch_types
    from kicad_mcp.ipc._master_client import MasterAny

    def make(cls: type, kiid: str, text: str, x_nm: int, y_nm: int) -> object:
        label = cls()
        label.id.value = kiid
        label.text.text = text
        label.position.x_nm, label.position.y_nm = x_nm, y_nm
        return label

    vin_at, vout_at = (40_640_000, 40_640_000), (45_720_000, 40_640_000)
    globals_ = [make(sch_types.GlobalLabel, f"vin-{i}", "VIN", *vin_at) for i in range(42)]
    globals_ += [make(sch_types.GlobalLabel, f"vout-{i}", "VOUT", *vout_at) for i in range(21)]
    globals_.append(make(sch_types.GlobalLabel, "vin-real", "VIN", 10_160_000, 10_160_000))
    locals_ = [make(sch_types.LocalLabel, "vin-local", "VIN", *vin_at)]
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
                for kind, items in ((KOT_SCH_GLOBAL_LABEL, globals_), (KOT_SCH_LABEL, locals_)):
                    if kind in kinds:
                        for item in items:
                            packed = MasterAny()
                            packed.Pack(item)
                            reply.items.append(packed)
                return reply
            deleted.extend(item.value for item in command.item_ids)  # type: ignore[attr-defined]
            return _confirm_all(command)

    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

    # Asking for a local label at the point leaves the globals alone.
    local_only = runtime_gate.route_schematic_delete_items(
        labels=[{"name": "VIN", "x": 40.64, "y": 40.64}],
        kicad_factory=Client,  # type: ignore[arg-type]
    )
    assert (local_only["labels"], local_only["global_labels"]) == (1, 0)
    assert deleted == ["vin-local"]

    deleted.clear()
    done = runtime_gate.route_schematic_delete_items(
        global_labels=[
            {"name": "VIN", "x": 40.64, "y": 40.64},
            {"name": "VOUT", "x": 45.72, "y": 40.64},
            {"name": "VOUT", "x": 0, "y": 0},
        ],
        kicad_factory=Client,  # type: ignore[arg-type]
    )
    assert done["global_labels"] == 63
    assert done["labels"] == 0
    assert len(deleted) == 63 and "vin-real" not in deleted
    assert done["missing"] == ["global label 'VOUT' at (0, 0)"]


class _SymbolsClient(_HierarchyClient):
    """Serves placed symbols to GetItems and answers UpdateItems per item, as KiCad does."""

    def __init__(self, symbols: list[object], refuse: set[str] | None = None) -> None:
        self.symbols = symbols
        self.refuse = refuse or set()
        self.updated: list[object] = []

    def send(self, command: object, response_cls: type) -> object:
        from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
            GetItemsResponse,
            GetOpenDocumentsResponse,
            ItemStatusCode,
            UpdateItemsResponse,
        )
        from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import ItemRequestStatus
        from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
            SchematicSymbolInstance,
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
            reply.status = ItemRequestStatus.IRS_OK
            for symbol in self.symbols:
                packed = MasterAny()
                packed.Pack(symbol)
                reply.items.append(packed)
            return reply
        assert name == "UpdateItems"
        update = UpdateItemsResponse()
        update.status = ItemRequestStatus.IRS_OK
        for packed in reversed(command.items):  # type: ignore[attr-defined]
            symbol = SchematicSymbolInstance()
            assert packed.Unpack(symbol)
            result = update.updated_items.add()
            result.item.CopyFrom(packed)
            if symbol.id.value in self.refuse:
                result.status.code = ItemStatusCode.ISC_INVALID_DATA
                result.status.error_message = "bad field"
            else:
                self.updated.append(symbol)
                result.status.code = ItemStatusCode.ISC_OK
        return update


def _symbol(kiid: str, reference: str, unit: int = 0) -> object:
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        SchematicSymbolInstance,
    )

    symbol = SchematicSymbolInstance()
    symbol.id.value = kiid
    symbol.reference_field.text.text = reference
    symbol.value_field.text.text = "10k"
    symbol.position.x_nm, symbol.position.y_nm = 100_330_000, 99_060_000
    symbol.unit.unit = unit
    symbol.definition.id.entry_name = "R"
    lcsc = symbol.user_fields.add()
    lcsc.name = "LCSC Part"
    lcsc.text.text = "C1"
    return symbol


def _route(client: _SymbolsClient, reference: str, field: str, value: str) -> dict[str, Any]:
    return runtime_gate.route_schematic_update_property(
        reference, field, value, kicad_factory=lambda: client
    )


def test_update_property_sets_builtin_and_user_fields_over_ipc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SymbolsClient([_symbol("r1", "R1"), _symbol("r2", "R2")])
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

    assert _route(client, "R1", "LCSC Part", "C2930027")["updated"] == ["R1"]
    assert _route(client, "R1", "description", "FRC0603J103TS")["updated"] == ["R1"]

    first, second = client.updated
    assert [f.text.text for f in first.user_fields] == ["C2930027"]  # the existing field
    assert second.description_field.text.text == "FRC0603J103TS"  # built-ins: any case
    assert all(s.id.value == "r1" for s in client.updated)  # R2 untouched
    assert not any(s.HasField("definition") for s in client.updated)  # pins stay KiCad's


def test_update_property_adds_a_missing_user_field_hidden_on_every_unit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SymbolsClient([_symbol("u1a", "U1", unit=1), _symbol("u1b", "U1", unit=2)])
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

    # User fields match their exact name, as on disk: "lcsc part" is a new field.
    done = _route(client, "U1", "lcsc part", "C9")

    assert done["updated"] == ["U1 unit 1", "U1 unit 2"]  # matched by id, not order
    for symbol in client.updated:
        added = symbol.user_fields[-1]
        assert (added.name, added.text.text, added.visible) == ("lcsc part", "C9", False)
        assert added.text.position == symbol.position


def test_update_property_reports_refused_units_separately(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SymbolsClient(
        [_symbol("u1a", "U1", unit=1), _symbol("u1b", "U1", unit=2)], refuse={"u1b"}
    )
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

    done = _route(client, "U1", "Value", "TPS62130")

    assert done == {
        "updated": ["U1 unit 1"],
        "refused": ["U1 unit 2: bad field"],
        "unconfirmed": [],
        "request": "IRS_OK",
    }


@pytest.mark.parametrize(
    ("symbols", "reference", "field", "message"),
    [
        ([("a", "R?", 0), ("b", "R?", 0)], "R?", "Value", "not annotated"),
        ([("a", "R1", 1), ("b", "R1", 1)], "R1", "Value", "same unit"),
        ([("a", "U1", 1)], "U1", "Reference", "Reference cannot be changed"),
        ([("a", "R1", 0)], "R1", "  ", "field name is empty"),
    ],
)
def test_update_property_refuses_ambiguous_requests_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
    symbols: list[tuple[str, str, int]],
    reference: str,
    field: str,
    message: str,
) -> None:
    client = _SymbolsClient([_symbol(k, r, unit=u) for k, r, u in symbols])
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

    with pytest.raises(ValueError, match=message):
        _route(client, reference, field, "x")
    assert client.updated == []


def test_update_property_reports_nothing_when_not_on_sheet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _SymbolsClient([_symbol("r2", "R2")])
    monkeypatch.setattr(sch_gate, "check_ipc_gate", lambda **kwargs: (True, "ok"))

    assert _route(client, "R1", "Value", "4k7") == {
        "updated": [],
        "refused": [],
        "unconfirmed": [],
        "request": "",
    }
    assert client.updated == []


def _tool_harness(
    monkeypatch: pytest.MonkeyPatch,
    route: Any,  # noqa: ANN401
) -> tuple[list[str], list[str]]:
    """Patch the route; record file edits and reloads the tool makes."""
    monkeypatch.setattr(runtime_gate, "route_schematic_update_property", route)
    file_edits: list[str] = []
    reloads: list[str] = []
    monkeypatch.setattr(
        "kicad_mcp.tools.schematic_edit_tools.update_symbol_property",
        lambda reference, field, value: file_edits.append(f"{reference}.{field}") or "file",
    )
    monkeypatch.setattr(
        "kicad_mcp.tools.schematic_edit_tools._reload_schematic",
        lambda: reloads.append("reload") or "reloaded",
    )
    return file_edits, reloads


async def _update(reference: str, field: str = "Value", value: str = "4k7") -> str:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    return await call_tool_text(
        build_server("full"),
        "sch_update_properties",
        {"reference": reference, "field": field, "value": value},
    )


@pytest.mark.anyio
async def test_update_properties_tool_uses_ipc_and_canonical_builtin_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, str]] = []

    def route(reference: str, field: str, value: str) -> dict[str, Any]:
        calls.append((reference, field, value))
        return {"updated": [reference], "refused": [], "unconfirmed": []}

    file_edits, reloads = _tool_harness(monkeypatch, route)
    text = await _update("R1", field="value")
    assert "Updated Value on R1 on sheet / via IPC" in text
    assert calls == [("R1", "Value", "4k7")] and file_edits == [] and reloads == []


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["target", "not_on_sheet", "ambiguous"])
async def test_update_properties_tool_never_falls_back_when_kicad_is_up(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Another project open, a wrong sheet, or an ambiguous reference: stop, no file edit."""

    def route(reference: str, field: str, value: str) -> dict[str, Any]:
        if failure == "target":
            raise sch_gate.SchematicTargetError("another project is open")
        if failure == "ambiguous":
            raise ValueError("R1 names 2 symbols with the same unit")
        return {"updated": [], "refused": [], "unconfirmed": []}

    file_edits, reloads = _tool_harness(monkeypatch, route)
    runtime_gate.set_active_sheet("/Power 3V3/") if failure == "not_on_sheet" else None
    try:
        text = await _update("R1")
    finally:
        runtime_gate.set_active_sheet("")
    assert file_edits == [] and reloads == []
    assert "nothing was changed" in text.casefold()


@pytest.mark.anyio
async def test_update_properties_tool_edits_the_root_file_only_when_kicad_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def route(reference: str, field: str, value: str) -> dict[str, Any]:
        raise sch_gate.SchematicIPCRequiredError("KiCad is not running")

    file_edits, reloads = _tool_harness(monkeypatch, route)
    assert await _update("R9") == "file\nreloaded"
    assert file_edits == ["R9.Value"] and reloads == ["reload"]

    file_edits.clear()
    runtime_gate.set_active_sheet("/Power 3V3/")
    try:
        text = await _update("R9")
    finally:
        runtime_gate.set_active_sheet("")
    assert "only be edited on the root sheet" in text and file_edits == []


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["target", "not_on_sheet", "child_sheet_offline"])
async def test_delete_symbol_never_edits_the_file_for_the_wrong_sheet(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Codex: with /Child/ active, a refusal or a miss must not delete R1 from the root file."""
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    def route(reference: str) -> dict[str, Any]:
        if failure == "target":
            raise sch_gate.SchematicTargetError("KiCad's listing of the sheet failed")
        if failure == "child_sheet_offline":
            raise sch_gate.SchematicIPCRequiredError("KiCad is not running")
        return {"deleted": [], "refused": [], "unconfirmed": [], "request": ""}

    monkeypatch.setattr(runtime_gate, "route_schematic_delete_by_reference", route)
    writes: list[object] = []
    monkeypatch.setattr("kicad_mcp.tools.schematic_edit_tools.transactional_write", writes.append)
    monkeypatch.setattr(
        "kicad_mcp.tools.schematic_edit_tools._reload_schematic", lambda: writes.append("reload")
    )
    runtime_gate.set_active_sheet("/Power 3V3/")
    try:
        text = await call_tool_text(build_server("full"), "sch_delete_symbol", {"reference": "R1"})
    finally:
        runtime_gate.set_active_sheet("")

    assert writes == []
    assert "nothing deleted" in text.casefold() or "nothing was deleted" in text.casefold()


@pytest.mark.anyio
@pytest.mark.parametrize("probe", ["error_answer", "no_answer", "closed"])
async def test_a_kicad_that_failed_the_live_checks_still_blocks_the_file_edit(
    monkeypatch: pytest.MonkeyPatch, probe: str
) -> None:
    """Codex: an old KiCad or a failed probe is not "offline"; it may hold the schematic."""
    from kicad_mcp.ipc._master_client import ApiError
    from kicad_mcp.ipc._master_client import ConnectionError as IPCConnectionError

    def route(reference: str, field: str, value: str) -> dict[str, Any]:
        raise sch_gate.SchematicIPCRequiredError("KiCad IPC version does not contain the fix")

    file_edits, reloads = _tool_harness(monkeypatch, route)

    class Probe:
        def send(self, command: object, response_cls: type) -> object:
            if probe == "error_answer":
                raise ApiError("KiCad returned error: AS_UNHANDLED")
            if probe == "no_answer":
                raise IPCConnectionError("IPC exchange failed: timed out")
            raise IPCConnectionError("Failed to connect to KiCad at ipc:///x: refused")

    monkeypatch.setattr("kicad_mcp.ipc._master_client.MasterKiCadClient", Probe)
    runtime_gate.set_active_sheet("/")
    text = await _update("R1")

    if probe == "closed":
        assert file_edits == ["R1.Value"]
    else:
        assert file_edits == [] and reloads == []
        assert "KiCad has the schematic open, but it cannot be edited live" in text


@pytest.mark.anyio
async def test_delete_symbol_reports_deleted_refused_and_unanswered_units(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    monkeypatch.setattr(
        runtime_gate,
        "route_schematic_delete_by_reference",
        lambda reference: {
            "deleted": ["U1 unit 1"],
            "refused": ["U1 unit 3: IDS_IMMUTABLE"],
            "unconfirmed": ["U1 unit 2"],
            "request": "IRS_OK",
        },
    )
    text = await call_tool_text(build_server("full"), "sch_delete_symbol", {"reference": "U1"})

    assert "Deleted U1 unit 1 on sheet / via IPC." in text
    assert "KiCad refused: U1 unit 3: IDS_IMMUTABLE" in text
    assert "Not confirmed either way (check the sheet): U1 unit 2" in text
    assert "Nothing deleted" not in text


@pytest.mark.anyio
async def test_update_properties_shows_a_failed_request_status_even_with_ok_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex: an IRS error around ISC_OK items read as an ordinary success."""

    def route(reference: str, field: str, value: str) -> dict[str, Any]:
        return {
            "updated": ["R1"],
            "refused": [],
            "unconfirmed": [],
            "request": "IRS_DOCUMENT_NOT_FOUND",
        }

    _tool_harness(monkeypatch, route)
    text = await _update("R1")

    assert "Updated Value on R1" in text
    assert "KiCad answered IRS_DOCUMENT_NOT_FOUND for the request; check the sheet." in text
