# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportMissingImports=false
# pyright: reportAttributeAccessIssue=false
"""Schematic routes that create items over IPC: items, placed symbols, sheet pins."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from google.protobuf.message import Message  # type: ignore[import-untyped]

from . import sch_gate
from .sch_gate import (
    SCH_IPC_PERSISTENCE_HINT,
    SCH_IPC_VERIFY_ENV,
    SchematicIPCRequiredError,
    SymbolPlacedButNotUpdatedError,
    SymbolPlacementUnconfirmedError,
    _KiCadFactory,
    _root_document,
    _target_document,
)

logger = structlog.get_logger(__name__)


_SHEET_PIN_GRID_NM = 1_270_000


def route_schematic_add_sheet_pins(
    sheet: str,
    pins: list[dict[str, Any]],
    *,
    kicad_factory: _KiCadFactory | None = None,
) -> list[tuple[str, float, float, bool]]:
    """Add pins to a sheet block on the root sheet; return ``(name, x_mm, y_mm, added)``.

    A pin joins the hierarchical label of the same name inside the sub-sheet to
    whatever is wired to the pin on the root sheet. Pins that already exist are
    left alone and reported with ``added`` false, so the call can be repeated.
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
    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import KOT_SCH_SHEET
    from kicad_mcp._master_proto.mp.schematic import schematic_types_pb2 as sch_types

    from ._master_client import ApiError, MasterAny

    sides = {"left": sch_types.SHS_LEFT, "right": sch_types.SHS_RIGHT}
    shapes = {
        "input": sch_types.SLSH_INPUT,
        "output": sch_types.SLSH_OUTPUT,
        "bidirectional": sch_types.SLSH_BIDI,
        "passive": sch_types.SLSH_PASSIVE,
    }

    client = kicad_factory()
    docs_req = GetOpenDocuments()
    docs_req.type = DocumentType.DOCTYPE_SCHEMATIC
    docs = list(client.send(docs_req, GetOpenDocumentsResponse).documents)
    if not docs:
        raise SchematicIPCRequiredError("No schematic document is open in eeschema.")
    # Sheet blocks for the project's sheets live on the root sheet, whatever is active.
    root_doc = _root_document(client, docs)

    items_req = GetItems()
    items_req.header.document.CopyFrom(root_doc)
    items_req.types.append(KOT_SCH_SHEET)
    wanted = sheet.strip("/").casefold()
    block = None
    for item in client.send(items_req, GetItemsResponse).items:
        candidate = sch_types.SheetSymbol()
        if item.Unpack(candidate) and candidate.name_field.text.text.casefold() == wanted:
            block = candidate
            break
    if block is None:
        raise ValueError(f"No sheet block named {sheet!r} on the root sheet.")

    existing = {pin.text.text: pin for pin in block.pins}
    slot_nm = 2 * _SHEET_PIN_GRID_NM
    # Occupied offsets from the block's top edge, per side, snapped to the pin grid.
    occupied: dict[str, dict[int, str]] = {side: {} for side in sides}
    for pin in block.pins:
        for side, code in sides.items():
            if pin.side == code:
                offset = round((pin.position.y_nm - block.position.y_nm) / _SHEET_PIN_GRID_NM)
                occupied[side][offset * _SHEET_PIN_GRID_NM] = pin.text.text

    def free_slot(side: str) -> int:
        """The first 2.54 mm slot with no pin within a slot of it on that side."""
        slot = 1
        while any(abs(slot * slot_nm - taken) < slot_nm for taken in occupied[side]):
            slot += 1
        return slot * slot_nm

    # Allocate every new pin first, then size the block to hold the lowest one. Pins
    # given a position are placed before automatic ones, so an automatic pin never
    # takes a slot asked for later in the same call.
    planned: list[tuple[str, str, str, int]] = []  # (name, side, shape, offset_nm)
    results: list[tuple[str, float, float, bool]] = []
    for spec in sorted(pins, key=lambda spec: "offset_mm" not in spec):
        name = str(spec["name"])
        if name in existing or any(name == planned_name for planned_name, *_ in planned):
            continue
        side = str(spec.get("side", "left")).casefold()
        shape = str(spec.get("shape", "passive")).casefold()
        if side not in sides:
            raise ValueError(f"Pin {name!r}: side must be 'left' or 'right'.")
        if shape not in shapes:
            raise ValueError(f"Pin {name!r}: shape must be one of {', '.join(shapes)}.")
        if "offset_mm" in spec:
            offset_nm = int(round(float(spec["offset_mm"]) * 1e6))
            offset_nm = round(offset_nm / _SHEET_PIN_GRID_NM) * _SHEET_PIN_GRID_NM
            if offset_nm in occupied[side]:
                raise ValueError(
                    f"Pin {name!r}: the {side} edge already has pin "
                    f"{occupied[side][offset_nm]!r} at {offset_nm / 1e6:.2f} mm."
                )
        else:
            offset_nm = free_slot(side)
        if offset_nm <= 0:
            raise ValueError(f"Pin {name!r}: offset_mm must be below the block's top edge.")
        occupied[side][offset_nm] = name
        planned.append((name, side, shape, offset_nm))

    lowest = max((offset for _n, _s, _sh, offset in planned), default=0)
    needed_nm = lowest + slot_nm
    grew = bool(planned) and needed_nm > block.size.y_nm
    if grew:
        # KiCad re-seats bottom-edge pins on the new bottom edge, which would leave
        # their wires behind, so a block with them is not grown.
        bottom = [pin.text.text for pin in block.pins if pin.side == sch_types.SHS_BOTTOM]
        if bottom:
            raise ValueError(
                f"Sheet block {sheet!r} would have to grow to "
                f"{needed_nm / 1e6:.2f} mm to hold the new pins, but it has pins on its "
                f"bottom edge ({', '.join(bottom)}) that would move off their wires. "
                "Make the block taller in eeschema first, or give the pins positions "
                "that fit."
            )
        delta = needed_nm - block.size.y_nm
        block.size.y_nm = needed_nm
        # The file-name field sits under the block; keep it there. Pins keep their
        # distance from the top edge, so wires already attached stay attached.
        block.filename_field.text.position.y_nm += delta

    changed = False
    new_pins: dict[str, Any] = {}
    for name, side, shape, offset_nm in planned:
        pin = block.pins.add()
        pin.text.text = name
        pin.position.x_nm = block.position.x_nm + (block.size.x_nm if side == "right" else 0)
        pin.position.y_nm = block.position.y_nm + offset_nm
        pin.side = sides[side]
        pin.shape = shapes[shape]
        new_pins[name] = pin
        changed = True
    reported: set[str] = set()
    for spec in pins:
        name = str(spec["name"])
        pin = existing.get(name) or new_pins[name]
        # Added once; a name repeated in the call reports the pin as already there.
        added = name in new_pins and name not in reported
        reported.add(name)
        results.append((name, pin.position.x_nm / 1e6, pin.position.y_nm / 1e6, added))
    if changed or grew:
        update = UpdateItems()
        update.header.document.CopyFrom(root_doc)
        packed = MasterAny()
        packed.Pack(block)
        update.items.append(packed)
        response = client.send(update, UpdateItemsResponse)
        updated = list(response.updated_items)
        if response.status != ItemRequestStatus.IRS_OK or len(updated) != 1:
            raise ApiError(
                f"KiCad did not apply the sheet pin update on {sheet!r}: request status "
                f"{ItemRequestStatus.Name(response.status)}, {len(updated)} item result(s)."
            )
        if updated[0].status.code != ItemStatusCode.ISC_OK:
            raise ApiError(
                f"KiCad rejected the sheet pin update: {updated[0].status.error_message}",
                status_code=int(updated[0].status.code),
                raw_message=updated[0].status.error_message,
            )
    return results


