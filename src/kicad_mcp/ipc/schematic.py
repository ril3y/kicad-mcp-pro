# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportMissingImports=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportOptionalMemberAccess=false
"""IPC client for eeschema schematic editing — master-proto edition.

Talks to eeschema via the IPC `CreateItems` / `UpdateItems` / `SaveDocument`
flow using the *master KiCad* proto field layouts. Vendored stubs live in
:mod:`kicad_mcp._master_proto` (regenerated from
KiCad master's `api/proto/` by `scripts/regen_master_proto.py`).

Why we don't reuse :mod:`kipy`
-----------------------------

kipy releases ship older schematic proto stubs whose field shape doesn't
match KiCad master's wire format:

* kipy: ``GlobalLabel.text -> schematic_types.Text -> base_types.Text``
  (three-deep nesting; the inner ``text`` string field is at
  ``label.text.text.text``).
* master: ``GlobalLabel.text -> base_types.Text`` directly (two-deep;
  the text string field is at ``label.text.text``).

When kipy's proto descriptors are loaded into the global protobuf
descriptor pool, our master-aligned stubs can't co-exist (duplicate
file name registration). So this module talks to KiCad via its own
nanomsg transport (:class:`_master_client.MasterKiCadClient`) and
imports only the master stubs. No ``import kipy`` anywhere in this
file or its transitive callers.

Compatibility
-------------

This works against KiCad master (or any release containing
``3dca4e0e38`` "API: implement schematic item creation" + the April
2026 schematic serialization follow-ups). Stable releases 10.0.x
through 10.0.3 either crash on input or return empty items. The
:mod:`kicad_mcp.ipc.runtime_gate` gates calls to this module so
the MCP tools never invoke it against a non-master eeschema.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
    BeginCommit,
    BeginCommitResponse,
    CommitAction,
    CreateItems,
    CreateItemsResponse,
    EndCommit,
    EndCommitResponse,
    GetOpenDocuments,
    GetOpenDocumentsResponse,
    ItemCreationResult,
    ItemStatusCode,
    ItemUpdateResult,
    UpdateItems,
    UpdateItemsResponse,
)
from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import (
    KIID,
    DocumentSpecifier,
    DocumentType,
    ItemRequestStatus,
)
from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
    GlobalLabel,
    HierarchicalLabel,
    Junction,
    LocalLabel,
    NoConnectMarker,
    SchematicLine,
    SchematicLineType,
)
from kicad_mcp.ipc._master_client import ApiError, MasterKiCadClient

if TYPE_CHECKING:
    from google.protobuf.message import Message  # type: ignore[import-untyped]


# Default text size for new labels — 1.27mm × 1.27mm, matches KiCad's
# GUI default for new labels. Without explicit attributes, eeschema
# renders zero-size text (invisible).
DEFAULT_LABEL_TEXT_SIZE_NM = 1_270_000


def mm_to_nm(value_mm: float) -> int:
    return int(round(value_mm * 1_000_000))


class SchematicCreateIncompleteError(ApiError):
    """KiCad did not confirm every item of a CreateItems request.

    KiCad commits the items it accepted even when it refuses others, so some of the
    batch may be on the sheet. ``created_ids`` holds the KIIDs KiCad confirmed (an
    empty string where it confirmed an item but its id could not be read),
    ``failures`` one line per refused item, and ``requested`` the batch size.
    """

    def __init__(
        self, message: str, *, created_ids: list[str], failures: list[str], requested: int
    ) -> None:
        super().__init__(message)
        self.created_ids = created_ids
        self.failures = failures
        self.requested = requested

    @property
    def unanswered(self) -> int:
        """Items KiCad gave no result for: they may or may not have been created."""
        return max(0, self.requested - len(self.created_ids) - len(self.failures))


def _created_id(result: ItemCreationResult, sent: Message) -> str:
    """The KIID of a created item, read back as the type that was sent ("" if not)."""
    echo = type(sent)()
    try:
        if result.item.Unpack(echo):
            return str(echo.id.value)
    except Exception:  # noqa: BLE001 - an unreadable echo is reported as an unknown id
        return ""
    return ""


def _require_item_status(
    response: CreateItemsResponse | UpdateItemsResponse,
) -> None:
    """Raise :class:`ApiError` if any per-item status is not OK.

    The transport already raises on ApiStatusCode failures, but per-
    item :class:`ItemStatus` payloads inside the response can still
    indicate trouble (invalid type, wrong container, etc.).
    """
    for result in _iter_results(response):
        if result.status.code != ItemStatusCode.ISC_OK:
            raise ApiError(
                f"KiCad rejected schematic item: {result.status.error_message}",
                status_code=int(result.status.code),
                raw_message=result.status.error_message,
            )


def _iter_results(
    response: CreateItemsResponse | UpdateItemsResponse,
) -> list[ItemCreationResult] | list[ItemUpdateResult]:
    # CreateItems and UpdateItems use slightly different field names
    # for the per-item result list. Accept either.
    if isinstance(response, CreateItemsResponse):
        return list(response.created_items)
    return list(response.updated_items)


class Commit:
    """Lightweight Commit handle.

    Mirrors :class:`kipy.common_types.Commit` so callers can treat
    schematic commits the same way they treat board commits.
    """

    __slots__ = ("id",)

    def __init__(self, kiid: KIID) -> None:
        self.id = kiid


class Schematic:
    """Open schematic document accessible via IPC.

    Mirrors the public surface of :class:`kipy.board.Board` for
    schematic items. Uses master proto stubs and a self-contained
    nanomsg transport — no kipy dependency.
    """

    def __init__(
        self,
        document: DocumentSpecifier,
        *,
        client: MasterKiCadClient | None = None,
    ) -> None:
        self._client = client or MasterKiCadClient()
        self._doc = document

    @property
    def client(self) -> MasterKiCadClient:
        return self._client

    @property
    def document(self) -> DocumentSpecifier:
        return self._doc

    @property
    def name(self) -> str:
        return self._doc.board_filename

    # ----- save / commit lifecycle -----

    def save(self) -> None:
        """Save not supported via IPC against master.

        Master's editor_commands.proto removed the explicit
        ``SaveDocument`` message (line 53 is commented). The user must
        Ctrl-S in eeschema, OR we rely on the user's persistence flow.
        Provided as a no-op stub for API compatibility with the
        previous kipy-backed wrapper; callers should check
        ``schematic.save_supported`` before invoking.
        """
        raise NotImplementedError(
            "SaveDocument is not part of master KiCad's IPC. Save manually in eeschema (Ctrl-S)."
        )

    save_supported: bool = False

    def begin_commit(self) -> Commit:
        command = BeginCommit()
        response = self._client.send(command, BeginCommitResponse)
        return Commit(response.id)

    def push_commit(self, commit: Commit, message: str = "") -> None:
        command = EndCommit()
        command.id.CopyFrom(commit.id)
        command.action = CommitAction.CMA_COMMIT
        command.message = message
        self._client.send(command, EndCommitResponse)

    def drop_commit(self, commit: Commit) -> None:
        command = EndCommit()
        command.id.CopyFrom(commit.id)
        command.action = CommitAction.CMA_DROP
        self._client.send(command, EndCommitResponse)

    # ----- generic mutation -----

    def create_items(self, items: list[Message]) -> list[ItemCreationResult]:
        from kicad_mcp.ipc._master_client import MasterAny as Any  # noqa

        command = CreateItems()
        command.header.document.CopyFrom(self._doc)
        for item in items:
            any_item = Any()
            any_item.Pack(item)
            command.items.append(any_item)
        response = self._client.send(command, CreateItemsResponse)
        results = list(response.created_items)
        created_ids: list[str] = []
        failures: list[str] = []
        for index, result in enumerate(results):
            if result.status.code == ItemStatusCode.ISC_OK:
                created_ids.append(_created_id(result, items[index]) if index < len(items) else "")
            else:
                kind = type(items[index]).__name__ if index < len(items) else "?"
                code = ItemStatusCode.Name(result.status.code)
                failures.append(
                    f"item {index + 1} ({kind}): {code} {result.status.error_message}".strip()
                )
        if response.status != ItemRequestStatus.IRS_OK or len(results) != len(items) or failures:
            detail = "; ".join(failures) if failures else "no reason given"
            raise SchematicCreateIncompleteError(
                f"KiCad confirmed {len(created_ids)} of {len(items)} schematic item(s) "
                f"(request status {ItemRequestStatus.Name(response.status)}, "
                f"{len(results)} result(s)): {detail}",
                created_ids=created_ids,
                failures=failures,
                requested=len(items),
            )
        return results

    def update_items(self, items: list[Message]) -> list[ItemUpdateResult]:
        from kicad_mcp.ipc._master_client import MasterAny as Any  # noqa

        command = UpdateItems()
        command.header.document.CopyFrom(self._doc)
        for item in items:
            any_item = Any()
            any_item.Pack(item)
            command.items.append(any_item)
        response = self._client.send(command, UpdateItemsResponse)
        _require_item_status(response)
        return list(response.updated_items)

    # ----- helpers -----

    def _create_single(self, item: Message) -> KIID:
        results = self.create_items([item])
        if not results:
            raise ApiError("KiCad returned no created item")
        from kicad_mcp.ipc._master_client import MasterAny as Any  # noqa

        # Unpack the response into the same proto type so we can read
        # the assigned KIID back.
        target_cls = type(item)
        unpacked = target_cls()
        any_msg = cast(Any, results[0].item)
        if not any_msg.Unpack(unpacked):
            raise ApiError("Could not unpack item from CreateItems response")
        return unpacked.id  # type: ignore[no-any-return]

    def _populate_label_text(
        self,
        label: GlobalLabel | LocalLabel | HierarchicalLabel,
        x_mm: float,
        y_mm: float,
        text: str,
    ) -> None:
        """Set position + inner text string + sane text attributes.

        Master's proto layout: ``label.text`` is directly a
        ``base_types.Text`` proto (not wrapped). The string lives at
        ``label.text.text``. Without explicit ``attributes.size``
        eeschema renders zero-height text (invisible).
        """
        x_nm = mm_to_nm(x_mm)
        y_nm = mm_to_nm(y_mm)
        label.position.x_nm = x_nm
        label.position.y_nm = y_nm
        label.text.text = text
        label.text.position.x_nm = x_nm
        label.text.position.y_nm = y_nm
        label.text.attributes.size.x_nm = DEFAULT_LABEL_TEXT_SIZE_NM
        label.text.attributes.size.y_nm = DEFAULT_LABEL_TEXT_SIZE_NM

    # ----- typed convenience wrappers -----

    def add_global_label(self, x_mm: float, y_mm: float, text: str) -> KIID:
        label = GlobalLabel()
        self._populate_label_text(label, x_mm, y_mm, text)
        return self._create_single(label)

    def add_local_label(self, x_mm: float, y_mm: float, text: str) -> KIID:
        label = LocalLabel()
        self._populate_label_text(label, x_mm, y_mm, text)
        return self._create_single(label)

    def add_hierarchical_label(self, x_mm: float, y_mm: float, text: str) -> KIID:
        label = HierarchicalLabel()
        self._populate_label_text(label, x_mm, y_mm, text)
        return self._create_single(label)

    def add_wire(
        self,
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
    ) -> KIID:
        line = SchematicLine()
        line.start.x_nm = mm_to_nm(x1_mm)
        line.start.y_nm = mm_to_nm(y1_mm)
        line.end.x_nm = mm_to_nm(x2_mm)
        line.end.y_nm = mm_to_nm(y2_mm)
        line.type = SchematicLineType.SLT_WIRE
        return self._create_single(line)

    def add_junction(self, x_mm: float, y_mm: float) -> KIID:
        junction = Junction()
        junction.position.x_nm = mm_to_nm(x_mm)
        junction.position.y_nm = mm_to_nm(y_mm)
        return self._create_single(junction)

    def add_no_connect(self, x_mm: float, y_mm: float) -> KIID:
        nc = NoConnectMarker()
        nc.position.x_nm = mm_to_nm(x_mm)
        nc.position.y_nm = mm_to_nm(y_mm)
        return self._create_single(nc)


def open_schematic(*, client: MasterKiCadClient | None = None) -> Schematic:
    """Return a :class:`Schematic` for the first open eeschema document.

    Raises :class:`ApiError` if no schematic is open.
    """
    c = client or MasterKiCadClient()
    cmd = GetOpenDocuments()
    cmd.type = DocumentType.DOCTYPE_SCHEMATIC
    response = c.send(cmd, GetOpenDocumentsResponse)
    docs = list(response.documents)
    if not docs:
        raise ApiError("No schematic document open in eeschema")
    from .project_match import other_project_open

    refusal = other_project_open(docs[0], editor="schematic editor")
    if refusal:
        raise ApiError(refusal)
    return Schematic(docs[0], client=c)
