"""Refuse live edits unless KiCad has the configured project's document open.

The IPC routes act on whatever document eeschema or pcbnew has open. When the agent
called ``kicad_set_project`` for one project while KiCad shows another, an edit would
land in the wrong design, so every route that picks an open document checks it here.
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["other_project_open", "same_folder"]


def same_folder(a: str | Path, b: str | Path) -> bool:
    """Whether two paths name the same folder (symlinks, case rules and a trailing /)."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()


def other_project_open(document: object, *, editor: str) -> str | None:
    """Return why editing ``document`` is refused, or ``None`` when it may be edited.

    ``document`` is the ``DocumentSpecifier`` KiCad reports for the open schematic or
    board. With no project configured anything may be edited. With one configured, the
    document must name the same project folder, the same project name (when KiCad gives
    one) and, for a board, the configured board file; a document that does not say which
    project it belongs to is refused, since it cannot be told apart from another one.
    An object without a ``project.path`` string is not a KiCad document and is left to
    the caller (test doubles).
    """
    project = getattr(document, "project", None)
    open_path = getattr(project, "path", None)
    if not isinstance(open_path, str):
        return None
    from kicad_mcp.config import get_config

    cfg = get_config()
    configured = cfg.project_dir
    if configured is None:
        return None
    fix = (
        "Nothing was changed. Open the configured project in KiCad, or call "
        "kicad_set_project() for the one that is open."
    )
    if not open_path.strip():
        return (
            f"KiCad's {editor} did not say which project its open document belongs to, "
            f"so it cannot be told apart from the configured project in {configured}. {fix}"
        )
    if not same_folder(open_path, configured):
        return (
            f"KiCad's {editor} has the project in {open_path} open, but the server is set "
            f"to the project in {configured}. {fix}"
        )
    open_name = getattr(project, "name", "")
    expected_name = cfg.project_file.stem if cfg.project_file is not None else None
    if isinstance(open_name, str) and open_name and expected_name and open_name != expected_name:
        return (
            f"KiCad's {editor} has project {open_name!r} open, but the server is set to "
            f"project {expected_name!r} in the same folder. {fix}"
        )
    board_file = getattr(document, "board_filename", "")
    if (
        isinstance(board_file, str)
        and board_file
        and cfg.pcb_file is not None
        and board_file != cfg.pcb_file.name
    ):
        return (
            f"KiCad's {editor} has {board_file} open, but the server is set to "
            f"{cfg.pcb_file.name}. {fix}"
        )
    return None