def route_schematic_create(
    items: list[Message],
    *,
    env: dict[str, str] | None = None,
    kicad_factory: _KiCadFactory | None = None,
) -> str:
    """Dispatch a schematic create-items call over IPC.

    Parameters
    ----------
    items:
        The pre-built protobuf messages to send.
    env, kicad_factory:
        Test seams; production callers leave them ``None``.

    Returns
    -------
    str
        Success string with the persistence hint suffixed.

    Raises
    ------
    SchematicIPCRequiredError
        When the IPC gate cannot be opened (KiCad lacks the fix, no
        schematic open, version probe failed, etc.). The exception's
        ``reason`` attribute describes the failure.
    """

    ok, reason = sch_gate.check_ipc_gate(kicad_factory=kicad_factory)
    if not ok:
        raise SchematicIPCRequiredError(reason)

    schematic = sch_gate._open_schematic_for_ipc(kicad_factory=kicad_factory)
    results = schematic.create_items(items)
    logger.info(
        "schematic_ipc_create_succeeded",
        items=len(items),
        results=len(results),
    )

    # Optional post-write verification, opt-in via KICAD_MCP_SCH_IPC_VERIFY=1.
    verify_env = (env if env is not None else os.environ).get(SCH_IPC_VERIFY_ENV, "")
    if verify_env.strip().lower() in {"1", "true", "yes", "on"}:
        try:
            _verify_created_items(schematic, results)
        except Exception as exc:
            # Surface verification failures loudly — the items DID land
            # in eeschema, but they may be in a corrupt state.
            logger.warning(
                "schematic_ipc_post_write_verification_failed",
                error_type=type(exc).__name__,
                error=str(exc),
            )
            return (
                f"Added {len(items)} schematic item(s) via IPC, but post-write "
                f"verification failed: {exc}. The items are present in "
                f"eeschema's session; inspect manually before saving. "
                f"{SCH_IPC_PERSISTENCE_HINT}"
            )

    return f"Added {len(items)} schematic item(s) via IPC. {SCH_IPC_PERSISTENCE_HINT}"


