"""PCB read/write tools backed by KiCad IPC."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Protocol, cast

import structlog
from kipy.board_types import (
    Net,
    Via,
)
from kipy.geometry import PolygonWithHoles, PolyLine, PolyLineNode, Vector2
from kipy.proto.board.board_types_pb2 import BoardLayer
from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..connection import (
    PERSISTENCE_HINT as _PERSISTENCE_HINT,
)
from ..connection import (
    KiCadConnectionError,
    get_board,
)
from ..discovery import find_kicad_user_env_vars
from ..models.common import _FootprintLike, _PadLike
from ..models.pcb import (
    AutoPlaceBySchematicInput,
    SetDesignRulesInput,
    StackupLayerSpec,
    SyncPcbFromSchematicInput,
)
from ..utils.arc_geometry import TOLERANCE_MM, arc_bounds, arc_points, distance_to_arc
from ..utils.board_tracks import TrackSegment
from ..utils.cache import clear_ttl_cache
from ..utils.impedance import TraceType, copper_thickness_mm
from ..utils.layers import CANONICAL_LAYER_NAMES, resolve_layer, resolve_layer_name
from ..utils.placement import (
    ForceDirectedConfig,
    PlacementComponent,
    PlacementNet,
    force_directed_placement,
)
from ..utils.sexpr import _extract_block, _sexpr_string
from ..utils.units import nm_to_mm
from .board_file import (
    FLOAT_PATTERN,
    STRING_PATTERN,
    _bbox_from_block,
    _board_frame_mm,
    _default_board_text,
    _iter_blocks,
    _normalize_board_content,
    _parse_board_footprint_blocks,
    _placement_boxes_overlap,
)

# validation._pcb_transfer_helpers reads these two from this module at call time,
# so a test can swap the schematic transfer for both the gate and the sync.
from .schematic_transfer import (
    _collect_schematic_components as _collect_schematic_components,
)
from .schematic_transfer import _export_schematic_net_map as _export_schematic_net_map
from .schematic_transfer import _parse_netlist_text as _parse_netlist_text  # re-export

logger = structlog.get_logger(__name__)
PLACEMENT_MARGIN_MM = 1.27
DECOUPLING_RULES: dict[str, dict[str, object]] = {
    "100n": {"max_dist_mm": 2.5, "prefer_side": "same"},
    "1u": {"max_dist_mm": 5.0, "prefer_side": "same"},
    "10u": {"max_dist_mm": 10.0, "prefer_side": "same"},
}
STACKUP_STATE_FILE = "stackup_profile.json"

_COPPER_LAYER_SEQUENCE = [
    "F_Cu",
    "In1_Cu",
    "In2_Cu",
    "In3_Cu",
    "In4_Cu",
    "In5_Cu",
    "In6_Cu",
    "In7_Cu",
    "In8_Cu",
    "B_Cu",
]


class _ComponentPlacement(Protocol):
    reference: str
    value: str
    footprint: str
    x: float
    y: float
    rotation: int


def _limit[T](items: Iterable[T]) -> tuple[list[T], int]:
    cfg = get_config()
    collected = list(items)
    return collected[: cfg.max_items_per_response], len(collected)


def _iter_board_pads_with_refs() -> list[tuple[_PadLike, str]]:
    """Return (pad, footprint_reference) tuples for every pad on the live board.

    kipy's ``Pad`` class has no ``parent`` back-reference, so consumers must
    walk ``board.get_footprints()`` and inspect each footprint's
    ``definition.pads``. Centralizing the iteration here ensures every
    consumer goes through the same code path (and lets tests exercise the
    real production iteration with parent-less fakes).

    Footprints without a ``definition`` attribute are skipped — that path
    is only relevant for older kipy builds or test fakes; we don't want a
    single-footprint quirk to bring down the whole walk.
    """
    pad_entries: list[tuple[_PadLike, str]] = []
    for fp in get_board().get_footprints():
        ref = str(fp.reference_field.text.value)
        definition = getattr(fp, "definition", None)
        if definition is None:
            continue
        for pad in getattr(definition, "pads", ()):
            pad_entries.append((cast(_PadLike, pad), ref))
    return pad_entries


def _page_size(requested: int) -> int:
    if requested < 1:
        raise ValueError("page_size must be at least 1.")
    return min(requested, get_config().max_items_per_response)


def _paginate[T](items: Iterable[T], *, page: int, page_size: int) -> tuple[list[T], int, int]:
    if page < 1:
        raise ValueError("page must be at least 1.")
    normalized_page_size = _page_size(page_size)
    collected = list(items)
    total = len(collected)
    if total == 0:
        return [], 0, 0
    page_count = max(math.ceil(total / normalized_page_size), 1)
    if page > page_count:
        return [], total, page_count
    start = (page - 1) * normalized_page_size
    stop = start + normalized_page_size
    return collected[start:stop], total, page_count


def _matches_layer_filter(layer: int, filter_layer: str) -> bool:
    if not filter_layer:
        return True
    board_layer_name = BoardLayer.Name(layer)
    if board_layer_name.startswith("BL_"):
        board_layer_name = board_layer_name[3:]
    return resolve_layer_name(filter_layer) == resolve_layer_name(board_layer_name)


def _matches_layer_filter_name(layer_name: str, filter_layer: str) -> bool:
    """Headless variant of :func:`_matches_layer_filter` that takes a layer name
    string (as found in a parsed ``.kicad_pcb`` block) instead of an integer
    enum value. Used by file-based readers when no live ``BoardLayer`` enum is
    available."""
    if not filter_layer:
        return True
    return resolve_layer_name(filter_layer) == resolve_layer_name(layer_name)


def _find_net(name: str) -> Net:
    """Resolve a net name to the live ``Net`` instance on the active board.

    Pre-fix this constructed a bare ``Net()`` carrying only the requested
    name — no proto code, no real linkage — so callers assigning the result
    to ``track.net`` / ``via.net`` / ``zone.net`` ended up with a ghost net
    that didn't match any net on the board. KiCad either silently mis-routed
    or auto-allocated a stray net, both of which produce broken DRC.

    The lookup walks ``board.get_nets()``. A typo or bogus name raises
    :class:`ValueError` so the failure surfaces immediately instead of
    leaking through as a silent net-mis-assignment downstream.
    """
    board = get_board()
    for net in cast(Iterable[Net], board.get_nets()):
        if net.name == name:
            return net
    raise ValueError(
        f"Net '{name}' was not found on the active board. "
        f"Use pcb_get_nets() to list available net names."
    )


def _board_file_layer_name(layer_name: str) -> str:
    canonical = resolve_layer_name(layer_name)
    return canonical.replace("_", ".")


def _is_copper_stackup_layer(layer: StackupLayerSpec) -> bool:
    normalized_name = layer.name.replace(".", "_")
    material = layer.material.casefold()
    return (normalized_name in CANONICAL_LAYER_NAMES and normalized_name.endswith("_Cu")) or (
        material == "copper"
    )


def _indent_block(block: str, level: int) -> str:
    prefix = "\t" * level
    return "\n".join(f"{prefix}{line}" for line in block.strip().splitlines())


def _replace_or_append_root_block(content: str, keyword: str, block: str) -> str:
    normalized = _normalize_board_content(content)
    replacement = _indent_block(block, 1)
    match = re.search(rf"(?m)^\s*\({re.escape(keyword)}\b", normalized)
    if match is None:
        return _append_board_blocks(normalized, [block])
    existing, length = _extract_block(normalized, match.start())
    if not existing:
        return _append_board_blocks(normalized, [block])
    return normalized[: match.start()] + replacement + normalized[match.start() + length :]


def _replace_or_append_child_block(parent_block: str, keyword: str, child_block: str) -> str:
    replacement = _indent_block(child_block, 2)
    match = re.search(rf"(?m)^\s*\({re.escape(keyword)}\b", parent_block)
    if match is not None:
        existing, length = _extract_block(parent_block, match.start())
        if existing:
            return (
                parent_block[: match.start()] + replacement + parent_block[match.start() + length :]
            )

    insert_at = parent_block.rfind(")")
    if insert_at == -1:
        raise ValueError("Unable to update the board setup block.")
    before = parent_block[:insert_at].rstrip()
    after = parent_block[insert_at:]
    return f"{before}\n{replacement}\n\t{after.lstrip()}"


def _stackup_state_path() -> Path:
    return get_config().ensure_output_dir() / STACKUP_STATE_FILE


def _write_stackup_state(layers: list[StackupLayerSpec]) -> Path:
    """Save the stackup profile in one step, so a failure never leaves half a file."""
    from ..utils.files import write_atomic

    path = _stackup_state_path()
    write_atomic(path, json.dumps([layer.model_dump() for layer in layers], indent=2))
    return path


def _load_stackup_state() -> list[StackupLayerSpec] | None:
    path = _stackup_state_path()
    if not path.exists():
        return None
    payload = cast(list[dict[str, Any]], json.loads(path.read_text(encoding="utf-8")))
    return [StackupLayerSpec.model_validate(item) for item in payload]


def _stackup_specs_from_board() -> list[StackupLayerSpec] | None:
    if not _board_is_open():
        return None

    stackup = get_board().get_stackup()
    specs: list[StackupLayerSpec] = []
    for index, layer in enumerate(getattr(stackup, "layers", [])):
        raw_layer = getattr(layer, "layer", "")
        if isinstance(raw_layer, int):
            name = BoardLayer.Name(raw_layer).removeprefix("BL_")
        else:
            name = str(raw_layer or f"dielectric_{index}")
        normalized_name = name.replace(".", "_")
        thickness_nm = int(getattr(layer, "thickness", 0))
        material = str(getattr(layer, "material_name", "") or "")
        if not material:
            material = "Copper" if normalized_name.endswith("_Cu") else "FR4"
        layer_type = str(getattr(layer, "type_name", "") or getattr(layer, "type", "") or "")
        if not layer_type:
            layer_type = "signal" if normalized_name.endswith("_Cu") else "dielectric"
        spec_kwargs: dict[str, Any] = {
            "name": normalized_name if normalized_name in CANONICAL_LAYER_NAMES else name,
            "type": layer_type,
            "thickness_mm": nm_to_mm(thickness_nm) if thickness_nm else 0.18,
            "material": material,
        }
        epsilon_r = getattr(layer, "epsilon_r", None)
        if isinstance(epsilon_r, int | float) and epsilon_r != 0:
            spec_kwargs["epsilon_r"] = float(epsilon_r)
        loss_tangent = getattr(layer, "loss_tangent", None)
        if isinstance(loss_tangent, int | float) and loss_tangent != 0:
            spec_kwargs["loss_tangent"] = float(loss_tangent)
        specs.append(StackupLayerSpec.model_validate(spec_kwargs))
    return specs or None


def _parse_stackup_specs_from_board_text(content: str) -> list[StackupLayerSpec] | None:
    match = re.search(r"(?m)^\s*\(setup\b", content)
    if match is None:
        return None
    setup_block, _ = _extract_block(content, match.start())
    stackup_match = re.search(r"(?m)^\s*\(stackup\b", setup_block)
    if stackup_match is None:
        return None
    stackup_block, _ = _extract_block(setup_block, stackup_match.start())
    if not stackup_block:
        return None

    specs: list[StackupLayerSpec] = []
    cursor = 0
    while cursor < len(stackup_block):
        layer_match = re.search(r"(?m)^\s*\(layer\b", stackup_block[cursor:])
        if layer_match is None:
            break
        start = cursor + layer_match.start()
        layer_block, length = _extract_block(stackup_block, start)
        if not layer_block:
            break
        cursor = start + length
        stripped = layer_block.lstrip()
        quoted = re.match(r'\(layer\s+"([^"]+)"\s+(\d+)', stripped)
        dielectric = re.match(r"\(layer\s+dielectric\s+(\d+)", stripped)
        if quoted is not None:
            layer_name = resolve_layer_name(quoted.group(1))
        elif dielectric is not None:
            layer_name = f"dielectric_{dielectric.group(1)}"
        else:
            continue

        type_match = re.search(r'\(type\s+"([^"]+)"\)', layer_block)
        thickness_match = re.search(rf"\(thickness\s+({FLOAT_PATTERN})\)", layer_block)
        if thickness_match is None:
            continue
        material_match = re.search(r'\(material\s+"([^"]+)"\)', layer_block)
        epsilon_match = re.search(rf"\(epsilon_r\s+({FLOAT_PATTERN})\)", layer_block)
        loss_match = re.search(rf"\(loss_tangent\s+({FLOAT_PATTERN})\)", layer_block)
        epsilon_text = epsilon_match.group(1) if epsilon_match is not None else None
        loss_text = loss_match.group(1) if loss_match is not None else None

        specs.append(
            StackupLayerSpec.model_validate(
                {
                    "name": layer_name,
                    "type": type_match.group(1) if type_match else "signal",
                    "thickness_mm": float(thickness_match.group(1)),
                    "material": material_match.group(1) if material_match else "FR4",
                    "epsilon_r": float(epsilon_text) if epsilon_text is not None else None,
                    "loss_tangent": float(loss_text) if loss_text is not None else None,
                }
            )
        )
    return specs or None


def _current_stackup_specs() -> list[StackupLayerSpec]:
    if (board_specs := _stackup_specs_from_board()) is not None:
        return board_specs
    if (state_specs := _load_stackup_state()) is not None:
        return state_specs
    board_text = _get_pcb_file_for_sync().read_text(encoding="utf-8", errors="ignore")
    if (parsed_specs := _parse_stackup_specs_from_board_text(board_text)) is not None:
        return parsed_specs
    raise ValueError(
        "No stackup data is available. Configure one with pcb_set_stackup() "
        "or open the board in KiCad."
    )


def _total_stackup_thickness_mm(layers: list[StackupLayerSpec]) -> float:
    return round(sum(layer.thickness_mm for layer in layers), 4)


def _render_general_block(total_thickness_mm: float) -> str:
    return f"(general\n\t(thickness {total_thickness_mm:.4f})\n)"


def _render_stackup_layer_block(layer: StackupLayerSpec, order: int) -> str:
    if _is_copper_stackup_layer(layer):
        header = f'(layer "{_board_file_layer_name(layer.name)}" {order}'
    else:
        header = f"(layer dielectric {order}"
    lines = [
        header,
        f'\t(type "{layer.type}")',
        f"\t(thickness {layer.thickness_mm:.4f})",
        f'\t(material "{layer.material}")',
    ]
    if layer.epsilon_r is not None:
        lines.append(f"\t(epsilon_r {layer.epsilon_r:.4f})")
    if layer.loss_tangent is not None:
        lines.append(f"\t(loss_tangent {layer.loss_tangent:.4f})")
    lines.append(")")
    return "\n".join(lines)


def _render_stackup_block(layers: list[StackupLayerSpec]) -> str:
    blocks = [_render_stackup_layer_block(layer, order) for order, layer in enumerate(layers)]
    rendered_layers = "\n".join(_indent_block(block, 1) for block in blocks)
    return (
        f'(stackup\n{rendered_layers}\n\t(copper_finish "None")\n\t(dielectric_constraints no)\n)'
    )


def _copper_layer_order(layer_name: str) -> int:
    canonical = resolve_layer_name(layer_name)
    if canonical not in _COPPER_LAYER_SEQUENCE:
        raise ValueError(f"Layer '{layer_name}' is not a copper routing layer.")
    return _COPPER_LAYER_SEQUENCE.index(canonical)


def _configure_layer_via(via: Via, *, from_layer: str, to_layer: str) -> None:
    start_layer = resolve_layer(from_layer)
    end_layer = resolve_layer(to_layer)
    via.padstack.proto.ClearField("layers")
    layer_container = cast(Any, via.padstack.layers)
    layer_container.extend([start_layer, end_layer])
    via.padstack.drill.start_layer = start_layer
    via.padstack.drill.end_layer = end_layer


def _impedance_context_for_layer(
    specs: list[StackupLayerSpec],
    layer_name: str,
) -> tuple[TraceType, float, float, float]:
    canonical = resolve_layer_name(layer_name)
    target_index = next(
        (index for index, layer in enumerate(specs) if layer.name.replace(".", "_") == canonical),
        None,
    )
    if target_index is None:
        available = ", ".join(layer.name for layer in specs)
        raise ValueError(f"Layer '{layer_name}' was not found in the current stackup: {available}")

    copper_indices = [index for index, layer in enumerate(specs) if _is_copper_stackup_layer(layer)]
    target = specs[target_index]
    previous_dielectric = next(
        (
            specs[index]
            for index in range(target_index - 1, -1, -1)
            if not _is_copper_stackup_layer(specs[index])
        ),
        None,
    )
    next_dielectric = next(
        (
            specs[index]
            for index in range(target_index + 1, len(specs))
            if not _is_copper_stackup_layer(specs[index])
        ),
        None,
    )
    adjacent_dielectrics = [
        layer for layer in (previous_dielectric, next_dielectric) if layer is not None
    ]
    if not adjacent_dielectrics:
        raise ValueError(
            "The current stackup does not define dielectric spacing around that layer."
        )

    is_outer = target_index in {copper_indices[0], copper_indices[-1]}
    if is_outer:
        dielectric = previous_dielectric or next_dielectric
        if dielectric is None:
            raise ValueError(
                "The current stackup does not define dielectric spacing around that layer."
            )
        trace_type: TraceType = "microstrip"
        height_mm = dielectric.thickness_mm
        er = dielectric.epsilon_r or 4.2
    else:
        trace_type = "stripline"
        height_mm = sum(layer.thickness_mm for layer in adjacent_dielectrics) / len(
            adjacent_dielectrics
        )
        er_values = [layer.epsilon_r or 4.2 for layer in adjacent_dielectrics]
        er = sum(er_values) / len(er_values)

    copper_oz = target.thickness_mm / copper_thickness_mm(1.0)
    return trace_type, height_mm, er, max(copper_oz, 0.1)


def _required_creepage_mm(
    voltage_v: float,
    pollution_degree: int,
    material_group: int,
) -> float:
    base_table: dict[int, list[tuple[float, float]]] = {
        1: [(50.0, 0.2), (100.0, 0.4), (150.0, 0.6), (300.0, 1.2), (600.0, 2.4)],
        2: [(50.0, 0.6), (100.0, 1.0), (150.0, 1.5), (300.0, 2.5), (600.0, 5.0)],
        3: [(50.0, 1.0), (100.0, 1.5), (150.0, 2.5), (300.0, 4.0), (600.0, 8.0)],
        4: [(50.0, 1.6), (100.0, 2.5), (150.0, 4.0), (300.0, 6.3), (600.0, 12.5)],
    }
    group_multiplier = {1: 0.8, 2: 0.9, 3: 1.0, 4: 1.1}
    table = base_table[pollution_degree]
    required_mm = table[-1][1]
    for threshold_v, creepage_mm in table:
        if voltage_v <= threshold_v:
            required_mm = creepage_mm
            break
    if voltage_v > table[-1][0]:
        required_mm += ((voltage_v - table[-1][0]) / 100.0) * 1.5
    return round(required_mm * group_multiplier[material_group], 3)


def _apply_stackup_to_board(content: str, layers: list[StackupLayerSpec]) -> str:
    updated = _replace_or_append_root_block(
        content,
        "general",
        _render_general_block(_total_stackup_thickness_mm(layers)),
    )
    stackup_block = _render_stackup_block(layers)
    match = re.search(r"(?m)^\s*\(setup\b", updated)
    if match is None:
        setup_block = "(setup\n" + _indent_block(stackup_block, 1) + "\n)"
        return _replace_or_append_root_block(updated, "setup", setup_block)

    existing_setup, _ = _extract_block(updated, match.start())
    refreshed_setup = _replace_or_append_child_block(existing_setup, "stackup", stackup_block)
    return _replace_or_append_root_block(updated, "setup", refreshed_setup)


def _find_footprint_by_reference(reference: str) -> _FootprintLike | None:
    board = get_board()
    for footprint in cast(Iterable[_FootprintLike], board.get_footprints()):
        if footprint.reference_field.text.value == reference:
            return footprint
    return None


def net_name_matcher(
    patterns: list[str], net_names: Iterable[str] = ()
) -> Callable[[str], str | None]:
    """A function giving the pattern a net name matches, or None.

    A name is matched exactly as written, upper and lower case included. Only ``*``
    (any run of characters) and ``?`` (one character) are wildcards; every other
    character stands for itself, so "D[0]" is that net and not also "D0". A pattern
    that is itself one of ``net_names`` means that net alone, whatever it contains.
    """
    literal = set(patterns) & set(net_names)
    compiled = [
        (
            pattern,
            re.compile(
                "".join(
                    ".*" if char == "*" else "." if char == "?" else re.escape(char)
                    for char in pattern
                ),
                re.DOTALL,
            ),
        )
        for pattern in patterns
        if pattern not in literal
    ]

    def match(name: str) -> str | None:
        if name in literal:
            return name
        for pattern, expression in compiled:
            if expression.fullmatch(name):
                return pattern
        return None

    return match


def delete_items_confirmed(
    item_ids: list[str],
    transaction: Callable[[], Any],
) -> tuple[list[str], list[str], list[str], str]:
    """Ask KiCad to delete the items and read its answer for each.

    Returns the ids it confirmed as deleted, the ones it refused (with the reason),
    the ones it did not answer for, and the request's own status when not OK ("").
    kipy's remove_items_by_id drops this answer.
    """
    from kipy.proto.common.commands.editor_commands_pb2 import (
        DeleteItems,
        DeleteItemsResponse,
        ItemDeletionStatus,
    )
    from kipy.proto.common.types import KIID
    from kipy.proto.common.types.base_types_pb2 import ItemRequestStatus

    command = DeleteItems()
    for item_id in item_ids:
        kiid = KIID()
        kiid.value = item_id
        command.item_ids.append(kiid)
    with transaction() as board:
        command.header.document.CopyFrom(board.document)
        response = board.client.send(command, DeleteItemsResponse)
    status = {result.id.value: result.status for result in response.deleted_items}
    deleted = [i for i in item_ids if status.get(i) == ItemDeletionStatus.IDS_OK]
    refused = [
        f"{i} ({ItemDeletionStatus.Name(status[i])})"
        for i in item_ids
        if i in status and status[i] != ItemDeletionStatus.IDS_OK
    ]
    unconfirmed = [i for i in item_ids if i not in status]
    request = (
        ""
        if response.status == ItemRequestStatus.IRS_OK
        else ItemRequestStatus.Name(response.status)
    )
    return deleted, refused, unconfirmed, request


def create_items_confirmed(
    items: list[Any],
    transaction: Callable[[], Any],
) -> tuple[list[bool], list[str]]:
    """Ask KiCad to create the items and read its answer for each.

    Returns, item by item, whether KiCad confirmed it, and why not for the rest
    (one text per item, or one for the request). An item KiCad did not answer for
    is not confirmed. kipy's create_items drops these statuses.
    """
    from kipy.proto.common.commands.editor_commands_pb2 import (
        CreateItems,
        CreateItemsResponse,
        ItemStatusCode,
    )
    from kipy.proto.common.types.base_types_pb2 import ItemRequestStatus
    from kipy.util.proto import pack_any

    command = CreateItems()
    command.items.extend(pack_any(item.proto) for item in items)
    with transaction() as board:
        command.header.document.CopyFrom(board.document)
        response = board.client.send(command, CreateItemsResponse)
    problems: list[str] = []
    if response.status != ItemRequestStatus.IRS_OK:
        problems.append(f"request {ItemRequestStatus.Name(response.status)}")
    # KiCad answers in the order of the request.
    results = list(response.created_items)
    confirmed = [False] * len(items)
    for index, result in enumerate(results[: len(items)]):
        if result.status.code == ItemStatusCode.ISC_OK:
            confirmed[index] = True
        else:
            reason = result.status.error_message or ItemStatusCode.Name(result.status.code)
            problems.append(reason)
    if len(results) < len(items):
        problems.append(f"{len(items) - len(results)} item(s) not answered for")
    return confirmed, problems


UPDATE_OK, UPDATE_REFUSED, UPDATE_UNANSWERED = "ok", "refused", "unanswered"


def update_items_confirmed(
    items: list[Any],
    transaction: Callable[[], Any],
) -> tuple[list[str], list[str]]:
    """Ask KiCad to update the items and read its answer for each.

    Returns, item by item, UPDATE_OK, UPDATE_REFUSED (KiCad said no; the item is
    unchanged) or UPDATE_UNANSWERED (no answer that names the item; it may or may
    not have changed), and texts saying why for the rest. KiCad echoes a refused
    item back with a status, and kipy's update_items drops that status, so its
    returned list cannot tell a refusal from a success.
    """
    from google.protobuf.message import DecodeError  # type: ignore[import-untyped]
    from kipy.proto.common.commands.editor_commands_pb2 import (
        ItemStatusCode,
        UpdateItems,
        UpdateItemsResponse,
    )
    from kipy.proto.common.types.base_types_pb2 import ItemRequestStatus
    from kipy.util.proto import pack_any

    if not items:
        return [], []
    command = UpdateItems()
    command.items.extend(pack_any(item.proto) for item in items)
    with transaction() as board:
        command.header.document.CopyFrom(board.document)
        response = board.client.send(command, UpdateItemsResponse)
    problems: list[str] = []
    states = [UPDATE_UNANSWERED] * len(items)
    if response.status == ItemRequestStatus.IRS_UNKNOWN:
        problems.append("KiCad gave no status for the request")
        return states, problems
    if response.status != ItemRequestStatus.IRS_OK:
        # The whole request was turned down: nothing was applied.
        problems.append(f"request {ItemRequestStatus.Name(response.status)}")
        return [UPDATE_REFUSED] * len(items), problems
    results = list(response.updated_items)
    if len(results) != len(items):
        problems.append(f"KiCad answered for {len(results)} of {len(items)} item(s)")
    position = {item.proto.id.value: index for index, item in enumerate(items)}
    answers: dict[int, list[Any]] = {}
    for result in results:
        echoed = type(items[0].proto)()
        try:
            unpacked = result.item.Unpack(echoed)
        except DecodeError:
            unpacked = False
        index = position.get(echoed.id.value) if unpacked else None
        if index is None:
            problems.append("an answer names no item that was sent")
            continue
        answers.setdefault(index, []).append(result.status)
    for index, statuses in answers.items():
        if len(statuses) > 1:
            problems.append(f"item {index + 1}: KiCad answered {len(statuses)} times")
            continue
        code = statuses[0].code
        if code == ItemStatusCode.ISC_OK:
            states[index] = UPDATE_OK
        elif code == ItemStatusCode.ISC_UNKNOWN:
            problems.append(f"item {index + 1}: no status")
        else:
            states[index] = UPDATE_REFUSED
            reason = statuses[0].error_message or ItemStatusCode.Name(code)
            problems.append(f"item {index + 1}: {reason}")
    return states, problems


def stub_reach(
    grid: dict[str, Any],
    layer_name: str,
    pad_nm: tuple[int, int],
    unit: tuple[int, int],
    stub_limit_nm: int,
    via_target_nm: int = 0,
    via_limit_nm: int = 0,
) -> tuple[int, bool, bool]:
    """How far a straight stub may run out of a pad, on a clearance map's own samples.

    ``unit`` is the direction, (+-1, 0) or (0, +-1). Returns the distance from the pad
    centre (nm) of the furthest usable sample, and whether a via fits there. The
    distance is always that of a sampled point, so what is drawn is what was tested.
    Every sample from the pad centre outward is tested, not only those past the pad.
    When the map is not lined up with the pad (a whole-board map), the stub's own
    line is not sampled: the two grid lines either side of it must both be clear,
    which is a close check for a track but not a proof, and no via is offered.

    A via is looked for from ``via_target_nm`` to ``via_limit_nm`` (0 = no via);
    without one the stub stops at ``stub_limit_nm``. The third value says whether
    the map was lined up with the pad, so that the stub's own line was tested.
    """
    cell = int(grid["cell_nm"])
    origin_x, origin_y = grid["origin_nm"]
    columns, rows = int(grid["columns"]), int(grid["rows"])
    blocked = grid["blocked"][layer_name]
    via_blocked = grid.get("via_blocked") or b""
    along_x = unit[0] != 0
    sign = unit[0] if along_x else unit[1]
    centre = (pad_nm[0] - origin_x) if along_x else (pad_nm[1] - origin_y)
    lateral = (pad_nm[1] - origin_y) if along_x else (pad_nm[0] - origin_x)
    count_along, count_lateral = (columns, rows) if along_x else (rows, columns)
    low = lateral // cell
    exact = lateral % cell == 0
    laterals = [low] if exact else [low, low + 1]
    if any(not 0 <= index < count_lateral for index in laterals):
        return 0, False, exact

    def cells(step: int) -> list[int]:
        return [
            (index * columns + step) if along_x else (step * columns + index) for index in laterals
        ]

    # The sample at the pad centre, or the first one behind it.
    step = centre // cell if sign > 0 else -((-centre) // cell)
    plain = 0
    limit = max(stub_limit_nm, via_limit_nm)
    while 0 <= step < count_along:
        distance = sign * (step * cell - centre)
        if distance > limit:
            break
        here = cells(step)
        if any(blocked[index] for index in here):
            break
        if 0 <= distance <= stub_limit_nm:
            plain = distance
        if (
            via_limit_nm
            and exact
            and distance >= via_target_nm
            and len(via_blocked) > max(here)
            and not any(via_blocked[index] for index in here)
        ):
            return distance, True, exact
        step += sign
    return plain, False, exact


def _format_selection_id(item: object) -> str:
    """The item's whole UUID: pcb_delete_items and the other tools that take an id
    need all of it."""
    return str(getattr(getattr(item, "id", None), "value", "") or "")


def _validate_board_text(content: str) -> None:
    depth = 0
    in_string = False
    escaped = False
    for char in content:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                break
    if depth != 0 or in_string:
        raise ValueError("Refusing to write an invalid PCB file with unbalanced parentheses.")


def _pcb_path_for_sync() -> Path:
    """The board file file-based tools work on, without creating it.

    The configured board, else the project's ``<name>.kicad_pcb``.
    """
    cfg = get_config()
    if cfg.pcb_file is not None:
        return Path(cfg.pcb_file)
    if cfg.project_file is not None:
        path = cfg.project_file.with_suffix(".kicad_pcb")
        cfg.pcb_file = path
        return path
    raise ValueError(
        "No PCB file is configured. Call kicad_set_project() or set KICAD_MCP_PCB_FILE."
    )


def _get_pcb_file_for_sync() -> Path:
    """:func:`_pcb_path_for_sync`, created as an empty board when it does not exist."""
    path = _pcb_path_for_sync()
    try:
        # "x": never truncate a board that appeared since the check.
        with path.open("x", encoding="utf-8") as handle:
            handle.write(_default_board_text())
    except FileExistsError:
        pass
    return path


def run_auto_refill_zones() -> str:
    """Module-level zone refill — callable from project_auto_fix_loop.

    Tries to refill all copper zones via KiCad IPC.  Gracefully returns an
    informational message (not an exception) when no KiCad session is running,
    so the auto-fix loop can continue to the next gate without aborting.
    """
    from ..connection import KiCadConnectionError
    from ..connection import get_board as _get_board

    try:
        board = _get_board()
        board.refill_zones(block=True, max_poll_seconds=60.0)
        return f"Zones refilled successfully. {_PERSISTENCE_HINT}"
    except KiCadConnectionError:
        return (
            "Zone refill skipped — KiCad is not running. "
            "Open the PCB in KiCad and run Edit > Fill All Zones (B) manually."
        )
    except Exception as exc:
        return f"Zone refill failed: {exc}"


class BoardFileOpenError(ValueError):
    """The board file may be open in KiCad, so writing it was refused."""


def _refuse_if_board_file_open(operation: str = "board file edit") -> None:
    """Raise :class:`BoardFileOpenError` unless KiCad is known not to have the board open."""
    if _board_file_may_be_open():
        raise BoardFileOpenError(
            f"Refusing the {operation}: the board file may be open in KiCad, whose next "
            "save would undo it. Close the board in KiCad first, or rerun with "
            "allow_open_board=True where the tool offers it, to have KiCad reload the file."
        )


def _transactional_board_write(
    mutator: Callable[[str], str], *, allow_open_board: bool = False
) -> str:
    """Rewrite the configured board file through ``mutator``.

    Refused while KiCad may have the board open, unless the caller has the user's
    ``allow_open_board=True`` and reloads the board in KiCad afterwards.
    """
    if not allow_open_board:
        _refuse_if_board_file_open()
    board_file = _get_pcb_file_for_sync()
    current = _normalize_board_content(board_file.read_text(encoding="utf-8", errors="ignore"))
    updated = mutator(current)
    _validate_board_text(updated)
    with NamedTemporaryFile("w", encoding="utf-8", delete=False, dir=board_file.parent) as handle:
        handle.write(updated)
        temp_path = Path(handle.name)
    temp_path.replace(board_file)
    clear_ttl_cache()
    return str(board_file)


def _format_layer_breakdown(layer_counts: dict[str, int]) -> str:
    """Render a ``{'F.Cu': 8, 'B.Cu': 4}`` breakdown as ``8 on F.Cu, 4 on B.Cu``.

    Sorted by descending count so the dominant layer shows first.
    """
    sorted_layers = sorted(layer_counts.items(), key=lambda item: (-item[1], item[0]))
    return ", ".join(f"{count} on {layer}" for layer, count in sorted_layers)


def _limiting_segment(segments: list[TrackSegment]) -> TrackSegment:
    """Pick the segment with the smallest width — that's the ampacity bottleneck.

    Ties broken by layer name (deterministic for snapshot tests).
    """
    return min(segments, key=lambda seg: (seg.width_mm, seg.layer))


def _resolve_read_source() -> tuple[Path | None, bool]:
    """Decide whether a read-only ``pcb_get_*`` tool should use live IPC or
    parse from the configured project's ``.kicad_pcb`` on disk.

    Returns ``(pcb_path, use_live)``:
    - ``pcb_path`` is the configured PCB file path, or ``None`` if no
      project is configured AND a board IS open (live-only mode).
    - ``use_live`` is ``True`` when the live-IPC path should be used.

    Raises ``ValueError`` (via ``_get_pcb_file_for_sync``) only when no
    project is configured AND no board is open — there's no data source.
    """
    try:
        pcb_path: Path | None = _get_pcb_file_for_sync()
    except ValueError:
        pcb_path = None

    if _board_is_open():
        use_live = pcb_path is None or _live_board_matches_configured(pcb_path)
    else:
        if pcb_path is None:
            raise ValueError(
                "No PCB file is configured. Call kicad_set_project() or set KICAD_MCP_PCB_FILE."
            )
        use_live = False
    return pcb_path, use_live


def _live_board_matches_configured(pcb_path: Path) -> bool:
    """Decide whether the running pcbnew has the configured project open.

    ``kipy.board.Board.name`` returns the **basename** of the board file
    (e.g. ``"junction.kicad_pcb"``), NOT a full path — verified against
    ``kipy/board.py`` and the upstream ``board_filename`` proto spec.
    So we compare basenames only.

    When the open board's identity can't be determined (mock boards in
    tests, IPC returning an empty / unexpected value), we **default to
    True**. The headless file-parse fallback is meant for the deliberate
    "configured a different project than what pcbnew has open" case;
    falling to it on ambiguity would silently bypass mocks in existing
    integration tests and hide real IPC data.
    """
    try:
        live_name = str(get_board().name)
    except Exception as exc:  # noqa: BLE001 - any IPC weirdness => stay live
        logger.debug("board_name_unavailable", error=str(exc))
        return True
    # Only attempt the basename comparison if the IPC reply looks like an
    # actual .kicad_pcb filename. Mock boards in tests, partially-initialized
    # IPC state, or future kipy versions that change the field shape can all
    # return strings that don't (e.g. ``"<MagicMock ...>"``). Treat anything
    # that isn't recognisably a PCB filename as "trust the live board" —
    # the alternative is silently dropping mock-injected board state in
    # existing integration tests.
    if not live_name or not live_name.lower().endswith(".kicad_pcb"):
        return True
    return Path(live_name).name == pcb_path.name


def _board_is_open() -> bool:
    """Whether the configured board can be read and edited live through KiCad."""
    try:
        get_board()
    except (KiCadConnectionError, OSError) as exc:
        logger.debug("board_not_open", error=str(exc))
        return False
    return True


def _board_file_may_be_open() -> bool:
    """True unless the configured board file is known not to be open in a KiCad.

    A file-based edit may only write the board when KiCad is not running, lists no
    board, or positively has another file open, and no KiCad holds the board's lock
    file. A board that cannot be told apart from the configured one, or a KiCad that
    does not answer, counts as open: its next save would undo the edit.
    """
    from ..connection import open_board_relation
    from ..ipc.project_match import lock_file

    relation = open_board_relation()
    if relation not in ("closed", "different"):
        return True
    try:
        pcb_file: Path | None = _pcb_path_for_sync()  # the file a writer would write
    except ValueError:
        pcb_file = None
    locked = pcb_file is not None and lock_file(pcb_file).exists()
    if locked:
        logger.debug("board_locked_by_kicad", board=str(pcb_file))
    return locked


def _reload_board_after_file_sync() -> str:
    try:
        board = get_board()
    except (KiCadConnectionError, OSError) as exc:
        logger.debug("board_reload_skipped", error=str(exc))
        return "The PCB file was updated. Reload it manually in KiCad if needed."

    try:
        revert = cast(Callable[[], None], board.revert)
        revert()
        return "The PCB file was updated and KiCad was asked to reload it."
    except Exception as exc:
        logger.debug("board_reload_after_sync_failed", error=str(exc))
        return "The PCB file was updated. Reload it manually in KiCad if needed."


def _footprint_size_from_assignment(assignment: str) -> tuple[float, float]:
    library, footprint = _split_footprint_assignment(assignment)
    path = _footprint_file(library, footprint)
    if not path.exists():
        raise FileNotFoundError(f"Footprint '{assignment}' was not found.")
    return _bbox_from_block(path.read_text(encoding="utf-8", errors="ignore"))


def _footprint_pad_numbers_from_assignment(assignment: str) -> list[str]:
    library, footprint = _split_footprint_assignment(assignment)
    path = _footprint_file(library, footprint)
    if not path.exists():
        raise FileNotFoundError(f"Footprint '{assignment}' was not found.")
    block = path.read_text(encoding="utf-8", errors="ignore")
    pad_numbers: list[str] = []
    for pad_block in _iter_blocks(block, "pad"):
        match = re.match(rf"\(pad\s+{STRING_PATTERN}", pad_block.lstrip())
        if match is None or not match.group(1):
            continue
        pad_numbers.append(match.group(1))
    return pad_numbers


def _schematic_pad_net_summary(
    components: list[dict[str, Any]],
    net_map: dict[tuple[str, str], str],
) -> dict[str, Any]:
    total_pads = 0
    named_pads = 0
    unresolved_refs: list[str] = []
    fully_named_refs = 0
    partial_refs = 0
    for component in components:
        reference = str(component["reference"])
        pad_numbers = _footprint_pad_numbers_from_assignment(str(component["footprint"]))
        if not pad_numbers:
            continue
        unresolved_count = 0
        for pad_number in pad_numbers:
            total_pads += 1
            if net_map.get((reference, pad_number)):
                named_pads += 1
            else:
                unresolved_count += 1
        if unresolved_count == 0:
            fully_named_refs += 1
        else:
            partial_refs += 1
        if unresolved_count:
            unresolved_refs.append(
                f"{reference} ({unresolved_count}/{len(pad_numbers)} pad(s) without net names)"
            )
    coverage_pct = round((named_pads / total_pads) * 100, 1) if total_pads else 100.0
    if total_pads == 0:
        quality = "UNKNOWN"
    elif named_pads == total_pads:
        quality = "CLEAN"
    elif coverage_pct >= 50.0:
        quality = "DEGRADED"
    else:
        quality = "POOR"
    return {
        "total_pads": total_pads,
        "named_pads": named_pads,
        "no_net_pads": total_pads - named_pads,
        "coverage_pct": coverage_pct,
        "quality": quality,
        "fully_named_refs": fully_named_refs,
        "partial_refs": partial_refs,
        "unresolved_refs": unresolved_refs,
    }


def _replace_root_at(block: str, *, x_mm: float, y_mm: float, rotation: int) -> str:
    lines = block.splitlines()
    for index, line in enumerate(lines[:20]):
        match = re.match(
            rf"(\s*)\(at\s+{FLOAT_PATTERN}\s+{FLOAT_PATTERN}(?:\s+{FLOAT_PATTERN})?\)",
            line,
        )
        if match:
            indent = match.group(1)
            lines[index] = f"{indent}(at {x_mm:.4f} {y_mm:.4f} {rotation})"
            return "\n".join(lines)
    return _inject_root_placement(block, x_mm=x_mm, y_mm=y_mm, rotation=rotation)


def _collect_occupied_boxes(
    footprints: dict[str, dict[str, Any]],
    *,
    exclude_refs: set[str] | None = None,
) -> list[dict[str, float]]:
    excluded = exclude_refs or set()
    return [
        {
            "x_mm": float(entry["x_mm"]),
            "y_mm": float(entry["y_mm"]),
            "width_mm": float(entry["width_mm"]),
            "height_mm": float(entry["height_mm"]),
        }
        for reference, entry in footprints.items()
        if reference not in excluded and entry["x_mm"] is not None and entry["y_mm"] is not None
    ]


def _guard_file_based_board_edit(operation: str, allow_open_board: bool) -> str | None:
    if _board_file_may_be_open() and not allow_open_board:
        return (
            f"Refusing file-based {operation} while a board is open in KiCad. "
            "Close the board first, or rerun with allow_open_board=True if you want "
            "KiCad to reload the updated file from disk."
        )
    return None


def _finalize_file_based_board_edit(allow_open_board: bool) -> str:
    if allow_open_board and _board_is_open():
        return _reload_board_after_file_sync()
    return "The PCB file was updated. Reload it manually in KiCad if needed."


def _strategy_board_positions(
    components: list[dict[str, Any]],
    payload: AutoPlaceBySchematicInput,
    occupied_boxes: list[dict[str, float]],
) -> dict[str, tuple[float, float]]:
    sync_payload = SyncPcbFromSchematicInput(
        origin_x_mm=payload.origin_x_mm,
        origin_y_mm=payload.origin_y_mm,
        scale_x=payload.scale_x,
        scale_y=payload.scale_y,
        grid_mm=payload.grid_mm,
        allow_open_board=payload.allow_open_board,
    )
    if payload.strategy == "cluster":
        return _planned_board_positions(components, sync_payload, occupied_boxes)

    positions: dict[str, tuple[float, float]] = {}
    occupied = list(occupied_boxes)
    ordered = sorted(components, key=lambda item: str(item["reference"]))

    if payload.strategy == "linear":
        cursor_x_mm = payload.origin_x_mm
        base_y_mm = payload.origin_y_mm
        for component in ordered:
            width_mm, height_mm = _footprint_size_from_assignment(str(component["footprint"]))
            resolved_x_mm, resolved_y_mm = _find_open_position(
                cursor_x_mm,
                base_y_mm,
                width_mm,
                height_mm,
                sync_payload,
                occupied,
            )
            positions[str(component["reference"])] = (resolved_x_mm, resolved_y_mm)
            occupied.append(
                {
                    "x_mm": resolved_x_mm,
                    "y_mm": resolved_y_mm,
                    "width_mm": width_mm,
                    "height_mm": height_mm,
                }
            )
            cursor_x_mm = resolved_x_mm + width_mm + payload.grid_mm + PLACEMENT_MARGIN_MM
        return positions

    angle_step = (2 * math.pi) / max(6, len(ordered) - 1)
    for index, component in enumerate(ordered):
        width_mm, height_mm = _footprint_size_from_assignment(str(component["footprint"]))
        if index == 0:
            seed_x_mm = payload.origin_x_mm
            seed_y_mm = payload.origin_y_mm
        else:
            ring = ((index - 1) // 6) + 1
            angle = (index - 1) * angle_step
            radius_mm = ring * max(10.0, payload.grid_mm * 6)
            seed_x_mm = payload.origin_x_mm + (math.cos(angle) * radius_mm)
            seed_y_mm = payload.origin_y_mm + (math.sin(angle) * radius_mm)
        resolved_x_mm, resolved_y_mm = _find_open_position(
            seed_x_mm,
            seed_y_mm,
            width_mm,
            height_mm,
            sync_payload,
            occupied,
        )
        positions[str(component["reference"])] = (resolved_x_mm, resolved_y_mm)
        occupied.append(
            {
                "x_mm": resolved_x_mm,
                "y_mm": resolved_y_mm,
                "width_mm": width_mm,
                "height_mm": height_mm,
            }
        )
    return positions


def _placement_net_weight(net_name: str) -> float:
    normalized = net_name.upper()
    if not normalized or normalized in {"NC", "NO_CONNECT", "N/C"}:
        return 0.0
    if normalized in {"GND", "GNDA", "GNDD", "VCC", "VDD", "VSS"} or normalized.startswith(
        ("+", "-")
    ):
        return 3.0
    if normalized.endswith(("_P", "_N", "+", "-")):
        return 5.0
    return 1.0


def _placement_nets_from_footprints(
    footprints: dict[str, dict[str, Any]],
) -> list[PlacementNet]:
    refs_by_net: dict[str, set[str]] = {}
    for reference, entry in footprints.items():
        pad_nets = cast(dict[str, str], entry.get("pad_nets", {}))
        for net_name in pad_nets.values():
            if net_name:
                refs_by_net.setdefault(net_name, set()).add(reference)
    return [
        PlacementNet(
            name=net_name,
            refs=sorted(refs),
            weight=_placement_net_weight(net_name),
        )
        for net_name, refs in sorted(refs_by_net.items())
        if len(refs) >= 2 and _placement_net_weight(net_name) > 0.0
    ]


def _decoupling_rule_for_value(value: str, fallback_max_distance_mm: float) -> dict[str, object]:
    normalized = value.strip().lower().replace(" ", "")
    for key, rule in DECOUPLING_RULES.items():
        if normalized == key.lower():
            return dict(rule)
    return {"max_dist_mm": fallback_max_distance_mm, "prefer_side": "same"}


def _auto_place_force_directed_board_file(
    *,
    grid_mm: float = 1.0,
    max_seconds: float = 30.0,
    allow_open_board: bool = False,
) -> str:
    board_file = _get_pcb_file_for_sync()
    board_content = _normalize_board_content(
        board_file.read_text(encoding="utf-8", errors="ignore")
    )
    footprints = _parse_board_footprint_blocks(board_content)
    movable = [
        (reference, entry)
        for reference, entry in sorted(footprints.items())
        if entry["x_mm"] is not None and entry["y_mm"] is not None
    ]
    if len(movable) < 2:
        return "Auto-placement skipped: fewer than two placed footprints."

    x_min, y_min, x_max, y_max = _board_frame_mm(board_content, footprints)
    components = [
        PlacementComponent(
            ref=reference,
            x=float(entry["x_mm"]),
            y=float(entry["y_mm"]),
            w=float(entry["width_mm"]),
            h=float(entry["height_mm"]),
            fixed=False,
        )
        for reference, entry in movable
    ]
    nets = _placement_nets_from_footprints(footprints)
    if not nets:
        return "Auto-placement skipped: no multi-footprint named nets were found."

    result = force_directed_placement(
        components,
        nets,
        ForceDirectedConfig(
            iterations=300,
            k_spring=0.4,
            k_repel=80.0,
            board_w=max(1.0, x_max - x_min),
            board_h=max(1.0, y_max - y_min),
            seed=42,
            grid_mm=grid_mm,
            max_seconds=max_seconds,
        ),
    )
    replacements: dict[str, str] = {}
    for placed in result:
        entry = footprints[placed.ref]
        replacements[placed.ref] = _replace_root_at(
            str(entry["block"]),
            x_mm=placed.x,
            y_mm=placed.y,
            rotation=int(entry["rotation"]),
        )
    _transactional_board_write(
        lambda current: _replace_board_blocks(current, replacements, []),
        allow_open_board=allow_open_board,
    )
    return (
        "Force-directed auto-placement completed after PCB sync: "
        f"{len(replacements)} footprint(s), {len(nets)} weighted net(s)."
    )


def _mounting_hole_block(
    reference: str,
    x_mm: float,
    y_mm: float,
    diameter_mm: float,
    clearance_mm: float,
) -> str:
    outer_radius_mm = max((diameter_mm / 2) + clearance_mm, diameter_mm)
    outer_size_mm = diameter_mm + (clearance_mm * 2)
    return "\n".join(
        [
            f'(footprint "MountingHole_{diameter_mm:.2f}mm"',
            '\t(layer "F.Cu")',
            f'\t(uuid "{uuid.uuid4()}")',
            f"\t(at {x_mm:.4f} {y_mm:.4f} 0)",
            f'\t(property "Reference" "{reference}"',
            "\t\t(at 0 -4.0 0)",
            '\t\t(layer "F.SilkS")',
            "\t)",
            f'\t(property "Value" "MountingHole_{diameter_mm:.2f}mm"',
            "\t\t(at 0 4.0 0)",
            '\t\t(layer "F.Fab")',
            "\t)",
            "\t(attr board_only exclude_from_pos_files exclude_from_bom)",
            (
                f"\t(fp_circle (center 0 0) (end {outer_radius_mm:.4f} 0) "
                '(stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))'
            ),
            (
                f"\t(fp_circle (center 0 0) (end {(diameter_mm / 2):.4f} 0) "
                '(stroke (width 0.1) (type solid)) (fill none) (layer "Cmts.User"))'
            ),
            (
                f'\t(pad "" np_thru_hole circle (at 0 0) '
                f"(size {outer_size_mm:.4f} {outer_size_mm:.4f}) "
                f'(drill {diameter_mm:.4f}) (layers "*.Cu" "*.Mask"))'
            ),
            ")",
        ]
    )


def _fiducial_block(reference: str, x_mm: float, y_mm: float, diameter_mm: float) -> str:
    courtyard_radius_mm = max((diameter_mm / 2) + 0.5, diameter_mm)
    return "\n".join(
        [
            f'(footprint "Fiducial_{diameter_mm:.2f}mm"',
            '\t(layer "F.Cu")',
            f'\t(uuid "{uuid.uuid4()}")',
            f"\t(at {x_mm:.4f} {y_mm:.4f} 0)",
            f'\t(property "Reference" "{reference}"',
            "\t\t(at 0 -2.2 0)",
            '\t\t(layer "F.SilkS")',
            "\t)",
            f'\t(property "Value" "Fiducial_{diameter_mm:.2f}mm"',
            "\t\t(at 0 2.2 0)",
            '\t\t(layer "F.Fab")',
            "\t)",
            "\t(attr smd board_only exclude_from_pos_files exclude_from_bom)",
            (
                f"\t(fp_circle (center 0 0) (end {courtyard_radius_mm:.4f} 0) "
                '(stroke (width 0.05) (type solid)) (fill none) (layer "F.CrtYd"))'
            ),
            (
                f'\t(pad "1" smd circle (at 0 0) (size {diameter_mm:.4f} {diameter_mm:.4f}) '
                '(layers "F.Cu" "F.Mask"))'
            ),
            ")",
        ]
    )


def _next_reference(existing_refs: set[str], prefix: str) -> str:
    index = 1
    while f"{prefix}{index}" in existing_refs:
        index += 1
    reference = f"{prefix}{index}"
    existing_refs.add(reference)
    return reference


def _rectangle_polygon(
    x_mm: float,
    y_mm: float,
    width_mm: float,
    height_mm: float,
) -> PolygonWithHoles:
    polygon = PolygonWithHoles()
    outline = PolyLine()
    left_mm = x_mm - (width_mm / 2)
    right_mm = x_mm + (width_mm / 2)
    top_mm = y_mm - (height_mm / 2)
    bottom_mm = y_mm + (height_mm / 2)
    for point_x_mm, point_y_mm in [
        (left_mm, top_mm),
        (right_mm, top_mm),
        (right_mm, bottom_mm),
        (left_mm, bottom_mm),
    ]:
        outline.append(PolyLineNode.from_point(Vector2.from_xy_mm(point_x_mm, point_y_mm)))
    outline.closed = True
    polygon.outline = outline
    return polygon


def _polygon_from_points(points_nm: list[tuple[int, int]]) -> PolygonWithHoles:
    polygon = PolygonWithHoles()
    outline = PolyLine()
    for point_x_nm, point_y_nm in points_nm:
        outline.append(PolyLineNode.from_point(Vector2.from_xy(point_x_nm, point_y_nm)))
    outline.closed = True
    polygon.outline = outline
    return polygon


def _polygon_from_mm_points(points_mm: list[tuple[float, float]]) -> PolygonWithHoles:
    polygon = PolygonWithHoles()
    outline = PolyLine()
    for point_x_mm, point_y_mm in points_mm:
        outline.append(PolyLineNode.from_point(Vector2.from_xy_mm(point_x_mm, point_y_mm)))
    outline.closed = True
    polygon.outline = outline
    return polygon


def _append_board_blocks(content: str, blocks: list[str]) -> str:
    normalized = _normalize_board_content(content).rstrip()
    if not normalized.endswith(")"):
        raise ValueError("The active PCB file does not end with a closing parenthesis.")
    body = normalized[:-1].rstrip()
    rendered = "\n".join("\n".join("\t" + line for line in block.splitlines()) for block in blocks)
    return f"{body}\n{rendered}\n)\n"


def _replace_board_blocks(
    content: str,
    replacements: dict[str, str],
    additions: list[str],
) -> str:
    normalized = _normalize_board_content(content)
    if replacements:
        parsed = _parse_board_footprint_blocks(normalized)
        pieces: list[str] = []
        cursor = 0
        for reference, entry in sorted(
            parsed.items(),
            key=lambda item: int(cast(int, item[1]["start"])),
        ):
            start = int(entry["start"])
            end = int(entry["end"])
            pieces.append(normalized[cursor:start])
            pieces.append(replacements.get(reference, str(entry["block"])))
            cursor = end
        pieces.append(normalized[cursor:])
        normalized = "".join(pieces)
    if additions:
        normalized = _append_board_blocks(normalized, additions)
    return normalized


def _pcb_state_path(filename: str) -> Path:
    cfg = get_config()
    if cfg.project_dir is None:
        raise ValueError("No active project is configured.")
    target = cfg.project_dir / ".kicad-mcp"
    target.mkdir(parents=True, exist_ok=True)
    return target / filename


def _load_pcb_state(filename: str, default: dict[str, Any]) -> dict[str, Any]:
    path = _pcb_state_path(filename)
    if not path.exists():
        path.write_text(json.dumps(default, indent=2), encoding="utf-8")
        return dict(default)
    return cast(dict[str, Any], json.loads(path.read_text(encoding="utf-8")))


def _save_pcb_state(filename: str, payload: dict[str, Any]) -> Path:
    path = _pcb_state_path(filename)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def _footprint_layers_from_block(block: str) -> list[str]:
    layers = set(re.findall(r'\(layer\s+"([^"]+)"\)', block))
    for match in re.findall(r"\(layers\s+([^)]+)\)", block):
        layers.update(re.findall(r'"([^"]+)"', match))
    return sorted(layers)


def _append_to_footprint_block(block: str, child_block: str) -> str:
    insert_at = block.rfind("\n)")
    if insert_at == -1:
        insert_at = block.rfind(")")
    if insert_at == -1:
        raise ValueError("Could not update the footprint block.")
    return block[:insert_at] + "\n" + child_block + block[insert_at:]


def _refresh_uuid_fields(block: str) -> str:
    return re.sub(
        r'(?<=\(uuid\s")[0-9a-fA-F-]{36}(?="\))',
        lambda _match: str(uuid.uuid4()),
        block,
    )


def _inner_layer_graphic_block(
    shape_type: str,
    layer: str,
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    text: str,
    stroke_width_mm: float,
) -> str:
    layer_name = layer.replace("_", ".")
    if shape_type == "line":
        return (
            f"\t(fp_line (start {x1_mm:.4f} {y1_mm:.4f}) (end {x2_mm:.4f} {y2_mm:.4f}) "
            f'(stroke (width {stroke_width_mm:.4f}) (type solid)) (layer "{layer_name}") '
            f'(uuid "{uuid.uuid4()}"))'
        )
    if shape_type == "rect":
        return (
            f"\t(fp_rect (start {x1_mm:.4f} {y1_mm:.4f}) (end {x2_mm:.4f} {y2_mm:.4f}) "
            f"(stroke (width {stroke_width_mm:.4f}) (type solid)) (fill none) "
            f'(layer "{layer_name}") (uuid "{uuid.uuid4()}"))'
        )
    if shape_type == "text":
        rendered_text = text or "INNER"
        return (
            f'\t(fp_text user "{rendered_text}" (at {x1_mm:.4f} {y1_mm:.4f} 0) '
            f'(layer "{layer_name}") (effects (font (size 1.0000 1.0000))) '
            f'(uuid "{uuid.uuid4()}"))'
        )
    raise ValueError("shape_type must be one of: line, rect, text.")


def _expand_kicad_lib_uri(uri: str, project_dir: Path | None) -> str:
    """Expand KiCad-style ``${VAR}`` placeholders in an ``fp-lib-table`` URI.

    Substitutes, in order of decreasing precedence (KiCad GUI behavior):
      1. ``${KIPRJMOD}`` / ``${KICAD_PROJECT_DIR}`` -> project_dir
      2. Process environment (``os.environ``) — matches what the GUI
         does when its own runtime sees an overriding env var (e.g. a CI
         job exporting ``EASYEDA2KICAD`` in shell). Pre-this-precedence
         change the OS env was ignored entirely.
      3. User-defined vars from ``kicad_common.json::environment.vars``
         (KiCad ``Preferences > Configure Paths``). These are the
         normal source for things like ``${EASYEDA2KICAD}``,
         ``${MY_LIBS}`` — KiCad itself only injects them when the GUI
         is running, so we read them out of the config file.

    Unknown placeholders are left intact so the caller's ``exists()``
    probe fails loudly rather than dispatching to a partially-
    substituted path.
    """
    if project_dir is not None:
        uri = uri.replace("${KIPRJMOD}", str(project_dir))
        uri = uri.replace("${KICAD_PROJECT_DIR}", str(project_dir))
    # OS env wins over kicad_common.json — matches the GUI's documented
    # precedence per `kicad/include/env_paths.h` (OS env consulted before
    # falling back to the config-file mapping).
    for key, value in os.environ.items():
        token = "${" + key + "}"
        if token in uri:
            uri = uri.replace(token, value)
    for key, value in find_kicad_user_env_vars().items():
        uri = uri.replace("${" + key + "}", value)
    return uri


def _footprint_file(library: str, footprint: str) -> Path:
    """Resolve a ``Library:Footprint`` reference to a ``.kicad_mod`` path.

    Project-local ``fp-lib-table`` is consulted before the global library
    directory so user-imported libraries (e.g. easyeda2kicad symbols + the
    Amphenol footprints they bring) resolve in headless flows that don't go
    through KiCad's GUI library resolver. KiCad's S-expression
    ``fp-lib-table`` carries entries of the form
    ``(lib (name "x") (type "KiCad") (uri "${KIPRJMOD}/foo.pretty") ...)``
    or ``(uri "${EASYEDA2KICAD}/easyeda2kicad.pretty") ...)`` — we parse
    the ``name`` / ``uri`` pair, expand both the standard project variables
    AND user-defined env vars from ``kicad_common.json``, then probe the
    candidate ``.kicad_mod`` file. Falls through to the global directory
    if the table is missing, the entry is absent, or the candidate doesn't
    exist on disk — preserves the legacy single-source behavior.
    """
    cfg = get_config()
    if cfg.project_dir is not None:
        fp_table = cfg.project_dir / "fp-lib-table"
        if fp_table.exists():
            try:
                table_text = fp_table.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                table_text = ""
            entry_pattern = re.compile(
                r'\(name\s+"?'
                + re.escape(library)
                + r'"?\s*\)\s*\(type\s+"?[^")]+"?\s*\)\s*\(uri\s+"([^"]+)"\s*\)',
                re.IGNORECASE,
            )
            match = entry_pattern.search(table_text)
            if match:
                expanded = _expand_kicad_lib_uri(match.group(1), cfg.project_dir)
                candidate = Path(expanded) / f"{footprint}.kicad_mod"
                if candidate.exists():
                    return candidate
    if cfg.footprint_library_dir is None or not cfg.footprint_library_dir.exists():
        raise FileNotFoundError("No KiCad footprint library directory is configured.")
    return cfg.footprint_library_dir / f"{library}.pretty" / f"{footprint}.kicad_mod"


def _split_footprint_assignment(assignment: str) -> tuple[str, str]:
    if ":" not in assignment:
        raise ValueError(
            f"Footprint assignment '{assignment}' must use the 'Library:Footprint' format."
        )
    library, footprint = assignment.split(":", 1)
    if not library or not footprint:
        raise ValueError(
            f"Footprint assignment '{assignment}' must use the 'Library:Footprint' format."
        )
    return library, footprint


def _snap_board_coord(value: float, grid_mm: float) -> float:
    snapped = round(round(value / grid_mm) * grid_mm, 4)
    return 0.0 if abs(snapped) < 1e-6 else snapped


def _replace_property_value(block: str, field_name: str, value: str) -> str:
    pattern = re.compile(rf'(\(property\s+"{re.escape(field_name)}"\s+){STRING_PATTERN}')
    return pattern.sub(lambda match: f"{match.group(1)}{_sexpr_string(value)}", block, count=1)


def _set_pad_net_name(pad_block: str, net_name: str, net_code: int | None = None) -> str:
    """Replace the ``(net ...)`` clause inside a pad block with ``net_name``.

    Tolerates both serialization forms KiCad uses:

      ``(net "/GND_RTN")``       - bare-name form (no integer code)
      ``(net 12 "/GND_RTN")``    - canonical form with the .kicad_pcb's
                                   integer code; this is what real boards
                                   carry, and net codes are the load-time
                                   identifier pcbnew uses internally

    When ``net_code`` is supplied (caller looked it up in the top-level
    net table), the rewrite emits the canonical form. When it's omitted,
    an existing integer is preserved across the rename, or the bare-name
    form is written. Before this fix the regex only matched the
    bare-name form, so against a real board (which always uses the
    integer form) it fell through to the append branch and produced two
    contradictory ``(net ...)`` clauses on the same pad.
    """
    net_pattern = re.compile(rf"\(net\s+(\d+)?\s*{STRING_PATTERN}\)")
    match = net_pattern.search(pad_block)
    if match is not None:
        if net_code is not None:
            replacement = f"(net {net_code} {_sexpr_string(net_name)})"
        elif match.group(1):
            replacement = f"(net {match.group(1)} {_sexpr_string(net_name)})"
        else:
            replacement = f"(net {_sexpr_string(net_name)})"
        return pad_block[: match.start()] + replacement + pad_block[match.end() :]
    insert_at = pad_block.rfind("\n)")
    if insert_at == -1:
        insert_at = pad_block.rfind(")")
    if insert_at == -1:
        return pad_block
    if net_code is not None:
        new_clause = f"\n\t\t(net {net_code} {_sexpr_string(net_name)})"
    else:
        new_clause = f"\n\t\t(net {_sexpr_string(net_name)})"
    return pad_block[:insert_at] + new_clause + pad_block[insert_at:]


def _parse_pcb_net_table(content: str) -> dict[str, int]:
    """Return ``{net_name: code}`` from the top-level ``(net N "name")``
    entries inside ``(kicad_pcb ...)``. Boards that have never been
    synced through pcbnew (or that were assembled by a previous
    headless-sync round) may have zero entries — pcbnew tolerates
    bare-name pad clauses in that case. The caller decides whether to
    emit canonical integer-coded clauses based on whether this returns
    a non-empty mapping.
    """
    table: dict[str, int] = {}
    for match in re.finditer(rf"\(net\s+(\d+)\s+{STRING_PATTERN}\s*\)", content):
        try:
            code = int(match.group(1))
        except ValueError:
            continue
        name = match.group(2)
        # Skip clauses that sit INSIDE a (pad ...) — only top-level
        # entries count. We don't have a real s-expression parser here,
        # so use a cheap heuristic: top-level net entries appear
        # immediately after a newline + a single tab; pad-level ones
        # are nested deeper (two-plus tabs) or inline on the pad's line.
        start = match.start()
        line_start = content.rfind("\n", 0, start)
        prefix = content[line_start + 1 : start] if line_start >= 0 else content[:start]
        if prefix != "\t":
            continue
        if name not in table:
            table[name] = code
    return table


def _allocate_pcb_net_codes(
    existing: dict[str, int],
    new_net_names: set[str],
) -> tuple[dict[str, int], list[tuple[int, str]]]:
    """Allocate integer codes for net names that aren't yet in ``existing``.

    Returns ``(combined_table, new_entries)`` where ``combined_table``
    maps every name (existing + new) to its code and ``new_entries`` is
    the ordered ``(code, name)`` list of additions the caller must
    inject into the top-level net table on disk.
    """
    combined = dict(existing)
    next_code = (max(existing.values()) + 1) if existing else 1
    new_entries: list[tuple[int, str]] = []
    for name in sorted(new_net_names):
        if name in combined:
            continue
        combined[name] = next_code
        new_entries.append((next_code, name))
        next_code += 1
    return combined, new_entries


def _inject_pcb_net_table_entries(content: str, new_entries: list[tuple[int, str]]) -> str:
    """Insert new ``(net <code> "name")`` lines into the top-level net
    table. If a table already exists, append after the last entry; if
    no table exists, slot the new block right after ``(setup ...)`` so
    KiCad's loader sees nets defined before any footprint references
    them.
    """
    if not new_entries:
        return content
    new_lines = "\n".join(f"\t(net {code} {_sexpr_string(name)})" for code, name in new_entries)

    # Find last existing top-level net entry
    last_match = None
    for match in re.finditer(rf"\n\t\(net\s+\d+\s+{STRING_PATTERN}\s*\)", content):
        last_match = match
    if last_match is not None:
        insert_at = last_match.end()
        return content[:insert_at] + "\n" + new_lines + content[insert_at:]

    # No existing table — insert after (setup ...) so it precedes any
    # footprint blocks that will reference these nets.
    setup_match = re.search(r"\n\t\(setup\b", content)
    if setup_match is not None:
        # Balance-extract the setup block to find its closing paren.
        setup_block, length = _extract_block(content, setup_match.start() + 1)
        if setup_block:
            insert_at = setup_match.start() + 1 + length
            return content[:insert_at] + "\n" + new_lines + content[insert_at:]

    # Last resort: insert right before the first (footprint ...) block.
    fp_match = re.search(r"\n\t\(footprint\s", content)
    if fp_match is not None:
        return content[: fp_match.start()] + "\n" + new_lines + content[fp_match.start() :]

    return content + "\n" + new_lines


def _assign_pad_nets(
    block: str,
    pad_nets: dict[str, str],
    net_codes: dict[str, int] | None = None,
) -> str:
    """Rewrite every named pad's ``(net ...)`` clause in ``block``.

    When ``net_codes`` is supplied, the rewrite uses canonical
    ``(net <code> "name")`` form, ensuring the pad references the same
    integer code KiCad's loader reads from the top-level net table. Without
    it, an existing integer code is preserved and only the name changes —
    safe for in-place renames, but unsafe for net REASSIGNMENTS where the
    pad is being moved from one logical net to another.
    """
    rebuilt: list[str] = []
    cursor = 0
    codes = net_codes or {}
    while cursor < len(block):
        if block[cursor:].startswith("(pad"):
            pad_block, length = _extract_block(block, cursor)
            if pad_block:
                pad_match = re.match(rf"\(pad\s+{STRING_PATTERN}", pad_block.lstrip())
                if pad_match and pad_match.group(1) in pad_nets:
                    target_name = pad_nets[pad_match.group(1)]
                    pad_block = _set_pad_net_name(
                        pad_block,
                        target_name,
                        net_code=codes.get(target_name),
                    )
                rebuilt.append(pad_block)
                cursor += length
                continue
        rebuilt.append(block[cursor])
        cursor += 1
    return "".join(rebuilt)


def _inject_root_placement(block: str, *, x_mm: float, y_mm: float, rotation: int) -> str:
    layer_match = re.search(r'\n(\s*\(layer\s+"[^"]+"\))', block)
    insertion = (
        f"\n\t(uuid {_sexpr_string(str(uuid.uuid4()))})\n\t(at {x_mm:.4f} {y_mm:.4f} {rotation})"
    )
    if layer_match:
        end = layer_match.end()
        return block[:end] + insertion + block[end:]
    line_end = block.find("\n")
    if line_end == -1:
        return block[:-1] + insertion + "\n)"
    return block[:line_end] + insertion + block[line_end:]


def _render_board_footprint_block(
    footprint_assignment: str,
    *,
    reference: str,
    value: str,
    x_mm: float,
    y_mm: float,
    rotation: int,
    pad_nets: dict[str, str],
) -> str:
    library, footprint = _split_footprint_assignment(footprint_assignment)
    path = _footprint_file(library, footprint)
    if not path.exists():
        raise FileNotFoundError(f"Footprint '{footprint_assignment}' was not found.")
    block = path.read_text(encoding="utf-8", errors="ignore").strip()
    # Stand-alone ``.kicad_mod`` files store only the footprint name in the
    # header; the form embedded inside a ``.kicad_pcb`` is the prefixed
    # ``Library:Footprint`` token. Without this rewrite, a synced board
    # carries headers like ``(footprint "CONN-TH_9-6437287-8" ...)`` instead
    # of ``(footprint "easyeda2kicad:CONN-TH_9-6437287-8" ...)``, which
    # breaks downstream library-aware tooling and KiCad's "Update Footprint
    # from Library" flow.
    block = re.sub(
        r'\(footprint\s+"[^"]+"',
        f'(footprint "{library}:{footprint}"',
        block,
        count=1,
    )
    # Stand-alone .kicad_mod libraries ship deterministic UUIDs on every
    # pad and graphic element. Embedding the same library file twice
    # (e.g. two SOT-23 instances) without re-rolling these would have
    # the new footprints sharing UUIDs with each other — pcbnew accepts
    # it, but every UUID-keyed downstream tool (selections, change-
    # tracking, IPC referents) silently breaks. Roll fresh UUIDs for
    # every element.
    block = _refresh_uuid_fields(block)
    block = _replace_property_value(block, "Reference", reference)
    block = _replace_property_value(block, "Value", value)
    block = _assign_pad_nets(block, pad_nets)
    return _inject_root_placement(block, x_mm=x_mm, y_mm=y_mm, rotation=rotation)


def _find_open_position(
    seed_x_mm: float,
    seed_y_mm: float,
    width_mm: float,
    height_mm: float,
    payload: SyncPcbFromSchematicInput,
    occupied: list[dict[str, float]],
) -> tuple[float, float]:
    margin_mm = PLACEMENT_MARGIN_MM

    def is_free(candidate_x_mm: float, candidate_y_mm: float) -> bool:
        return not any(
            _placement_boxes_overlap(
                candidate_x_mm,
                candidate_y_mm,
                width_mm,
                height_mm,
                box["x_mm"],
                box["y_mm"],
                box["width_mm"],
                box["height_mm"],
                margin_mm,
            )
            for box in occupied
        )

    snapped_seed = (
        _snap_board_coord(seed_x_mm, payload.grid_mm),
        _snap_board_coord(seed_y_mm, payload.grid_mm),
    )
    if is_free(*snapped_seed):
        return snapped_seed

    step_x_mm = max(
        payload.grid_mm,
        _snap_board_coord(width_mm + margin_mm, payload.grid_mm),
    )
    step_y_mm = max(
        payload.grid_mm,
        _snap_board_coord(height_mm + margin_mm, payload.grid_mm),
    )

    for radius in range(1, 25):
        candidates: list[tuple[int, int]] = []
        for delta_x in range(-radius, radius + 1):
            candidates.append((delta_x, -radius))
            candidates.append((delta_x, radius))
        for delta_y in range(-radius + 1, radius):
            candidates.append((-radius, delta_y))
            candidates.append((radius, delta_y))
        seen: set[tuple[int, int]] = set()
        for delta_x, delta_y in candidates:
            if (delta_x, delta_y) in seen:
                continue
            seen.add((delta_x, delta_y))
            candidate_x_mm = _snap_board_coord(seed_x_mm + (delta_x * step_x_mm), payload.grid_mm)
            candidate_y_mm = _snap_board_coord(seed_y_mm + (delta_y * step_y_mm), payload.grid_mm)
            if is_free(candidate_x_mm, candidate_y_mm):
                return candidate_x_mm, candidate_y_mm

    return snapped_seed


def _pcb_sync_gate_failures(*, force: bool = False) -> list[str]:
    from .validation import _evaluate_pre_sync_gate

    outcome = _evaluate_pre_sync_gate()
    if outcome.status == "PASS" or force:
        return []

    lines = ["PCB sync aborted because the schematic is not ready:"]
    lines.append(f"- {outcome.name} quality gate: {outcome.status}")
    lines.append(f"  {outcome.summary}")
    for detail in outcome.details[:12]:
        lines.append(f"  {detail}")
    lines.append(
        "Re-run `schematic_quality_gate()` and `schematic_connectivity_gate()` after fixing "
        "the schematic, or rerun with force=True to override for debugging."
    )
    return lines


def _planned_board_positions(
    components: list[dict[str, Any]],
    payload: SyncPcbFromSchematicInput,
    occupied_boxes: list[dict[str, float]] | None = None,
) -> dict[str, tuple[float, float]]:
    if not components:
        return {}
    min_x = min(float(component["x"]) for component in components)
    min_y = min(float(component["y"]) for component in components)
    positions: dict[str, tuple[float, float]] = {}
    occupied = list(occupied_boxes or [])
    for component in sorted(
        components,
        key=lambda item: (float(item["y"]), float(item["x"]), str(item["reference"])),
    ):
        seed_x_mm = payload.origin_x_mm + ((float(component["x"]) - min_x) * payload.scale_x)
        seed_y_mm = payload.origin_y_mm + ((float(component["y"]) - min_y) * payload.scale_y)
        width_mm, height_mm = _footprint_size_from_assignment(str(component["footprint"]))
        resolved_x_mm, resolved_y_mm = _find_open_position(
            seed_x_mm,
            seed_y_mm,
            width_mm,
            height_mm,
            payload,
            occupied,
        )
        positions[str(component["reference"])] = (resolved_x_mm, resolved_y_mm)
        occupied.append(
            {
                "x_mm": resolved_x_mm,
                "y_mm": resolved_y_mm,
                "width_mm": width_mm,
                "height_mm": height_mm,
            }
        )
    return positions


# ---------------------------------------------------------------------------
# Headless "Update PCB from Schematic" (the F8 menu action) — file-based
# implementation that bypasses pcbnew's in-process eeschema loader. We
# generate the netlist with ``kicad-cli sch export netlist`` and compare it
# against the .kicad_pcb on disk, so the result is identical regardless of
# whether KiCad's GUI is open (and immune to its in-memory caching).
#
# The legacy ``_parse_netlist_text`` parser above expects the older
# single-line node form (``(node (ref "X") (pin "Y"))``) and silently
# returns an empty map against KiCad 10's actual multi-line output. The
# helpers below balance-extract each block so they cope with either layout.
# ---------------------------------------------------------------------------


def _run_kicad_cli_netlist_export(sch_path: Path, out_path: Path) -> tuple[int, str]:
    """Run ``kicad-cli sch export netlist --format kicadsexpr``.

    Returns ``(returncode, combined_stdout_stderr)``. Tries the modern
    positional-input form first; falls back to the older ``--input`` form
    if the positional one is rejected (older kicad-cli builds shipped both
    spellings during the 9.0/10.0 transition).
    """
    cfg = get_config()
    if not cfg.kicad_cli.exists():
        return -1, "kicad-cli binary is not available."
    variants = [
        [
            "sch",
            "export",
            "netlist",
            "--format",
            "kicadsexpr",
            "--output",
            str(out_path),
            str(sch_path),
        ],
        [
            "sch",
            "export",
            "netlist",
            "--format",
            "kicadsexpr",
            "--input",
            str(sch_path),
            "--output",
            str(out_path),
        ],
    ]
    last_msg = "unknown error"
    for variant in variants:
        try:
            result = subprocess.run(
                [str(cfg.kicad_cli), *variant],
                capture_output=True,
                text=True,
                timeout=cfg.cli_timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            last_msg = f"{type(exc).__name__}: {exc}"
            continue
        if result.returncode == 0 and out_path.exists():
            return 0, (result.stdout + result.stderr).strip()
        last_msg = (result.stderr or result.stdout or "kicad-cli failed").strip()
    return 1, last_msg


def _parse_netlist_components(text: str) -> dict[str, dict[str, str]]:
    """Parse the ``(comp ...)`` entries of a kicadsexpr netlist."""
    components: dict[str, dict[str, str]] = {}
    for m in re.finditer(r"\(comp\s", text):
        block, _ = _extract_block(text, m.start())
        ref_m = re.search(rf"\(ref\s+{STRING_PATTERN}\)", block)
        if not ref_m or not ref_m.group(1):
            continue
        ref = ref_m.group(1)
        value_m = re.search(rf"\(value\s+{STRING_PATTERN}\)", block)
        fp_m = re.search(rf"\(footprint\s+{STRING_PATTERN}\)", block)
        components[ref] = {
            "value": value_m.group(1) if value_m else "",
            "footprint": fp_m.group(1) if fp_m else "",
        }
    return components


def _parse_netlist_net_nodes(block: str) -> list[tuple[str, str]]:
    """Parse the ``(node ...)`` children of a single netlist ``(net ...)`` block."""
    nodes: list[tuple[str, str]] = []
    for nm in re.finditer(r"\(node\s", block):
        node_block, _ = _extract_block(block, nm.start())
        ref_m = re.search(rf"\(ref\s+{STRING_PATTERN}\)", node_block)
        pin_m = re.search(rf"\(pin\s+{STRING_PATTERN}\)", node_block)
        if ref_m and pin_m and ref_m.group(1) and pin_m.group(1):
            nodes.append((ref_m.group(1), pin_m.group(1)))
    return nodes


def _parse_kicadsexpr_netlist(
    text: str,
) -> tuple[dict[str, dict[str, str]], dict[str, list[tuple[str, str]]]]:
    """Parse a ``kicadsexpr``-format netlist into components + nets.

    Returns ``(components_by_ref, nets_by_name)`` where:
      - ``components_by_ref[ref]`` → ``{"value": ..., "footprint": ...}``
      - ``nets_by_name[net]`` → ``[(ref, pin), ...]``

    Robust against both single-line and multi-line node serializations
    (KiCad 10's kicad-cli emits multi-line — `(node\\n\\t(ref ...)`).
    """
    components = _parse_netlist_components(text)
    nets: dict[str, list[tuple[str, str]]] = {}
    for m in re.finditer(r"\(net\s+\(code\s", text):
        block, _ = _extract_block(text, m.start())
        name_m = re.search(rf"\(name\s+{STRING_PATTERN}\)", block)
        if not name_m:
            continue
        nets[name_m.group(1)] = _parse_netlist_net_nodes(block)
    return components, nets


def _diff_pcb_against_netlist(
    nl_components: dict[str, dict[str, str]],
    nl_nets: dict[str, list[tuple[str, str]]],
    pcb_footprints: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Compute what an Update-PCB-from-Schematic would change.

    Outputs a structured diff:
      - ``additions``: schematic refs not on the PCB (need to be placed)
      - ``removals``: PCB refs not in the schematic (would be deleted)
      - ``footprint_mismatches``: same ref, different footprint name
      - ``net_changes``: pad-level net reassignments on existing footprints
    """
    nl_refs = set(nl_components)
    pcb_refs = set(pcb_footprints)
    additions = sorted(nl_refs - pcb_refs)
    removals = sorted(pcb_refs - nl_refs)
    common = nl_refs & pcb_refs

    footprint_mismatches: list[tuple[str, str, str]] = []
    for ref in sorted(common):
        nl_fp = nl_components[ref]["footprint"]
        pcb_fp = str(pcb_footprints[ref].get("name", ""))
        if nl_fp and pcb_fp and nl_fp != pcb_fp:
            footprint_mismatches.append((ref, pcb_fp, nl_fp))

    # Flatten netlist nodes to (ref, pin) -> net
    nl_pad_nets: dict[tuple[str, str], str] = {}
    for net_name, nodes in nl_nets.items():
        for ref, pin in nodes:
            nl_pad_nets[(ref, pin)] = net_name

    net_changes: list[tuple[str, str, str, str]] = []
    for (ref, pin), nl_net in nl_pad_nets.items():
        if ref not in pcb_footprints:
            continue
        pcb_pad_nets = cast(dict[str, str], pcb_footprints[ref].get("pad_nets", {}))
        pcb_net = pcb_pad_nets.get(pin, "")
        if pcb_net != nl_net:
            net_changes.append((ref, pin, pcb_net, nl_net))
    net_changes.sort()

    return {
        "additions": additions,
        "removals": removals,
        "footprint_mismatches": footprint_mismatches,
        "net_changes": net_changes,
    }


def _format_pcb_netlist_diff_report(
    diff: dict[str, Any],
    nl_components: dict[str, dict[str, str]],
) -> str:
    """Render a structured diff into a human-readable report for the MCP
    response. Caps each section so a giant board doesn't blow the context
    window — first 30 entries shown, count + "and N more" beyond that."""
    additions = cast(list[str], diff["additions"])
    removals = cast(list[str], diff["removals"])
    footprint_mismatches = cast(list[tuple[str, str, str]], diff["footprint_mismatches"])
    net_changes = cast(list[tuple[str, str, str, str]], diff["net_changes"])

    lines: list[str] = ["Headless F8 (Update PCB from Schematic) diff:"]

    lines.append(f"  Add to PCB: {len(additions)} footprint(s)")
    for ref in additions[:30]:
        info = nl_components.get(ref, {})
        lines.append(
            f"    + {ref:8s} {info.get('footprint', ''):42s} value={info.get('value', '')}"
        )
    if len(additions) > 30:
        lines.append(f"    ... and {len(additions) - 30} more")

    lines.append(f"  Remove from PCB: {len(removals)} footprint(s)")
    for ref in removals[:30]:
        lines.append(f"    - {ref}")
    if len(removals) > 30:
        lines.append(f"    ... and {len(removals) - 30} more")

    lines.append(f"  Footprint mismatches: {len(footprint_mismatches)}")
    for ref, pcb_fp, nl_fp in footprint_mismatches[:30]:
        lines.append(f"    ~ {ref}: {pcb_fp} -> {nl_fp}")
    if len(footprint_mismatches) > 30:
        lines.append(f"    ... and {len(footprint_mismatches) - 30} more")

    lines.append(f"  Net changes on existing pads: {len(net_changes)}")
    for ref, pin, pcb_net, nl_net in net_changes[:40]:
        old = pcb_net or "(none)"
        lines.append(f"    {ref}.{pin}: {old} -> {nl_net}")
    if len(net_changes) > 40:
        lines.append(f"    ... and {len(net_changes) - 40} more")

    return "\n".join(lines)


def _board_design_rule_definitions(
    payload: SetDesignRulesInput,
) -> list[tuple[str, str, list[str]]]:
    """Build the (name, condition, constraint-lines) tuples for board-level rules.

    Shared by ``pcb_set_design_rules`` and ``pcb_apply_manufacturer_profile`` so
    both write identical rule blocks. The constraint string formatting is
    locked to the same _mm() helper used everywhere else in the .kicad_dru
    pipeline.
    """
    from .routing_rules import _mm

    return [
        (
            "Board minimum track width",
            "A.Type == 'track'",
            [
                f"  (constraint track_width (min {_mm(payload.min_trace_width_mm)}) "
                f"(opt {_mm(payload.min_trace_width_mm)}))",
            ],
        ),
        (
            "Board minimum clearance",
            (
                "A.Type == 'track' || A.Type == 'via' || A.Type == 'pad' || "
                "B.Type == 'track' || B.Type == 'via' || B.Type == 'pad'"
            ),
            [
                f"  (constraint clearance (min {_mm(payload.min_clearance_mm)}))",
                f"  (constraint hole_to_hole (min {_mm(payload.min_hole_to_hole_mm)}))",
            ],
        ),
        (
            "Board minimum via geometry",
            "A.Type == 'via' || A.Type == 'micro_via' || A.Type == 'buried_via'",
            [
                f"  (constraint via_diameter (min {_mm(payload.min_via_diameter_mm)}))",
                f"  (constraint hole_size (min {_mm(payload.min_via_drill_mm)}))",
                f"  (constraint annular_width (min {_mm(payload.min_annular_ring_mm)}))",
            ],
        ),
    ]


def _apply_board_design_rules(payload: SetDesignRulesInput) -> Path:
    """Apply ``payload`` to the active .kicad_dru file and return its path.

    Raises ``OSError`` or ``ValueError`` on failure (caller surfaces as a
    non-success MCP response).
    """
    from ..utils.files import write_atomic
    from .routing_rules import _load_rules_content, _rules_file_path, _upsert_rule

    path = _rules_file_path()
    content = _load_rules_content(path)
    # Board minimums are defaults: they go ahead of every other rule, so that net-class
    # and hand-written rules, which KiCad lets override earlier ones, keep their own
    # limits. A net class set below a board minimum therefore is not held to that
    # minimum. Placed in reverse so they end up in their listed order.
    for rule_name, condition, constraints in reversed(_board_design_rule_definitions(payload)):
        rule_body = "\n".join(
            [
                f"(rule {_sexpr_string(rule_name)}",
                f'  (condition "{condition}")',
                *constraints,
                ")",
            ]
        )
        content = _upsert_rule(content, rule_name, rule_body, first=True)
    write_atomic(path, content)
    return path


def _track_arc_mm(
    track: Any,  # noqa: ANN401 - kipy Track or ArcTrack
) -> tuple[tuple[float, float], tuple[float, float], tuple[float, float]] | None:
    """(start, mid, end) in mm for an arc track; None for a straight one."""
    mid = getattr(track, "mid", None)
    if mid is None:
        return None
    return (
        (nm_to_mm(track.start.x), nm_to_mm(track.start.y)),
        (nm_to_mm(mid.x), nm_to_mm(mid.y)),
        (nm_to_mm(track.end.x), nm_to_mm(track.end.y)),
    )


def _track_bounds_mm(track: Any) -> tuple[float, float, float, float]:  # noqa: ANN401
    """(min_x, min_y, max_x, max_y) of the copper centreline, following an arc's bulge."""
    arc = _track_arc_mm(track)
    if arc is not None:
        return arc_bounds(*arc)
    xs = (nm_to_mm(track.start.x), nm_to_mm(track.end.x))
    ys = (nm_to_mm(track.start.y), nm_to_mm(track.end.y))
    return min(xs), min(ys), max(xs), max(ys)


def _track_within_mm(
    track: Any,  # noqa: ANN401
    left: float,
    top: float,
    right: float,
    bottom: float,
) -> bool:
    """Whether the whole track, an arc's bulge included, lies in the box (edges count)."""
    min_x, min_y, max_x, max_y = _track_bounds_mm(track)
    tol = TOLERANCE_MM
    return (
        left - tol <= min_x
        and max_x <= right + tol
        and top - tol <= min_y
        and max_y <= bottom + tol
    )


def _track_distance_mm(track: Any, x: float, y: float) -> float:  # noqa: ANN401
    """Distance from (x, y) to the track's centreline: the curve for an arc."""
    arc = _track_arc_mm(track)
    if arc is not None:
        return distance_to_arc(x, y, *arc)
    ax, ay = nm_to_mm(track.start.x), nm_to_mm(track.start.y)
    bx, by = nm_to_mm(track.end.x), nm_to_mm(track.end.y)
    dx, dy = bx - ax, by - ay
    span = dx * dx + dy * dy
    along = 0.0 if span == 0 else max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / span))
    return float(((x - ax - along * dx) ** 2 + (y - ay - along * dy) ** 2) ** 0.5)


