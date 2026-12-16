"""Project-local symbol and footprint libraries.

Parts that the stock libraries lack are kept inside the project, in ``<project>/libs``,
and listed in the project's ``sym-lib-table`` / ``fp-lib-table`` so that KiCad itself
(and therefore the IPC placement commands) can find them by ``library:name``.
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Literal

from .sexpr import _extract_block, _sexpr_string
from .symbol_library import symbol_blocks_of

LIBS_DIRNAME = "libs"
_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.+-]+$")
_SYMBOL_LIB_HEADER = '(kicad_symbol_lib\n\t(version 20250316)\n\t(generator "kicad-mcp-pro")\n)\n'

LibraryKind = Literal["symbol", "footprint"]
_TABLE = {
    "symbol": ("sym-lib-table", "sym_lib_table"),
    "footprint": ("fp-lib-table", "fp_lib_table"),
}


def _write_atomic(path: Path, text: str | bytes) -> None:
    """Write ``text`` to ``path`` so a failure leaves the old file whole.

    The text goes to a temporary file beside ``path`` first and replaces it in one step.
    """
    handle, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(text.encode("utf-8") if isinstance(text, str) else text)
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            os.chmod(temp_name, path.stat().st_mode & 0o777)
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


def _top_level_blocks(text: str, where: str) -> tuple[str, list[tuple[int, int, str, str]]]:
    """Read ``text`` as one s-expression; return its head and its direct children.

    Each child is ``(start, end, head, first_atom)``. Raises ``ValueError`` naming
    ``where`` if the text is not exactly one well-formed expression.
    """
    start = text.find("(")
    if start == -1 or text[:start].strip():
        raise ValueError(f"{where} is not an s-expression.")
    root, length = _extract_block(text, start)
    if not root or text[start + length :].strip():
        raise ValueError(f"{where} is damaged: its brackets do not balance.")
    head = re.match(r"\(\s*([^\s()\"]+)", root)
    children: list[tuple[int, int, str, str]] = []
    depth = 0
    in_string = escaped = False
    index = 0
    while index < len(root):
        char = root[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "(":
            depth += 1
            if depth == 2:
                block, size = _extract_block(root, index)
                match = re.match(r'\(\s*([^\s()"]+)\s+(?:"((?:\\.|[^"\\])*)"|([^\s()]+))?', block)
                child_head = match.group(1) if match else ""
                atom = (match.group(2) or match.group(3) or "") if match else ""
                children.append((start + index, start + index + size, child_head, atom))
                index += size
                depth -= 1
                continue
        elif char == ")":
            depth -= 1
        index += 1
    return (head.group(1) if head else ""), children


def check_library_name(name: str) -> str:
    """Return ``name`` if it is safe as a library name and file name, else raise."""
    if not _NAME_PATTERN.match(name):
        raise ValueError(
            f"Invalid library name {name!r}. Use letters, digits and . _ + - (no spaces)."
        )
    return name


def _read_text(path: Path) -> str:
    """Read a library file strictly: damaged bytes are refused, never dropped."""
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{path.name} is not valid UTF-8 ({exc}); fix it in KiCad first.") from exc


def _planned_table(
    project_dir: Path, kind: LibraryKind, name: str, uri: str
) -> tuple[Path, str | None]:
    """The library table and its new text with ``name`` listed (None if already listed).

    The existing table is checked first, so a damaged one stops the change before any
    file is written.
    """
    filename, root = _TABLE[kind]
    table = project_dir / filename
    if table.exists():
        text = _read_text(table)
        head, _children = _top_level_blocks(text, filename)
        if head != root:
            raise ValueError(f"{filename} is not a {root}.")
    else:
        text = f"({root}\n\t(version 7)\n)\n"
    if re.search(rf'\(name\s+"?{re.escape(name)}"?\s*\)', text):
        return table, None
    entry = (
        f'\t(lib (name {_sexpr_string(name)}) (type "KiCad") (uri {_sexpr_string(uri)})'
        ' (options "") (descr "Project library"))\n'
    )
    close = text.rstrip().rfind(")")
    updated = text[:close].rstrip() + "\n" + entry + ")\n"
    head, _children = _top_level_blocks(updated, filename)
    if head != root:
        raise ValueError(f"{filename} is not a {root}.")
    return table, updated


def register_library(project_dir: Path, kind: LibraryKind, name: str, uri: str) -> bool:
    """List ``name`` in the project library table. Returns False if already listed."""
    table, updated = _planned_table(project_dir, kind, name, uri)
    if updated is None:
        return False
    _write_atomic(table, updated)
    return True


def _write_with_table(path: Path, text: str, table: Path, table_text: str | None) -> None:
    """Write a library file and then its table entry; undo the first if the second fails.

    Both texts are already checked. If the table cannot be written, the library file is
    put back as it was (or removed if it is new), so the project is left unchanged.
    """
    original = path.read_bytes() if path.exists() else None
    _write_atomic(path, text)
    if table_text is None:
        return
    try:
        _write_atomic(table, table_text)
    except BaseException as exc:
        try:
            if original is None:
                path.unlink(missing_ok=True)
            else:
                _write_atomic(path, original)
        except Exception as undo:  # noqa: BLE001 - report both, the table error first
            raise OSError(
                f"{table.name} could not be written ({exc}), and {path.name} could not be "
                f"put back ({undo}): {path.name} has the new content but is not listed."
            ) from exc
        raise


def symbol_library_file(project_dir: Path, library: str) -> Path:
    """Path of the project symbol library ``library`` (it may not exist yet)."""
    return project_dir / LIBS_DIRNAME / f"{check_library_name(library)}.kicad_sym"


def footprint_library_dir(project_dir: Path, library: str) -> Path:
    """Path of the project footprint library ``library`` (it may not exist yet)."""
    return project_dir / LIBS_DIRNAME / f"{check_library_name(library)}.pretty"


def add_symbol_block(project_dir: Path, library: str, name: str, block: str) -> Path:
    """Put one ``(symbol "name" ...)`` block into project library ``library``.

    An older symbol of the same name is replaced. The library is created and listed
    in ``sym-lib-table`` when needed.
    """
    block = block.strip()
    # The block itself must be exactly one expression, with nothing before or after.
    block_head, _ = _top_level_blocks(block, "The symbol block")
    _wrap, parts = _top_level_blocks(f"(wrap {block})", "The symbol block")
    if block_head != "symbol" or len(parts) != 1 or parts[0][3] != name:
        raise ValueError(
            f"The symbol block must be exactly one (symbol {_sexpr_string(name)} ...)."
        )
    lib_file = symbol_library_file(project_dir, library)
    lib_file.parent.mkdir(parents=True, exist_ok=True)
    text = _read_text(lib_file) if lib_file.exists() else _SYMBOL_LIB_HEADER

    where = f"{library}.kicad_sym"
    head, children = _top_level_blocks(text, where)
    if head != "kicad_symbol_lib":
        raise ValueError(f"{where} is not a kicad_symbol_lib.")
    # Only a symbol directly in the library is replaced: a unit sub-symbol of the same
    # name inside another symbol ("Foo_1_1" in "Foo") is part of that symbol.
    for start, end, child_head, atom in reversed(children):
        if child_head == "symbol" and atom == name:
            text = text[:start].rstrip() + "\n" + text[end:].lstrip("\n")

    close = text.rstrip().rfind(")")
    updated = text[:close].rstrip() + "\n\t" + block + "\n)\n"
    _head, after = _top_level_blocks(updated, where)
    if sum(1 for _s, _e, h, a in after if h == "symbol" and a == name) != 1:
        raise ValueError(f"Adding {name!r} to {where} did not give one top-level symbol.")
    table, table_text = _planned_table(
        project_dir, "symbol", library, f"${{KIPRJMOD}}/{LIBS_DIRNAME}/{library}.kicad_sym"
    )
    _write_with_table(lib_file, updated, table, table_text)
    return lib_file


def add_symbol(project_dir: Path, library: str, name: str, generated_library_text: str) -> Path:
    """Put the symbol ``name`` into project library ``library``, replacing an older copy.

    ``generated_library_text`` is a complete one-symbol ``kicad_symbol_lib`` text; only
    its symbol block is kept.
    """
    block = symbol_blocks_of(generated_library_text)
    if not block:
        raise ValueError("The generated text holds no symbol.")
    return add_symbol_block(project_dir, library, name, block)


_HIDDEN_FIELD = "(at 0 0 0) (effects (font (size 1.27 1.27)) (hide yes))"


def set_symbol_fields(block: str, fields: dict[str, str]) -> str:
    """Set properties on a library symbol block, adding the ones it lacks (hidden)."""
    for field, value in fields.items():
        pattern = re.compile(
            r"(\(property\s+" + re.escape(_sexpr_string(field)) + r'\s+)"(?:\\.|[^"\\])*"'
        )
        quoted = _sexpr_string(value)
        if pattern.search(block):
            block = pattern.sub(lambda match, q=quoted: match.group(1) + q, block, count=1)
            continue
        # Insert after the last top-level property of the symbol.
        last = None
        for match in re.finditer(r'\n(\s*)\(property\s+"', block):
            sub_symbol = block.find('(symbol "', 1)
            if sub_symbol != -1 and match.start() > sub_symbol:
                break
            last = match
        entry = f"(property {_sexpr_string(field)} {quoted} {_HIDDEN_FIELD})"
        if last is None:
            head_end = block.index("\n") if "\n" in block else len(block)
            block = block[:head_end] + "\n\t\t" + entry + block[head_end:]
            continue
        prop_start = last.start() + 1 + len(last.group(1))
        prop_block, _ = _extract_block(block, prop_start)
        insert_at = prop_start + len(prop_block)
        block = block[:insert_at] + "\n" + last.group(1) + entry + block[insert_at:]
    return block


def derive_symbol_block(base_block: str, base_name: str, new_name: str) -> str:
    """Copy a library symbol block under a new name (its unit sub-symbols follow)."""
    if not _NAME_PATTERN.match(new_name):
        raise ValueError(
            f"Invalid symbol name {new_name!r}. Use letters, digits and . _ + - (no spaces)."
        )
    if re.search(r"\(extends\s", base_block):
        raise ValueError(
            f"{base_name!r} is derived from another symbol; derive from its parent instead."
        )
    block = base_block.replace(
        f"(symbol {_sexpr_string(base_name)}", f"(symbol {_sexpr_string(new_name)}", 1
    )
    return re.sub(
        r'\(symbol "' + re.escape(base_name) + r'_(\d+_\d+)"',
        lambda match: f'(symbol "{new_name}_{match.group(1)}"',
        block,
    )


def add_footprint(project_dir: Path, library: str, name: str, footprint_text: str) -> Path:
    """Write footprint ``name`` into project library ``library`` and list the library."""
    if not _NAME_PATTERN.match(name):
        raise ValueError(
            f"Invalid footprint name {name!r}. Use letters, digits and . _ + - (no spaces)."
        )
    lib_dir = footprint_library_dir(project_dir, library)
    lib_dir.mkdir(parents=True, exist_ok=True)
    fp_file = lib_dir / f"{name}.kicad_mod"
    table, table_text = _planned_table(
        project_dir, "footprint", library, f"${{KIPRJMOD}}/{LIBS_DIRNAME}/{library}.pretty"
    )
    _write_with_table(fp_file, footprint_text.rstrip() + "\n", table, table_text)
    return fp_file


def safe_name(text: str) -> str:
    """Make ``text`` usable as a symbol or footprint name (letters, digits, . _ + -)."""
    cleaned = re.sub(r"[^A-Za-z0-9_.+-]", "_", text.strip()).strip("_")
    if not cleaned:
        raise ValueError(f"Cannot make a library name from {text!r}.")
    return cleaned


def first_symbol(library_text: str) -> tuple[str, str]:
    """Return ``(name, block)`` of the first top-level symbol in a library text."""
    match = re.search(r'\(symbol\s+"((?:\\.|[^"\\])*)"', library_text)
    if match is None:
        raise ValueError("The library holds no symbol.")
    block, _ = _extract_block(library_text, match.start())
    if not block:
        raise ValueError("The symbol block is not well formed.")
    return match.group(1), block


def rename_symbol_block(block: str, old_name: str, new_name: str) -> str:
    """Rename a symbol block and its unit sub-symbols (any header spacing)."""
    check_library_name(new_name)
    block = re.sub(
        r'\(symbol\s+"' + re.escape(old_name) + r'"',
        f'(symbol "{new_name}"',
        block,
        count=1,
    )
    return re.sub(
        r'\(symbol\s+"' + re.escape(old_name) + r'_(\d+_\d+)"',
        lambda match: f'(symbol "{new_name}_{match.group(1)}"',
        block,
    )
