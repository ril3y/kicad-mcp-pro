# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownParameterType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportMissingImports=false
# pyright: reportAttributeAccessIssue=false
"""The IPC gate for schematic edits: KiCad version check, open-schematic check, active sheet.

Every schematic route asks ``check_ipc_gate`` before touching KiCad, and resolves the
sheet it edits with ``_target_document``. The version cache and the active-sheet
variable live here only.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from .schematic import Schematic

logger = structlog.get_logger(__name__)


# ``kipy.kicad.KiCad`` is marked ``py.typed`` upstream but pyright still
# resolves its public API as Unknown — using the real class name in
# typed signatures here would push 1+ ``partially unknown`` errors into
# every caller's file. We alias to ``Any`` so the gate's public surface
# stays clean for downstream type-checking. The runtime contract is
# unaffected: callers always pass a callable that yields a real
# :class:`kipy.kicad.KiCad`.
_KiCadFactory = Callable[[], Any]


#: When set, the gate treats an ``AS_UNHANDLED`` response to ``GetVersion``
#: as "trust the operator" instead of raising. This is the standalone-
#: eeschema case (eeschema launched directly doesn't register
#: ``GetVersion`` — only the project manager does), so the operator has
#: to opt INTO a slightly-relaxed verification path. Without this flag
#: the gate raises on ``AS_UNHANDLED``.
SCH_IPC_FORCE_ENV = "KICAD_MCP_SCH_IPC_FORCE"


#: Optional post-write verification. When set, after a successful
#: ``CreateItems`` we round-trip the created items back via
#: ``GetItemsById`` and assert their KIIDs land where we expect. Doubles
#: the IPC traffic per call but catches the case where eeschema's
#: deserializer accepts garbage and stores a malformed item.
SCH_IPC_VERIFY_ENV = "KICAD_MCP_SCH_IPC_VERIFY"


#: Persistence hint appended to IPC success responses, mirroring the
#: pcbnew convention in :data:`kicad_mcp.connection.PERSISTENCE_HINT`.
#: When an edit went through IPC, the change lives only in eeschema's
#: in-memory document; the user MUST call ``sch_save()`` to flush.
SCH_IPC_PERSISTENCE_HINT = (
    "Call sch_save() to persist — the change is in eeschema's session only and "
    "will be lost if the editor closes without saving."
)


class SchematicIPCRequiredError(RuntimeError):
    """Raised when a schematic mutation cannot be dispatched over IPC.

    There is no file-edit fallback. Callers receive this exception with
    a concrete ``reason`` describing what gate failed (version missing
    fix, no open schematic, connection refused, etc.) so the operator
    can act on it.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SchematicTargetError(SchematicIPCRequiredError):
    """KiCad is reachable, but the document or sheet to edit cannot be safely named.

    Another project is open, the sheet is ambiguous or missing, or KiCad's answer was
    not usable. Unlike a closed KiCad this must stop the edit: falling back to the
    schematic file would edit a sheet nobody asked for.
    """


class SymbolPlacedButNotUpdatedError(RuntimeError):
    """A symbol was placed, but KiCad did not confirm the follow-up field update.

    The symbol is on the sheet: placing it again would make a duplicate. Carries the
    placed symbol's ``placed_id`` (KIID) and ``reference`` so callers can say which.
    """

    def __init__(self, message: str, *, placed_id: str, reference: str) -> None:
        super().__init__(message)
        self.placed_id = placed_id
        self.reference = reference


class SymbolPlacementUnconfirmedError(RuntimeError):
    """KiCad accepted a placement but its reply did not show the placed symbol.

    KiCad commits the placement before it builds the reply, so the symbol is probably
    on the sheet; it cannot be named, so the sheet must be checked before retrying.
    """


#: Upstream commit hash that landed the defensive ``CreateItems`` fix.
#: Build strings AFTER this commit will contain a hash newer than this in
#: their ``g<hash>`` suffix, but we cannot easily compare two arbitrary
#: git hashes for ordering. Instead we use a coarse heuristic on the
#: major/minor version (see :func:`_full_version_has_fix`) and treat the
#: literal hash match as a positive signal.
_FIX_COMMIT_HASH = "3dca4e0e38"


