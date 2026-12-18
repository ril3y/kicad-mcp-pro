"""Footprint 3D model paths: remap them, resolve them, and edit them in a board file.

A board keeps each footprint's 3D models as ``(model "path" ...)`` entries. Paths
often carry KiCad path variables (``${KIPRJMOD}``, ``${KICAD11_3DMODEL_DIR}``) or an
absolute path from another machine. These helpers rewrite paths by prefix or suffix,
say whether a path points at a file on this machine, and rewrite the entries in a
``.kicad_pcb`` text without touching anything else in it.
"""

from __future__ import annotations

import math
import os
import platform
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


LIBRARY_DIRS_ENV = "KICAD_MCP_3DMODEL_DIRS"
"""Extra KiCad 3D model library folders to search, separated by ``os.pathsep``."""

# A path into KiCad's own model library, under any version's variable.
_LIBRARY_PATH = re.compile(r"^\$\{(KICAD\d*_3DMODEL_DIR|KISYS3DMOD)\}/(.+)$")


def _is_model_library(folder: Path) -> bool:
    """A folder laid out like KiCad's model library: it holds ``*.3dshapes`` folders."""
    try:
        return folder.is_dir() and any(child.is_dir() for child in folder.glob("*.3dshapes"))
    except OSError:
        return False


def _install_roots(kicad_cli: Path) -> list[Path]:
    """The KiCad install ``kicad_cli`` belongs to, then KiCad installs beside it."""
    app = next((parent for parent in kicad_cli.parents if parent.suffix == ".app"), None)
    install = app.parent if app is not None else kicad_cli.parent.parent
    roots = [install]
    try:
        # Names first: under /usr the parent is /, and probing every mount is slow.
        named = [s for s in install.parent.iterdir() if s.name.casefold().startswith("kicad")]
        roots += sorted(
            (s for s in named if s != install and s.is_dir()),
            key=_version_key,
            reverse=True,  # newest first
        )
    except OSError:
        pass
    return roots


def _version_key(folder: Path) -> tuple[tuple[int, ...], str]:
    """Sort key putting KiCad-11 after KiCad-9 and 10.0 after 9.0."""
    numbers = tuple(int(n) for n in re.findall(r"\d+", folder.name))
    return numbers, folder.name


def _library_candidates(root: Path) -> list[Path]:
    candidates = [
        root / "libraries" / "kicad-packages3D",  # macOS download with the libraries
        root / "kicad-packages3D",
        root / "3dmodels",
        root / "share" / "kicad" / "3dmodels",  # Linux, Windows install prefix
    ]
    try:
        candidates += [
            app / "Contents" / "SharedSupport" / "3dmodels" for app in sorted(root.glob("*.app"))
        ]
    except OSError:
        pass
    return candidates


def _platform_candidates() -> list[Path]:
    system = platform.system()
    if system == "Darwin":
        roots = sorted(Path("/Applications").glob("KiCad*"), reverse=True)
        return [c for root in roots for c in _library_candidates(root)]
    if system == "Windows":
        program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        versions = sorted((program_files / "KiCad").glob("*"), key=_version_key, reverse=True)
        return [v / "share" / "kicad" / "3dmodels" for v in versions]
    flatpak = "app/org.kicad.KiCad/current/active/files/share/kicad/3dmodels"
    return [
        Path("/usr/share/kicad/3dmodels"),
        Path("/usr/local/share/kicad/3dmodels"),
        Path("/var/lib/flatpak") / flatpak,
        Path.home() / ".local" / "share" / "flatpak" / flatpak,
    ]


def _model_libraries(kicad_cli: str, extra: str) -> tuple[Path, ...]:
    candidates = [Path(entry).expanduser() for entry in extra.split(os.pathsep) if entry]
    for root in _install_roots(Path(kicad_cli)):
        candidates += _library_candidates(root)
    candidates += _platform_candidates()
    found: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            key = candidate.resolve()
        except OSError:
            continue
        if key not in seen and _is_model_library(candidate):
            seen.add(key)
            found.append(candidate)
    return tuple(found)


