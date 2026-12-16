"""Footprint 3D model paths: remap them, resolve them, and edit them in a board file.

A board keeps each footprint's 3D models as ``(model "path" ...)`` entries. Paths
often carry KiCad path variables (``${KIPRJMOD}``, ``${KICAD11_3DMODEL_DIR}``) or an
absolute path from another machine. These helpers rewrite paths by prefix or suffix,
say whether a path points at a file on this machine, and rewrite the entries in a
``.kicad_pcb`` text without touching anything else in it.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .sexpr import _sexpr_string, _unescape_sexpr_string, top_level_blocks

Match = Literal["prefix", "suffix"]

_VARIABLE = re.compile(r"\$\{([^}]+)\}")
_MODEL_PATH = re.compile(r'\(model\s+("(?:\\.|[^"\\])*"|[^\s()]+)')
_REFERENCE = re.compile(
    r'\((?:property\s+"Reference"|fp_text\s+reference)\s+("(?:\\.|[^"\\])*"|[^\s()]+)'
)


def _slashes(path: str) -> str:
    return path.replace("\\", "/")


def remap(path: str, old: str, new: str, match: Match = "prefix") -> str | None:
    """Return ``path`` with ``old`` replaced by ``new``, or None if it does not match.

    ``prefix`` matches whole leading path parts (``a/b`` matches ``a/b/c.step`` but not
    ``a/bc/c.step``); ``suffix`` matches whole trailing parts (``r.wrl`` matches
    ``x/r.wrl`` but not ``x/ar.wrl``). Back and forward slashes are treated alike.
    """
    text, wanted = _slashes(path), _slashes(old)
    if match == "prefix":
        wanted = wanted.rstrip("/")
        if text == wanted:
            return new
        if wanted and text.startswith(wanted + "/"):
            return new.rstrip("/") + text[len(wanted) :]
        return None
    wanted = wanted.lstrip("/")
    if text == wanted:
        return new
    if wanted and text.endswith("/" + wanted):
        return text[: -len(wanted)] + new.lstrip("/")
    return None


def _user_variables() -> dict[str, str]:
    """Path variables defined in KiCad's preferences (Configure Paths)."""
    try:
        from ..discovery import find_kicad_user_env_vars

        return dict(find_kicad_user_env_vars())
    except Exception:  # noqa: BLE001 - no KiCad config means no user variables
        return {}


def bundled_model_dir(kicad_cli: Path) -> Path | None:
    """The 3D model folder shipped with the KiCad that ``kicad_cli`` belongs to."""
    contents = kicad_cli.parent.parent
    for candidate in (
        contents / "SharedSupport" / "3dmodels",  # macOS app bundle
        contents / "share" / "kicad" / "3dmodels",  # Linux, Windows
    ):
        if candidate.is_dir():
            return candidate
    return None


def variables(board_dir: Path, kicad_cli: Path, kicad_major: int) -> dict[str, str]:
    """The path variables KiCad would use for a board, lowest precedence first.

    KiCad's own default for its model folder, then the user's KiCad preferences, then
    the process environment; ``KIPRJMOD`` is always the board's folder.
    """
    values: dict[str, str] = {}
    bundled = bundled_model_dir(kicad_cli)
    if bundled is not None:
        values[f"KICAD{kicad_major}_3DMODEL_DIR"] = str(bundled)
    values.update(_user_variables())
    values.update({key: value for key, value in os.environ.items() if key.startswith("KICAD")})
    values["KIPRJMOD"] = str(board_dir)
    return values


def resolve(
    path: str,
    board_dir: Path,
    kicad_cli: Path,
    kicad_major: int,
    known: dict[str, str] | None = None,
) -> Path | None:
    """The file ``path`` points at on this machine, or None if it does not exist."""
    values = known if known is not None else variables(board_dir, kicad_cli, kicad_major)
    missing = False

    def expand(match: re.Match[str]) -> str:
        nonlocal missing
        if match.group(1) in values:
            return values[match.group(1)]
        missing = True
        return match.group(0)

    expanded = _VARIABLE.sub(expand, _slashes(path))
    if missing:
        return None
    candidate = Path(expanded)
    if not candidate.is_absolute():
        candidate = board_dir / candidate
    return candidate if candidate.is_file() else None


