"""Thread-safe KiCad IPC connection management."""

from __future__ import annotations

import threading
from collections.abc import Generator
from contextlib import contextmanager
from typing import cast

import structlog
from kipy.board import Board
from kipy.kicad import KiCad

from . import kipy_compat
from .config import get_config
from .errors import (
    KiCadBoardNotOpenError,
    KiCadConnectionTimeoutError,
    KiCadMcpError,
    KiCadNotRunningError,
)
from .kicad.session import KiCadSession

kipy_compat.install()


class KiCadConnectionError(KiCadNotRunningError):
    """Raised when KiCad IPC connection fails."""


logger = structlog.get_logger(__name__)
_lock = threading.RLock()
_session: KiCadSession | None = None
_kicad: object | None = None


def _get_session() -> KiCadSession:
    """Return the process-wide KiCad session adapter."""
    global _session
    with _lock:
        if _session is None:
            _session = KiCadSession(client_factory=KiCad, logger=logger)
        return _session


def _connection_error(exc: KiCadMcpError) -> KiCadConnectionError:
    return KiCadConnectionError(
        str(exc)
        or (
            "Could not connect to KiCad IPC API.\n"
            "Make sure KiCad is running and the IPC API is enabled:\n"
            "  KiCad -> Preferences -> Scripting -> Enable IPC API Server\n"
            "If you use a custom socket or token, set:\n"
            "  KICAD_MCP_KICAD_SOCKET_PATH\n"
            "  KICAD_MCP_KICAD_TOKEN"
        )
    )


def get_kicad() -> KiCad:
    """Return a thread-safe KiCad IPC connection."""
    global _kicad
    _ = get_config()
    try:
        _kicad = _get_session().client()
        return cast(KiCad, _kicad)
    except KiCadConnectionError:
        raise
    except KiCadMcpError as exc:
        raise _connection_error(exc) from exc


def _headless_board_server_gone() -> bool:
    """True in headless mode when the board's background API server is not running."""
    from .ipc import headless

    return headless.enabled() and "board" not in headless.status()


def get_board() -> Board:
    """Return the active board from KiCad, refusing one from another project."""
    board = _open_board()
    from .ipc.project_match import other_project_open

    try:
        document = board.document
    except AttributeError:
        document = None
    refusal = other_project_open(document, editor="PCB editor")
    if refusal:
        raise KiCadConnectionError(refusal)
    return board


def _shows_no_board_open(exc: BaseException) -> bool:
    """Whether ``exc`` (or what caused it) proves KiCad has no board open.

    True when nothing answers on the socket or KiCad answers that no PCB is open. A
    timeout or a busy KiCad proves nothing: it may be working on the board right now.
    """
    seen: BaseException | None = exc
    while seen is not None:
        text = str(seen)
        if isinstance(seen, KiCadConnectionTimeoutError) or "busy" in text.casefold():
            return False
        # Exactly the session's "nothing answered" error: KiCadConnectionError and the
        # timeout error subclass it but say nothing about whether a board is open.
        if type(seen) is KiCadNotRunningError:
            return True
        if (
            text.startswith(("Failed to connect", "Could not connect to KiCad IPC API. Make"))
            or "no PCB is open" in text
        ):
            return True
        seen = seen.__cause__
    return False


def open_board_relation() -> str:
    """How the board KiCad has open relates to the configured one.

    "closed" when KiCad is not running or has no board open; otherwise
    :func:`~kicad_mcp.ipc.project_match.document_relation`'s answer ("same",
    "different", "unknown" or "unconfigured"). Only nothing answering on KiCad's socket,
    or KiCad answering that no PCB is open, counts as closed: a busy, slow or failing
    KiCad may still have the board open.
    """
    from .ipc.project_match import document_relation

    try:
        board = _open_board()
    except (KiCadMcpError, OSError) as exc:
        closed = _shows_no_board_open(exc)
        logger.debug("open_board_relation", closed=closed, error=str(exc))
        return "closed" if closed else "unknown"
    try:
        document = board.document
    except AttributeError:
        document = None
    relation, _reason = document_relation(document, editor="PCB editor")
    return relation


def _open_board() -> Board:
    """Return the board KiCad has open, reconnecting once to a restarted headless server."""
    try:
        return cast(Board, _get_session().board())
    except (KiCadConnectionError, KiCadBoardNotOpenError, KiCadMcpError) as first:
        # The headless server can be stopped from outside (it shares KiCad's process
        # name). The cached client then points at a dead socket: drop it and connect
        # again, which starts a fresh server.
        from .ipc import headless

        if headless.enabled():
            # Also when a new server is already up (another client started it): the
            # cached client still belongs to the one that went away.
            reset_connection()
        elif isinstance(first, KiCadConnectionError):
            raise
        elif not isinstance(first, KiCadBoardNotOpenError):
            raise _connection_error(first) from first
    try:
        return cast(Board, _get_session().board())
    except KiCadConnectionError:
        raise
    except KiCadBoardNotOpenError as exc:
        logger.debug("kicad_get_board_failed", error=str(exc))
        message = str(exc)
        if "busy" not in message.casefold():
            message = (
                "KiCad IPC is reachable, but no PCB is open in the active KiCad session.\n"
                "Open a .kicad_pcb file in KiCad or call kicad_set_project() to point the "
                "server at the expected project files."
            )
        raise KiCadConnectionError(message) from exc
    except KiCadMcpError as exc:
        raise _connection_error(exc) from exc


def reset_connection() -> None:
    """Force reconnect on next use."""
    global _session, _kicad
    with _lock:
        if _kicad is not None:
            close_fn = getattr(_kicad, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as exc:
                    logger.debug("kicad_close_failed", error=str(exc))
        if _session is not None:
            _session.reset()
        _session = None
        _kicad = None


@contextmanager
def board_transaction() -> Generator[Board, None, None]:
    """Context manager for board operations."""
    with _lock:
        board = get_board()
        try:
            yield board
        except KiCadConnectionError:
            reset_connection()
            raise


# Suffix appended to every success response from a tool that mutates pcbnew's
# in-memory board over IPC (``board.update_items`` / ``create_items`` /
# ``remove_items_by_id`` / ``refill_zones``). These tools never write to the
# ``.kicad_pcb`` file themselves; the change lives only in pcbnew's session
# until ``pcb_save()`` flushes it. KiCad's autosave timer writes
# ``_autosave-*.kicad_pcb`` siblings, not the canonical file, so close-without-
# save silently loses the edit. Lives in ``connection.py`` (alongside
# ``board_transaction``) so every IPC-mutating module can import it without
# crossing tool-package boundaries — see ``tools/pcb.py``, ``tools/routing.py``,
# ``tools/power_integrity.py``.
PERSISTENCE_HINT = (
    "Call pcb_save() to persist — the change is in-memory only and "
    "will be lost if pcbnew closes without saving."
)