def model_libraries(kicad_cli: Path) -> tuple[Path, ...]:
    """KiCad 3D model library folders on this machine, most relevant first.

    The folders in ``KICAD_MCP_3DMODEL_DIRS``, then the libraries of the KiCad that
    ``kicad_cli`` belongs to and of KiCad installs beside it (a ``kicad-packages3D``
    checkout, an app's bundled ``3dmodels``), then the platform's usual places.
    """
    return _model_libraries(str(kicad_cli), os.environ.get(LIBRARY_DIRS_ENV, ""))


def library_variable(path: str) -> str | None:
    """The KiCad model library variable ``path`` starts with, e.g. KICAD9_3DMODEL_DIR."""
    found = _LIBRARY_PATH.match(_slashes(path))
    return found.group(1) if found else None


def find_in_libraries(path: str, libraries: tuple[Path, ...]) -> tuple[Path, Path] | None:
    """Where a KiCad library model path's file is in ``libraries``: (library, file).

    The model libraries keep one folder layout across KiCad versions, so a
    ``${KICAD9_3DMODEL_DIR}`` path is looked for in every library found.
    """
    found = _LIBRARY_PATH.match(_slashes(path))
    if not found:
        return None
    for library in libraries:
        candidate = library / found.group(2)
        if candidate.is_file():
            return library, candidate
    return None


@dataclass(frozen=True)
class BoardModel:
    """One ``(model ...)`` entry of one footprint in a board file."""

    footprint: int  # position of the footprint among the board's footprints
    reference: str
    index: int  # position of the model among that footprint's models
    path: str
    path_start: int  # span of the path token in the board text
    path_end: int
    block_start: int = 0  # span of the whole (model ...) entry in the board text
    block_end: int = 0


# The placement of a model in its footprint: "offset" (mm), "rotate" (degrees) and
# "scale", each an (x, y, z). The names are the board file's own keywords.
Transform = dict[str, tuple[float, float, float]]
TRANSFORM_KEYS = ("offset", "scale", "rotate")
_NUMBER = r"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_XYZ = {
    key: re.compile(rf"\(\s*{key}\s*\(\s*xyz\s+({_NUMBER})\s+({_NUMBER})\s+({_NUMBER})\s*\)\s*\)")
    for key in TRANSFORM_KEYS
}
_LIB_ID = re.compile(r'\(footprint\s+("(?:\\.|[^"\\])*"|[^\s()]+)')


def _number(value: float) -> str:
    text = f"{float(value):.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def _xyz(key: str, values: tuple[float, float, float]) -> str:
    return f"({key} (xyz {' '.join(_number(value) for value in values)}))"


def _transform_children(block: str) -> dict[str, tuple[int, int, tuple[float, float, float]]]:
    """Span and values of each placement list that is a direct child of the entry.

    Only whole direct children count, so text inside the file name (or anywhere
    deeper) that looks like a placement list is never read or rewritten.
    """
    _head, children = top_level_blocks(block, "A model entry")
    found: dict[str, tuple[int, int, tuple[float, float, float]]] = {}
    for start, end, child, _a in children:
        if child not in _XYZ:
            continue
        if child in found:
            raise ValueError(f"the model entry has more than one ({child} ...) list")
        match = _XYZ[child].fullmatch(block[start:end])
        if not match:
            raise ValueError(f"the model entry's ({child} ...) list could not be read")
        values = (float(match.group(1)), float(match.group(2)), float(match.group(3)))
        found[child] = (start, end, values)
    return found


def check_transform(transform: Transform) -> None:
    """Raise ``ValueError`` for values that cannot be written as given."""
    for key, values in transform.items():
        for value in values:
            if not math.isfinite(value):
                raise ValueError(f"{key} holds a value that is not a number")
            if value and float(_number(value)) == 0:
                raise ValueError(f"{key} value {value:g} is too small to be stored")
        if key == "scale" and any(float(_number(value)) == 0 for value in values):
            raise ValueError("a scale of 0 would hide the model")


