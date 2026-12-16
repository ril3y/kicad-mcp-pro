"""PCB edit tools: tracks, vias, graphics, board outline, text, barcodes, deletes."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, cast

import structlog
from kipy.board_types import (
    BoardCircle,
    BoardRectangle,
    BoardSegment,
    BoardText,
    Track,
    Via,
)
from kipy.geometry import Vector2
from kipy.proto.board.board_types_pb2 import BoardLayer, ViaType
from kipy.proto.common import types as common_types
from mcp.server.fastmcp import FastMCP

from ..connection import (
    PERSISTENCE_HINT as _PERSISTENCE_HINT,
)
from ..connection import (
    board_transaction,
    get_board,
)
from ..models.pcb import (
    AddCircleInput,
    AddRectangleInput,
    AddSegmentInput,
    AddTextInput,
    AddTrackInput,
    AddViaInput,
    BulkTrackItem,
    LayerViaInput,
    SetBoardOutlineInput,
)
from ..utils.layers import resolve_layer, resolve_layer_name
from ..utils.units import mm_to_nm
from .metadata import headless_compatible, requires_kicad_running
from .pcb import (
    _COPPER_LAYER_SEQUENCE,
    _append_board_blocks,
    _configure_layer_via,
    _copper_layer_order,
    _find_net,
    _transactional_board_write,
)
from .schematic_transfer import _parse_netlist_text as _parse_netlist_text  # re-export

logger = structlog.get_logger(__name__)


def register(mcp: FastMCP) -> None:
    """Register the PCB edit tools."""

    @mcp.tool()
    @requires_kicad_running
    def pcb_add_track(
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
        layer: str = "F_Cu",
        width_mm: float = 0.25,
        net_name: str = "",
    ) -> str:
        """Add a single track segment."""
        payload = AddTrackInput(
            x1_mm=x1_mm,
            y1_mm=y1_mm,
            x2_mm=x2_mm,
            y2_mm=y2_mm,
            layer=layer,
            width_mm=width_mm,
            net_name=net_name,
        )
        with board_transaction() as board:
            track = Track()
            track.start = Vector2.from_xy_mm(payload.x1_mm, payload.y1_mm)
            track.end = Vector2.from_xy_mm(payload.x2_mm, payload.y2_mm)
            track.layer = resolve_layer(payload.layer)
            track.width = mm_to_nm(payload.width_mm)
            if payload.net_name:
                track.net = _find_net(payload.net_name)
            board.create_items([track])
        return f"Track added successfully. {_PERSISTENCE_HINT}"

    @mcp.tool()
    def pcb_add_tracks_bulk(tracks: list[BulkTrackItem]) -> str:
        """Add multiple tracks in a single operation."""
        validated = [BulkTrackItem.model_validate(track) for track in tracks]
        created: list[Track] = []
        for track_input in validated:
            track = Track()
            track.start = Vector2.from_xy_mm(track_input.x1, track_input.y1)
            track.end = Vector2.from_xy_mm(track_input.x2, track_input.y2)
            track.layer = resolve_layer(track_input.layer)
            track.width = mm_to_nm(track_input.width)
            if track_input.net:
                track.net = _find_net(track_input.net)
            created.append(track)
        with board_transaction() as board:
            board.create_items(created)
        return f"Added {len(created)} tracks. {_PERSISTENCE_HINT}"

    @mcp.tool()
    @requires_kicad_running
    def pcb_add_via(
        x_mm: float,
        y_mm: float,
        diameter_mm: float = 0.8,
        drill_mm: float = 0.4,
        net_name: str = "",
        via_type: str = "through",
    ) -> str:
        """Add a via."""
        payload = AddViaInput(
            x_mm=x_mm,
            y_mm=y_mm,
            diameter_mm=diameter_mm,
            drill_mm=drill_mm,
            net_name=net_name,
            via_type=via_type,
        )
        type_map: dict[str, ViaType.ValueType] = {
            "through": ViaType.VT_THROUGH,
            "blind": ViaType.VT_BLIND_BURIED,
            "micro": ViaType.VT_MICRO,
        }
        via = Via()
        via.position = Vector2.from_xy_mm(payload.x_mm, payload.y_mm)
        via.diameter = mm_to_nm(payload.diameter_mm)
        via.drill_diameter = mm_to_nm(payload.drill_mm)
        via.type = type_map[payload.via_type]
        if payload.net_name:
            via.net = _find_net(payload.net_name)
        with board_transaction() as board:
            board.create_items([via])
        return f"Via added successfully. {_PERSISTENCE_HINT}"

    @mcp.tool()
    def pcb_add_blind_via(
        x_mm: float,
        y_mm: float,
        from_layer: str,
        to_layer: str,
        drill_mm: float = 0.2,
        diameter_mm: float = 0.45,
        net_name: str = "",
    ) -> str:
        """Add a blind or buried via between the requested copper layers."""
        payload = LayerViaInput(
            x_mm=x_mm,
            y_mm=y_mm,
            from_layer=from_layer,
            to_layer=to_layer,
            drill_mm=drill_mm,
            diameter_mm=diameter_mm,
            net_name=net_name,
        )
        start_order = _copper_layer_order(payload.from_layer)
        end_order = _copper_layer_order(payload.to_layer)
        if start_order == end_order:
            raise ValueError("Blind vias require two different copper layers.")
        if {start_order, end_order} == {0, len(_COPPER_LAYER_SEQUENCE) - 1}:
            raise ValueError("Use pcb_add_via for full-stack through vias.")

        via = Via()
        via.position = Vector2.from_xy_mm(payload.x_mm, payload.y_mm)
        via.diameter = mm_to_nm(payload.diameter_mm)
        via.drill_diameter = mm_to_nm(payload.drill_mm)
        via.type = ViaType.VT_BLIND_BURIED
        _configure_layer_via(via, from_layer=payload.from_layer, to_layer=payload.to_layer)
        if payload.net_name:
            via.net = _find_net(payload.net_name)
        with board_transaction() as board:
            board.create_items([via])
        from_name = resolve_layer_name(payload.from_layer)
        to_name = resolve_layer_name(payload.to_layer)
        return (
            f"Blind or buried via added successfully from {from_name} to {to_name}. "
            f"{_PERSISTENCE_HINT}"
        )

    @mcp.tool()
    def pcb_add_microvia(
        x_mm: float,
        y_mm: float,
        from_layer: str,
        to_layer: str,
        drill_mm: float = 0.1,
        diameter_mm: float = 0.25,
        net_name: str = "",
    ) -> str:
        """Add a microvia between adjacent copper layers."""
        payload = LayerViaInput(
            x_mm=x_mm,
            y_mm=y_mm,
            from_layer=from_layer,
            to_layer=to_layer,
            drill_mm=drill_mm,
            diameter_mm=diameter_mm,
            net_name=net_name,
        )
        start_order = _copper_layer_order(payload.from_layer)
        end_order = _copper_layer_order(payload.to_layer)
        if start_order == end_order:
            raise ValueError("Microvias require two different copper layers.")
        if abs(start_order - end_order) != 1:
            raise ValueError("Microvias should connect adjacent copper layers.")

        via = Via()
        via.position = Vector2.from_xy_mm(payload.x_mm, payload.y_mm)
        via.diameter = mm_to_nm(payload.diameter_mm)
        via.drill_diameter = mm_to_nm(payload.drill_mm)
        via.type = ViaType.VT_MICRO
        _configure_layer_via(via, from_layer=payload.from_layer, to_layer=payload.to_layer)
        if payload.net_name:
            via.net = _find_net(payload.net_name)
        with board_transaction() as board:
            board.create_items([via])
        from_name = resolve_layer_name(payload.from_layer)
        to_name = resolve_layer_name(payload.to_layer)
        return f"Microvia added successfully from {from_name} to {to_name}. {_PERSISTENCE_HINT}"

    @mcp.tool()
    def pcb_add_segment(
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
        layer: str = "Edge_Cuts",
        width_mm: float = 0.05,
    ) -> str:
        """Add a board graphic segment."""
        payload = AddSegmentInput(
            x1_mm=x1_mm,
            y1_mm=y1_mm,
            x2_mm=x2_mm,
            y2_mm=y2_mm,
            layer=layer,
            width_mm=width_mm,
        )
        segment = BoardSegment()
        segment.layer = resolve_layer(payload.layer)
        segment.start = Vector2.from_xy_mm(payload.x1_mm, payload.y1_mm)
        segment.end = Vector2.from_xy_mm(payload.x2_mm, payload.y2_mm)
        segment.attributes.stroke.width = mm_to_nm(payload.width_mm)
        with board_transaction() as board:
            board.create_items([segment])
        return f"Graphic segment added successfully. {_PERSISTENCE_HINT}"

    @mcp.tool()
    def pcb_add_circle(
        cx_mm: float,
        cy_mm: float,
        radius_mm: float,
        layer: str = "Edge_Cuts",
        width_mm: float = 0.05,
    ) -> str:
        """Add a board graphic circle."""
        payload = AddCircleInput(
            cx_mm=cx_mm,
            cy_mm=cy_mm,
            radius_mm=radius_mm,
            layer=layer,
            width_mm=width_mm,
        )
        circle = BoardCircle()
        circle.layer = resolve_layer(payload.layer)
        circle.center = Vector2.from_xy_mm(payload.cx_mm, payload.cy_mm)
        circle.radius_point = Vector2.from_xy_mm(payload.cx_mm + payload.radius_mm, payload.cy_mm)
        circle.attributes.stroke.width = mm_to_nm(payload.width_mm)
        with board_transaction() as board:
            board.create_items([circle])
        return f"Graphic circle added successfully. {_PERSISTENCE_HINT}"

    @mcp.tool()
    def pcb_add_rectangle(
        x1_mm: float,
        y1_mm: float,
        x2_mm: float,
        y2_mm: float,
        layer: str = "Edge_Cuts",
        width_mm: float = 0.05,
    ) -> str:
        """Add a board graphic rectangle."""
        payload = AddRectangleInput(
            x1_mm=x1_mm,
            y1_mm=y1_mm,
            x2_mm=x2_mm,
            y2_mm=y2_mm,
            layer=layer,
            width_mm=width_mm,
        )
        rectangle = BoardRectangle()
        rectangle.layer = resolve_layer(payload.layer)
        rectangle.top_left = Vector2.from_xy_mm(payload.x1_mm, payload.y1_mm)
        rectangle.bottom_right = Vector2.from_xy_mm(payload.x2_mm, payload.y2_mm)
        rectangle.attributes.stroke.width = mm_to_nm(payload.width_mm)
        with board_transaction() as board:
            board.create_items([rectangle])
        return f"Graphic rectangle added successfully. {_PERSISTENCE_HINT}"

    @mcp.tool()
    def pcb_set_board_outline(
        width_mm: float = 0.0,
        height_mm: float = 0.0,
        origin_x_mm: float = 0.0,
        origin_y_mm: float = 0.0,
        points: list[list[float]] | None = None,
        replace: bool = True,
    ) -> str:
        """Draw the board outline on Edge.Cuts: a rectangle, or any closed polygon.

        Args:
            width_mm: Rectangle width; used when ``points`` is not given.
            height_mm: Rectangle height.
            origin_x_mm: Rectangle top-left corner X.
            origin_y_mm: Rectangle top-left corner Y.
            points: Corners of a polygon outline as ``[x_mm, y_mm]`` each, in order
                round the board (for a notched or stepped board). The last corner
                joins the first.
            replace: Remove the shapes already on Edge.Cuts first, so the board has
                one outline. Pass false to add a cut-out inside an existing outline.

        Nothing is saved until pcb_save().
        """
        items: list[Any] = []
        if points:
            if len(points) < 3:
                return "An outline polygon needs at least three corners."
            for index, (x1, y1) in enumerate(points):
                x2, y2 = points[(index + 1) % len(points)]
                segment = BoardSegment()
                segment.layer = BoardLayer.BL_Edge_Cuts
                segment.start = Vector2.from_xy_mm(float(x1), float(y1))
                segment.end = Vector2.from_xy_mm(float(x2), float(y2))
                segment.attributes.stroke.width = mm_to_nm(0.05)
                items.append(segment)
            what = f"{len(points)}-corner outline"
        else:
            payload = SetBoardOutlineInput(
                width_mm=width_mm,
                height_mm=height_mm,
                origin_x_mm=origin_x_mm,
                origin_y_mm=origin_y_mm,
            )
            rectangle = BoardRectangle()
            rectangle.layer = BoardLayer.BL_Edge_Cuts
            rectangle.top_left = Vector2.from_xy_mm(payload.origin_x_mm, payload.origin_y_mm)
            rectangle.bottom_right = Vector2.from_xy_mm(
                payload.origin_x_mm + payload.width_mm,
                payload.origin_y_mm + payload.height_mm,
            )
            rectangle.attributes.stroke.width = mm_to_nm(0.05)
            items.append(rectangle)
            what = "rectangular outline"
        removed = 0
        with board_transaction() as board:
            if replace:
                old = [
                    shape.id
                    for shape in cast(Iterable[Any], board.get_shapes())
                    if getattr(shape, "layer", None) == BoardLayer.BL_Edge_Cuts
                ]
                if old:
                    board.remove_items_by_id(old)
                    removed = len(old)
            board.create_items(items)
        gone = f" {removed} earlier Edge.Cuts shape(s) removed." if removed else ""
        return f"Board outline added: {what}.{gone} {_PERSISTENCE_HINT}"

    @mcp.tool()
    def pcb_add_text(
        text: str,
        x_mm: float,
        y_mm: float,
        layer: str = "F_SilkS",
        size_mm: float = 1.0,
        rotation_deg: float = 0.0,
        bold: bool = False,
        italic: bool = False,
    ) -> str:
        """Add board text."""
        payload = AddTextInput(
            text=text,
            x_mm=x_mm,
            y_mm=y_mm,
            layer=layer,
            size_mm=size_mm,
            rotation_deg=rotation_deg,
            bold=bold,
            italic=italic,
        )
        text_item = BoardText()
        text_item.layer = resolve_layer(payload.layer)
        text_item.position = Vector2.from_xy_mm(payload.x_mm, payload.y_mm)
        text_item.value = payload.text
        text_item.attributes.size = Vector2.from_xy_mm(payload.size_mm, payload.size_mm)
        text_item.attributes.bold = payload.bold
        text_item.attributes.italic = payload.italic
        text_item.attributes.horizontal_alignment = common_types.HA_LEFT
        text_item.attributes.vertical_alignment = common_types.VA_BOTTOM
        try:
            text_item.attributes.angle = payload.rotation_deg
        except (AttributeError, TypeError) as exc:
            # Narrow on purpose: only swallow legacy-kipy compat cases —
            # AttributeError when the setter doesn't exist on older kipy
            # builds, TypeError when the proto float field rejects the
            # value. Anything else (RuntimeError from IPC failure,
            # AssertionError from kipy's internal shape checks, kipy.errors.*)
            # MUST propagate so genuine bugs surface instead of writing a
            # rotation-less item silently. Pre-fix this was a bare
            # ``except Exception`` that masked everything at DEBUG.
            logger.debug("board_text_angle_not_supported", error=str(exc))
        with board_transaction() as board:
            board.create_items([text_item])
        return f"Board text added successfully. {_PERSISTENCE_HINT}"

    @mcp.tool()
    @headless_compatible
    def pcb_add_barcode(
        content: str,
        x_mm: float,
        y_mm: float,
        layer: str = "F.Fab",
        barcode_type: str = "qr",
        size_mm: float = 10.0,
    ) -> str:
        """Add a production barcode marker to the board file."""
        normalized_type = barcode_type.casefold()
        if normalized_type not in {"qr", "datamatrix", "code128"}:
            return "barcode_type must be one of 'qr', 'datamatrix', or 'code128'."
        board_block = (
            f'(gr_text "{normalized_type.upper()}:{content}" (at {x_mm:.4f} {y_mm:.4f} 0) '
            f'(layer "{layer}") (effects (font (size {size_mm / 4:.4f} {size_mm / 4:.4f}))))'
        )
        _transactional_board_write(lambda current: _append_board_blocks(current, [board_block]))
        return (
            f"Barcode marker added at ({x_mm:.2f}, {y_mm:.2f}) mm on {layer}. "
            "The KiCad 10 native barcode renderer can refine the appearance in the GUI."
        )

    @mcp.tool()
    def pcb_delete_items(item_ids: list[str]) -> str:
        """Delete board items by UUID: tracks, vias, zones, shapes, text.

        Zone UUIDs come from pcb_get_zones. Reports what KiCad confirmed and any
        UUID it did not delete. Nothing is saved until pcb_save().
        """
        from kipy.board import Board
        from kipy.proto.common.commands.editor_commands_pb2 import (
            DeleteItems,
            DeleteItemsResponse,
            ItemDeletionStatus,
        )
        from kipy.proto.common.types import KIID
        from kipy.proto.common.types.base_types_pb2 import ItemRequestStatus

        wanted = list(dict.fromkeys(i.strip() for i in item_ids if i.strip()))
        if not wanted:
            return "No item IDs were supplied."
        kiids = []
        for item_id in wanted:
            kiid = KIID()
            kiid.value = item_id
            kiids.append(kiid)
        with board_transaction() as board:
            if not isinstance(board, Board):  # a test double: nothing to confirm with
                board.remove_items_by_id(kiids)
                return f"Deleted {len(kiids)} item(s). {_PERSISTENCE_HINT}"
            # kipy's remove_items_by_id drops KiCad's answer; send it here to read it.
            command = DeleteItems()
            command.header.document.CopyFrom(board.document)
            command.item_ids.extend(kiids)
            response = board._kicad.send(command, DeleteItemsResponse)  # noqa: SLF001
        if response.status != ItemRequestStatus.IRS_OK:
            return (
                f"KiCad refused the delete ({ItemRequestStatus.Name(response.status)}); "
                "nothing was deleted."
            )
        status = {result.id.value: result.status for result in response.deleted_items}
        deleted = [i for i in wanted if status.get(i) == ItemDeletionStatus.IDS_OK]
        problems = [
            f"{i} ({ItemDeletionStatus.Name(status[i]) if i in status else 'no answer'})"
            for i in wanted
            if i not in deleted
        ]
        text = f"Deleted {len(deleted)} of {len(wanted)} item(s)."
        if problems:
            text += f" Not deleted: {', '.join(problems)}."
        return f"{text} {_PERSISTENCE_HINT}" if deleted else text

    @mcp.tool()
    def pcb_delete_footprints(references: list[str]) -> str:
        """Delete footprints from the board by reference designator.

        Use it to bring a changed library footprint onto the board: delete the
        part, then run pcb_import_netlist, which adds it again from the library
        (it arrives unplaced). Nothing is saved until pcb_save().
        """
        hint = _PERSISTENCE_HINT
        wanted = {reference.strip() for reference in references if reference.strip()}
        if not wanted:
            return "No reference designators were supplied."
        found: dict[str, Any] = {}
        for footprint in cast(Iterable[Any], get_board().get_footprints()):
            reference = str(footprint.reference_field.text.value)
            if reference in wanted:
                found[reference] = footprint.id
        if not found:
            return "None of those footprints are on the board."
        with board_transaction() as board:
            board.remove_items_by_id(list(found.values()))
        missing = sorted(wanted - set(found))
        tail = f" Not on the board: {', '.join(missing)}." if missing else ""
        return f"Deleted {', '.join(sorted(found))}.{tail} {hint}"
