"""Shared helpers for KiCad S-expression text handling."""

from __future__ import annotations

import re


def _escape_sexpr_string(value: str) -> str:
    """Escape a Python string for inclusion in a KiCad S-expression."""
    return (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
    )


def _sexpr_string(value: str) -> str:
    """Wrap an escaped KiCad S-expression string in quotes."""
    return f'"{_escape_sexpr_string(value)}"'


def _unescape_sexpr_string(value: str) -> str:
    """Unescape a KiCad S-expression string payload."""
    chars: list[str] = []
    escaped = False
    for char in value:
        if escaped:
            chars.append("\n" if char == "n" else char)
            escaped = False
        elif char == "\\":
            escaped = True
        else:
            chars.append(char)
    if escaped:
        chars.append("\\")
    return "".join(chars)


def _extract_block(content: str, start: int) -> tuple[str, int]:
    """Extract a balanced S-expression block starting at ``start``."""
    depth = 0
    in_string = False
    escaped = False
    for index, char in enumerate(content[start:]):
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
        elif char == ")":
            depth -= 1
            if depth == 0:
                return content[start : start + index + 1], index + 1
    return "", 0


def top_level_blocks(text: str, where: str) -> tuple[str, list[tuple[int, int, str, str]]]:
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


__all__ = [
    "_escape_sexpr_string",
    "_extract_block",
    "_sexpr_string",
    "_unescape_sexpr_string",
    "top_level_blocks",
]
