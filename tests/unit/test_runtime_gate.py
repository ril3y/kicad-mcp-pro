# pyright: reportPrivateUsage=false
# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportMissingImports=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportOptionalMemberAccess=false
# pyright: reportArgumentType=false
# pyright: reportUnusedFunction=false
# ruff: noqa: ANN401
"""Unit tests for :mod:`kicad_mcp.ipc.runtime_gate` — IPC-only edition.

The gate decides whether a schematic mutation should be sent over IPC.
Since 2026-05-22 there is no file-edit fallback: a closed gate causes
the routing helper to raise :class:`SchematicIPCRequiredError` with a
human-readable reason. These tests pin the new contract.

Every IPC call is mocked through a fake ``MasterKiCadClient`` — no
socket is opened and no KiCad process is required.

These ``route_schematic_*`` tests are the indirect coverage for the
MCP tool surfaces ``sch_save``, ``sch_clear_all``, ``sch_add_junction``,
``sch_add_text`` and ``sch_add_textbox`` — every tool calls into the
corresponding ``route_*`` helper and stringifies its return value, so
exercising the route function exercises the tool's hot path. (Names
are spelled out here so the static tool-metadata lint can find them.)
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from kicad_mcp._master_proto.mp.common.commands.base_commands_pb2 import (
    GetVersion,
    GetVersionResponse,
)
from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
    CreateItems,
    CreateItemsResponse,
    DeleteItems,
    GetItems,
    GetItemsResponse,
    GetOpenDocuments,
    GetOpenDocumentsResponse,
    ItemCreationResult,
    ItemStatusCode,
    ItemUpdateResult,
    UpdateItems,
    UpdateItemsResponse,
)
from kicad_mcp._master_proto.mp.common.commands.library_commands_pb2 import (
    PlaceFromLibraryResponse,
)
from kicad_mcp._master_proto.mp.common.commands.project_commands_pb2 import (
    SaveDocument,
)
from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import (
    DocumentSpecifier,
    DocumentType,
)
from kicad_mcp._master_proto.mp.schematic.schematic_commands_pb2 import (
    PlaceSymbolFromLibrary,
    SchematicHierarchyResponse,
)
from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
    GlobalLabel,
    HierarchicalLabel,
    Junction,
    LocalLabel,
    SchematicLine,
    SchematicLineType,
    SchematicSymbolInstance,
    SchematicSymbolOrientation,
    SchematicText,
    SchematicTextBox,
)
from kicad_mcp.ipc import runtime_gate, sch_create
from kicad_mcp.ipc._master_client import ApiError, MasterAny
from kicad_mcp.ipc.runtime_gate import (
    SCH_IPC_FORCE_ENV,
    SCH_IPC_PERSISTENCE_HINT,
    SchematicIPCRequiredError,
    _connected_kicad_has_fix,
    _full_version_has_fix,
    _has_open_schematic,
    build_global_label_proto,
    build_hierarchical_label_proto,
    build_junction_proto,
    build_local_label_proto,
    build_text_proto,
    build_textbox_proto,
    build_wire_proto,
    check_ipc_gate,
    reset_runtime_gate_cache,
    route_schematic_clear_all,
    route_schematic_create,
    route_schematic_delete_by_reference,
    route_schematic_place_symbol,
    route_schematic_save,
    route_schematic_set_field_position,
)

if TYPE_CHECKING:
    from google.protobuf.message import Message


# ---------------------------------------------------------------------------
# Scaffolding
# ---------------------------------------------------------------------------


class FakeClient:
    """Stand-in for :class:`MasterKiCadClient` driven by command type."""

    def __init__(
        self,
        *,
        responses_by_cmd: dict[type, list[Message]] | None = None,
        raise_on: type | tuple[type, ...] | None = None,
        raise_with: Exception | None = None,
    ) -> None:
        self.sent: list[tuple[Message, type[Message]]] = []
        self._responses = {k: list(v) for k, v in (responses_by_cmd or {}).items()}
        self._raise_on = raise_on
        self._raise_with = raise_with

    def send(self, command, response_cls):  # type: ignore[no-untyped-def]  # noqa: ANN201
        self.sent.append((command, response_cls))
        if self._raise_on is not None and isinstance(command, self._raise_on):
            raise self._raise_with or ApiError("scripted failure")
        queue = self._responses.get(type(command))
        if queue:
            return queue.pop(0)
        if response_cls is SchematicHierarchyResponse:
            # Real KiCad always reports the root sheet; writes refuse without it.
            return _root_hierarchy()
        return response_cls()


def _root_hierarchy() -> SchematicHierarchyResponse:
    response = SchematicHierarchyResponse()
    root = response.top_level_sheets.add()
    root.name = "root"
    root.path.path_human_readable = "/"
    root.path.path.add().value = "root-id"
    return response


def _version_response(full_version: str) -> GetVersionResponse:
    response = GetVersionResponse()
    response.version.full_version = full_version
    return response


def _docs_response(filenames: list[str]) -> GetOpenDocumentsResponse:
    response = GetOpenDocumentsResponse()
    for name in filenames:
        doc = DocumentSpecifier()
        doc.type = DocumentType.DOCTYPE_SCHEMATIC
        doc.board_filename = name
        response.documents.append(doc)
    return response


def _ok_create_response() -> CreateItemsResponse:
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import ItemRequestStatus

    response = CreateItemsResponse()
    response.status = ItemRequestStatus.IRS_OK
    result = ItemCreationResult()
    result.status.code = ItemStatusCode.ISC_OK
    any_item = MasterAny()
    any_item.Pack(GlobalLabel())
    result.item.CopyFrom(any_item)
    response.created_items.append(result)
    return response


@pytest.fixture(autouse=True)
def _reset_cache() -> None:
    """Each test starts with a clean version-detection cache."""

    reset_runtime_gate_cache()


# ---------------------------------------------------------------------------
# _full_version_has_fix — string heuristic
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "version,expected",
    [
        ("", False),
        ("10.0.3", False),
        ("10.0.1", False),
        ("garbage", False),
        ("not-a-version", False),
        ("not.a.version-15-ghashy", False),
        ("10.0.3-12-gabcdef1234", False),  # patched stable, uncertain
        ("9.99.0", False),  # major < fixed
        ("10.98.0", False),  # minor < fixed
        ("10.99.0-1059-g0895df3e3c", True),  # master nightly
        ("v10.99.0-1-gdeadbeef00", True),  # leading 'v' tolerated
        ("11.0.0", True),  # future release
        ("11.2.5-7-gabcdef1234", True),  # patched future release
        ("0.0.0-99-g3dca4e0e38ff", True),  # explicit hash match
        ("anything-with-3dca4e0e38-inside", True),
    ],
)
def test_full_version_has_fix(version: str, expected: bool) -> None:
    assert _full_version_has_fix(version) is expected


# ---------------------------------------------------------------------------
# _connected_kicad_has_fix
# ---------------------------------------------------------------------------


def test_version_probe_returns_true_for_master() -> None:
    client = FakeClient(
        responses_by_cmd={GetVersion: [_version_response("10.99.0-1059-g0895df3e3c")]}
    )
    assert _connected_kicad_has_fix(kicad_factory=lambda: client) is True


def test_version_probe_returns_false_for_stable() -> None:
    client = FakeClient(responses_by_cmd={GetVersion: [_version_response("10.0.3")]})
    assert _connected_kicad_has_fix(kicad_factory=lambda: client) is False


def test_version_probe_fails_closed_on_no_handler_available_by_default() -> None:
    """AS_UNHANDLED + no force flag -> False.

    Standalone eeschema doesn't register GetVersion, so the probe gets
    'no handler available'. The default policy is to refuse — operators
    set ``KICAD_MCP_SCH_IPC_FORCE=1`` to bypass.
    """

    client = FakeClient(
        raise_on=GetVersion,
        raise_with=ApiError("no handler available for GetVersion"),
    )
    assert _connected_kicad_has_fix(kicad_factory=lambda: client) is False


def test_version_probe_returns_true_on_no_handler_with_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``KICAD_MCP_SCH_IPC_FORCE=1`` flips AS_UNHANDLED handling to assume-ok."""

    monkeypatch.setenv(SCH_IPC_FORCE_ENV, "1")
    client = FakeClient(
        raise_on=GetVersion,
        raise_with=ApiError("no handler available for GetVersion"),
    )
    assert _connected_kicad_has_fix(kicad_factory=lambda: client) is True