#: The first KiCad release branch that will SHIP with the fix already
#: applied. Anything < (major, minor) gates the IPC path off; anything >=
#: is presumed safe. This is a conservative lower bound: the fix landed
#: while master was tracking ``10.99.x`` (the pre-release series for
#: KiCad 11), so any build reporting a minor of 99 or higher is on a
#: branch that contains the fix.
_FIRST_FIXED_RELEASE: tuple[int, int] = (10, 99)


def _full_version_has_fix(full_version: str) -> bool:
    """Heuristic: does this git-describe string represent a KiCad with the fix?

    The ``full_version`` field comes from kipy's :class:`KiCadVersion`
    proto, which mirrors KiCad's ``git describe --tags`` output. The
    format observed in practice is::

        <major>.<minor>.<patch>-<n_commits>-g<short_hash>

    Examples:

    * ``10.0.3``                       — stable release, NO fix
    * ``10.0.3-12-gabcdef1234``        — patched stable, fix is uncertain
                                        (we'd need full git ordering to be
                                        sure), so we treat it as missing
    * ``10.99.0-1059-g0895df3e3c``     — pre-release master, HAS fix
    * ``11.0.0-0-gffffffffff``         — future release, HAS fix
    * any string containing ``3dca4e0e38`` — explicit positive match

    The heuristic is conservative: when in doubt, return ``False`` and
    route to the safer file-based path.
    """

    if not full_version:
        return False

    # Explicit match on the fix commit hash anywhere in the describe
    # string — this is the strongest positive signal we have. Real-world
    # describe output never contains the merge-target hash directly, but
    # nightly tarballs sometimes embed it in build metadata, and it makes
    # the function easy to reason about under test.
    if _FIX_COMMIT_HASH in full_version:
        return True

    # Strip any leading "v" and split on "-" to peel off the version
    # tuple. We tolerate trailing parts (commit count, hash) but require
    # the leading element to parse as <major>.<minor>.<patch>.
    head = full_version.lstrip("v").split("-", 1)[0]
    match = re.match(r"^(\d+)\.(\d+)\.(\d+)$", head)
    if match is None:
        return False

    major = int(match.group(1))
    minor = int(match.group(2))

    fixed_major, fixed_minor = _FIRST_FIXED_RELEASE
    if major > fixed_major:
        return True
    if major == fixed_major and minor >= fixed_minor:
        return True
    return False


_cache_lock = threading.Lock()


_version_cache: bool | None = None


def reset_runtime_gate_cache() -> None:
    """Forget the cached version-detection result.

    Public so tests can call it between scenarios; production code does
    not need to invoke this since the connected KiCad version cannot
    change within a single MCP server lifetime.
    """

    global _version_cache
    with _cache_lock:
        _version_cache = None


