# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportMissingImports=false
# pyright: reportAttributeAccessIssue=false
"""Schematic routes that change or remove items over IPC: save, delete, field position, clear."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    pass
from . import sch_gate
from .sch_gate import SchematicIPCRequiredError, _KiCadFactory, _target_document, get_active_sheet

logger = structlog.get_logger(__name__)


def route_schematic_save(
    *,
    kicad_factory: _KiCadFactory | None = None,
) -> str:
    """Persist the live schematic session to disk via IPC ``SaveDocument``.

    Returns a one-line success message. Raises
    :class:`SchematicIPCRequiredError` if the gate is closed.
    """

    ok, reason = sch_gate.check_ipc_gate(kicad_factory=kicad_factory)
    if not ok:
        raise SchematicIPCRequiredError(reason)

    if kicad_factory is None:
        from ._master_client import MasterKiCadClient

        def _factory() -> MasterKiCadClient:
            return MasterKiCadClient()

        kicad_factory = _factory

    from google.protobuf.empty_pb2 import Empty  # type: ignore[import-untyped]

    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        GetOpenDocuments,
        GetOpenDocumentsResponse,
    )
    from kicad_mcp._master_proto.mp.common.commands.project_commands_pb2 import (
        SaveDocument,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import DocumentType

    client = kicad_factory()
    docs_req = GetOpenDocuments()
    docs_req.type = DocumentType.DOCTYPE_SCHEMATIC
    docs = list(client.send(docs_req, GetOpenDocumentsResponse).documents)
    if not docs:
        raise SchematicIPCRequiredError(
            "No schematic document is open in eeschema. Cannot dispatch SaveDocument."
        )
    doc = _target_document(client, docs)

    save = SaveDocument()
    save.document.CopyFrom(doc)
    client.send(save, Empty)
    logger.info("schematic_ipc_save_succeeded", project=doc.project.name)
    return f"Saved schematic '{doc.project.name}' to disk via IPC."


def route_schematic_delete_by_reference(
    reference: str,
    *,
    kicad_factory: _KiCadFactory | None = None,
) -> dict[str, Any]:
    """Delete every symbol on the active sheet whose reference is ``reference``.

    Returns the units KiCad confirmed (``deleted``), refused (``refused``, with the
    reason) and did not answer for (``unconfirmed``), as reference/unit labels, plus
    KiCad's request status (``request``). All lists empty means the reference is not
    on the active sheet and nothing was sent. Attached wires are left alone.

    Raises :class:`SchematicIPCRequiredError` if KiCad cannot be reached and
    :class:`SchematicTargetError` if the sheet or KiCad's listing cannot be trusted.
    """

    ok, reason = sch_gate.check_ipc_gate(kicad_factory=kicad_factory)
    if not ok:
        raise SchematicIPCRequiredError(reason)

    if kicad_factory is None:
        from ._master_client import MasterKiCadClient

        def _factory() -> MasterKiCadClient:
            return MasterKiCadClient()

        kicad_factory = _factory

    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        DeleteItems,
        DeleteItemsResponse,
        GetItems,
        GetItemsResponse,
        GetOpenDocuments,
        GetOpenDocumentsResponse,
        ItemDeletionStatus,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import (
        DocumentType,
        ItemRequestStatus,
    )
    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import KOT_SCH_SYMBOL
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        SchematicSymbolInstance,
    )

    from .sch_gate import SchematicTargetError

    client = kicad_factory()

    docs_req = GetOpenDocuments()
    docs_req.type = DocumentType.DOCTYPE_SCHEMATIC
    docs = list(client.send(docs_req, GetOpenDocumentsResponse).documents)
    if not docs:
        raise SchematicIPCRequiredError(
            "No schematic document is open in eeschema. Cannot dispatch DeleteItems."
        )
    doc = _target_document(client, docs)

    get = GetItems()
    get.header.document.CopyFrom(doc)
    get.types.append(KOT_SCH_SYMBOL)
    listing = client.send(get, GetItemsResponse)
    if listing.status != ItemRequestStatus.IRS_OK:
        raise SchematicTargetError(
            f"KiCad did not list the sheet's symbols ({ItemRequestStatus.Name(listing.status)}"
            "), so nothing was deleted."
        )
    items = list(listing.items)

    matches: list[Any] = []
    for any_item in items:
        inst = SchematicSymbolInstance()
        if any_item.Unpack(inst) and inst.reference_field.text.text == reference and inst.id.value:
            matches.append(inst)
    result: dict[str, Any] = {"deleted": [], "refused": [], "unconfirmed": [], "request": ""}
    if not matches:
        return result

    def label(symbol: Any) -> str:  # noqa: ANN401
        return reference if len(matches) == 1 else f"{reference} unit {symbol.unit.unit or 1}"

    delete = DeleteItems()
    delete.header.document.CopyFrom(doc)
    for symbol in matches:
        delete.item_ids.add().value = symbol.id.value
    response = client.send(delete, DeleteItemsResponse)
    result["request"] = ItemRequestStatus.Name(response.status)
    # KiCad may reorder the answers; match them to the ids asked for.
    status = {r.id.value: r.status for r in response.deleted_items}
    for symbol in matches:
        answer = status.get(symbol.id.value)
        if answer is None:
            result["unconfirmed"].append(label(symbol))
        elif answer == ItemDeletionStatus.IDS_OK:
            result["deleted"].append(label(symbol))
        else:
            result["refused"].append(f"{label(symbol)}: {ItemDeletionStatus.Name(answer)}")
    logger.info(
        "schematic_ipc_delete_by_reference",
        reference=reference,
        request=result["request"],
        deleted=len(result["deleted"]),
        refused=len(result["refused"]),
        unconfirmed=len(result["unconfirmed"]),
    )
    return result


_MANDATORY_FIELD_ATTRS = {
    "reference": "reference_field",
    "value": "value_field",
    "footprint": "footprint_field",
    "datasheet": "datasheet_field",
    "description": "description_field",
}


def _parse_field_justify(justify: str) -> tuple[int | None, int | None]:
    """Parse "left", "right bottom", "center top" or "top" into (horizontal, vertical) enums.

    The horizontal word (left/right/center) comes first; an optional vertical word
    (top/bottom/center) follows. A lone "top" or "bottom" sets only the vertical.
    Axes not named are left as they are (None).
    """
    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import (
        HorizontalAlignment,
        VerticalAlignment,
    )

    horizontal = {
        "left": HorizontalAlignment.HA_LEFT,
        "center": HorizontalAlignment.HA_CENTER,
        "right": HorizontalAlignment.HA_RIGHT,
    }
    vertical = {
        "top": VerticalAlignment.VA_TOP,
        "center": VerticalAlignment.VA_CENTER,
        "bottom": VerticalAlignment.VA_BOTTOM,
    }
    words = justify.casefold().split()
    if len(words) == 1 and words[0] in ("top", "bottom"):
        return None, vertical[words[0]]
    if (
        len(words) in (1, 2)
        and words[0] in horizontal
        and (len(words) == 1 or words[1] in vertical)
    ):
        return horizontal[words[0]], vertical[words[1]] if len(words) == 2 else None
    raise ValueError(
        "justify is left/right/center, optionally followed by top/bottom/center "
        f"(e.g. 'left', 'right top'); got {justify!r}"
    )


def route_schematic_set_field_position(
    reference: str,
    field: str,
    *,
    x_mm: float | None = None,
    y_mm: float | None = None,
    angle: int | None = None,
    justify: str | None = None,
    hidden: bool | None = None,
    relative: bool = False,
    unit: int | None = None,
    kicad_factory: _KiCadFactory | None = None,
) -> dict[str, Any]:
    """Move, rotate, justify or hide one field of a placed symbol on the active sheet.

    ``x_mm``/``y_mm`` are where the field text is drawn, in sheet coordinates, or offsets
    from the symbol origin when ``relative``. KiCad converts them into the symbol's frame,
    so they mean the same thing whatever the symbol's rotation. Only the named field
    changes; the symbol, its pins and its wires stay put. Fields-autoplaced is cleared so
    KiCad does not move the text back. ``angle`` is in the symbol's own frame: 0 draws
    vertically on a symbol turned 90 degrees. Units of a multi-unit part share a
    reference and each carry their own fields, so ``unit`` picks one when the reference
    names several on the sheet. Returns the field's resulting state.
    """
    if (x_mm is None) != (y_mm is None):
        raise ValueError("Give both x_mm and y_mm, or neither.")
    if x_mm is None and angle is None and justify is None and hidden is None:
        raise ValueError("Nothing to change: give x_mm/y_mm, angle, justify or hidden.")
    if angle is not None and angle not in (0, 90):
        raise ValueError(
            f"angle must be 0 or 90 (KiCad field text is horizontal or vertical); got {angle}"
        )
    h_align, v_align = _parse_field_justify(justify) if justify is not None else (None, None)

    ok, reason = sch_gate.check_ipc_gate(kicad_factory=kicad_factory)
    if not ok:
        raise SchematicIPCRequiredError(reason)
    if kicad_factory is None:
        from ._master_client import MasterKiCadClient

        kicad_factory = MasterKiCadClient

    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        GetItems,
        GetItemsResponse,
        GetOpenDocuments,
        GetOpenDocumentsResponse,
        ItemStatusCode,
        UpdateItems,
        UpdateItemsResponse,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import (
        DocumentType,
        ItemRequestStatus,
    )
    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import KOT_SCH_SYMBOL
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        SchematicSymbolInstance,
    )

    from ._master_client import ApiError, MasterAny

    client = kicad_factory()
    docs_req = GetOpenDocuments()
    docs_req.type = DocumentType.DOCTYPE_SCHEMATIC
    docs = list(client.send(docs_req, GetOpenDocumentsResponse).documents)
    if not docs:
        raise SchematicIPCRequiredError("No schematic document is open in eeschema.")
    doc = _target_document(client, docs)

    get = GetItems()
    get.header.document.CopyFrom(doc)
    get.types.append(KOT_SCH_SYMBOL)
    matches: list[Any] = []
    for any_item in client.send(get, GetItemsResponse).items:
        inst = SchematicSymbolInstance()
        if any_item.Unpack(inst) and inst.reference_field.text.text == reference:
            matches.append(inst)
    sheet = get_active_sheet() or "/"
    if unit is not None:
        # A single-unit symbol reports no unit (0); treat that as unit 1.
        matches = [m for m in matches if (m.unit.unit or 1) == unit]
    if not matches:
        where = f"unit {unit} of {reference!r}" if unit is not None else f"Symbol {reference!r}"
        raise ValueError(
            f"{where} is not on sheet {sheet}. Call sch_set_active_sheet() with the sheet it is on."
        )
    if len(matches) > 1:
        units = ", ".join(str(m.unit.unit or 1) for m in matches)
        raise ValueError(
            f"{reference} names {len(matches)} symbols on sheet {sheet} (units {units}); "
            "give unit to pick one."
        )
    symbol = matches[0]

    wanted = field.strip().casefold()
    target: Any = None
    if wanted in _MANDATORY_FIELD_ATTRS:
        target = getattr(symbol, _MANDATORY_FIELD_ATTRS[wanted])
    else:
        target = next((f for f in symbol.user_fields if f.name.casefold() == wanted), None)
    if target is None:
        names = ["Reference", "Value", "Footprint", "Datasheet", "Description"]
        names += [f.name for f in symbol.user_fields]
        raise ValueError(f"{reference} has no field {field!r}. Its fields: {', '.join(names)}.")

    if x_mm is not None and y_mm is not None:
        if relative:
            x_nm = symbol.position.x_nm + int(round(x_mm * 1_000_000))
            y_nm = symbol.position.y_nm + int(round(y_mm * 1_000_000))
        else:
            x_nm = int(round(x_mm * 1_000_000))
            y_nm = int(round(y_mm * 1_000_000))
        target.text.position.x_nm = x_nm
        target.text.position.y_nm = y_nm
    if angle is not None:
        target.text.attributes.angle.value_degrees = float(angle)
    if h_align is not None:
        target.text.attributes.horizontal_alignment = h_align
    if v_align is not None:
        target.text.attributes.vertical_alignment = v_align
    if hidden is not None:
        target.visible = not hidden
    symbol.fields_autoplaced = False
    # Without a definition KiCad keeps the placed symbol's own library symbol and pins;
    # sending back the packed one would rebuild it from a copy that omits pins.
    symbol.ClearField("definition")

    update = UpdateItems()
    update.header.document.CopyFrom(doc)
    packed = MasterAny()
    packed.Pack(symbol)
    update.items.append(packed)
    response = client.send(update, UpdateItemsResponse)
    results = list(response.updated_items)
    if response.status != ItemRequestStatus.IRS_OK or len(results) != 1:
        raise ApiError(
            f"KiCad did not apply the field change on {reference}: request status "
            f"{ItemRequestStatus.Name(response.status)}, {len(results)} item result(s)."
        )
    if results[0].status.code != ItemStatusCode.ISC_OK:
        raise ApiError(
            f"KiCad rejected the field change on {reference}: {results[0].status.error_message}",
            status_code=int(results[0].status.code),
            raw_message=results[0].status.error_message,
        )

    logger.info(
        "schematic_ipc_set_field_position_succeeded",
        reference=reference,
        field=field,
        sheet=sheet,
    )
    return {
        "reference": reference,
        "field": target.name or field,
        "sheet": sheet,
        "x_mm": target.text.position.x_nm / 1_000_000,
        "y_mm": target.text.position.y_nm / 1_000_000,
        "angle": target.text.attributes.angle.value_degrees,
        "visible": target.visible,
        "unit": symbol.unit.unit or 1,
    }


def route_schematic_update_property(
    reference: str,
    field: str,
    value: str,
    *,
    kicad_factory: _KiCadFactory | None = None,
) -> dict[str, Any]:
    """Set one field of a placed symbol on the active sheet, over IPC.

    Every unit of the reference on the active sheet gets the value; units on other
    sheets are not touched. The built-in fields (Value, Footprint, Datasheet,
    Description) match whatever their case; user fields match their exact name, and a
    missing one is added, hidden, at the symbol's origin. Reference cannot be changed
    here, because the units of a package can sit on several sheets.

    Raises ``ValueError`` for an unusable request (an unannotated reference, a
    reference naming two symbols of the same unit) and :class:`SchematicTargetError`
    when KiCad's answer cannot be trusted. Returns the units KiCad confirmed
    (``updated``), refused (``refused``, with the reason) and did not answer for
    (``unconfirmed``), as reference/unit labels; all three empty means the reference is
    not on the active sheet and nothing was sent.
    """
    reference = reference.strip()
    field = field.strip()
    if not reference or "?" in reference:
        raise ValueError(
            f"{reference or 'An empty reference'!r} is not annotated; annotate the "
            "schematic first (sch_annotate)."
        )
    if not field:
        raise ValueError("The field name is empty.")
    if field.casefold() == "reference":
        raise ValueError(
            "Reference cannot be changed with sch_update_properties: the units of a "
            "package can sit on several sheets. Re-annotate instead."
        )

    ok, reason = sch_gate.check_ipc_gate(kicad_factory=kicad_factory)
    if not ok:
        raise SchematicIPCRequiredError(reason)
    if kicad_factory is None:
        from ._master_client import MasterKiCadClient

        kicad_factory = MasterKiCadClient

    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        GetItems,
        GetItemsResponse,
        GetOpenDocuments,
        GetOpenDocumentsResponse,
        ItemStatusCode,
        UpdateItems,
        UpdateItemsResponse,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import (
        DocumentType,
        ItemRequestStatus,
    )
    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import KOT_SCH_SYMBOL
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        SchematicSymbolInstance,
    )

    from ._master_client import MasterAny
    from .sch_gate import SchematicTargetError

    client = kicad_factory()
    docs_req = GetOpenDocuments()
    docs_req.type = DocumentType.DOCTYPE_SCHEMATIC
    docs = list(client.send(docs_req, GetOpenDocumentsResponse).documents)
    if not docs:
        raise SchematicIPCRequiredError("No schematic document is open in eeschema.")
    doc = _target_document(client, docs)

    get = GetItems()
    get.header.document.CopyFrom(doc)
    get.types.append(KOT_SCH_SYMBOL)
    listing = client.send(get, GetItemsResponse)
    if listing.status != ItemRequestStatus.IRS_OK:
        raise SchematicTargetError(
            f"KiCad did not list the sheet's symbols ({ItemRequestStatus.Name(listing.status)}"
            "), so nothing was changed."
        )
    matches: list[Any] = []
    for any_item in listing.items:
        inst = SchematicSymbolInstance()
        if any_item.Unpack(inst) and inst.reference_field.text.text == reference:
            matches.append(inst)
    result: dict[str, Any] = {"updated": [], "refused": [], "unconfirmed": [], "request": ""}
    if not matches:
        return result
    units = [m.unit.unit or 1 for m in matches]
    if len(set(units)) != len(units):
        raise ValueError(
            f"{reference} names {len(matches)} symbols with the same unit on sheet "
            f"{get_active_sheet() or '/'}; fix the duplicate reference first."
        )

    def label(symbol: Any) -> str:  # noqa: ANN401
        return reference if len(matches) == 1 else f"{reference} unit {symbol.unit.unit or 1}"

    wanted = field.casefold()
    update = UpdateItems()
    update.header.document.CopyFrom(doc)
    for symbol in matches:
        if wanted in _MANDATORY_FIELD_ATTRS:
            target = getattr(symbol, _MANDATORY_FIELD_ATTRS[wanted])
        else:
            target = next((f for f in symbol.user_fields if f.name == field), None)
            if target is None:
                target = symbol.user_fields.add()
                target.name = field
                target.visible = False
                target.text.position.CopyFrom(symbol.position)
        target.text.text = value
        # Without a definition KiCad keeps the placed symbol's own library symbol and pins;
        # sending back the packed one would rebuild it from a copy that omits pins.
        symbol.ClearField("definition")
        packed = MasterAny()
        packed.Pack(symbol)
        update.items.append(packed)

    response = client.send(update, UpdateItemsResponse)
    result["request"] = ItemRequestStatus.Name(response.status)
    by_id: dict[str, Any] = {}
    for item_result in response.updated_items:
        echoed = SchematicSymbolInstance()
        if item_result.item.Unpack(echoed) and echoed.id.value:
            by_id[echoed.id.value] = item_result.status
    for symbol in matches:
        status = by_id.get(symbol.id.value)
        if status is None:
            result["unconfirmed"].append(label(symbol))
        elif status.code == ItemStatusCode.ISC_OK:
            result["updated"].append(label(symbol))
        else:
            reason = status.error_message or ItemStatusCode.Name(status.code)
            result["refused"].append(f"{label(symbol)}: {reason}")
    logger.info(
        "schematic_ipc_update_property",
        reference=reference,
        field=field,
        request_status=ItemRequestStatus.Name(response.status),
        updated=len(result["updated"]),
        refused=len(result["refused"]),
        unconfirmed=len(result["unconfirmed"]),
    )
    return result


def route_schematic_delete_items(
    wires: list[list[float]] | None = None,
    labels: list[dict[str, Any]] | None = None,
    global_labels: list[dict[str, Any]] | None = None,
    *,
    kicad_factory: _KiCadFactory | None = None,
) -> dict[str, Any]:
    """Delete wires and labels on the active sheet, each named by where it is.

    ``wires`` are ``[x1, y1, x2, y2]`` in mm, either direction; only wires match,
    never buses or graphic lines. ``labels`` are ``{"name", "x", "y"}``; local and
    hierarchical labels both match. ``global_labels`` are ``{"name", "x", "y"}`` too
    and match only global labels, which ``labels`` never touches. Every matching label
    at the point is deleted, including copies stacked on top of each other; labels
    on other sheets are never touched. An item named twice is deleted once.

    Returns the counts KiCad confirmed as deleted, the entries that matched nothing
    (``missing``) and the entries KiCad did not confirm (``failed``, with the reason).
    """
    ok, reason = sch_gate.check_ipc_gate(kicad_factory=kicad_factory)
    if not ok:
        raise SchematicIPCRequiredError(reason)
    if kicad_factory is None:
        from ._master_client import MasterKiCadClient

        kicad_factory = MasterKiCadClient

    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        DeleteItems,
        DeleteItemsResponse,
        GetItems,
        GetItemsResponse,
        GetOpenDocuments,
        GetOpenDocumentsResponse,
        ItemDeletionStatus,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import (
        DocumentType,
        ItemRequestStatus,
    )
    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import (
        KOT_SCH_GLOBAL_LABEL,
        KOT_SCH_HIER_LABEL,
        KOT_SCH_LABEL,
        KOT_SCH_LINE,
    )
    from kicad_mcp._master_proto.mp.schematic import schematic_types_pb2 as sch_types

    client = kicad_factory()
    docs_req = GetOpenDocuments()
    docs_req.type = DocumentType.DOCTYPE_SCHEMATIC
    docs = list(client.send(docs_req, GetOpenDocumentsResponse).documents)
    if not docs:
        raise SchematicIPCRequiredError("No schematic document is open in eeschema.")
    doc = _target_document(client, docs)

    def fetch(kind: Any, message_cls: Any) -> list[Any]:  # noqa: ANN401
        request = GetItems()
        request.header.document.CopyFrom(doc)
        request.types.append(kind)
        found = []
        for packed in client.send(request, GetItemsResponse).items:
            message = message_cls()
            if packed.Unpack(message):
                found.append(message)
        return found

    def nm(value: float) -> int:
        return int(round(float(value) * 1_000_000))

    missing: list[str] = []
    # id -> (kind, description); a dict so an item named twice is sent once
    queued: dict[str, tuple[str, str]] = {}

    if wires:
        # KOT_SCH_LINE also returns buses and graphic lines; only wires may match.
        existing = [
            line
            for line in fetch(KOT_SCH_LINE, sch_types.SchematicLine)
            if line.type == sch_types.SchematicLineType.SLT_WIRE
        ]
        for x1, y1, x2, y2 in wires:
            ends = {(nm(x1), nm(y1)), (nm(x2), nm(y2))}
            hits = [
                line
                for line in existing
                if {(line.start.x_nm, line.start.y_nm), (line.end.x_nm, line.end.y_nm)} == ends
            ]
            description = f"wire ({x1}, {y1}) - ({x2}, {y2})"
            if not hits:
                missing.append(description)
            for line in hits:
                queued.setdefault(line.id.value, ("wire", description))

    def queue_labels(wanted_labels: list[dict[str, Any]], existing: list[Any], kind: str) -> None:
        noun = "global label" if kind == "global_label" else "label"
        for wanted in wanted_labels:
            at = (nm(wanted["x"]), nm(wanted["y"]))
            hits = [
                label
                for label in existing
                if label.text.text == wanted["name"]
                and (label.position.x_nm, label.position.y_nm) == at
            ]
            description = f"{noun} {wanted['name']!r} at ({wanted['x']}, {wanted['y']})"
            if not hits:
                missing.append(description)
            for label in hits:
                queued.setdefault(label.id.value, (kind, description))

    if labels:
        queue_labels(
            labels,
            fetch(KOT_SCH_LABEL, sch_types.LocalLabel)
            + fetch(KOT_SCH_HIER_LABEL, sch_types.HierarchicalLabel),
            "label",
        )
    if global_labels:
        queue_labels(
            global_labels, fetch(KOT_SCH_GLOBAL_LABEL, sch_types.GlobalLabel), "global_label"
        )

    counts = {"wire": 0, "label": 0, "global_label": 0}
    failed: list[str] = []
    if queued:
        delete = DeleteItems()
        delete.header.document.CopyFrom(doc)
        for item_id in queued:
            delete.item_ids.add().value = item_id
        response = client.send(delete, DeleteItemsResponse)
        confirmed = (
            {result.id.value: result.status for result in response.deleted_items}
            if response.status == ItemRequestStatus.IRS_OK
            else {}
        )
        for item_id, (kind, description) in queued.items():
            status = confirmed.get(item_id)
            if status == ItemDeletionStatus.IDS_OK:
                counts[kind] += 1
            elif status is None:
                failed.append(f"{description}: not confirmed by KiCad")
            else:
                failed.append(f"{description}: {ItemDeletionStatus.Name(status)}")
    return {
        "wires": counts["wire"],
        "labels": counts["label"],
        "global_labels": counts["global_label"],
        "missing": missing,
        "failed": failed,
    }


def route_schematic_clear_all(
    *,
    kicad_factory: _KiCadFactory | None = None,
) -> dict[str, int]:
    """Delete every schematic item — symbols, wires, labels, junctions, etc.

    Returns a dict of per-type deletion counts. Raises
    :class:`SchematicIPCRequiredError` if the gate is closed.
    """

    ok, reason = sch_gate.check_ipc_gate(kicad_factory=kicad_factory)
    if not ok:
        raise SchematicIPCRequiredError(reason)

    if kicad_factory is None:
        from ._master_client import MasterKiCadClient

        def _factory() -> MasterKiCadClient:
            return MasterKiCadClient()

        kicad_factory = _factory

    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        DeleteItems,
        DeleteItemsResponse,
        GetItems,
        GetItemsResponse,
        GetOpenDocuments,
        GetOpenDocumentsResponse,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import DocumentType
    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import (
        KOT_SCH_BUS_WIRE_ENTRY,
        KOT_SCH_DIRECTIVE_LABEL,
        KOT_SCH_GLOBAL_LABEL,
        KOT_SCH_HIER_LABEL,
        KOT_SCH_JUNCTION,
        KOT_SCH_LABEL,
        KOT_SCH_LINE,
        KOT_SCH_NO_CONNECT,
        KOT_SCH_SYMBOL,
        KOT_SCH_TEXT,
        KOT_SCH_TEXTBOX,
    )
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        BusEntry,
        DirectiveLabel,
        GlobalLabel,
        HierarchicalLabel,
        Junction,
        LocalLabel,
        NoConnectMarker,
        SchematicLine,
        SchematicSymbolInstance,
        SchematicText,
        SchematicTextBox,
    )

    client = kicad_factory()
    docs_req = GetOpenDocuments()
    docs_req.type = DocumentType.DOCTYPE_SCHEMATIC
    docs = list(client.send(docs_req, GetOpenDocumentsResponse).documents)
    if not docs:
        raise SchematicIPCRequiredError(
            "No schematic document is open in eeschema. Cannot dispatch DeleteItems."
        )
    doc = _target_document(client, docs)

    get = GetItems()
    get.header.document.CopyFrom(doc)
    for kot in (
        KOT_SCH_SYMBOL,
        KOT_SCH_LINE,
        KOT_SCH_GLOBAL_LABEL,
        KOT_SCH_LABEL,
        KOT_SCH_HIER_LABEL,
        KOT_SCH_DIRECTIVE_LABEL,
        KOT_SCH_JUNCTION,
        KOT_SCH_NO_CONNECT,
        KOT_SCH_BUS_WIRE_ENTRY,
        KOT_SCH_TEXT,
        KOT_SCH_TEXTBOX,
    ):
        get.types.append(kot)
    items = list(client.send(get, GetItemsResponse).items)

    candidate_types = (
        ("symbols", SchematicSymbolInstance),
        ("wires_buses", SchematicLine),
        ("global_labels", GlobalLabel),
        ("local_labels", LocalLabel),
        ("hier_labels", HierarchicalLabel),
        ("directive_labels", DirectiveLabel),
        ("junctions", Junction),
        ("no_connect_markers", NoConnectMarker),
        ("bus_entries", BusEntry),
        ("texts", SchematicText),
        ("textboxes", SchematicTextBox),
    )

    delete = DeleteItems()
    delete.header.document.CopyFrom(doc)
    counts: dict[str, int] = {key: 0 for key, _ in candidate_types}
    for any_item in items:
        for key, kls in candidate_types:
            msg = kls()
            if any_item.Unpack(msg) and msg.id.value:
                delete.item_ids.add().value = msg.id.value
                counts[key] += 1
                break

    if delete.item_ids:
        client.send(delete, DeleteItemsResponse)

    counts["_total"] = sum(counts.values())
    logger.info("schematic_ipc_clear_all_succeeded", **counts)
    return counts