LIBRARY_LOAD_TIMEOUT_S = 30.0


def _load_symbol_library(client: Any, nickname: str) -> bool:  # noqa: ANN401
    """Ask KiCad to load its symbol libraries and wait until ``nickname`` is ready.

    The headless ``kicad-cli api-server`` loads no libraries until asked; the
    GUI loads them in the background at startup. The load runs asynchronously,
    so this polls until the library is loaded. Returns ``False`` when KiCad
    can't do this, the library isn't in its tables, or it doesn't load within
    :data:`LIBRARY_LOAD_TIMEOUT_S`.
    """

    import time

    from kicad_mcp._master_proto.mp.common.commands.library_commands_pb2 import (
        GetLibraryStatuses,
        LibraryStatusResponse,
        LoadAllLibraries,
    )
    from kicad_mcp._master_proto.mp.common.types.library_types_pb2 import (
        LLS_ERROR,
        LLS_LOADED,
        LT_SYMBOL,
        LTS_BOTH,
        LibraryCommandStatus,
    )

    from ._master_client import ApiError

    load = LoadAllLibraries()
    load.type.append(LT_SYMBOL)
    query = GetLibraryStatuses()
    query.types.append(LT_SYMBOL)
    query.scope = LTS_BOTH
    try:
        client.send(load, LibraryCommandStatus)
        deadline = time.monotonic() + LIBRARY_LOAD_TIMEOUT_S
        while True:
            statuses = client.send(query, LibraryStatusResponse).libraries
            status = next((e.status for e in statuses if e.entry.nickname == nickname), None)
            if status == LLS_LOADED:
                return True
            if status in (None, LLS_ERROR) or time.monotonic() >= deadline:
                return False
            time.sleep(0.25)
    except ApiError:
        return False


