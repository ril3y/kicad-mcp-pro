# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportMissingImports=false
# pyright: reportAttributeAccessIssue=false
"""Protobuf builders for schematic items (labels, wires, buses, junctions, text)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from google.protobuf.message import Message  # type: ignore[import-untyped]


def _mm_to_nm(value_mm: float) -> int:
    return int(round(value_mm * 1_000_000))


def _populate_label(label: Any, x_mm: float, y_mm: float, text: str) -> None:  # noqa: ANN401
    """Master proto field shape: ``label.text`` is directly base_types.Text.

    Set the string + position + 1.27mm default text attributes (KiCad's
    GUI default). Without explicit attributes eeschema renders zero-
    size text (invisible label box).
    """
    x_nm = _mm_to_nm(x_mm)
    y_nm = _mm_to_nm(y_mm)
    label.position.x_nm = x_nm
    label.position.y_nm = y_nm
    label.text.text = text
    label.text.position.x_nm = x_nm
    label.text.position.y_nm = y_nm
    label.text.attributes.size.x_nm = 1_270_000
    label.text.attributes.size.y_nm = 1_270_000
    # Without explicit alignment, text centers on the anchor and
    # straddles the flat edge of the pentagon body (see incident
    # 2026-05-22). Match the GUI default: left-aligned, vertically
    # centered.
    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import HA_LEFT, VA_CENTER

    label.text.attributes.horizontal_alignment = HA_LEFT
    label.text.attributes.vertical_alignment = VA_CENTER


def build_global_label_proto(x_mm: float, y_mm: float, text: str) -> Message:
    """Build a master ``GlobalLabel`` proto carrying ``text``.

    Matches GUI default: ``SCH_GLOBALLABEL`` constructs with
    ``LABEL_FLAG_SHAPE::L_BIDI`` (sch_label.cpp:2105). Leaving
    ``shape`` unset (= ``SLSH_UNKNOWN``) renders a plain rectangle.
    """

    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        SLSH_BIDI,
        GlobalLabel,
    )

    label = GlobalLabel()
    _populate_label(label, x_mm, y_mm, text)
    label.shape = SLSH_BIDI
    return label


def build_local_label_proto(x_mm: float, y_mm: float, text: str) -> Message:
    """Build a master ``LocalLabel`` proto carrying ``text``."""

    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import LocalLabel

    label = LocalLabel()
    _populate_label(label, x_mm, y_mm, text)
    return label


def build_hierarchical_label_proto(x_mm: float, y_mm: float, text: str) -> Message:
    """Build a master ``HierarchicalLabel`` proto carrying ``text``."""

    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import HierarchicalLabel

    label = HierarchicalLabel()
    _populate_label(label, x_mm, y_mm, text)
    return label


def build_wire_proto(x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float) -> Message:
    """Build a master ``SchematicLine`` proto for a wire."""

    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        SchematicLine,
        SchematicLineType,
    )

    line = SchematicLine()
    line.start.x_nm = _mm_to_nm(x1_mm)
    line.start.y_nm = _mm_to_nm(y1_mm)
    line.end.x_nm = _mm_to_nm(x2_mm)
    line.end.y_nm = _mm_to_nm(y2_mm)
    line.type = SchematicLineType.SLT_WIRE
    return line


def build_bus_proto(x1_mm: float, y1_mm: float, x2_mm: float, y2_mm: float) -> Message:
    """Build a master ``SchematicLine`` proto for a bus."""

    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        SchematicLine,
        SchematicLineType,
    )

    line = SchematicLine()
    line.start.x_nm = _mm_to_nm(x1_mm)
    line.start.y_nm = _mm_to_nm(y1_mm)
    line.end.x_nm = _mm_to_nm(x2_mm)
    line.end.y_nm = _mm_to_nm(y2_mm)
    # The master ``SchematicLine`` proto names this field ``type``; the
    # generated Python getter exposes it as ``line.type`` (the existing
    # ``build_wire_proto`` writes to ``line.line_type`` which silently
    # sets a non-existent attribute and leaves the on-wire enum at
    # SLT_UNKNOWN — a pre-existing bug that's harmless while the IPC path
    # is off-by-default but should be revisited when the gate stabilises).
    # We use the correct field name here so the bus dispatch carries the
    # right line type when an operator opts in.
    line.type = SchematicLineType.SLT_BUS
    return line


def build_junction_proto(x_mm: float, y_mm: float) -> Message:
    """Build a master ``Junction`` proto at the given position."""

    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import Junction

    junction = Junction()
    junction.position.x_nm = _mm_to_nm(x_mm)
    junction.position.y_nm = _mm_to_nm(y_mm)
    return junction


def build_no_connect_proto(x_mm: float, y_mm: float) -> Message:
    """Build a master ``NoConnectMarker`` proto at the given position."""

    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import NoConnectMarker

    marker = NoConnectMarker()
    marker.position.x_nm = _mm_to_nm(x_mm)
    marker.position.y_nm = _mm_to_nm(y_mm)
    return marker


def build_text_proto(
    x_mm: float,
    y_mm: float,
    text: str,
    *,
    size_mm: float = 1.27,
) -> Message:
    """Build a master ``SchematicText`` proto (free-floating note)."""

    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import HA_LEFT, VA_CENTER
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import SchematicText

    sch_text = SchematicText()
    sch_text.text.text = text
    sch_text.text.position.x_nm = _mm_to_nm(x_mm)
    sch_text.text.position.y_nm = _mm_to_nm(y_mm)
    sch_text.text.attributes.size.x_nm = _mm_to_nm(size_mm)
    sch_text.text.attributes.size.y_nm = _mm_to_nm(size_mm)
    sch_text.text.attributes.horizontal_alignment = HA_LEFT
    sch_text.text.attributes.vertical_alignment = VA_CENTER
    if "\n" in text:
        sch_text.text.attributes.multiline = True
        sch_text.text.attributes.line_spacing = 1.0
    return sch_text


def build_textbox_proto(
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    text: str,
    *,
    size_mm: float = 1.27,
) -> Message:
    """Build a master ``SchematicTextBox`` proto (annotated note with border)."""

    from kicad_mcp._master_proto.mp.common.types.enums_pb2 import HA_LEFT, VA_TOP
    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        SchematicTextBox,
    )

    box = SchematicTextBox()
    box.textbox.text = text
    box.textbox.top_left.x_nm = _mm_to_nm(min(x1_mm, x2_mm))
    box.textbox.top_left.y_nm = _mm_to_nm(min(y1_mm, y2_mm))
    box.textbox.bottom_right.x_nm = _mm_to_nm(max(x1_mm, x2_mm))
    box.textbox.bottom_right.y_nm = _mm_to_nm(max(y1_mm, y2_mm))
    box.textbox.attributes.size.x_nm = _mm_to_nm(size_mm)
    box.textbox.attributes.size.y_nm = _mm_to_nm(size_mm)
    box.textbox.attributes.horizontal_alignment = HA_LEFT
    box.textbox.attributes.vertical_alignment = VA_TOP
    box.textbox.attributes.multiline = True
    box.textbox.attributes.line_spacing = 1.0
    # Small interior margins so text doesn't crash into the border.
    margin_nm = _mm_to_nm(0.635)  # half a fine-grid step
    box.margin_left.value_nm = margin_nm
    box.margin_right.value_nm = margin_nm
    box.margin_top.value_nm = margin_nm
    box.margin_bottom.value_nm = margin_nm
    return box


#: Mapping from the file-path ``direction`` string used by
#: ``sch_add_bus_wire_entry`` to the (dx_mm, dy_mm) size vector that the
#: file-format ``bus_entry`` block emits. Keep these in sync with
#: ``tools.schematic.bus_entry_block``.
_BUS_ENTRY_OFFSETS_MM: dict[str, tuple[float, float]] = {
    "up_right": (2.54, -2.54),
    "down_right": (2.54, 2.54),
    "up_left": (-2.54, -2.54),
    "down_left": (-2.54, 2.54),
}


def build_bus_wire_entry_proto(x_mm: float, y_mm: float, direction: str) -> Message:
    """Build a master ``BusEntry`` proto carrying the wire-to-bus marker.

    Parameters
    ----------
    x_mm, y_mm:
        Anchor (the bus-side endpoint) of the entry, in millimetres.
    direction:
        One of ``up_right``, ``down_right``, ``up_left``, ``down_left`` —
        the same enumeration the file-path helper accepts. Anything else
        raises ``ValueError`` so the mismatch is loud rather than silent.
    """

    from kicad_mcp._master_proto.mp.schematic.schematic_types_pb2 import (
        BusEntry,
        BusEntryType,
    )

    try:
        dx_mm, dy_mm = _BUS_ENTRY_OFFSETS_MM[direction]
    except KeyError as exc:
        raise ValueError(
            f"Unknown bus_entry direction {direction!r}; expected one of "
            f"{sorted(_BUS_ENTRY_OFFSETS_MM)}."
        ) from exc

    entry = BusEntry()
    entry.position.x_nm = _mm_to_nm(x_mm)
    entry.position.y_nm = _mm_to_nm(y_mm)
    entry.size.x_nm = _mm_to_nm(dx_mm)
    entry.size.y_nm = _mm_to_nm(dy_mm)
    entry.type = BusEntryType.BET_WIRE_TO_BUS
    return entry