def _connected_kicad_has_fix(kicad_factory: _KiCadFactory | None = None) -> bool:
    """Return True iff the connected KiCad's reported version contains the fix.

    Results are cached for the lifetime of the process — see
    :func:`reset_runtime_gate_cache` for the test-side reset.

    ``kicad_factory`` is injectable for tests; production callers leave
    it ``None`` and pick up :func:`kicad_mcp.connection.get_kicad`. We
    import that lazily so that this module remains importable in
    environments where the IPC stack is not wired up.
    """

    global _version_cache
    with _cache_lock:
        if _version_cache is not None:
            return _version_cache

    if kicad_factory is None:
        from . import headless

        if headless.enabled():
            # ``kicad-cli api-server`` exists only in builds that have the fix, and it
            # does not answer GetVersion.
            with _cache_lock:
                _version_cache = True
            return True

    if kicad_factory is None:
        # Direct master client — kipy is deliberately NOT imported here
        # because it ships older proto descriptors that collide with our
        # vendored master stubs in the global protobuf descriptor pool.
        # We construct a fresh client per call (the gate caches the
        # final has_fix decision anyway).
        from ._master_client import MasterKiCadClient

        def _factory() -> MasterKiCadClient:
            return MasterKiCadClient()

        kicad_factory = _factory

    try:
        # The master client doesn't expose ``.get_version`` directly;
        # send the proto and parse the response.
        from kicad_mcp._master_proto.mp.common.commands.base_commands_pb2 import (
            GetVersion,
            GetVersionResponse,
        )

        client = kicad_factory()
        response = client.send(GetVersion(), GetVersionResponse)
        full = str(response.version.full_version or "")
        has_fix = _full_version_has_fix(full)
    except Exception as exc:
        # ``GetVersion`` is only registered by the ``kicad.exe`` project
        # manager — when the user launches eeschema directly (a common
        # workflow on nightlies and the case live-tested 2026-05-22),
        # the version probe returns AS_UNHANDLED. We can't tell from
        # that whether the connected build is stable or nightly, so we
        # defer to the operator: if they explicitly opted in via the
        # env var (already checked at this point), trust them. If the
        # probe failed for any OTHER reason (no socket, parse error,
        # connection refused), fail-closed.
        message = str(exc)
        is_unhandled = (
            "no handler available" in message.lower() or "as_unhandled" in message.lower()
        )
        force_env = os.environ.get(SCH_IPC_FORCE_ENV, "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        # Fallback: flag file at ~/.kicad-mcp-force-ipc. On Windows the User
        # env var is unreliable for child processes of GUI shells (Claude
        # Code, VS Code, etc.) that don't re-read HKCU\Environment on
        # WM_SETTINGCHANGE. A flag file is read fresh every invocation.
        force_file = False
        try:
            from pathlib import Path as _Path

            if (_Path.home() / ".kicad-mcp-force-ipc").exists():
                force_file = True
        except Exception:  # noqa: BLE001, S110
            pass
        force = force_env or force_file
        if is_unhandled and force:
            # Standalone eeschema (no project manager) doesn't register
            # GetVersion. The operator has explicitly opted into the
            # relaxed verification path; trust them.
            logger.info(
                "schematic_ipc_version_probe_unhandled_force_assume_ok",
                error=message,
            )
            has_fix = True
        elif is_unhandled:
            # Default behaviour for AS_UNHANDLED: fail closed. The module
            # docstring's promised contract.
            logger.info(
                "schematic_ipc_version_probe_unhandled_fail_closed",
                error=message,
                hint=f"Set {SCH_IPC_FORCE_ENV}=1 to bypass when launching eeschema directly.",
            )
            has_fix = False
        else:
            logger.info(
                "schematic_ipc_version_probe_failed",
                error_type=type(exc).__name__,
                error=message,
            )
            has_fix = False
    else:
        logger.info(
            "schematic_ipc_version_probed",
            full_version=full,
            has_fix=has_fix,
        )

    with _cache_lock:
        _version_cache = has_fix
    return has_fix


def _has_open_schematic(kicad_factory: _KiCadFactory | None = None) -> bool:
    """Return True iff at least one schematic document is open in eeschema."""

    if kicad_factory is None:
        from ._master_client import MasterKiCadClient

        def _factory() -> MasterKiCadClient:
            return MasterKiCadClient()

        kicad_factory = _factory

    try:
        # Use master protos — kipy.proto stays out of the descriptor pool.
        from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
            GetOpenDocuments,
            GetOpenDocumentsResponse,
        )
        from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import DocumentType

        client = kicad_factory()
        cmd = GetOpenDocuments()
        cmd.type = DocumentType.DOCTYPE_SCHEMATIC
        response = client.send(cmd, GetOpenDocumentsResponse)
        docs = list(response.documents)
    except Exception as exc:
        logger.info(
            "schematic_ipc_open_doc_probe_failed",
            error_type=type(exc).__name__,
            error=str(exc),
        )
        return False
    return bool(docs)