@dataclass(frozen=True)
class BoardModel:
    """One ``(model ...)`` entry of one footprint in a board file."""

    footprint: int  # position of the footprint among the board's footprints
    reference: str
    index: int  # position of the model among that footprint's models
    path: str
    path_start: int  # span of the path token in the board text
    path_end: int


def _atom(token: str) -> str:
    return _unescape_sexpr_string(token[1:-1]) if token.startswith('"') else token


def _footprints(text: str) -> list[tuple[int, int]]:
    head, children = top_level_blocks(text, "The board file")
    if head != "kicad_pcb":
        raise ValueError("The board file is not a kicad_pcb.")
    return [(start, end) for start, end, child, _atom_ in children if child == "footprint"]


def footprint_references(text: str) -> list[str]:
    """The reference of each footprint in the board, in file order ("" if none)."""
    references = []
    for start, end in _footprints(text):
        block = text[start:end]
        _head, children = top_level_blocks(block, "A footprint")
        reference = ""
        for child_start, child_end, child, _a in children:
            if child in ("property", "fp_text"):
                found = _REFERENCE.match(block[child_start:child_end])
                if found:
                    reference = _atom(found.group(1))
                    break
        references.append(reference)
    return references


def board_models(text: str) -> list[BoardModel]:
    """Every footprint 3D model entry in a ``.kicad_pcb`` text, in file order."""
    references = footprint_references(text)
    models: list[BoardModel] = []
    for ordinal, (start, end) in enumerate(_footprints(text)):
        block = text[start:end]
        _head, children = top_level_blocks(block, "A footprint")
        index = 0
        for child_start, child_end, child, _a in children:
            if child != "model":
                continue
            found = _MODEL_PATH.match(block[child_start:child_end])
            if not found:
                continue
            token_start = start + child_start + found.start(1)
            models.append(
                BoardModel(
                    footprint=ordinal,
                    reference=references[ordinal],
                    index=index,
                    path=_atom(found.group(1)),
                    path_start=token_start,
                    path_end=token_start + len(found.group(1)),
                )
            )
            index += 1
    return models


def rewrite_board_models(
    text: str,
    changes: dict[tuple[int, int], str],
    *,
    add: dict[int, str] | None = None,
) -> str:
    """Return the board text with model paths replaced and models added.

    ``changes`` maps ``(footprint position, model position)`` to a new path; ``add``
    maps a footprint position to the path of a model to append to it. Nothing else in
    the text changes. The result is checked to still parse as a board.
    """
    edits: list[tuple[int, int, str]] = []
    seen = set()
    for model in board_models(text):
        key = (model.footprint, model.index)
        if key in changes:
            edits.append((model.path_start, model.path_end, _sexpr_string(changes[key])))
            seen.add(key)
    unknown = set(changes) - seen
    if unknown:
        raise ValueError(f"No such footprint model: {sorted(unknown)}")
    footprints = _footprints(text)
    for ordinal, path in (add or {}).items():
        if not 0 <= ordinal < len(footprints):
            raise ValueError(f"No footprint at position {ordinal}.")
        _start, end = footprints[ordinal]
        close = end - 1  # the footprint's closing bracket
        entry = (
            f"\t(model {_sexpr_string(path)}\n\t\t\t(offset (xyz 0 0 0))\n"
            "\t\t\t(scale (xyz 1 1 1))\n\t\t\t(rotate (xyz 0 0 0))\n\t\t)\n\t"
        )
        edits.append((close, close, entry))
    for start, end, replacement in sorted(edits, key=lambda edit: edit[0], reverse=True):
        text = text[:start] + replacement + text[end:]
    _footprints(text)  # still a well-formed board
    return text
