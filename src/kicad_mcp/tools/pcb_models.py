"""Tools that change the 3D model paths of footprints on a board.

They work on the board open in KiCad's PCB editor when that is the board asked for,
over IPC, and otherwise on the ``.kicad_pcb`` file itself.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

import structlog
from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..connection import PERSISTENCE_HINT as _PERSISTENCE_HINT
from ..connection import KiCadConnectionError, board_transaction, get_board
from ..utils import model_paths
from ..utils.files import write_atomic
from .metadata import headless_compatible
from .pcb import (
    UPDATE_OK,
    UPDATE_REFUSED,
    UPDATE_UNANSWERED,
    _footprint_file,
    update_items_confirmed,
)

logger = structlog.get_logger(__name__)

_LIST_LIMIT = 40
_PARTIAL = "WARNING: not all of this was confirmed."


@dataclass
class _Model:
    footprint: int
    reference: str
    index: int
    path: str


@lru_cache(maxsize=4)
def _kicad_major(cli: str) -> int:
    from ..discovery import find_kicad_version

    version = find_kicad_version(Path(cli)) or ""
    found = re.search(r"(\d+)\.(\d+)", version)
    if not found:
        return 11
    major, minor = int(found.group(1)), int(found.group(2))
    # A development build (10.99) ships the next release's libraries.
    return major + 1 if minor >= 99 else major


def _target_board(pcb_path: str) -> Path:
    cfg = get_config()
    if pcb_path:
        path = cfg.resolve_within_project(pcb_path)
    elif cfg.pcb_file is not None:
        path = cfg.pcb_file
    elif cfg.project_file is not None:
        path = cfg.project_file.with_suffix(".kicad_pcb")
    else:
        raise ValueError("No board is set. Call kicad_set_project() or pass pcb_path.")
    if path.suffix != ".kicad_pcb" or not path.is_file():
        raise ValueError(f"{path.name} is not a board file in the project.")
    return path


def _document_path(document: Any) -> Path | None:  # noqa: ANN401
    """Full path of the board a KiCad DocumentSpecifier names, or None if it does not."""
    folder = str(getattr(getattr(document, "project", None), "path", "") or "")
    name = str(getattr(document, "board_filename", "") or "")
    return Path(folder) / name if folder.strip() and name else None


def _open_board_for(path: Path) -> Any | None:  # noqa: ANN401 - kipy Board
    """The board open in KiCad if it is the file ``path``, else None (edit the file).

    Raises ``ValueError`` when that cannot be told safely: KiCad did not say which
    board it has open, it has ``path`` open but it is not the configured board (live
    edits go to the configured one), the open board could not be reached, or another
    KiCad holds ``path``'s lock file. Editing the file then could be undone by KiCad.
    """
    from ..config import get_config
    from ..ipc.open_documents import open_documents
    from ..ipc.project_match import lock_file, same_file

    documents = open_documents("board")
    if documents is None:
        raise ValueError(
            "KiCad did not say which board it has open, so it cannot be told whether "
            f"{path.name} is open there. Try again, or close the board in KiCad."
        )
    open_paths = [_document_path(document) for document in documents]
    if None in open_paths:
        raise ValueError("KiCad did not say which board file it has open.")
    if any(same_file(open_path, path) for open_path in open_paths if open_path):
        configured = get_config().pcb_file
        if configured is None or not same_file(path, Path(configured)):
            raise ValueError(
                f"{path} is open in KiCad but is not the configured board; call "
                "kicad_set_project() for it first."
            )
        try:
            board = get_board()
            live = _document_path(board.document)
        except (KiCadConnectionError, OSError, AttributeError) as exc:
            raise ValueError(
                f"{path.name} is open in KiCad, but the board could not be reached: {exc}"
            ) from exc
        if live is None or not same_file(live, path):
            raise ValueError(f"KiCad's open board changed while reading {path.name}.")
        return board
    if lock_file(path).exists():
        raise ValueError(
            f"{path.name} is open in a KiCad this server cannot edit through (its lock file "
            f"{lock_file(path).name} exists). Close it there, or open it as the configured "
            "board."
        )
    return None


def _live_models(board: Any) -> tuple[list[Any], list[_Model]]:  # noqa: ANN401
    footprints = list(cast(Iterable[Any], board.get_footprints()))
    models = [
        _Model(ordinal, str(footprint.reference_field.text.value), index, str(model.filename))
        for ordinal, footprint in enumerate(footprints)
        for index, model in enumerate(footprint.definition.models)
    ]
    return footprints, models


def _apply_live(
    board: Any,  # noqa: ANN401
    footprints: list[Any],
    changes: dict[tuple[int, int], str],
    add: dict[int, str],
    transforms: dict[tuple[int, int], model_paths.Transform] | None = None,
) -> tuple[list[str], list[str]]:
    """Set the models on the open board; KiCad's answer per footprint, and why."""
    from kipy.board_types import Footprint3DModel
    from kipy.geometry import Vector3D

    def place(model: Any, transform: model_paths.Transform) -> None:  # noqa: ANN401
        # KiCad gives and takes these as plain mm, degrees and factors.
        if "offset" in transform:
            model.offset = Vector3D.from_xyz(*transform["offset"])
        if "rotate" in transform:
            model.rotation = Vector3D.from_xyz(*transform["rotate"])
        if "scale" in transform:
            model.scale = Vector3D.from_xyz(*transform["scale"])

    transforms = dict(transforms or {})
    touched: dict[int, Any] = {}
    for (ordinal, index), path in changes.items():
        footprint = footprints[ordinal]
        footprint.definition.models[index].filename = path
        touched[ordinal] = footprint
    for ordinal, path in add.items():
        footprint = footprints[ordinal]
        model = Footprint3DModel()
        model.filename = path
        model.visible = True
        model.opacity = 1.0
        model.scale = Vector3D.from_xyz(1.0, 1.0, 1.0)
        place(model, transforms.pop((ordinal, len(footprint.definition.models)), {}))
        footprint.definition.add_item(model)
        touched[ordinal] = footprint
    for (ordinal, index), transform in transforms.items():
        footprint = footprints[ordinal]
        place(footprint.definition.models[index], transform)
        touched[ordinal] = footprint
    return update_items_confirmed(list(touched.values()), board_transaction)


