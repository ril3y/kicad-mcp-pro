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

__all__ = ["Relation", "document_relation", "lock_file", "other_project_open", "same_folder"]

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


def _expected_name(cfg: object, editor: str) -> tuple[str | None, str | None]:
    """The project name the open document must report, or a conflict message."""
    project_file = getattr(cfg, "project_file", None)
    own = getattr(cfg, "pcb_file" if editor == "PCB editor" else "sch_file", None)
    if project_file is not None and own is not None and own.stem != project_file.stem:
        return None, (
            f"The server is set to project {project_file.name} but to {own.name} for the "
            f"{editor}, so the open document cannot be matched to either."
        )
    if project_file is not None:
        return project_file.stem, None
    return (own.stem if own is not None else None), None


def document_relation(document: object, *, editor: str) -> tuple[Relation, str | None]:
    """Classify ``document`` (KiCad's ``DocumentSpecifier``) against the configuration.

    Returns the relation and, unless it is ``same`` or ``unconfigured``, why an edit of
    the open document is refused. ``editor`` is "PCB editor" or "schematic editor".
    """
    from kicad_mcp.config import get_config

    cfg = get_config()
    configured = cfg.project_dir
    if configured is None:
        return "unconfigured", None
    project = getattr(document, "project", None)
    open_path = getattr(project, "path", None)
    if not isinstance(open_path, str) or not open_path.strip():
        return "unknown", (
            f"KiCad's {editor} did not say which project its open document belongs to, "
            f"so it cannot be told apart from the configured project in {configured}. {_FIX}"
        )
    if not same_folder(open_path, configured):
        return "different", (
            f"KiCad's {editor} has the project in {open_path} open, but the server is set "
            f"to the project in {configured}. {_FIX}"
        )
    expected, conflict = _expected_name(cfg, editor)
    if conflict:
        return "unknown", f"{conflict} {_FIX}"
    open_name = getattr(project, "name", None)
    if expected and (not isinstance(open_name, str) or open_name != expected):
        return "unknown", (
            f"KiCad's {editor} has project {open_name or '(unnamed)'!r} open in the "
            f"configured folder, but the server is set to project {expected!r}. {_FIX}"
        )
    pcb_file = getattr(cfg, "pcb_file", None)
    if editor == "PCB editor" and pcb_file is not None:
        board_file = getattr(document, "board_filename", None)
        if not isinstance(board_file, str) or not board_file:
            return "unknown", (f"KiCad's {editor} did not say which board file it has open. {_FIX}")
        if board_file != pcb_file.name:
            return "different", (
                f"KiCad's {editor} has {board_file} open, but the server is set to "
                f"{pcb_file.name}. {_FIX}"
            )
    return "same", None


def other_project_open(document: object, *, editor: str) -> str | None:
    """Why editing the open ``document`` is refused, or ``None`` when it may be edited."""
    relation, reason = document_relation(document, editor=editor)
    return None if relation in ("same", "unconfigured") else reason