def schematic_may_be_open(kicad_factory: _KiCadFactory | None = None) -> bool:
    """False only when KiCad is known to have no schematic open.

    That is when nothing answers on its socket, or when it answers that no schematic
    is open. A KiCad that answers with an error, or not at all after connecting, may
    still have the schematic open, so a file edit then could be undone by its next
    save.
    """
    from ._master_client import ConnectionError as IPCConnectionError
    from ._master_client import MasterKiCadClient

    factory: _KiCadFactory = kicad_factory or MasterKiCadClient
    try:
        from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
            GetOpenDocuments,
            GetOpenDocumentsResponse,
        )
        from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import DocumentType

        command = GetOpenDocuments()
        command.type = DocumentType.DOCTYPE_SCHEMATIC
        response = factory().send(command, GetOpenDocumentsResponse)
    except IPCConnectionError as exc:
        if str(exc).startswith("Failed to connect"):
            return False
        logger.info("schematic_open_probe_unanswered", error=str(exc))
        return True
    except Exception as exc:  # noqa: BLE001 - an error answer is not "closed"
        logger.info("schematic_open_probe_failed", error_type=type(exc).__name__)
        return True
    return bool(list(response.documents))


def check_ipc_gate(
    *,
    kicad_factory: _KiCadFactory | None = None,
) -> tuple[bool, str]:
    """Probe the IPC gate. Returns ``(ok, reason)``.

    ``ok`` is True only when both of these hold:

    1. The connected KiCad reports a version containing the fix.
    2. There is at least one open schematic document.

    On failure ``reason`` is a human-readable string explaining which
    gate failed. There is no fallback — the caller is expected to either
    proceed (``ok=True``) or raise :class:`SchematicIPCRequiredError`.
    """

    if not _connected_kicad_has_fix(kicad_factory):
        reason = (
            "KiCad IPC version does not contain the schematic-IPC fix "
            "(commit 3dca4e0e38, first shipped on 10.99 / nightly). "
            f"If you are running standalone eeschema, set {SCH_IPC_FORCE_ENV}=1 "
            "to bypass the version probe."
        )
        logger.info("schematic_route_decision", path="raise", reason="version_lacks_fix")
        return False, reason

    if not _has_open_schematic(kicad_factory):
        reason = (
            "No schematic document is open in eeschema. Open the project "
            "in eeschema before calling schematic mutation tools."
        )
        logger.info("schematic_route_decision", path="raise", reason="no_open_schematic")
        return False, reason

    logger.info("schematic_route_decision", path="ipc", reason="all_gates_passed")
    return True, ""


# Kept in the process environment, not in a module variable: after dev_reload_tools
# more than one copy of this module can be alive, and they must agree on the sheet.
_ACTIVE_SHEET_ENV = "KICAD_MCP_ACTIVE_SHEET_STATE"


os.environ.pop(_ACTIVE_SHEET_ENV, None)  # a fresh import starts at the root sheet


def get_active_sheet() -> str:
    """Return the sheet schematic edits are directed to; "" means the root sheet."""
    return os.environ.get(_ACTIVE_SHEET_ENV, "")


def set_active_sheet(sheet: str) -> None:
    """Direct later schematic edits to a sheet, by name or path; "" or "/" is the root."""
    os.environ[_ACTIVE_SHEET_ENV] = "" if sheet.strip() in ("", "/") else sheet.strip()


def list_sheet_paths(client: Any, document: Any) -> list[tuple[str, str, Any]]:  # noqa: ANN401
    """Return (human path, name, SheetPath) for every sheet in the open schematic."""
    from kicad_mcp._master_proto.mp.schematic.schematic_commands_pb2 import (
        GetSchematicHierarchy,
        SchematicHierarchyResponse,
    )

    request = GetSchematicHierarchy()
    request.document.CopyFrom(document)
    response = client.send(request, SchematicHierarchyResponse)
    found: list[tuple[str, str, Any]] = []
    pending = list(response.top_level_sheets)
    while pending:
        sheet = pending.pop(0)
        found.append((sheet.path.path_human_readable, sheet.name, sheet.path))
        pending.extend(sheet.children)
    return found


def _target_document(client: Any, docs: list[Any]) -> Any:  # noqa: ANN401
    """Return the open schematic document, pointed at the active sheet (root if none).

    Every caller writes to the sheet this returns, so it never guesses; see
    :func:`_resolve_sheet`.
    """
    return _resolve_sheet(client, docs[0], get_active_sheet())


