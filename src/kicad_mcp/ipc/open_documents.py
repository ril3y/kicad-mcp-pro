"""Ask KiCad which documents it has open, telling "none" apart from "could not tell".

File-based edits may only write a board or schematic that KiCad does not have open,
or KiCad's next save puts the old contents back. Whether it is open must therefore be
known, not guessed from an error: only nothing listening on KiCad's socket, or KiCad
listing its open documents, is an answer. A timeout, an error reply or a busy KiCad is
not, because KiCad may be working on the very document right now.
"""

from __future__ import annotations

from typing import Any, Literal

import structlog

logger = structlog.get_logger(__name__)

__all__ = ["open_documents"]

Kind = Literal["board", "schematic"]


def _socket_for(kind: Kind) -> str | None:
    """The socket of the KiCad that edits ``kind`` documents, or None when no KiCad
    can have one open (headless mode with no server of that kind running).

    Each kind is asked of the KiCad its own client talks to: boards go through
    KiCadSession and kipy (the configured socket, else ``KICAD_API_SOCKET``, else the
    platform default), schematics through the master client's choice.
    """
    from . import headless
    from ._master_client import default_socket_path

    if headless.enabled():
        if kind not in headless.status():
            return None
        return headless.socket_for(kind)
    if kind == "schematic":
        return default_socket_path()
    import kipy.kicad

    from kicad_mcp.connection import _get_session

    chosen = _get_session().build_kwargs().get("socket_path")
    return str(chosen) if chosen else kipy.kicad._default_socket_path()


def open_documents(kind: Kind, *, timeout_ms: int = 5_000) -> list[Any] | None:
    """The documents of ``kind`` KiCad has open; ``[]`` when KiCad is not running.

    ``None`` means it could not be told: KiCad answered with an error, did not answer
    in time, or the reply could not be read. Each document is a ``DocumentSpecifier``
    (``project.path``, ``project.name`` and, for a board, ``board_filename``).
    """
    import pynng  # type: ignore[import-untyped]

    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        GetOpenDocuments,
        GetOpenDocumentsResponse,
    )
    from kicad_mcp._master_proto.mp.common.envelope_pb2 import (
        ApiRequest,
        ApiResponse,
        ApiStatusCode,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import DocumentType

    try:
        socket = _socket_for(kind)
    except Exception as exc:  # noqa: BLE001 - e.g. a headless server that will not start
        logger.info("open_documents_unknown", kind=kind, error=str(exc))
        return None
    if socket is None:
        return []
    command = GetOpenDocuments()
    command.type = DocumentType.DOCTYPE_PCB if kind == "board" else DocumentType.DOCTYPE_SCHEMATIC
    request = ApiRequest()
    request.message.Pack(command)
    request.header.client_name = "kicad-mcp"
    sock = pynng.Req0(recv_timeout=timeout_ms, send_timeout=timeout_ms)
    try:
        try:
            # block=True: pynng's default falls back to a background dial that never
            # fails, which would turn "KiCad is not running" into a timeout.
            sock.dial(socket, block=True)
        except pynng.exceptions.ConnectionRefused:
            return []
        except FileNotFoundError:
            return []
        sock.send(request.SerializeToString())
        reply = ApiResponse()
        reply.ParseFromString(sock.recv())
        if reply.status.status != ApiStatusCode.AS_OK:
            logger.info("open_documents_unknown", kind=kind, error=reply.status.error_message)
            return None
        response = GetOpenDocumentsResponse()
        if not reply.message.Unpack(response):
            return None
        return list(response.documents)
    except Exception as exc:  # noqa: BLE001 - any other failure: cannot tell
        logger.info("open_documents_unknown", kind=kind, error=str(exc))
        return None
    finally:
        sock.close()
