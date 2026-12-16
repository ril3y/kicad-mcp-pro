"""Tell whether the document KiCad has open is the configured project's.

The IPC routes act on whatever document eeschema or pcbnew has open. When the agent
called ``kicad_set_project`` for one project while KiCad shows another, an edit would
land in the wrong design, so every route that picks an open document checks it here.
File-based edits use the same answer the other way round: they may only write the
configured file when KiCad is known not to have it open.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

__all__ = [
    "Relation",
    "document_relation",
    "lock_file",
    "other_project_open",
    "same_file",
    "same_folder",
]

Relation = Literal["unconfigured", "same", "different", "unknown"]
"""How an open document relates to the configured target.

``same``: it is the configured project (and board file). ``different``: it is
positively another file, so the configured file is not open in it. ``unknown``: it
cannot be told apart from the configured target. ``unconfigured``: no project is set.
"""

_FIX = (
    "Nothing was changed. Open the configured project in KiCad, or call "
    "kicad_set_project() for the one that is open."
)


def same_folder(a: str | Path, b: str | Path) -> bool:
    """Whether two paths name the same folder (symlinks, case rules and a trailing /)."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()


def lock_file(path: Path) -> Path:
    """The lock file KiCad keeps beside a document it has open (``~name.ext.lck``)."""
    return path.with_name(f"~{path.name}.lck")


def same_file(a: Path, b: Path) -> bool:
    """Whether two paths name the same file; a missing file compares by resolved path."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return a.expanduser().resolve() == b.expanduser().resolve()


def document_relation(document: object, *, editor: str) -> tuple[Relation, str | None]:
    """Classify ``document`` (KiCad's ``DocumentSpecifier``) against the configuration.

    Returns the relation and, unless it is ``same`` or ``unconfigured``, why an edit of
    the open document is refused. ``editor`` is "PCB editor" or "schematic editor".

    A board is identified by its full path: the project folder KiCad reports joined
    with its ``board_filename``. A schematic document names only its project, so its
    root sheet is taken as ``<project folder>/<project name>.kicad_sch``.
    """
    from kicad_mcp.config import get_config

    cfg = get_config()
    if cfg.project_dir is None:
        return "unconfigured", None
    project = getattr(document, "project", None)
    open_path = getattr(project, "path", None)
    open_name = getattr(project, "name", None)
    if not isinstance(open_path, str) or not open_path.strip():
        return "unknown", (
            f"KiCad's {editor} did not say which project its open document belongs to, "
            f"so it cannot be told apart from the configured project in "
            f"{cfg.project_dir}. {_FIX}"
        )
    folder = Path(open_path)
    if editor == "PCB editor":
        return _board_relation(cfg, document, folder, open_name)
    return _schematic_relation(cfg, folder, open_name)


def _board_relation(
    cfg: object, document: object, folder: Path, open_name: object
) -> tuple[Relation, str | None]:
    configured = getattr(cfg, "pcb_file", None)
    board_file = getattr(document, "board_filename", None)
    if not isinstance(board_file, str) or not board_file:
        return "unknown", f"KiCad's PCB editor did not say which board file it has open. {_FIX}"
    open_board = folder / board_file
    if configured is None:
        if same_folder(folder, cfg.project_dir):  # type: ignore[attr-defined]
            return "unknown", (
                f"KiCad's PCB editor has {open_board} open, but the server has no board "
                f"configured. {_FIX}"
            )
        return "different", (
            f"KiCad's PCB editor has {open_board} open, outside the configured project "
            f"in {cfg.project_dir}. {_FIX}"  # type: ignore[attr-defined]
        )
    if not same_file(open_board, Path(configured)):
        return "different", (
            f"KiCad's PCB editor has {open_board} open, but the server is set to "
            f"{configured}. {_FIX}"
        )
    project_file = getattr(cfg, "project_file", None)
    expected = Path(project_file).stem if project_file is not None else Path(configured).stem
    if not isinstance(open_name, str) or open_name != expected:
        return "unknown", (
            f"KiCad's PCB editor has {open_board} open as project {open_name or '(unnamed)'!r}, "
            f"but the server is set to project {expected!r}. {_FIX}"
        )
    return "same", None


def _schematic_relation(
    cfg: object, folder: Path, open_name: object
) -> tuple[Relation, str | None]:
    if not isinstance(open_name, str) or not open_name:
        return "unknown", f"KiCad's schematic editor did not say which project it has open. {_FIX}"
    open_root = folder / f"{open_name}.kicad_sch"
    configured = getattr(cfg, "sch_file", None)
    project_file = getattr(cfg, "project_file", None)
    if configured is None:
        if project_file is None:
            return "unknown", f"The server has no schematic configured. {_FIX}"
        configured = Path(project_file).with_suffix(".kicad_sch")
    configured = Path(configured)
    if project_file is not None and not same_file(
        configured, Path(project_file).with_suffix(".kicad_sch")
    ):
        # A schematic that is not the project's root may be one of its sheets, which
        # KiCad then holds in memory: neither "this one" nor "another" can be told.
        return "unknown", (
            f"The server is set to project {Path(project_file).name} but to schematic "
            f"{configured}, which is not its root sheet, so the open document cannot be "
            f"matched to either. {_FIX}"
        )
    if same_file(open_root, configured):
        return "same", None
    return "different", (
        f"KiCad's schematic editor has {open_root} open, but the server is set to "
        f"{configured}. {_FIX}"
    )


def other_project_open(document: object, *, editor: str) -> str | None:
    """Why editing the open ``document`` is refused, or ``None`` when it may be edited."""
    relation, reason = document_relation(document, editor=editor)
    return None if relation in ("same", "unconfigured") else reason