def _unresolved(paths: Iterable[str], board_dir: Path, cli: Path, major: int) -> Counter[str]:
    known = model_paths.variables(board_dir, cli, major)
    return Counter(
        path for path in paths if model_paths.resolve(path, board_dir, cli, major, known) is None
    )


def _located(missing: Counter[str], cli: Path) -> dict[str, tuple[Path, Path]]:
    """The unresolved paths that are in a KiCad model library on this machine."""
    if not missing:
        return {}
    libraries = model_paths.model_libraries(cli)
    located = {}
    for path in missing:
        found = model_paths.find_in_libraries(path, libraries)
        if found is not None:
            located[path] = found
    return located


def _set_variable_for(library: Path, defined: dict[str, str]) -> str | None:
    """A model library variable that is already set to ``library``, if any."""
    for name, value in sorted(defined.items(), reverse=True):
        if model_paths.library_variable(f"${{{name}}}/x") is None:
            continue
        try:
            if Path(value).resolve() == library.resolve():
                return name
        except OSError:
            continue
    return None


def _remap_keeps_everything(
    old: str,
    new: str,
    board_paths: Iterable[str],
    resolves: Callable[[str], bool] | None,
) -> bool:
    """Whether every board path under ``${old}`` still resolves as ``${new}``."""
    if resolves is None:
        return False
    for path in set(board_paths):
        moved = model_paths.remap(path, f"${{{old}}}", f"${{{new}}}")
        if moved is not None and not resolves(moved):
            return False
    return True