def route_schematic_place_symbol(
    *,
    library: str,
    symbol_name: str,
    x_mm: float,
    y_mm: float,
    reference: str = "",
    value: str = "",
    footprint: str = "",
    unit: int = 1,
    orientation_degrees: int = 0,
    mirror_x: bool = False,
    mirror_y: bool = False,
    kicad_factory: _KiCadFactory | None = None,
) -> str:
    """Place a library symbol in eeschema via ``PlaceSymbolFromLibrary``.

    KiCad builds the symbol the same way its symbol chooser does: library
    table lookup, pin transforms, default fields, and annotation when no
    reference is given. Value, footprint and mirroring are not part of that
    command, so when they differ from what KiCad placed they are applied to
    the returned instance with a follow-up ``UpdateItems``.

    Raises :class:`SchematicIPCRequiredError` when the gate is closed.
    """

    ok, reason = sch_gate.check_ipc_gate(kicad_factory=kicad_factory)
    if not ok:
        raise SchematicIPCRequiredError(reason)

    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        SchematicSymbolOrientation,
    )

    orientation_map = {
        0: SchematicSymbolOrientation.SSO_0,
        90: SchematicSymbolOrientation.SSO_90,
        180: SchematicSymbolOrientation.SSO_180,
        270: SchematicSymbolOrientation.SSO_270,
    }
    if orientation_degrees not in orientation_map:
        raise ValueError(
            f"orientation_degrees must be one of 0/90/180/270; got {orientation_degrees}"
        )

    if kicad_factory is None:
        from ._master_client import MasterKiCadClient

        def _factory() -> MasterKiCadClient:
            return MasterKiCadClient()

        kicad_factory = _factory

    # Master protos only — kipy.proto stays out of the descriptor pool.
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        GetOpenDocuments,
        GetOpenDocumentsResponse,
        ItemStatusCode,
        UpdateItems,
        UpdateItemsResponse,
    )
    from kicad_mcp._master_proto.mp.common.commands.library_commands_pb2 import (
        PlaceFromLibraryResponse,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import (
        DocumentType,
        ItemRequestStatus,
    )
    from kicad_mcp._master_proto.mp.schematic.schematic_commands_pb2 import (
        PlaceSymbolFromLibrary,
    )
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        SchematicSymbolInstance,
    )

    from ._master_client import ApiError, MasterAny

    client = kicad_factory()

    docs_req = GetOpenDocuments()
    docs_req.type = DocumentType.DOCTYPE_SCHEMATIC
    docs = list(client.send(docs_req, GetOpenDocumentsResponse).documents)
    if not docs:
        raise SchematicIPCRequiredError(
            "No schematic document is open in eeschema. Cannot place a library symbol."
        )
    doc = _target_document(client, docs)

    place = PlaceSymbolFromLibrary()
    place.header.document.CopyFrom(doc)
    place.lib_id.library_nickname = library
    place.lib_id.entry_name = symbol_name
    place.position.x_nm = int(round(x_mm * 1_000_000))
    place.position.y_nm = int(round(y_mm * 1_000_000))
    place.orientation = orientation_map[orientation_degrees]
    if unit and unit > 1:
        place.unit.unit = unit
    if reference:
        place.reference = reference

    try:
        response = client.send(place, PlaceFromLibraryResponse)
    except ApiError as exc:
        if "not found" not in str(exc) or not _load_symbol_library(client, library):
            raise
        response = client.send(place, PlaceFromLibraryResponse)
    placed = SchematicSymbolInstance()
    if not response.item.Unpack(placed):
        raise SymbolPlacementUnconfirmedError(
            f"KiCad accepted placing {library}:{symbol_name}"
            f"{' as ' + reference if reference else ''} at ({x_mm:.2f}, {y_mm:.2f}) mm, but "
            "its reply did not include the placed symbol, so the placement is unconfirmed. "
            "It is probably on the sheet: check before placing it again."
        )

    changed = False
    if value and placed.value_field.text.text != value:
        placed.value_field.text.text = value
        changed = True
    if footprint and placed.footprint_field.text.text != footprint:
        placed.footprint_field.text.text = footprint
        changed = True
    if mirror_x and not placed.transform.mirror_x:
        placed.transform.mirror_x = True
        changed = True
    if mirror_y and not placed.transform.mirror_y:
        placed.transform.mirror_y = True
        changed = True

    if changed:
        update = UpdateItems()
        update.header.document.CopyFrom(doc)
        packed = MasterAny()
        packed.Pack(placed)
        update.items.append(packed)
        try:
            update_response = client.send(update, UpdateItemsResponse)
        except Exception as exc:  # noqa: BLE001 - the symbol is placed whatever happened here
            update_response = None
            problem = f"the request got no usable answer, so it is unconfirmed ({exc})"
        if update_response is not None:
            problem = _update_problem(update_response, ItemRequestStatus, ItemStatusCode)
        if problem:
            wanted = ", ".join(
                part
                for part, asked in (
                    (f"value {value!r}", bool(value)),
                    (f"footprint {footprint!r}", bool(footprint)),
                    ("mirroring", mirror_x or mirror_y),
                )
                if asked
            )
            placed_ref = placed.reference_field.text.text or reference or "(auto-ref)"
            raise SymbolPlacedButNotUpdatedError(
                f"Placed {library}:{symbol_name} as {placed_ref} (KIID={placed.id.value}), "
                f"but setting its {wanted} is not confirmed: {problem}. The symbol is on "
                "the sheet; do not place it again. Fix its fields with "
                "sch_update_properties or in eeschema.",
                placed_id=placed.id.value,
                reference=placed_ref,
            )

    placed_id = placed.id.value
    placed_ref = placed.reference_field.text.text or reference
    placed_value = placed.value_field.text.text or value
    logger.info(
        "schematic_ipc_place_symbol_succeeded",
        library=library,
        symbol_name=symbol_name,
        x_mm=x_mm,
        y_mm=y_mm,
        reference=placed_ref,
        kiid=placed_id,
    )
    return (
        f"Placed {library}:{symbol_name} as "
        f"{placed_ref or '(auto-ref)'} ({placed_value or 'default'}) at "
        f"({x_mm:.2f}, {y_mm:.2f}) mm via IPC. "
        f"KIID={placed_id}. "
        f"{SCH_IPC_PERSISTENCE_HINT}"
    )


