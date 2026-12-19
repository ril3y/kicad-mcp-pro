# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportMissingImports=false
# pyright: reportAttributeAccessIssue=false
"""Runtime gate for IPC-only schematic mutations.

Why this module exists
----------------------

The IPC path for schematic edits (``kicad_mcp.ipc.schematic.Schematic``)
crashes eeschema on every KiCad 10.0.x stable release shipped to date —
the input-validation handler in ``api_handler_sch.cpp`` is a TODO stub
until upstream commit ``3dca4e0e38`` ("API: implement schematic item
creation", Jon Evans, 2026-04-07), which lands on master / nightly. If
the connected KiCad lacks that fix the IPC mutation surface scrambles
the editor and risks corrupting the schematic.

Contract (2026-05-22)
---------------------

There is NO file-edit fallback. ``sch_add_*`` mutations either dispatch
over IPC or raise :class:`SchematicIPCRequiredError`. The deletion of
the fallback was a deliberate user-driven change after a session where
the silent file-edit path overwrote IPC-resident state — see the
``feedback_sch_mcp_incident_*`` and ``feedback_sch_ipc_*`` memories.

Design notes
------------

* **Fail-loud.** Any gate miss (missing fix, no open schematic, version
  probe failure) raises with a concrete reason. Callers do not get to
  silently write the file.
* **Cache once per server start.** The connected KiCad version cannot
  change without a process restart, so we memoise the detection result.
  Callers can reset it via :func:`reset_runtime_gate_cache` (tests).
* **Observability.** Every routing decision is logged at INFO with a
  reason field so the user can grep ``schematic_route_decision`` to see
  why the gate raised.
"""

from __future__ import annotations

from .board_netlist import (
    route_board_import_netlist,
)
from .sch_create import (
    LIBRARY_LOAD_TIMEOUT_S,
    route_schematic_add_sheet_pins,
    route_schematic_create,
    route_schematic_place_symbol,
)
from .sch_edit import (
    route_schematic_clear_all,
    route_schematic_delete_by_reference,
    route_schematic_delete_items,
    route_schematic_delete_no_connects,
    route_schematic_list_no_connects,
    route_schematic_save,
    route_schematic_set_field_position,
    route_schematic_set_symbol_attributes,
    route_schematic_update_property,
)
from .sch_gate import (
    SCH_IPC_FORCE_ENV,
    SCH_IPC_PERSISTENCE_HINT,
    SCH_IPC_VERIFY_ENV,
    SchematicIPCRequiredError,
    SchematicTargetError,
    SymbolPlacedButNotUpdatedError,
    SymbolPlacementUnconfirmedError,
    check_ipc_gate,
    get_active_sheet,
    list_sheet_paths,
    reset_runtime_gate_cache,
    set_active_sheet,
)
from .sch_gate import (
    _connected_kicad_has_fix as _connected_kicad_has_fix,
)
from .sch_gate import (
    _full_version_has_fix as _full_version_has_fix,
)
from .sch_gate import (
    _has_open_schematic as _has_open_schematic,
)
from .sch_gate import (
    _KiCadFactory as _KiCadFactory,
)
from .sch_gate import (
    _open_schematic_for_ipc as _open_schematic_for_ipc,
)
from .sch_gate import (
    _resolve_sheet as _resolve_sheet,
)
from .sch_gate import (
    _root_document as _root_document,
)
from .sch_gate import (
    _target_document as _target_document,
)
from .sch_protos import (
    build_bus_proto,
    build_bus_wire_entry_proto,
    build_global_label_proto,
    build_hierarchical_label_proto,
    build_junction_proto,
    build_local_label_proto,
    build_no_connect_proto,
    build_text_proto,
    build_textbox_proto,
    build_wire_proto,
)

# The routes and helpers live in sch_gate, sch_protos, sch_create, sch_edit and
# board_netlist. Patch a dependency on the module that calls it: the routes call
# sch_gate.check_ipc_gate and sch_gate._open_schematic_for_ipc through sch_gate.

__all__ = (
    "build_bus_proto",
    "build_bus_wire_entry_proto",
    "build_global_label_proto",
    "build_hierarchical_label_proto",
    "build_junction_proto",
    "build_local_label_proto",
    "build_no_connect_proto",
    "build_text_proto",
    "build_textbox_proto",
    "build_wire_proto",
    "check_ipc_gate",
    "get_active_sheet",
    "LIBRARY_LOAD_TIMEOUT_S",
    "list_sheet_paths",
    "reset_runtime_gate_cache",
    "route_board_import_netlist",
    "route_schematic_add_sheet_pins",
    "route_schematic_clear_all",
    "route_schematic_create",
    "route_schematic_delete_by_reference",
    "route_schematic_delete_items",
    "route_schematic_delete_no_connects",
    "route_schematic_list_no_connects",
    "route_schematic_set_symbol_attributes",
    "route_schematic_update_property",
    "route_schematic_place_symbol",
    "route_schematic_save",
    "route_schematic_set_field_position",
    "SCH_IPC_FORCE_ENV",
    "SCH_IPC_PERSISTENCE_HINT",
    "SCH_IPC_VERIFY_ENV",
    "SchematicIPCRequiredError",
    "SchematicTargetError",
    "set_active_sheet",
    "SymbolPlacedButNotUpdatedError",
    "SymbolPlacementUnconfirmedError",
)