def _setting_keeps_everything(variable: str, folder: Path, paths: Iterable[str]) -> bool:
    """Whether setting ``variable`` to ``folder`` would make every path under it resolve."""
    prefix = f"${{{variable}}}/"
    # KiCad accepts either separator, so a backslash path is under the variable too.
    normalised = (path.replace("\\", "/") for path in paths)
    under = [path[len(prefix) :] for path in normalised if path.startswith(prefix)]
    return bool(under) and all((folder / rest).is_file() for rest in under)


def _unresolved_lines(
    missing: Counter[str],
    located: dict[str, tuple[Path, Path]] | None = None,
    defined: dict[str, str] | None = None,
    board_paths: Iterable[str] = (),
    resolves: Callable[[str], bool] | None = None,
) -> list[str]:
    """Describe the model paths that do not resolve.

    A remap to an already set variable is only suggested when every board path under
    the old variable, including ones that work today, would still resolve after it;
    ``board_paths`` and ``resolves`` let that be checked.
    """
    if not missing:
        return ["Every model path now points at a file on this machine."]
    located = located or {}
    lines: list[str] = []
    if located:
        # variable -> library -> [files, references]
        found: dict[str, Counter[Path]] = {}
        refs: Counter[str] = Counter()
        for path, (library, _file) in located.items():
            variable = model_paths.library_variable(path) or "?"
            found.setdefault(variable, Counter())[library] += 1
            refs[variable] += missing[path]
        lines.append(
            f"On this machine, but not where KiCad looks: {len(located)} model file(s), "
            f"{sum(missing[path] for path in located)} reference(s)."
        )
        every_path = list(board_paths) or list(missing)
        remaps: list[tuple[str, str]] = []
        for variable in sorted(found):
            folders = found[variable]
            library, _files = folders.most_common(1)[0]
            totals = f"{sum(folders.values())} file(s), {refs[variable]} reference(s)"
            if len(folders) == 1 and _setting_keeps_everything(variable, library, every_path):
                lines.append(
                    f"  Set {variable} = {library} in Preferences > Configure Paths "
                    f"({totals}); every path under it is then found."
                )
            else:
                # One setting cannot serve several folders, and it would move paths that
                # work today, so only say where the files are.
                lines.append(
                    f"  ${{{variable}}} paths ({totals}) are in: "
                    + ", ".join(str(folder) for folder, _n in folders.most_common())
                    + ". No single setting covers them all; remap paths one folder at a "
                    "time with pcb_remap_3d_models, or set the model path per footprint."
                )
            # Only when every file is in that one folder would the remap find them all.
            already = None if len(folders) > 1 else _set_variable_for(library, defined or {})
            if (
                already
                and already != variable
                and _remap_keeps_everything(variable, already, board_paths, resolves)
            ):
                remaps.append((variable, already))
        for variable, already in remaps:
            lines.append(
                f"  That folder is already ${{{already}}}, so no setting is needed: "
                f'pcb_remap_3d_models(old_prefix="${{{variable}}}", '
                f'new_prefix="${{{already}}}") points the board at it.'
            )
    absent = Counter({path: count for path, count in missing.items() if path not in located})
    if not absent:
        return lines
    lines.append(
        f"Still not found on this machine: {len(absent)} model file(s), "
        f"{sum(absent.values())} reference(s):"
    )
    for path, count in sorted(absent.items())[:_LIST_LIMIT]:
        lines.append(f"  {path}  ({count})")
    if len(absent) > _LIST_LIMIT:
        lines.append(f"  ... and {len(absent) - _LIST_LIMIT} more")
    variables = sorted({name for path in absent for name in re.findall(r"\$\{([^}]+)\}", path)})
    if variables:
        lines.append(
            "Path variables used by those: "
            + ", ".join(variables)
            + ". Define any that are missing in KiCad's Preferences > Configure Paths, or "
            f"list extra model library folders in {model_paths.LIBRARY_DIRS_ENV}."
        )
    return lines


def _roots(paths: Iterable[str]) -> str:
    counts = Counter(path.replace("\\", "/").split("/")[0] or "/" for path in paths)
    return ", ".join(f"{root} {count}" for root, count in counts.most_common())