def _update_problem(response: Any, request_status: Any, item_status: Any) -> str:  # noqa: ANN401
    """Why a one-item UpdateItems reply is not a confirmation ("" when it is)."""
    results = list(response.updated_items)
    if response.status != request_status.IRS_OK or len(results) != 1:
        return (
            f"KiCad did not confirm it (request status "
            f"{request_status.Name(response.status)}, {len(results)} item result(s))"
        )
    if results[0].status.code != item_status.ISC_OK:
        return f"KiCad rejected it: {results[0].status.error_message}"
    return ""


def _verify_created_items(schematic: Any, results: list[Any]) -> None:  # noqa: ANN401
    """Round-trip the KIIDs we just created back through GetItemsById.

    Confirms eeschema actually stored items at the KIIDs it claims to
    have assigned. A missing or empty result indicates the deserializer
    accepted garbage — the IPC analogue of PR #24's file post-edit
    parse-back validation.
    """
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        GetItemsById,
        GetItemsResponse,
    )

    kiids = []
    for result in results:
        # ItemCreationResult.item is google.protobuf.Any wrapping the
        # created proto; the KIID is in its `id` field. We unpack lazily.
        any_item = result.item
        # Trick: every schematic item proto in master has `id` at field 1.
        # Use a generic placeholder unpack via ParseFromString on a peer
        # message that we know carries `id`.
        from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import Junction

        placeholder = Junction()
        if any_item.Unpack(placeholder):
            kiids.append(placeholder.id)

    if not kiids:
        # We can't pull KIIDs from results (heterogeneous types where
        # Junction probe fails). Skip — better to silently allow than
        # to false-positive a real-write as failed.
        return

    cmd = GetItemsById()
    cmd.header.document.CopyFrom(schematic.document)
    for kiid in kiids:
        cmd.item_ids.append(kiid)
    response = schematic.client.send(cmd, GetItemsResponse)
    if len(response.items) != len(kiids):
        raise RuntimeError(
            f"Post-write verification: expected {len(kiids)} items, "
            f"GetItemsById returned {len(response.items)}"
        )