def _root_document(client: Any, docs: list[Any]) -> Any:  # noqa: ANN401
    """Return the open schematic document pointed at the root sheet, whatever is active."""
    return _resolve_sheet(client, docs[0], "")


def _resolve_sheet(client: Any, doc: Any, sheet: str) -> Any:  # noqa: ANN401
    """Return a copy of ``doc`` pointed at ``sheet``, named outright from the hierarchy.

    The document KiCad reports points at whichever sheet was edited last, and falling
    back to it could send a destructive edit (clear-all, delete) to the wrong sheet, so
    this raises rather than guess.

    ``sheet`` is "" for the root. With a "/" in it ("/Power/", "A/Power") it is a path,
    matched exactly, never by its last part. Without one it is a sheet name, and a name
    shared by several sheets is refused as ambiguous.

    A document from another project than the configured one is refused too.
    """
    from .project_match import other_project_open

    refusal = other_project_open(doc, editor="schematic editor")
    if refusal:
        raise SchematicTargetError(refusal)
    try:
        paths = list_sheet_paths(client, doc)
    except Exception as exc:  # noqa: BLE001 - surfaced to the caller as a refusal
        logger.warning("schematic_sheet_lookup_failed", error=str(exc))
        raise SchematicTargetError(
            f"Could not list the schematic's sheets to find the "
            f"{'root sheet' if not sheet else repr(sheet) + ' sheet'}, so nothing was "
            f"changed: {exc}"
        ) from exc

    def pointed_at(sheet_path: Any) -> Any:  # noqa: ANN401
        target = type(doc)()
        target.CopyFrom(doc)
        target.sheet_path.CopyFrom(sheet_path)
        return target

    if not sheet:
        for human_path, _name, sheet_path in paths:
            if human_path == "/":
                return pointed_at(sheet_path)
        logger.warning("schematic_root_sheet_not_reported")
        raise SchematicTargetError(
            "KiCad did not report the root sheet, so nothing was changed. "
            "Call sch_set_active_sheet() with a sheet from sch_list_sheets()."
        )

    if "/" in sheet:
        wanted_path = sheet.strip().strip("/").casefold()
        hits = [(h, sp) for h, _n, sp in paths if h.strip("/").casefold() == wanted_path]
    else:
        wanted_name = sheet.strip().casefold()
        hits = [(h, sp) for h, n, sp in paths if n.casefold() == wanted_name]
    if len(hits) == 1:
        return pointed_at(hits[0][1])
    if len(hits) > 1:
        choices = ", ".join(h for h, _sp in hits)
        raise SchematicTargetError(
            f"Sheet {sheet!r} names {len(hits)} sheets ({choices}). "
            "Call sch_set_active_sheet() with the full path of one of them."
        )
    raise SchematicTargetError(
        f"Sheet {sheet!r} was not found in the open schematic. "
        "Call sch_set_active_sheet() with a sheet from sch_list_sheets()."
    )


def _open_schematic_for_ipc(
    kicad_factory: _KiCadFactory | None = None,
) -> Schematic:
    """Build a :class:`Schematic` wrapping the first open schematic document.

    Separate from :func:`kicad_mcp.ipc.schematic.open_schematic` so we
    can inject ``kicad_factory`` from tests without monkeypatching the
    other module.
    """

    if kicad_factory is None:
        from ._master_client import MasterKiCadClient

        def _factory() -> MasterKiCadClient:
            return MasterKiCadClient()

        kicad_factory = _factory

    # Master protos only — kipy.proto MUST NOT be imported here.
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        GetOpenDocuments,
        GetOpenDocumentsResponse,
    )
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import DocumentType

    from .schematic import Schematic

    client = kicad_factory()
    cmd = GetOpenDocuments()
    cmd.type = DocumentType.DOCTYPE_SCHEMATIC
    response = client.send(cmd, GetOpenDocumentsResponse)
    docs = list(response.documents)
    if not docs:
        raise RuntimeError(
            "No schematic document is open in eeschema. Cannot dispatch schematic IPC mutation."
        )
    return Schematic(_target_document(client, docs), client=client)
