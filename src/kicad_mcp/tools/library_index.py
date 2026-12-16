"""Symbol and footprint library lookup: library dirs, the symbol index, sym-lib-table resolution.

The symbol index and its lock live here only.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import cast

from ..config import get_config
from ..utils import symbol_library

_symbol_index: dict[str, dict[str, str]] | None = None


_symbol_index_lock = threading.Lock()


def _symbol_library_dir() -> Path:
    cfg = get_config()
    if cfg.symbol_library_dir is None or not cfg.symbol_library_dir.exists():
        raise FileNotFoundError("No KiCad symbol library directory is configured.")
    return cfg.symbol_library_dir


def _footprint_library_dir() -> Path:
    cfg = get_config()
    if cfg.footprint_library_dir is None or not cfg.footprint_library_dir.exists():
        raise FileNotFoundError("No KiCad footprint library directory is configured.")
    return cfg.footprint_library_dir


def _index_entries(library: str, content: str) -> dict[str, dict[str, str]]:
    entries: dict[str, dict[str, str]] = {}
    for match in re.finditer(r'\(symbol\s+"([^"]+)"', content):
        symbol_name = match.group(1)
        if re.search(r"_\d+_\d+$", symbol_name):
            continue
        description_match = re.search(
            rf'\(symbol\s+"{re.escape(symbol_name)}".*?\(property\s+"Description"\s+"([^"]*)"',
            content,
            re.DOTALL,
        )
        keyword_match = re.search(
            rf'\(symbol\s+"{re.escape(symbol_name)}".*?\(property\s+"ki_keywords"\s+"([^"]*)"',
            content,
            re.DOTALL,
        )
        entries[f"{library}:{symbol_name}"] = {
            "library": library,
            "name": symbol_name,
            "description": description_match.group(1) if description_match else "",
            "keywords": keyword_match.group(1) if keyword_match else "",
        }
    return entries


def _build_symbol_index() -> dict[str, dict[str, str]]:
    index: dict[str, dict[str, str]] = {}
    root = _symbol_library_dir()
    for library in symbol_library.library_names(root):
        path = symbol_library.library_path(root, library)
        if path is None:
            continue
        # A KiCad 11 folder library is indexed one symbol file at a time, which keeps
        # the per-symbol searches below short.
        for sym_file in symbol_library.symbol_files(path):
            try:
                content = sym_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            index.update(_index_entries(library, content))
    return index


def _get_symbol_index() -> dict[str, dict[str, str]]:
    global _symbol_index
    if _symbol_index is None:
        with _symbol_index_lock:
            if _symbol_index is None:
                _symbol_index = _build_symbol_index()
    return _symbol_index


def rebuild_symbol_index() -> int:
    """Rebuild the symbol index from the libraries on disk; return its entry count."""
    global _symbol_index
    with _symbol_index_lock:
        _symbol_index = _build_symbol_index()
        return len(_symbol_index)


def _read_symbol_file(library: str) -> str | None:
    path = symbol_library.library_path(_symbol_library_dir(), library)
    if path is None:
        return None
    return symbol_library.read_library_text(path)


def _library_text(library: str) -> str | None:
    """Text of a symbol library: a project library in ``libs/`` first, then a stock one."""
    from ..utils import project_library

    cfg = get_config()
    if cfg.project_dir is not None:
        try:
            local = project_library.symbol_library_file(cfg.project_dir, library)
        except ValueError:
            local = None
        if local is not None and local.exists():
            return local.read_text(encoding="utf-8", errors="ignore")
    return _read_symbol_file(library)


def _expand_kicad_lib_uri_envvars(uri: str, project_dir: Path) -> str:
    """Expand ``${KIPRJMOD}`` / ``${KICAD_PROJECT_DIR}`` / OS env / KiCad
    config env vars inside a sym-lib-table URI string."""
    import os

    uri = uri.replace("${KIPRJMOD}", str(project_dir))
    uri = uri.replace("${KICAD_PROJECT_DIR}", str(project_dir))
    for key, value in os.environ.items():
        token = "${" + key + "}"
        if token in uri:
            uri = uri.replace(token, value)
    try:
        from .. import discovery as _discovery

        loader_callable = cast(
            Callable[[], dict[str, str]] | None,
            getattr(_discovery, "find_kicad_user_env_vars", None),
        )
        if loader_callable is not None:
            for key, value in loader_callable().items():
                uri = uri.replace("${" + key + "}", value)
    except (ImportError, AttributeError):
        pass
    return uri


def _lookup_in_project_sym_lib_table(library: str, project_dir: Path) -> Path | None:
    """Look up ``library`` by name in the project-local ``sym-lib-table``
    and return its (env-var-expanded) URI path if the file exists."""
    sym_lib_table = project_dir / "sym-lib-table"
    if not sym_lib_table.exists():
        return None
    try:
        table_text = sym_lib_table.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return None
    entry_pattern = re.compile(
        r'\(lib\s+\(name\s+"?'
        + re.escape(library)
        + r'"?\s*\)\s*\(type\s+"?[^")]+"?\s*\)\s*\(uri\s+"([^"]+)"',
        re.IGNORECASE,
    )
    match = entry_pattern.search(table_text)
    if match is None:
        return None
    uri = _expand_kicad_lib_uri_envvars(match.group(1), project_dir)
    candidate = Path(uri)
    return candidate if candidate.exists() else None


def _resolve_symbol_library_path(library: str, library_path: str) -> Path:
    """Locate the ``.kicad_sym`` file for an editing operation.

    Priority:
      1. If ``library_path`` is provided, use it verbatim (after
         resolving ``~`` and ``${ENV}`` expansions).
      2. Otherwise treat ``library`` as a library name and look it up
         in the project-local ``sym-lib-table`` (env vars expanded), then
         fall back to ``cfg.symbol_library_dir``.

    Raises ``FileNotFoundError`` if no path resolves to an existing file.
    Used by tools that mutate library files; non-mutating reads can keep
    using the simpler ``_read_symbol_file``.
    """
    import os

    if library_path:
        expanded = os.path.expanduser(os.path.expandvars(library_path))
        candidate = Path(expanded)
        if not candidate.exists():
            raise FileNotFoundError(f"Library file not found: {candidate}")
        return candidate

    if not library:
        raise ValueError("Either library name or library_path must be supplied.")

    cfg = get_config()
    if cfg.project_dir is not None:
        from_project = _lookup_in_project_sym_lib_table(library, cfg.project_dir)
        if from_project is not None:
            return from_project

    fallback = _symbol_library_dir() / f"{library}.kicad_sym"
    if fallback.exists():
        return fallback
    raise FileNotFoundError(
        f"Library '{library}' was not found in project sym-lib-table or in "
        f"the global symbol library directory."
    )


def _footprint_file(library: str, footprint: str) -> Path:
    return _footprint_library_dir() / f"{library}.pretty" / f"{footprint}.kicad_mod"