def model_transform(block: str) -> Transform:
    """The offset, scale and rotation written in one ``(model ...)`` entry."""
    return {key: values for key, (_s, _e, values) in _transform_children(block).items()}


def footprint_models(text: str) -> list[tuple[str, Transform]]:
    """The models of a ``.kicad_mod`` footprint: path and placement, in file order."""
    _head, children = top_level_blocks(text, "The footprint file")
    models = []
    for start, end, child, _a in children:
        if child != "model":
            continue
        block = text[start:end]
        found = _MODEL_PATH.match(block)
        if found:
            models.append((_atom(found.group(1)), model_transform(block)))
    return models


def footprint_lib_ids(text: str) -> list[str]:
    """The library id ("Library:Name") of each footprint in the board, in file order."""
    ids = []
    for start, end in _footprints(text):
        found = _LIB_ID.match(text[start:end])
        ids.append(_atom(found.group(1)) if found else "")
    return ids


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
                    block_start=start + child_start,
                    block_end=start + child_end,
                )
            )
            index += 1
    return models


def rewrite_board_models(
    text: str,
    changes: dict[tuple[int, int], str],
    *,
    add: dict[int, str] | None = None,
    transforms: dict[tuple[int, int], Transform] | None = None,
) -> str:
    """Return the board text with model paths replaced and models added.

    ``changes`` maps ``(footprint position, model position)`` to a new path; ``add``
    maps a footprint position to the path of a model to append to it; ``transforms``
    maps ``(footprint position, model position)`` to the offset, scale and rotation
    to write (the position of an added model is the count of models before it).
    Nothing else in the text changes. The result is checked to still parse as a board.
    """
    transforms = transforms or {}
    edits: list[tuple[int, int, str]] = []
    seen = set()
    counts: dict[int, int] = {}
    for model in board_models(text):
        key = (model.footprint, model.index)
        counts[model.footprint] = model.index + 1
        if key in changes:
            edits.append((model.path_start, model.path_end, _sexpr_string(changes[key])))
            seen.add(key)
        if key in transforms:
            seen.add(key)
            block = text[model.block_start : model.block_end]
            check_transform(transforms[key])
            present = _transform_children(block)
            for name, values in transforms[key].items():
                if name in present:
                    child_start, child_end, _old = present[name]
                    edits.append(
                        (
                            model.block_start + child_start,
                            model.block_start + child_end,
                            _xyz(name, values),
                        )
                    )
                else:
                    close = model.block_end - 1
                    edits.append((close, close, f"\t{_xyz(name, values)}\n\t\t"))
    added = {(ordinal, counts.get(ordinal, 0)) for ordinal in (add or {})}
    unknown = (set(changes) | set(transforms)) - seen - added
    if unknown:
        raise ValueError(f"No such footprint model: {sorted(unknown)}")
    footprints = _footprints(text)
    for ordinal, path in (add or {}).items():
        if not 0 <= ordinal < len(footprints):
            raise ValueError(f"No footprint at position {ordinal}.")
        _start, end = footprints[ordinal]
        close = end - 1  # the footprint's closing bracket
        placed: Transform = {"offset": (0, 0, 0), "scale": (1, 1, 1), "rotate": (0, 0, 0)}
        placed.update(transforms.get((ordinal, counts.get(ordinal, 0)), {}))
        check_transform(placed)
        entry = (
            f"\t(model {_sexpr_string(path)}\n\t\t\t{_xyz('offset', placed['offset'])}\n"
            f"\t\t\t{_xyz('scale', placed['scale'])}\n"
            f"\t\t\t{_xyz('rotate', placed['rotate'])}\n\t\t)\n\t"
        )
        edits.append((close, close, entry))
    for start, end, replacement in sorted(edits, key=lambda edit: edit[0], reverse=True):
        text = text[:start] + replacement + text[end:]
    _footprints(text)  # still a well-formed board
    return text
