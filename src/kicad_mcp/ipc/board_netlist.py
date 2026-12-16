# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportMissingImports=false
# pyright: reportAttributeAccessIssue=false
"""Board route: import a netlist into the open board over IPC."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass
from .sch_gate import SchematicIPCRequiredError, _KiCadFactory


def route_board_import_netlist(
    netlist_path: Path,
    *,
    dry_run: bool = False,
    delete_extra_footprints: bool = False,
    update_footprints: bool = True,
    kicad_factory: _KiCadFactory | None = None,
) -> tuple[int, int, int, str]:
    """Run KiCad's own netlist import on the open board.

    This is the API form of "Update PCB from Schematic": KiCad loads the footprints
    from its libraries, assigns pad nets and reports what changed. Returns
    ``(errors, warnings, new_footprints, report)``. Raises
    :class:`SchematicIPCRequiredError` when no board is open in the PCB editor.
    """
    if kicad_factory is None:
        from ._master_client import MasterKiCadClient

        def _factory() -> MasterKiCadClient:
            return MasterKiCadClient()

        kicad_factory = _factory

    from kicad_mcp._master_proto.mp.board.board_commands_pb2 import (
        NMM_UUID,
        ImportNetlist,
        ImportNetlistResponse,
    )
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        GetOpenDocuments,
        GetOpenDocumentsResponse,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import DocumentType

    from ._master_client import ApiError

    client = kicad_factory()
    docs_req = GetOpenDocuments()
    docs_req.type = DocumentType.DOCTYPE_PCB
    try:
        docs = list(client.send(docs_req, GetOpenDocumentsResponse).documents)
    except ApiError as exc:
        raise SchematicIPCRequiredError(
            "The PCB editor is not open in KiCad. Open the board (PCB Editor) and try again."
        ) from exc
    if not docs:
        raise SchematicIPCRequiredError(
            "No board is open in KiCad's PCB editor. Open the board and try again."
        )

    from .project_match import other_project_open

    refusal = other_project_open(docs[0].project.path, editor="PCB editor")
    if refusal:
        raise SchematicIPCRequiredError(refusal)

    request = ImportNetlist()
    request.board.CopyFrom(docs[0])
    request.netlist_path = str(netlist_path)
    request.dry_run = dry_run
    request.match_mode = NMM_UUID
    request.delete_extra_footprints = delete_extra_footprints
    request.update_footprints = update_footprints
    response = client.send(request, ImportNetlistResponse)
    return (
        int(response.error_count),
        int(response.warning_count),
        int(response.new_footprint_count),
        str(response.report),
    )
