"""Refuse live edits when KiCad has a different project open than the configured one.

The IPC routes act on whatever document eeschema or pcbnew has open. When the agent
called ``kicad_set_project`` for one project while KiCad shows another, an edit would
land in the wrong design, so every route that picks an open document checks it here.
"""

from __future__ import annotations

import os
from pathlib import Path

__all__ = ["other_project_open"]


def other_project_open(project_path: object, *, editor: str) -> str | None:
    """Return why editing is refused, or ``None`` when the open document may be edited.

    ``project_path`` is the project directory KiCad reports for the open document
    (``DocumentSpecifier.project.path``). Editing is allowed when no project is
    configured, when KiCad reports no project, or when both name the same directory.
    """
    if not isinstance(project_path, str) or not project_path.strip():
        return None
    from kicad_mcp.config import get_config

    configured = get_config().project_dir
    if configured is None:
        return None
    open_dir = Path(project_path)
    try:
        if os.path.samefile(open_dir, configured):
            return None
    except OSError:
        if open_dir.expanduser().resolve() == Path(configured).expanduser().resolve():
            return None
    return (
        f"KiCad's {editor} has the project in {open_dir} open, but the server is set to "
        f"the project in {configured}. Nothing was changed there. Open the configured "
        f"project in KiCad, or call kicad_set_project() for the one that is open."
    )