def register(mcp: FastMCP) -> None:
    """Register the footprint 3D model tools."""

    def where(board: Any | None, path: Path) -> str:  # noqa: ANN401
        return f"{path.name} (open in KiCad)" if board is not None else f"{path.name} (file)"

    def finish(
        board: Any | None,  # noqa: ANN401
        path: Path,
        text: str | None,
        footprints: list[Any],
        changes: dict[tuple[int, int], str],
        add: dict[int, str],
        transforms: dict[tuple[int, int], model_paths.Transform] | None = None,
    ) -> str:
        """Apply the changes to the open board or to the file; describe the result."""
        transforms = transforms or {}
        if board is not None:
            states, problems = _apply_live(board, footprints, changes, add, transforms)
            why = f" ({'; '.join(problems)})" if problems else ""
            done = states.count(UPDATE_OK)
            unknown = states.count(UPDATE_UNANSWERED)
            if done == len(states):
                return (
                    f"{_PERSISTENCE_HINT} KiCad also said: {'; '.join(problems)}."
                    if problems
                    else _PERSISTENCE_HINT
                )
            if not done and not unknown:
                raise ValueError(f"KiCad refused the update{why}")
            return (
                f"{_PARTIAL} KiCad confirmed {done} of {len(states)} footprint update(s), "
                f"refused {states.count(UPDATE_REFUSED)} and gave no answer for {unknown}"
                f"{why}. Look at the board before saving or trying again."
            )
        if text is None:
            raise ValueError("the board file was not read")
        write_atomic(
            path,
            model_paths.rewrite_board_models(text, changes, add=add, transforms=transforms),
        )
        return (
            "The board file was changed. If it is open in KiCad, reload it there before "
            "editing, or KiCad's next save will undo this."
        )

    @dataclass
    class _Loaded:
        path: Path
        board: Any | None  # the open board, when it is this one
        text: str | None  # the file text, when working on the file
        footprints: list[Any]  # live footprints (empty when working on the file)
        references: list[str]  # reference of each footprint, in order
        models: list[_Model]

    def load(pcb_path: str) -> _Loaded:
        path = _target_board(pcb_path)
        board = _open_board_for(path)
        if board is not None:
            footprints, models = _live_models(board)
            references = [str(fp.reference_field.text.value) for fp in footprints]
            return _Loaded(path, board, None, footprints, references, models)
        text = path.read_text(encoding="utf-8")
        models = [
            _Model(m.footprint, m.reference, m.index, m.path)
            for m in model_paths.board_models(text)
        ]
        return _Loaded(path, None, text, [], model_paths.footprint_references(text), models)

    @mcp.tool()
    @headless_compatible
    def pcb_remap_3d_models(
        old_prefix: str,
        new_prefix: str,
        match: str = "prefix",
        dry_run: bool = True,
        pcb_path: str = "",
    ) -> str:
        """Rewrite footprint 3D model paths on a board, e.g. to move models into the project.

        Every model whose path starts with ``old_prefix`` gets ``new_prefix`` instead
        (whole path parts only; back and forward slashes count alike). With
        ``match="suffix"`` the end of the path is replaced instead, e.g.
        ``R_0603_1608Metric.wrl`` -> ``R_0603_1608Metric.step``. Works on the board open
        in KiCad when it is the one asked for (save with pcb_save()), otherwise on the
        file. Reports how many references and files change, and which model paths will
        still not be found on this machine afterwards.

        Args:
            old_prefix: The path start (or end, with match="suffix") to replace.
            new_prefix: What to put in its place, e.g. "${KIPRJMOD}/libs/models.3dshapes".
            match: "prefix" (default) or "suffix".
            dry_run: Only report what would change (default). Pass false to apply.
            pcb_path: Board file in the project; default the project's board.
        """
        if match not in ("prefix", "suffix"):
            return 'match must be "prefix" or "suffix".'
        if not old_prefix.strip() or not new_prefix.strip():
            return "old_prefix and new_prefix must not be empty."
        try:
            loaded = load(pcb_path)
        except (OSError, ValueError) as exc:
            return f"3D models not changed: {exc}"
        path, board, models = loaded.path, loaded.board, loaded.models
        changes: dict[tuple[int, int], str] = {}
        for model in models:
            new = model_paths.remap(model.path, old_prefix, new_prefix, match)  # type: ignore[arg-type]
            if new is not None and new != model.path:
                changes[(model.footprint, model.index)] = new
        after = [changes.get((m.footprint, m.index), m.path) for m in models]
        cli = get_config().kicad_cli
        missing = _unresolved(after, path.parent, cli, _kicad_major(str(cli)))
        matched_files = {m.path for m in models if (m.footprint, m.index) in changes}
        lines = [
            f"{where(board, path)}: {len(models)} model reference(s) "
            f"({_roots(m.path for m in models)}).",
            f"{old_prefix} -> {new_prefix} ({match}): {len(changes)} reference(s) in "
            f"{len({o for o, _i in changes})} footprint(s), {len(matched_files)} model file(s).",
        ]
        if not changes:
            lines.append("Nothing matched, so nothing was changed.")
        elif dry_run:
            lines.append("Dry run: nothing was changed. Call again with dry_run=false to apply.")
        else:
            try:
                note = finish(board, path, loaded.text, loaded.footprints, changes, {})
            except (OSError, ValueError) as exc:
                return f"3D models not changed: {exc}"
            if note.startswith(_PARTIAL):
                lines.append(f"Asked to change {len(changes)} model reference(s). {note}")
            else:
                lines.append(f"Changed {len(changes)} model reference(s). {note}")
        major = _kicad_major(str(cli))
        defined = model_paths.variables(path.parent, cli, major)
        lines.extend(
            _unresolved_lines(
                missing,
                _located(missing, cli),
                defined,
                after,
                lambda p: model_paths.resolve(p, path.parent, cli, major, defined) is not None,
            )
        )
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def pcb_set_footprint_model(
        reference: str,
        path: str = "",
        index: int = 0,
        pcb_path: str = "",
        offset_mm: list[float] | None = None,
        rotation_deg: list[float] | None = None,
        scale: list[float] | None = None,
        from_library: bool = False,
    ) -> str:
        """Set the 3D model of one footprint on a board: its path and where it sits.

        Changes the footprint's model at ``index`` (its first model by default); what
        is not given is kept. If the footprint has exactly ``index`` models, one is
        added (``path`` is then needed) with no offset or rotation and a scale of 1
        unless given. Works on the board open in KiCad when it is the one asked for
        (save with pcb_save()), otherwise on the file. Says whether the path is found
        on this machine.

        Args:
            reference: Reference designator, e.g. "U3".
            path: New model path, e.g. "${KIPRJMOD}/libs/models.3dshapes/U3.step".
                Empty keeps the current path.
            index: Which of the footprint's models to set (0 = first).
            pcb_path: Board file in the project; default the project's board.
            offset_mm: [x, y, z] offset of the model from the footprint's origin, mm.
            rotation_deg: [x, y, z] rotation of the model, degrees.
            scale: [x, y, z] scale factors (1 = the model's own size).
            from_library: Take the path, offset, rotation and scale from the model at
                the same index of the footprint's library footprint (like "Update
                footprint from library", for the model only). Anything given above
                is used instead of the library's value.
        """
        transform: model_paths.Transform = {}
        for name, key, values in (
            ("offset_mm", "offset", offset_mm),
            ("rotation_deg", "rotate", rotation_deg),
            ("scale", "scale", scale),
        ):
            if values is None:
                continue
            if len(values) != 3:
                return f"3D model not changed: {name} needs three numbers, [x, y, z]."
            transform[key] = (float(values[0]), float(values[1]), float(values[2]))
        try:
            model_paths.check_transform(transform)
        except ValueError as exc:
            return f"3D model not changed: {exc}."
        path = path.strip()
        if not path and not transform and not from_library:
            return "Give a path, offset_mm, rotation_deg, scale or from_library."
        try:
            loaded = load(pcb_path)
        except (OSError, ValueError) as exc:
            return f"3D model not changed: {exc}"
        board_file, board, models = loaded.path, loaded.board, loaded.models
        positions = [ordinal for ordinal, ref in enumerate(loaded.references) if ref == reference]
        if not positions:
            return f"3D model not changed: {reference} is not on {board_file.name}."
        if len(positions) > 1:
            return (
                f"3D model not changed: {len(positions)} footprints on {board_file.name} "
                f"are called {reference}; annotate the board first."
            )
        ordinal = positions[0]
        own = [m for m in models if m.footprint == ordinal]
        source = ""
        if from_library:
            if board is not None:
                lib_id = loaded.footprints[ordinal].definition.id
                library, name = str(lib_id.library), str(lib_id.name)
            else:
                ids = model_paths.footprint_lib_ids(loaded.text or "")
                library, _, name = ids[ordinal].partition(":")
            if not library or not name:
                return f"3D model not changed: {reference} names no library footprint."
            lib_file = _footprint_file(library, name)
            if not lib_file.is_file():
                return (
                    f"3D model not changed: the library footprint {library}:{name} was not "
                    f"found (looked for {lib_file})."
                )
            try:
                lib_models = model_paths.footprint_models(lib_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                return f"3D model not changed: {lib_file.name} could not be read: {exc}"
            if not 0 <= index < len(lib_models):
                return (
                    f"3D model not changed: {library}:{name} has {len(lib_models)} model(s), "
                    f"none at index {index}."
                )
            lib_path, lib_transform = lib_models[index]
            path = path or lib_path
            placed: model_paths.Transform = {
                "offset": (0, 0, 0),
                "scale": (1, 1, 1),
                "rotate": (0, 0, 0),
            }
            placed.update(lib_transform)
            placed.update(transform)
            transform = placed
            try:
                model_paths.check_transform(transform)
            except ValueError as exc:
                return f"3D model not changed: {library}:{name}: {exc}."
            source = f" from {library}:{name}"
        changes: dict[tuple[int, int], str] = {}
        add: dict[int, str] = {}
        if 0 <= index < len(own):
            done: list[str] = []
            if path and own[index].path != path:
                changes[(ordinal, index)] = path
                done.append(f"path set to {path} (was {own[index].path})")
            elif not transform:
                return f"{reference} model {index} is already {path}."
            path = path or own[index].path
        elif index == len(own):
            if not path:
                return (
                    f"3D model not changed: {reference} has no model {index}; give a path "
                    "to add one."
                )
            add[ordinal] = path
            done = [f"added {path}"]
        else:
            return (
                f"3D model not changed: {reference} has {len(own)} model(s); index must be "
                f"0-{len(own)}."
            )
        labels = {"offset": "offset {} mm", "rotate": "rotation {} deg", "scale": "scale {}"}
        for key in model_paths.TRANSFORM_KEYS:
            if key in transform:
                x, y, z = transform[key]
                done.append(labels[key].format(f"({x:g}, {y:g}, {z:g})"))
        transforms = {(ordinal, index): transform} if transform else {}
        try:
            note = finish(
                board, board_file, loaded.text, loaded.footprints, changes, add, transforms
            )
        except (OSError, ValueError) as exc:
            return f"3D model not changed: {exc}"
        cli = get_config().kicad_cli
        found = model_paths.resolve(path, board_file.parent, cli, _kicad_major(str(cli)))
        if found:
            status = f"found at {found}"
        elif located := model_paths.find_in_libraries(path, model_paths.model_libraries(cli)):
            status = (
                f"the file is at {located[1]}, but KiCad will not show it until "
                f"{model_paths.library_variable(path)} is set to {located[0]} in Preferences "
                "> Configure Paths"
            )
        else:
            status = "NOT found on this machine"
        asked = "asked for " if note.startswith(_PARTIAL) else ""
        return (
            f"{reference} on {where(board, board_file)}: model {index}{source}: {asked}"
            f"{'; '.join(done)}. The model file is {status}. {note}"
        )


__all__ = ["register"]
