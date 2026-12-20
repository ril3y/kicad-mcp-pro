"""A private copy of the board KiCad has open, made without writing the user's files.

KiCad's "save a copy" (``Board.save_as``) is not used: in the board editor it first
saves the open project's settings (``SavePcbCopy`` calls ``SaveProjectLocalSettings``,
which writes the ``.kicad_pro`` and ``.kicad_prl``). Instead the board is asked for its
file text (``SaveDocumentToString``, which writes nothing), and the project settings
and custom rules are copied as they are saved on disk. Board Setup changes that the
user has not saved yet are therefore not in the copy.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

SAVED_SETTINGS_NOTE = (
    "Project settings and custom rules are used as last saved; unsaved Board Setup "
    "changes are not included."
)


def rules_file(board: Any) -> Path | None:  # noqa: ANN401 - kipy Board
    """The open board's custom rules file (.kicad_dru), as KiCad finds it."""
    document = board.document
    if not document.board_filename or not document.project.path:
        return None
    name = Path(document.board_filename).with_suffix(".kicad_dru").name
    return Path(document.project.path) / name


def project_file(board: Any) -> Path | None:  # noqa: ANN401 - kipy Board
    """The open project's settings file (.kicad_pro)."""
    document = board.document
    if not document.project.path:
        return None
    stem = document.project.name or Path(document.board_filename).stem
    return Path(document.project.path) / f"{stem}.kicad_pro" if stem else None


def _read(path: Path | None) -> bytes | None:
    return path.read_bytes() if path is not None and path.is_file() else None


def snapshot(
    board: Any,  # noqa: ANN401 - kipy Board
    folder: Path,
    *,
    need_project: bool = False,
) -> tuple[Path, str, tuple[Any, ...]]:
    """Write the open board, its saved project settings and rules into ``folder``.

    Returns the board file written, its text, and everything a check of the copy
    depends on: which document it is, the board text, the project settings and the
    custom rules. Two snapshots with the same third part were checked alike.
    """
    folder.mkdir()
    document = board.document
    text = board.get_as_string()
    if not isinstance(text, str) or not text.lstrip().startswith("(kicad_pcb"):
        raise RuntimeError("KiCad gave no board text for the open board")
    copy = folder / "board.kicad_pcb"
    copy.write_text(text, encoding="utf-8")

    project = _read(project_file(board))
    if project is None and need_project:
        raise RuntimeError(
            "The board's project file is missing or not saved yet; save the board once "
            "(pcb_save) so its settings can be used"
        )
    if project is not None:
        (folder / "board.kicad_pro").write_bytes(project)
    rules = _read(rules_file(board))
    if rules is not None:
        (folder / "board.kicad_dru").write_bytes(rules)
    identity = (document.SerializeToString(deterministic=True), text, project, rules)
    return copy, text, identity


def write_copy(folder: Path, text: str, project: bytes | None, rules: bytes | None) -> Path:
    """Write a board text with the given project settings and rules into ``folder``."""
    folder.mkdir()
    copy = folder / "board.kicad_pcb"
    copy.write_text(text, encoding="utf-8")
    if project is not None:
        (folder / "board.kicad_pro").write_bytes(project)
    if rules is not None:
        (folder / "board.kicad_dru").write_bytes(rules)
    return copy


def run_drc(board_file: Path, name: str) -> dict[str, Any]:
    """KiCad's DRC report (JSON, all severities, zones refilled) for a board copy."""
    from typing import cast

    from ..utils.via_resize import check_report
    from .validation_reports import _run_check_report

    flags = ["--output", "{report}", "--format", "json", "--severity-all", "--refill-zones"]
    _path, report, error = _run_check_report(
        "DRC", [["pcb", "drc", *flags, "--exit-code-violations", str(board_file)]],
        board_file.with_name(f"{name}.json"),
    )  # fmt: skip
    if report is None:
        raise RuntimeError(error or "KiCad wrote no DRC report")
    return check_report(cast(dict[str, Any], report))