def test_version_probe_returns_true_on_as_unhandled_with_force(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(SCH_IPC_FORCE_ENV, "1")
    client = FakeClient(
        raise_on=GetVersion,
        raise_with=ApiError("AS_UNHANDLED on this message"),
    )
    assert _connected_kicad_has_fix(kicad_factory=lambda: client) is True


def test_version_probe_returns_false_on_other_api_error() -> None:
    client = FakeClient(
        raise_on=GetVersion,
        raise_with=ApiError("connection refused at socket"),
    )
    assert _connected_kicad_has_fix(kicad_factory=lambda: client) is False


def test_version_probe_returns_false_on_arbitrary_exception() -> None:
    client = FakeClient(
        raise_on=GetVersion,
        raise_with=RuntimeError("transport reset"),
    )
    assert _connected_kicad_has_fix(kicad_factory=lambda: client) is False


def test_version_probe_returns_false_on_factory_failure() -> None:
    def boom() -> FakeClient:
        raise RuntimeError("ipc unreachable")

    assert _connected_kicad_has_fix(kicad_factory=boom) is False


def test_version_probe_caches_result_across_calls() -> None:
    client = FakeClient(responses_by_cmd={GetVersion: [_version_response("10.99.0-1-gdeadbeef00")]})

    factory_calls: list[int] = []

    def factory() -> FakeClient:
        factory_calls.append(1)
        return client

    first = _connected_kicad_has_fix(kicad_factory=factory)
    second = _connected_kicad_has_fix(kicad_factory=factory)

    assert first is True
    assert second is True
    assert factory_calls == [1]
    assert len(client.sent) == 1


def test_reset_runtime_gate_cache_forces_reprobe() -> None:
    client = FakeClient(
        responses_by_cmd={
            GetVersion: [
                _version_response("10.99.0-1-gdeadbeef00"),
                _version_response("10.99.0-1-gdeadbeef00"),
            ]
        }
    )

    _connected_kicad_has_fix(kicad_factory=lambda: client)
    reset_runtime_gate_cache()
    _connected_kicad_has_fix(kicad_factory=lambda: client)

    sent_versions = [c for c, _ in client.sent if isinstance(c, GetVersion)]
    assert len(sent_versions) == 2


def test_version_probe_default_factory_constructs_master_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``kicad_factory=None`` -> the default factory creates a MasterKiCadClient."""

    constructed: list[Any] = []

    class _SpyClient:
        def __init__(self) -> None:
            constructed.append(self)

        def send(self, command, response_cls):  # type: ignore[no-untyped-def]  # noqa: ANN201
            return _version_response("10.99.0-1-gdeadbeef00")

    monkeypatch.setattr("kicad_mcp.ipc._master_client.MasterKiCadClient", _SpyClient)

    assert _connected_kicad_has_fix() is True
    assert len(constructed) == 1


# ---------------------------------------------------------------------------
# _has_open_schematic
# ---------------------------------------------------------------------------


def test_has_open_schematic_true_when_doc_present() -> None:
    client = FakeClient(responses_by_cmd={GetOpenDocuments: [_docs_response(["a.kicad_sch"])]})
    assert _has_open_schematic(kicad_factory=lambda: client) is True
    command, _ = client.sent[0]
    assert isinstance(command, GetOpenDocuments)
    assert command.type == DocumentType.DOCTYPE_SCHEMATIC


def test_has_open_schematic_false_when_empty() -> None:
    client = FakeClient(responses_by_cmd={GetOpenDocuments: [_docs_response([])]})
    assert _has_open_schematic(kicad_factory=lambda: client) is False


def test_has_open_schematic_false_when_factory_raises() -> None:
    def boom() -> FakeClient:
        raise RuntimeError("ipc unreachable")

    assert _has_open_schematic(kicad_factory=boom) is False


def test_has_open_schematic_false_when_send_raises() -> None:
    client = FakeClient(
        raise_on=GetOpenDocuments,
        raise_with=ApiError("transport reset"),
    )
    assert _has_open_schematic(kicad_factory=lambda: client) is False


def test_has_open_schematic_default_factory_constructs_master_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructed: list[Any] = []

    class _SpyClient:
        def __init__(self) -> None:
            constructed.append(self)

        def send(self, command, response_cls):  # type: ignore[no-untyped-def]  # noqa: ANN201
            return _docs_response(["a.kicad_sch"])

    monkeypatch.setattr("kicad_mcp.ipc._master_client.MasterKiCadClient", _SpyClient)

    assert _has_open_schematic() is True
    assert len(constructed) == 1


# ---------------------------------------------------------------------------
# check_ipc_gate — the public probe
#
# 4-cell matrix over (has_fix × has_open_doc). Returns (False, reason)
# unless both gates pass.
# ---------------------------------------------------------------------------


def _build_factory(*, has_fix: bool, has_open_doc: bool) -> Any:
    """Factory that yields a freshly configured FakeClient on every call."""

    full_version = "10.99.0-1059-g0895df3e3c" if has_fix else "10.0.3"
    docs = ["a.kicad_sch"] if has_open_doc else []

    def factory() -> FakeClient:
        return FakeClient(
            responses_by_cmd={
                GetVersion: [_version_response(full_version)],
                GetOpenDocuments: [_docs_response(docs)],
            }
        )

    return factory


def test_check_gate_ok_when_both_gates_pass() -> None:
    factory = _build_factory(has_fix=True, has_open_doc=True)
    ok, reason = check_ipc_gate(kicad_factory=factory)
    assert ok is True
    assert reason == ""


def test_check_gate_false_when_version_lacks_fix() -> None:
    factory = _build_factory(has_fix=False, has_open_doc=True)
    ok, reason = check_ipc_gate(kicad_factory=factory)
    assert ok is False
    assert "fix" in reason.lower() or "version" in reason.lower()


def test_check_gate_false_when_no_open_schematic() -> None:
    factory = _build_factory(has_fix=True, has_open_doc=False)
    ok, reason = check_ipc_gate(kicad_factory=factory)
    assert ok is False
    assert "schematic" in reason.lower() and "open" in reason.lower()


def test_check_gate_version_failure_short_circuits_before_doc_probe() -> None:
    """When the version probe fails, we must NOT also probe for documents."""

    sent_kinds: list[type] = []

    def factory() -> FakeClient:
        client = FakeClient(
            responses_by_cmd={
                GetVersion: [_version_response("10.0.3")],  # lacks fix
                GetOpenDocuments: [_docs_response(["a.kicad_sch"])],
            }
        )
        # Wrap send so we can capture command types.
        original_send = client.send

        def _record_send(command, response_cls):  # type: ignore[no-untyped-def]  # noqa: ANN202
            sent_kinds.append(type(command))
            return original_send(command, response_cls)

        client.send = _record_send  # type: ignore[method-assign]
        return client

    ok, _ = check_ipc_gate(kicad_factory=factory)
    assert ok is False
    assert GetVersion in sent_kinds
    assert GetOpenDocuments not in sent_kinds


# ---------------------------------------------------------------------------
# Proto builders
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "builder,proto_cls",
    [
        (build_global_label_proto, GlobalLabel),
        (build_local_label_proto, LocalLabel),
        (build_hierarchical_label_proto, HierarchicalLabel),
    ],
)
def test_label_builders_produce_master_shape(builder: Any, proto_cls: type[Any]) -> None:
    proto = builder(10.0, 20.0, "NET1")
    assert isinstance(proto, proto_cls)
    assert proto.text.text == "NET1"
    assert proto.position.x_nm == 10_000_000
    assert proto.position.y_nm == 20_000_000
    assert proto.text.position.x_nm == 10_000_000
    assert proto.text.position.y_nm == 20_000_000
    assert proto.text.attributes.size.x_nm == 1_270_000
    assert proto.text.attributes.size.y_nm == 1_270_000


def test_build_wire_proto_has_correct_endpoints_and_type() -> None:
    proto = build_wire_proto(0.0, 0.0, 2.54, 5.08)
    assert isinstance(proto, SchematicLine)
    assert proto.start.x_nm == 0
    assert proto.start.y_nm == 0
    assert proto.end.x_nm == 2_540_000
    assert proto.end.y_nm == 5_080_000
    assert proto.type == SchematicLineType.SLT_WIRE


@pytest.mark.parametrize(
    "x_mm,y_mm,expected_nm",
    [
        ((0.0, 0.0), (0.0, 0.0), (0, 0, 0, 0)),
        ((1.0, 1.0), (2.0, 2.0), (1_000_000, 1_000_000, 2_000_000, 2_000_000)),
        ((100.8, 50.4), (0.0, 0.0), (100_800_000, 50_400_000, 0, 0)),
        ((-2.5, -1.25), (-5.0, -6.25), (-2_500_000, -1_250_000, -5_000_000, -6_250_000)),
    ],
)
def test_build_wire_proto_coord_roundtrip(
    x_mm: tuple[float, float],
    y_mm: tuple[float, float],
    expected_nm: tuple[int, int, int, int],
) -> None:
    x1, y1 = x_mm
    x2, y2 = y_mm
    proto = build_wire_proto(x1, y1, x2, y2)
    assert proto.start.x_nm == expected_nm[0]
    assert proto.start.y_nm == expected_nm[1]
    assert proto.end.x_nm == expected_nm[2]
    assert proto.end.y_nm == expected_nm[3]


# ---------------------------------------------------------------------------
# route_schematic_create — IPC-only contract
# ---------------------------------------------------------------------------


def test_route_raises_when_version_lacks_fix() -> None:
    """Gate closed because of stable KiCad -> SchematicIPCRequiredError."""

    factory = _build_factory(has_fix=False, has_open_doc=True)
    proto = build_wire_proto(0.0, 0.0, 2.54, 0.0)

    with pytest.raises(SchematicIPCRequiredError) as excinfo:
        route_schematic_create([proto], kicad_factory=factory)

    assert "fix" in excinfo.value.reason.lower() or "version" in excinfo.value.reason.lower()


def test_route_raises_when_no_schematic_open() -> None:
    """Gate closed because no doc open -> SchematicIPCRequiredError."""

    factory = _build_factory(has_fix=True, has_open_doc=False)
    proto = build_wire_proto(0.0, 0.0, 2.54, 0.0)

    with pytest.raises(SchematicIPCRequiredError) as excinfo:
        route_schematic_create([proto], kicad_factory=factory)

    assert "schematic" in excinfo.value.reason.lower()


def test_route_dispatches_ipc_when_gate_permits() -> None:
    """Full gate-pass: master version + schematic open -> IPC."""

    create_response = _ok_create_response()
    client = FakeClient(
        responses_by_cmd={
            GetVersion: [_version_response("10.99.0-1059-g0895df3e3c")],
            GetOpenDocuments: [
                # First call: gate's _has_open_schematic probe.
                _docs_response(["a.kicad_sch"]),
                # Second call: _open_schematic_for_ipc.
                _docs_response(["a.kicad_sch"]),
            ],
            CreateItems: [create_response],
        }
    )

    proto = build_wire_proto(0.0, 0.0, 2.54, 0.0)
    result = route_schematic_create([proto], kicad_factory=lambda: client)

    assert isinstance(result, str)
    assert "via IPC" in result
    assert SCH_IPC_PERSISTENCE_HINT in result
    assert "sch_save()" in result


def test_route_returns_item_count_in_message() -> None:
    """The IPC success message includes the count of items created."""

    create_response = _ok_create_response()
    second = ItemCreationResult()
    second.status.code = ItemStatusCode.ISC_OK
    any_item = MasterAny()
    any_item.Pack(GlobalLabel())
    second.item.CopyFrom(any_item)
    create_response.created_items.append(second)

    client = FakeClient(
        responses_by_cmd={
            GetVersion: [_version_response("10.99.0-1059-g0895df3e3c")],
            GetOpenDocuments: [
                _docs_response(["a.kicad_sch"]),
                _docs_response(["a.kicad_sch"]),
            ],
            CreateItems: [create_response],
        }
    )

    result = route_schematic_create(
        [build_wire_proto(0, 0, 1, 1), build_wire_proto(0, 0, 2, 2)],
        kicad_factory=lambda: client,
    )

    assert isinstance(result, str)
    assert "2" in result


# ---------------------------------------------------------------------------
# _open_schematic_for_ipc helper
# ---------------------------------------------------------------------------


def test_open_schematic_for_ipc_raises_when_no_doc() -> None:
    client = FakeClient(responses_by_cmd={GetOpenDocuments: [_docs_response([])]})
    with pytest.raises(RuntimeError, match="No schematic document"):
        runtime_gate._open_schematic_for_ipc(kicad_factory=lambda: client)


def test_open_schematic_for_ipc_returns_schematic() -> None:
    from kicad_mcp.ipc.schematic import Schematic

    client = FakeClient(responses_by_cmd={GetOpenDocuments: [_docs_response(["a.kicad_sch"])]})
    result = runtime_gate._open_schematic_for_ipc(kicad_factory=lambda: client)
    assert isinstance(result, Schematic)
    # Writes are always pointed at a named sheet: the root when none is active.
    assert [p.value for p in result.document.sheet_path.path] == ["root-id"]


def test_open_schematic_for_ipc_default_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    """``kicad_factory=None`` -> constructor pulls MasterKiCadClient."""

    constructed: list[Any] = []

    class _SpyClient:
        def __init__(self) -> None:
            constructed.append(self)

        def send(self, command, response_cls):  # type: ignore[no-untyped-def]  # noqa: ANN201
            if response_cls is SchematicHierarchyResponse:
                return _root_hierarchy()
            return _docs_response(["a.kicad_sch"])

    monkeypatch.setattr("kicad_mcp.ipc._master_client.MasterKiCadClient", _SpyClient)

    result = runtime_gate._open_schematic_for_ipc()
    from kicad_mcp.ipc.schematic import Schematic

    assert isinstance(result, Schematic)
    assert len(constructed) == 1


# ---------------------------------------------------------------------------
# Backward-compatibility removal checks
# ---------------------------------------------------------------------------


def test_no_env_opt_in_helper_remains() -> None:
    """The opt-in env var was removed when the file-edit fallback was deleted.

    There should be no ``SCH_IPC_OPT_IN_ENV`` / ``_env_opt_in`` /
    ``should_use_ipc_for_schematic_mutation`` exports remaining on the
    module — keeping them would re-introduce silent-fallback semantics.
    """

    assert not hasattr(runtime_gate, "SCH_IPC_OPT_IN_ENV")
    assert not hasattr(runtime_gate, "_env_opt_in")
    assert not hasattr(runtime_gate, "should_use_ipc_for_schematic_mutation")


def test_schematic_ipc_required_error_carries_reason() -> None:
    err = SchematicIPCRequiredError("anything went wrong")
    assert err.reason == "anything went wrong"
    assert "anything went wrong" in str(err)


# ---------------------------------------------------------------------------
# route_schematic_place_symbol
# ---------------------------------------------------------------------------


def _place_response(
    kiid: str = "KIID-xyz",
    *,
    reference: str = "R1",
    value: str = "R",
    footprint: str = "",
) -> PlaceFromLibraryResponse:
    placed = SchematicSymbolInstance()
    placed.id.value = kiid
    placed.reference_field.text.text = reference
    placed.value_field.text.text = value
    placed.footprint_field.text.text = footprint
    response = PlaceFromLibraryResponse()
    response.item.Pack(placed)
    return response


def _open_place_client(
    place_response: PlaceFromLibraryResponse | None = None,
    update_response: UpdateItemsResponse | None = None,
) -> FakeClient:
    """Build a FakeClient that passes the gate and answers PlaceSymbolFromLibrary."""

    responses: dict[type, list[Message]] = {
        GetVersion: [_version_response("10.99.0-6510-ged2e743e11")],
        GetOpenDocuments: [
            # Gate's _has_open_schematic probe.
            _docs_response(["a.kicad_sch"]),
            # Routing helper's own GetOpenDocuments call.
            _docs_response(["a.kicad_sch"]),
        ],
        PlaceSymbolFromLibrary: [place_response or _place_response()],
    }
    responses[UpdateItems] = [update_response or _update_ok()]
    return FakeClient(responses_by_cmd=responses)


def _sent(client: FakeClient, kind: type) -> list[Message]:
    return [c for c, _ in client.sent if isinstance(c, kind)]


def _updated_symbol(client: FakeClient) -> SchematicSymbolInstance:
    (update,) = _sent(client, UpdateItems)
    symbol = SchematicSymbolInstance()
    assert update.items[0].Unpack(symbol)
    return symbol


def test_route_place_symbol_happy_path_returns_kiid_and_hint() -> None:
    client = _open_place_client(_place_response("KIID-abc-123", reference="R1"))

    result = route_schematic_place_symbol(
        library="Device",
        symbol_name="R",
        x_mm=12.7,
        y_mm=25.4,
        reference="R1",
        value="10k",
        kicad_factory=lambda: client,
    )

    assert isinstance(result, str)
    assert "KIID-abc-123" in result
    assert "R1" in result
    assert "10k" in result
    assert SCH_IPC_PERSISTENCE_HINT in result
    sent_kinds = [type(c) for c, _ in client.sent]
    assert GetOpenDocuments in sent_kinds
    assert PlaceSymbolFromLibrary in sent_kinds
    assert _updated_symbol(client).value_field.text.text == "10k"


def test_route_place_symbol_raises_when_gate_closed() -> None:
    factory = _build_factory(has_fix=False, has_open_doc=True)
    with pytest.raises(SchematicIPCRequiredError):
        route_schematic_place_symbol(
            library="Device",
            symbol_name="R",
            x_mm=0.0,
            y_mm=0.0,
            kicad_factory=factory,
        )


def test_route_place_symbol_raises_when_no_schematic_open() -> None:
    """With no open schematic the gate closes and the route raises."""

    factory = _build_factory(has_fix=True, has_open_doc=False)
    with pytest.raises(SchematicIPCRequiredError) as excinfo:
        route_schematic_place_symbol(
            library="Device",
            symbol_name="R",
            x_mm=0.0,
            y_mm=0.0,
            kicad_factory=factory,
        )
    assert "schematic" in excinfo.value.reason.lower()


@pytest.mark.parametrize(
    "degrees,expected_enum",
    [
        (0, SchematicSymbolOrientation.SSO_0),
        (90, SchematicSymbolOrientation.SSO_90),
        (180, SchematicSymbolOrientation.SSO_180),
        (270, SchematicSymbolOrientation.SSO_270),
    ],
)
def test_route_place_symbol_orientation_maps_to_enum(degrees: int, expected_enum: int) -> None:
    client = _open_place_client()
    route_schematic_place_symbol(
        library="Device",
        symbol_name="R",
        x_mm=0.0,
        y_mm=0.0,
        orientation_degrees=degrees,
        kicad_factory=lambda: client,
    )
    (place,) = _sent(client, PlaceSymbolFromLibrary)
    assert place.orientation == expected_enum


def test_route_place_symbol_invalid_orientation_raises_before_placing() -> None:
    client = _open_place_client()
    with pytest.raises(ValueError, match="orientation_degrees"):
        route_schematic_place_symbol(
            library="Device",
            symbol_name="R",
            x_mm=0.0,
            y_mm=0.0,
            orientation_degrees=45,
            kicad_factory=lambda: client,
        )
    assert not _sent(client, PlaceSymbolFromLibrary)


def test_route_place_symbol_mirror_flags_applied_by_update() -> None:
    client = _open_place_client()
    route_schematic_place_symbol(
        library="Device",
        symbol_name="R",
        x_mm=0.0,
        y_mm=0.0,
        mirror_x=True,
        mirror_y=True,
        kicad_factory=lambda: client,
    )
    symbol = _updated_symbol(client)
    assert symbol.transform.mirror_x is True
    assert symbol.transform.mirror_y is True
    assert symbol.id.value == "KIID-xyz"


def test_route_place_symbol_skips_update_when_nothing_differs() -> None:
    client = _open_place_client(_place_response(value="GND"))
    route_schematic_place_symbol(
        library="power",
        symbol_name="GND",
        x_mm=0.0,
        y_mm=0.0,
        value="GND",
        kicad_factory=lambda: client,
    )
    assert _sent(client, PlaceSymbolFromLibrary)
    assert not _sent(client, UpdateItems)


def test_route_place_symbol_footprint_applied_by_update() -> None:
    client = _open_place_client()
    route_schematic_place_symbol(
        library="Device",
        symbol_name="R",
        x_mm=0.0,
        y_mm=0.0,
        footprint="Resistor_SMD:R_0603_1608Metric",
        kicad_factory=lambda: client,
    )
    symbol = _updated_symbol(client)
    assert symbol.footprint_field.text.text == "Resistor_SMD:R_0603_1608Metric"
    assert symbol.value_field.text.text == "R"


def test_route_place_symbol_update_rejection_raises() -> None:
    rejected = UpdateItemsResponse()
    result = ItemUpdateResult()
    result.status.code = ItemStatusCode.ISC_INVALID_DATA
    result.status.error_message = "bad field"
    rejected.updated_items.append(result)
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import ItemRequestStatus
    from kicad_mcp.ipc.runtime_gate import SymbolPlacedButNotUpdatedError

    rejected.status = ItemRequestStatus.IRS_OK
    client = _open_place_client(update_response=rejected)

    with pytest.raises(SymbolPlacedButNotUpdatedError, match="bad field"):
        route_schematic_place_symbol(
            library="Device",
            symbol_name="R",
            x_mm=0.0,
            y_mm=0.0,
            value="10k",
            kicad_factory=lambda: client,
        )


def test_route_place_symbol_unconfirmed_update_names_the_placed_symbol() -> None:
    from kicad_mcp.ipc.runtime_gate import SymbolPlacedButNotUpdatedError

    client = _open_place_client(
        _place_response("KIID-abc-123", reference="R1"), update_response=UpdateItemsResponse()
    )
    with pytest.raises(SymbolPlacedButNotUpdatedError) as caught:
        route_schematic_place_symbol(
            library="Device",
            symbol_name="R",
            x_mm=0.0,
            y_mm=0.0,
            reference="R1",
            value="10k",
            kicad_factory=lambda: client,
        )
    assert caught.value.placed_id == "KIID-abc-123"
    assert caught.value.reference == "R1"
    message = str(caught.value)
    assert "R1" in message and "KIID-abc-123" in message
    assert "do not place it again" in message


def test_route_place_symbol_update_that_never_answers_names_the_placed_symbol() -> None:
    from kicad_mcp.ipc.runtime_gate import SymbolPlacedButNotUpdatedError

    client = _open_place_client(_place_response("KIID-abc-123", reference="R1"))
    client._raise_on = UpdateItems
    client._raise_with = TimeoutError("no reply")
    with pytest.raises(SymbolPlacedButNotUpdatedError, match="unconfirmed") as caught:
        route_schematic_place_symbol(
            library="Device",
            symbol_name="R",
            x_mm=0.0,
            y_mm=0.0,
            reference="R1",
            footprint="Resistor_SMD:R_0603_1608Metric",
            kicad_factory=lambda: client,
        )
    assert caught.value.placed_id == "KIID-abc-123"
    assert "no reply" in str(caught.value)


def test_route_place_symbol_empty_response_raises() -> None:
    from kicad_mcp.ipc.runtime_gate import SymbolPlacementUnconfirmedError

    # KiCad commits the placement before it packs the reply, so an empty reply means
    # the symbol is probably on the sheet: that is unconfirmed, not refused.
    client = _open_place_client(PlaceFromLibraryResponse())
    with pytest.raises(SymbolPlacementUnconfirmedError, match="unconfirmed"):
        route_schematic_place_symbol(
            library="Device",
            symbol_name="R",
            x_mm=0.0,
            y_mm=0.0,
            kicad_factory=lambda: client,
        )


class _NotFoundOnceClient(FakeClient):
    """Fails the first PlaceSymbolFromLibrary with 'not found', then behaves normally."""

    def __init__(
        self,
        *,
        library_status: int,
        load_error: Exception | None = None,
        responses_by_cmd: dict[type, list[Message]] | None = None,
    ) -> None:
        super().__init__(responses_by_cmd=responses_by_cmd)
        self._failed = False
        self._library_status = library_status
        self._load_error = load_error

    def send(self, command, response_cls):  # type: ignore[no-untyped-def]  # noqa: ANN201
        from kicad_mcp._master_proto.mp.common.commands.library_commands_pb2 import (
            GetLibraryStatuses,
            LibraryStatusResponse,
            LoadAllLibraries,
        )

        if isinstance(command, PlaceSymbolFromLibrary) and not self._failed:
            self._failed = True
            self.sent.append((command, response_cls))
            raise ApiError("KiCad returned error: symbol 'Device:R' not found")
        if isinstance(command, LoadAllLibraries) and self._load_error is not None:
            self.sent.append((command, response_cls))
            raise self._load_error
        if isinstance(command, GetLibraryStatuses):
            self.sent.append((command, response_cls))
            response = LibraryStatusResponse()
            entry = response.libraries.add()
            entry.entry.nickname = "Device"
            entry.status = self._library_status
            return response
        return super().send(command, response_cls)


def _not_found_once_client(
    *, library_status: int, load_error: Exception | None = None
) -> _NotFoundOnceClient:
    return _NotFoundOnceClient(
        library_status=library_status,
        load_error=load_error,
        responses_by_cmd={
            GetVersion: [_version_response("10.99.0-6510-ged2e743e11")],
            GetOpenDocuments: [_docs_response(["a.kicad_sch"]), _docs_response(["a.kicad_sch"])],
            PlaceSymbolFromLibrary: [_place_response()],
        },
    )


def test_route_place_symbol_loads_libraries_and_retries_when_not_found() -> None:
    from kicad_mcp._master_proto.mp.common.commands.library_commands_pb2 import LoadAllLibraries
    from kicad_mcp._master_proto.mp.common.types.library_types_pb2 import LLS_LOADED

    client = _not_found_once_client(library_status=LLS_LOADED)
    result = route_schematic_place_symbol(
        library="Device", symbol_name="R", x_mm=0.0, y_mm=0.0, kicad_factory=lambda: client
    )
    assert "KIID-xyz" in result
    assert _sent(client, LoadAllLibraries)
    assert len(_sent(client, PlaceSymbolFromLibrary)) == 2


def test_route_place_symbol_reraises_when_library_errors() -> None:
    from kicad_mcp._master_proto.mp.common.types.library_types_pb2 import LLS_ERROR

    client = _not_found_once_client(library_status=LLS_ERROR)
    with pytest.raises(ApiError, match="not found"):
        route_schematic_place_symbol(
            library="Device", symbol_name="R", x_mm=0.0, y_mm=0.0, kicad_factory=lambda: client
        )
    assert len(_sent(client, PlaceSymbolFromLibrary)) == 1


def test_route_place_symbol_reraises_when_libraries_cannot_load() -> None:
    from kicad_mcp._master_proto.mp.common.types.library_types_pb2 import LLS_LOADED

    client = _not_found_once_client(
        library_status=LLS_LOADED,
        load_error=ApiError("LoadAllLibraries is not available in GUI mode"),
    )
    with pytest.raises(ApiError, match="not found"):
        route_schematic_place_symbol(
            library="Device", symbol_name="R", x_mm=0.0, y_mm=0.0, kicad_factory=lambda: client
        )
    assert len(_sent(client, PlaceSymbolFromLibrary)) == 1


def test_route_place_symbol_reraises_when_library_stays_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp._master_proto.mp.common.types.library_types_pb2 import LLS_INVALID

    monkeypatch.setattr(sch_create, "LIBRARY_LOAD_TIMEOUT_S", 0.3)
    client = _not_found_once_client(library_status=LLS_INVALID)
    with pytest.raises(ApiError, match="not found"):
        route_schematic_place_symbol(
            library="Device", symbol_name="R", x_mm=0.0, y_mm=0.0, kicad_factory=lambda: client
        )
    assert len(_sent(client, PlaceSymbolFromLibrary)) == 1


def test_route_place_symbol_reference_populates_when_set() -> None:
    client = _open_place_client()
    route_schematic_place_symbol(
        library="Device",
        symbol_name="R",
        x_mm=0.0,
        y_mm=0.0,
        reference="R42",
        kicad_factory=lambda: client,
    )
    (place,) = _sent(client, PlaceSymbolFromLibrary)
    assert place.reference == "R42"


def test_route_place_symbol_reference_blank_when_omitted() -> None:
    client = _open_place_client()
    route_schematic_place_symbol(
        library="Device",
        symbol_name="R",
        x_mm=0.0,
        y_mm=0.0,
        kicad_factory=lambda: client,
    )
    (place,) = _sent(client, PlaceSymbolFromLibrary)
    assert place.reference == ""


def test_route_place_symbol_unit_propagates_when_gt_one() -> None:
    client = _open_place_client()
    route_schematic_place_symbol(
        library="Device",
        symbol_name="R",
        x_mm=0.0,
        y_mm=0.0,
        unit=3,
        kicad_factory=lambda: client,
    )
    (place,) = _sent(client, PlaceSymbolFromLibrary)
    assert place.HasField("unit")
    assert place.unit.unit == 3


def test_route_place_symbol_unit_one_leaves_unit_unset() -> None:
    client = _open_place_client()
    route_schematic_place_symbol(
        library="Device",
        symbol_name="R",
        x_mm=0.0,
        y_mm=0.0,
        unit=1,
        kicad_factory=lambda: client,
    )
    (place,) = _sent(client, PlaceSymbolFromLibrary)
    assert not place.HasField("unit")


def test_route_place_symbol_position_converts_mm_to_nm() -> None:
    client = _open_place_client()
    route_schematic_place_symbol(
        library="Device",
        symbol_name="R",
        x_mm=12.7,
        y_mm=-25.4,
        kicad_factory=lambda: client,
    )
    (place,) = _sent(client, PlaceSymbolFromLibrary)
    assert place.position.x_nm == 12_700_000
    assert place.position.y_nm == -25_400_000
    assert place.lib_id.library_nickname == "Device"
    assert place.lib_id.entry_name == "R"
    assert place.header.document.type == DocumentType.DOCTYPE_SCHEMATIC


# ---------------------------------------------------------------------------
# route_schematic_save
# ---------------------------------------------------------------------------


def test_route_save_happy_path_sends_save_document() -> None:
    client = FakeClient(
        responses_by_cmd={
            GetVersion: [_version_response("10.99.0-1059-g0895df3e3c")],
            GetOpenDocuments: [
                _docs_response(["a.kicad_sch"]),  # gate probe
                _docs_response(["a.kicad_sch"]),  # routing helper's own
            ],
        }
    )

    result = route_schematic_save(kicad_factory=lambda: client)

    assert isinstance(result, str)
    assert "Saved schematic" in result
    sent_kinds = [type(c) for c, _ in client.sent]
    assert GetOpenDocuments in sent_kinds
    assert SaveDocument in sent_kinds


def test_route_save_raises_when_gate_closed() -> None:
    factory = _build_factory(has_fix=False, has_open_doc=True)
    with pytest.raises(SchematicIPCRequiredError):
        route_schematic_save(kicad_factory=factory)


def test_route_save_raises_when_no_schematic_open() -> None:
    factory = _build_factory(has_fix=True, has_open_doc=False)
    with pytest.raises(SchematicIPCRequiredError) as excinfo:
        route_schematic_save(kicad_factory=factory)
    assert "schematic" in excinfo.value.reason.lower()


# ---------------------------------------------------------------------------
# route_schematic_clear_all
# ---------------------------------------------------------------------------


def _items_response_with(items: list[Any], *, ok: bool = True) -> GetItemsResponse:
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import ItemRequestStatus

    response = GetItemsResponse()
    response.status = ItemRequestStatus.IRS_OK if ok else ItemRequestStatus.IRS_DOCUMENT_NOT_FOUND
    for item in items:
        any_item = MasterAny()
        any_item.Pack(item)
        response.items.append(any_item)
    return response


def test_route_clear_all_raises_when_gate_closed() -> None:
    factory = _build_factory(has_fix=False, has_open_doc=True)
    with pytest.raises(SchematicIPCRequiredError):
        route_schematic_clear_all(kicad_factory=factory)


def test_route_clear_all_empty_schematic_returns_zero_counts() -> None:
    """No items -> all per-type counters at 0, no DeleteItems dispatched."""

    client = FakeClient(
        responses_by_cmd={
            GetVersion: [_version_response("10.99.0-1059-g0895df3e3c")],
            GetOpenDocuments: [
                _docs_response(["a.kicad_sch"]),  # gate probe
                _docs_response(["a.kicad_sch"]),  # routing helper
            ],
            GetItems: [_items_response_with([])],
        }
    )

    counts = route_schematic_clear_all(kicad_factory=lambda: client)

    assert isinstance(counts, dict)
    assert counts["_total"] == 0
    # No items -> DeleteItems must NOT be sent.
    sent_kinds = [type(c) for c, _ in client.sent]
    assert DeleteItems not in sent_kinds


def test_route_clear_all_counts_per_type_and_dispatches_delete() -> None:
    """Mixed items: one of each tracked type, with KIIDs, get counted + deleted."""

    # Build a per-type set of items with distinct, populated KIIDs.
    sym = SchematicSymbolInstance()
    sym.id.value = "kiid-sym"
    wire = SchematicLine()
    wire.id.value = "kiid-wire"
    glabel = GlobalLabel()
    glabel.id.value = "kiid-glabel"
    junction = Junction()
    junction.id.value = "kiid-junction"
    text = SchematicText()
    text.id.value = "kiid-text"

    client = FakeClient(
        responses_by_cmd={
            GetVersion: [_version_response("10.99.0-1059-g0895df3e3c")],
            GetOpenDocuments: [
                _docs_response(["a.kicad_sch"]),
                _docs_response(["a.kicad_sch"]),
            ],
            GetItems: [_items_response_with([sym, wire, glabel, junction, text])],
        }
    )

    counts = route_schematic_clear_all(kicad_factory=lambda: client)

    assert counts["symbols"] == 1
    assert counts["wires_buses"] == 1
    assert counts["global_labels"] == 1
    assert counts["junctions"] == 1
    assert counts["texts"] == 1
    assert counts["_total"] == 5

    # And a DeleteItems was actually dispatched with five KIIDs.
    delete_cmd = next(c for c, _ in client.sent if isinstance(c, DeleteItems))
    assert len(delete_cmd.item_ids) == 5


# ---------------------------------------------------------------------------
# route_schematic_delete_by_reference
# ---------------------------------------------------------------------------


def _deletion_response(confirmed: list[str]) -> Any:  # noqa: ANN401
    """A DeleteItemsResponse confirming ``confirmed``, as KiCad answers."""
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        DeleteItemsResponse,
        ItemDeletionStatus,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import ItemRequestStatus

    response = DeleteItemsResponse()
    response.status = ItemRequestStatus.IRS_OK
    for kiid in confirmed:
        result = response.deleted_items.add()
        result.id.value = kiid
        result.status = ItemDeletionStatus.IDS_OK
    return response


def _symbol_instance(reference: str, kiid: str) -> SchematicSymbolInstance:
    inst = SchematicSymbolInstance()
    inst.id.value = kiid
    inst.reference_field.text.text = reference
    return inst


def test_route_delete_by_reference_raises_when_gate_closed() -> None:
    factory = _build_factory(has_fix=False, has_open_doc=True)
    with pytest.raises(SchematicIPCRequiredError):
        route_schematic_delete_by_reference("R1", kicad_factory=factory)


def test_route_delete_by_reference_happy_path_deletes_matching_symbol() -> None:
    target = _symbol_instance("R1", "kiid-r1")
    other = _symbol_instance("R2", "kiid-r2")

    client = FakeClient(
        responses_by_cmd={
            GetVersion: [_version_response("10.99.0-1059-g0895df3e3c")],
            GetOpenDocuments: [
                _docs_response(["a.kicad_sch"]),
                _docs_response(["a.kicad_sch"]),
            ],
            GetItems: [_items_response_with([target, other])],
            DeleteItems: [_deletion_response(["kiid-r1"])],
        }
    )

    result = route_schematic_delete_by_reference("R1", kicad_factory=lambda: client)

    assert result == {"deleted": ["R1"], "refused": [], "unconfirmed": [], "request": "IRS_OK"}
    delete_cmd = next(c for c, _ in client.sent if isinstance(c, DeleteItems))
    kiids_deleted = [k.value for k in delete_cmd.item_ids]
    assert kiids_deleted == ["kiid-r1"]


def test_route_delete_by_reference_no_match_returns_zero() -> None:
    """No symbol matches -> (0, 0) and DeleteItems is NOT sent."""

    other = _symbol_instance("R2", "kiid-r2")
    client = FakeClient(
        responses_by_cmd={
            GetVersion: [_version_response("10.99.0-1059-g0895df3e3c")],
            GetOpenDocuments: [
                _docs_response(["a.kicad_sch"]),
                _docs_response(["a.kicad_sch"]),
            ],
            GetItems: [_items_response_with([other])],
        }
    )

    result = route_schematic_delete_by_reference("R1", kicad_factory=lambda: client)

    assert result == {"deleted": [], "refused": [], "unconfirmed": [], "request": ""}
    sent_kinds = [type(c) for c, _ in client.sent]
    assert DeleteItems not in sent_kinds


# ---------------------------------------------------------------------------
# build_text_proto / build_textbox_proto / build_junction_proto
# ---------------------------------------------------------------------------


def test_build_text_proto_single_line_does_not_set_multiline() -> None:
    proto = build_text_proto(10.0, 20.0, "hello")
    assert isinstance(proto, SchematicText)
    assert proto.text.text == "hello"
    assert proto.text.position.x_nm == 10_000_000
    assert proto.text.position.y_nm == 20_000_000
    assert proto.text.attributes.multiline is False


def test_build_text_proto_multi_line_sets_multiline_and_spacing() -> None:
    proto = build_text_proto(0.0, 0.0, "line1\nline2")
    assert isinstance(proto, SchematicText)
    assert proto.text.attributes.multiline is True
    assert proto.text.attributes.line_spacing == pytest.approx(1.0)


@pytest.mark.parametrize(
    "x1,y1,x2,y2,expected_tl,expected_br",
    [
        # Already-normalized corners pass through.
        (0.0, 0.0, 10.0, 5.0, (0, 0), (10_000_000, 5_000_000)),
        # x reversed.
        (10.0, 0.0, 0.0, 5.0, (0, 0), (10_000_000, 5_000_000)),
        # y reversed.
        (0.0, 5.0, 10.0, 0.0, (0, 0), (10_000_000, 5_000_000)),
        # Both reversed.
        (10.0, 5.0, 0.0, 0.0, (0, 0), (10_000_000, 5_000_000)),
    ],
)
def test_build_textbox_proto_normalises_corners(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    expected_tl: tuple[int, int],
    expected_br: tuple[int, int],
) -> None:
    proto = build_textbox_proto(x1, y1, x2, y2, "note")
    assert isinstance(proto, SchematicTextBox)
    assert proto.textbox.top_left.x_nm == expected_tl[0]
    assert proto.textbox.top_left.y_nm == expected_tl[1]
    assert proto.textbox.bottom_right.x_nm == expected_br[0]
    assert proto.textbox.bottom_right.y_nm == expected_br[1]


def test_build_textbox_proto_marks_multiline() -> None:
    """The textbox builder unconditionally enables multiline + spacing."""

    proto = build_textbox_proto(0.0, 0.0, 10.0, 5.0, "first\nsecond")
    assert proto.textbox.attributes.multiline is True
    assert proto.textbox.attributes.line_spacing == pytest.approx(1.0)
    assert proto.textbox.text == "first\nsecond"


def test_build_junction_proto_sets_position_in_nm() -> None:
    proto = build_junction_proto(2.54, -5.08)
    assert isinstance(proto, Junction)
    assert proto.position.x_nm == 2_540_000
    assert proto.position.y_nm == -5_080_000


# ---------------------------------------------------------------------------
# route_schematic_set_field_position
# ---------------------------------------------------------------------------


def _update_ok(results: int = 1, request_ok: bool = True) -> UpdateItemsResponse:
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import ItemRequestStatus

    response = UpdateItemsResponse()
    response.status = (
        ItemRequestStatus.IRS_OK if request_ok else ItemRequestStatus.IRS_DOCUMENT_NOT_FOUND
    )
    for _ in range(results):
        response.updated_items.add().status.code = ItemStatusCode.ISC_OK
    return response


def _field_client(
    *instances: SchematicSymbolInstance, update: UpdateItemsResponse | None = None
) -> FakeClient:
    return FakeClient(
        responses_by_cmd={
            GetVersion: [_version_response("10.99.0-1059-g0895df3e3c")],
            GetOpenDocuments: [
                _docs_response(["a.kicad_sch"]),
                _docs_response(["a.kicad_sch"]),
            ],
            GetItems: [_items_response_with(list(instances))],
            UpdateItems: [update if update is not None else _update_ok()],
        }
    )


def _placed(reference: str, kiid: str, x_mm: float, y_mm: float) -> SchematicSymbolInstance:
    inst = _symbol_instance(reference, kiid)
    inst.position.x_nm = int(x_mm * 1_000_000)
    inst.position.y_nm = int(y_mm * 1_000_000)
    inst.fields_autoplaced = True
    inst.value_field.name = "Value"
    inst.value_field.text.text = "10k"
    inst.value_field.visible = True
    inst.value_field.text.position.x_nm = int((x_mm + 2.54) * 1_000_000)
    inst.value_field.text.position.y_nm = int(y_mm * 1_000_000)
    user = inst.user_fields.add()
    user.name = "LCSC"
    user.text.text = "C25804"
    inst.definition.id.entry_name = "R"
    return inst


def _sent_update(client: FakeClient) -> SchematicSymbolInstance:
    update = next(c for c, _ in client.sent if isinstance(c, UpdateItems))
    assert len(update.items) == 1
    sent = SchematicSymbolInstance()
    assert update.items[0].Unpack(sent)
    return sent


def test_route_set_field_position_absolute_moves_only_that_field() -> None:
    client = _field_client(_placed("R71", "kiid-r71", 100.0, 50.0), _placed("R2", "k2", 0, 0))

    result = route_schematic_set_field_position(
        "R71", "Value", x_mm=105.0, y_mm=47.5, kicad_factory=lambda: client
    )

    sent = _sent_update(client)
    assert sent.id.value == "kiid-r71"
    assert sent.value_field.text.position.x_nm == 105_000_000
    assert sent.value_field.text.position.y_nm == 47_500_000
    assert sent.value_field.text.text == "10k"
    assert sent.reference_field.text.text == "R71"
    assert not sent.fields_autoplaced
    assert not sent.HasField("definition")
    assert [f.name for f in sent.user_fields] == ["LCSC"]
    assert result["x_mm"] == pytest.approx(105.0)
    assert result["y_mm"] == pytest.approx(47.5)


def test_route_set_field_position_relative_offsets_from_symbol_origin() -> None:
    client = _field_client(_placed("R71", "kiid-r71", 100.0, 50.0))

    route_schematic_set_field_position(
        "R71", "reference", x_mm=0.0, y_mm=-3.81, relative=True, kicad_factory=lambda: client
    )

    sent = _sent_update(client)
    assert sent.reference_field.text.position.x_nm == 100_000_000
    assert sent.reference_field.text.position.y_nm == 46_190_000


def test_route_set_field_position_angle_justify_hidden_on_user_field() -> None:
    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import (
        HorizontalAlignment,
        VerticalAlignment,
    )

    client = _field_client(_placed("R71", "kiid-r71", 100.0, 50.0))

    route_schematic_set_field_position(
        "R71", "lcsc", angle=90, justify="left bottom", hidden=True, kicad_factory=lambda: client
    )

    sent = _sent_update(client)
    field = next(f for f in sent.user_fields if f.name == "LCSC")
    assert field.text.attributes.angle.value_degrees == 90
    assert field.text.attributes.horizontal_alignment == HorizontalAlignment.HA_LEFT
    assert field.text.attributes.vertical_alignment == VerticalAlignment.VA_BOTTOM
    assert field.visible is False


def test_route_set_field_position_unknown_reference_raises_value_error() -> None:
    client = _field_client(_placed("R2", "k2", 0, 0))
    with pytest.raises(ValueError, match="R71"):
        route_schematic_set_field_position(
            "R71", "Value", x_mm=1, y_mm=1, kicad_factory=lambda: client
        )
    assert not any(isinstance(c, UpdateItems) for c, _ in client.sent)


def test_route_set_field_position_unknown_field_lists_fields() -> None:
    client = _field_client(_placed("R71", "kiid-r71", 100.0, 50.0))
    with pytest.raises(ValueError, match="LCSC"):
        route_schematic_set_field_position(
            "R71", "MPN", x_mm=1, y_mm=1, kicad_factory=lambda: client
        )


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"x_mm": 1.0}, {"angle": 45}, {"justify": "middle"}, {"justify": "left right"}],
)
def test_route_set_field_position_rejects_bad_arguments(kwargs: dict[str, Any]) -> None:
    client = _field_client(_placed("R71", "kiid-r71", 100.0, 50.0))
    with pytest.raises(ValueError):
        route_schematic_set_field_position("R71", "Value", kicad_factory=lambda: client, **kwargs)
    assert not any(isinstance(c, UpdateItems) for c, _ in client.sent)


def test_route_set_field_position_raises_when_gate_closed() -> None:
    factory = _build_factory(has_fix=False, has_open_doc=True)
    with pytest.raises(SchematicIPCRequiredError):
        route_schematic_set_field_position("R71", "Value", x_mm=1, y_mm=1, kicad_factory=factory)


def _unit(inst: SchematicSymbolInstance, unit: int, kiid: str) -> SchematicSymbolInstance:
    copy = SchematicSymbolInstance()
    copy.CopyFrom(inst)
    copy.id.value = kiid
    copy.unit.unit = unit
    return copy


def test_route_set_field_position_refuses_reference_shared_by_units() -> None:
    base = _placed("U1", "u1a", 10.0, 10.0)
    client = _field_client(_unit(base, 1, "u1a"), _unit(base, 2, "u1b"))
    with pytest.raises(ValueError, match="units 1, 2"):
        route_schematic_set_field_position("U1", "Value", hidden=True, kicad_factory=lambda: client)
    assert not any(isinstance(c, UpdateItems) for c, _ in client.sent)


def test_route_set_field_position_unit_picks_one_of_shared_reference() -> None:
    base = _placed("U1", "u1a", 10.0, 10.0)
    client = _field_client(_unit(base, 1, "u1a"), _unit(base, 2, "u1b"))
    result = route_schematic_set_field_position(
        "U1", "Value", hidden=True, unit=2, kicad_factory=lambda: client
    )
    assert _sent_update(client).id.value == "u1b"
    assert result["unit"] == 2


@pytest.mark.parametrize(
    "update",
    [
        pytest.param(lambda: _update_ok(results=0), id="no-item-result"),
        pytest.param(lambda: _update_ok(request_ok=False), id="request-not-ok"),
    ],
)
def test_route_set_field_position_fails_unless_kicad_confirms(update: Any) -> None:
    client = _field_client(_placed("R71", "kiid-r71", 100.0, 50.0), update=update())
    with pytest.raises(ApiError, match="did not apply"):
        route_schematic_set_field_position(
            "R71", "Value", hidden=True, kicad_factory=lambda: client
        )


def test_route_set_field_position_reports_item_rejection() -> None:
    rejected = _update_ok()
    rejected.updated_items[0].status.code = ItemStatusCode.ISC_INVALID_DATA
    rejected.updated_items[0].status.error_message = "bad field"
    client = _field_client(_placed("R71", "kiid-r71", 100.0, 50.0), update=rejected)
    with pytest.raises(ApiError, match="bad field"):
        route_schematic_set_field_position(
            "R71", "Value", hidden=True, kicad_factory=lambda: client
        )


def _delete_client(symbols: list[Any], response: Any, *, listing_ok: bool = True) -> Any:  # noqa: ANN401
    return FakeClient(
        responses_by_cmd={
            GetVersion: [_version_response("10.99.0-1059-g0895df3e3c")],
            GetOpenDocuments: [
                _docs_response(["a.kicad_sch"]),
                _docs_response(["a.kicad_sch"]),
            ],
            GetItems: [_items_response_with(symbols, ok=listing_ok)],
            DeleteItems: [response],
        }
    )


def test_route_delete_by_reference_stops_when_the_listing_failed() -> None:
    """A failed listing is a target error, so the tool cannot fall back to the file."""
    from kicad_mcp.ipc.runtime_gate import SchematicTargetError

    client = _delete_client(
        [_symbol_instance("R1", "k1")], _deletion_response([]), listing_ok=False
    )
    with pytest.raises(SchematicTargetError):
        route_schematic_delete_by_reference("R1", kicad_factory=lambda: client)


def test_route_delete_by_reference_reports_each_unit_by_id() -> None:
    """Codex: U1 A deleted and U1 B unanswered must not read as a clean delete. KiCad's
    answers are matched to the ids asked for, so a stray or repeated id counts for none."""
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        ItemDeletionStatus,
    )

    unit_a, unit_b, unit_c = (_symbol_instance("U1", k) for k in ("ka", "kb", "kc"))
    unit_a.unit.unit, unit_b.unit.unit, unit_c.unit.unit = 1, 2, 3
    response = _deletion_response(["ka", "ka", "stray"])
    refused = response.deleted_items.add()
    refused.id.value = "kc"
    refused.status = ItemDeletionStatus.IDS_IMMUTABLE
    client = _delete_client([unit_a, unit_b, unit_c], response)

    result = route_schematic_delete_by_reference("U1", kicad_factory=lambda: client)

    assert result == {
        "deleted": ["U1 unit 1"],
        "refused": ["U1 unit 3: IDS_IMMUTABLE"],
        "unconfirmed": ["U1 unit 2"],
        "request": "IRS_OK",
    }