def _track_points_mm(track: Any) -> list[tuple[float, float]]:  # noqa: ANN401
    """The centreline as a polyline: the two ends, or points along an arc."""
    arc = _track_arc_mm(track)
    if arc is not None:
        return arc_points(*arc, max_step_mm=0.25)
    return [
        (nm_to_mm(track.start.x), nm_to_mm(track.start.y)),
        (nm_to_mm(track.end.x), nm_to_mm(track.end.y)),
    ]


def register(mcp: FastMCP) -> None:
    """Register PCB tools."""

    from . import pcb_read_tools

    pcb_read_tools.register(mcp)

    from . import pcb_rules_tools

    pcb_rules_tools.register(mcp)

    from . import pcb_edit_tools

    pcb_edit_tools.register(mcp)

    from . import pcb_route_tools

    pcb_route_tools.register(mcp)

    from . import pcb_board_tools

    pcb_board_tools.register(mcp)

    from . import pcb_check_tools

    pcb_check_tools.register(mcp)

    from . import pcb_diff_tools

    pcb_diff_tools.register(mcp)

    from . import pcb_via_tools

    pcb_via_tools.register(mcp)

    from . import pcb_focus_tools

    pcb_focus_tools.register(mcp)

    from . import pcb_preview_tools

    pcb_preview_tools.register(mcp)

    from . import pcb_placement_tools

    pcb_placement_tools.register(mcp)

    from . import pcb_sync_tools

    pcb_sync_tools.register(mcp)

    from . import pcb_auto_place_tools

    pcb_auto_place_tools.register(mcp)

    from . import pcb_feature_tools

    pcb_feature_tools.register(mcp)

    # -----------------------------------------------------------------------
    # Force-directed placement (v2.1.0)
    # -----------------------------------------------------------------------

    # -----------------------------------------------------------------------
    # BGA fanout helper (v2.1.0)
    # -----------------------------------------------------------------------
