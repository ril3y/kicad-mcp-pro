"""Helpers for reading and writing KiCad ``.kicad_dru`` rule files.

KiCad's format is a sequence of top-level forms: ``(version 1)`` first, then any
number of ``(rule ...)`` forms. Lines whose first non-blank character is ``#`` are
comments. Older versions of this server wrapped the rules in a ``(rules ...)`` form,
which KiCad refuses ("Missing version statement"), so DRC stopped working for the
project; such files are still read, and the first edit rewrites them in KiCad's form.

Rules are kept as a tree ``["rules", *forms]`` for reading. Edits are made on the
file's text, replacing only the rule concerned, so comments and hand-written rules
elsewhere in the file are kept.
"""

from __future__ import annotations

import re
from typing import cast

from .sexpr import _sexpr_string

type SExprAtom = str
type SExprNode = list[SExprValue]
type SExprValue = SExprAtom | SExprNode

_SAFE_ATOM = re.compile(r"^[A-Za-z0-9_+./:-]+$")


def _starts_line(content: str, index: int) -> bool:
    """Whether only blanks precede ``index`` on its line (a ``#`` there is a comment)."""
    line_start = content.rfind("\n", 0, index) + 1
    return not content[line_start:index].strip()


def _tokenize(content: str) -> list[str]:
    tokens: list[str] = []
    index = 0
    while index < len(content):
        char = content[index]
        if char.isspace():
            index += 1
            continue
        if char == "#" and _starts_line(content, index):
            newline = content.find("\n", index)
            index = len(content) if newline < 0 else newline + 1
            continue
        if char in {"(", ")"}:
            tokens.append(char)
            index += 1
            continue
        if char == '"':
            cursor = index + 1
            escaped = False
            buffer: list[str] = []
            while cursor < len(content):
                current = content[cursor]
                if escaped:
                    buffer.append(current)
                    escaped = False
                elif current == "\\":
                    escaped = True
                elif current == '"':
                    tokens.append("".join(buffer))
                    index = cursor + 1
                    break
                else:
                    buffer.append(current)
                cursor += 1
            else:
                raise ValueError("Unterminated string literal in .kicad_dru content.")
            continue
        cursor = index
        while (
            cursor < len(content)
            and not content[cursor].isspace()
            and content[cursor]
            not in {
                "(",
                ")",
            }
        ):
            cursor += 1
        tokens.append(content[index:cursor])
        index = cursor
    return tokens


def _parse_expression(tokens: list[str], start_index: int = 0) -> tuple[SExprValue, int]:
    current_item = tokens[start_index]
    if current_item != "(":
        return current_item, start_index + 1

    index = start_index + 1
    result: SExprNode = []
    while index < len(tokens):
        current_item = tokens[index]
        if current_item == ")":
            return result, index + 1
        child, index = _parse_expression(tokens, index)
        result.append(child)
    raise ValueError("Unbalanced parentheses in .kicad_dru content.")


def _parse_forms(content: str) -> list[SExprValue]:
    tokens = _tokenize(content)
    forms: list[SExprValue] = []
    index = 0
    while index < len(tokens):
        if tokens[index] == ")":
            raise ValueError("Unbalanced parentheses in .kicad_dru content.")
        form, index = _parse_expression(tokens, index)
        forms.append(form)
    return forms


def _is_legacy_wrapper(forms: list[SExprValue]) -> bool:
    """The ``(rules ...)`` wrapper older versions of this server wrote."""
    return len(forms) == 1 and isinstance(forms[0], list) and forms[0][:1] == ["rules"]


def parse_dru(content: str) -> SExprNode:
    """Parse a KiCad ``.kicad_dru`` file into ``["rules", *forms]``.

    Accepts KiCad's form (``(version N)`` and ``(rule ...)`` at the top level) and the
    legacy ``(rules ...)`` wrapper. Raises ``ValueError`` for anything else.
    """
    forms = _parse_forms(content)
    if _is_legacy_wrapper(forms):
        forms = cast(SExprNode, forms[0])[1:]
    for form in forms:
        if not isinstance(form, list) or not form or form[0] not in ("version", "rule"):
            shown = form if not isinstance(form, list) else f"({form[0] if form else ''} ...)"
            raise ValueError(
                f"A KiCad .kicad_dru file holds only (version ...) and (rule ...) forms at "
                f"the top level, not {shown}."
            )
    return ["rules", *forms]


def dru_version(root: SExprNode) -> str:
    """The file's ``(version N)``, or "1" when it has none."""
    for form in root[1:]:
        if isinstance(form, list) and form[:1] == ["version"] and len(form) > 1:
            return str(form[1])
    return "1"


def _format_atom(value: str) -> str:
    return value if _SAFE_ATOM.fullmatch(value) else _sexpr_string(value)


def _dump_expression(node: SExprValue, indent: int = 0) -> str:
    if not isinstance(node, list):
        return _format_atom(node)
    if not node:
        return "()"

    prefix_parts: list[str] = []
    child_index = 0
    while child_index < len(node) and not isinstance(node[child_index], list):
        prefix_parts.append(_format_atom(cast(str, node[child_index])))
        child_index += 1

    indent_text = "  " * indent
    if child_index >= len(node):
        return f"{indent_text}({' '.join(prefix_parts)})"

    lines = [f"{indent_text}({' '.join(prefix_parts)}"]
    for child in node[child_index:]:
        if isinstance(child, list):
            lines.append(_dump_expression(child, indent + 1))
        else:
            lines[-1] += " " + _format_atom(child)
    lines[-1] += ")"
    return "\n".join(lines)


def dump_rule(rule: SExprNode) -> str:
    """One ``(rule ...)`` form as KiCad-readable text."""
    return _dump_expression(rule)


def dump_dru(node: SExprNode) -> str:
    """Serialize a parsed tree in KiCad's form: ``(version N)``, then the rules."""
    rules = [dump_rule(form) for form in iter_rule_nodes(node)]
    return "\n".join([f"(version {dru_version(node)})", *rules]) + "\n"


def iter_rule_nodes(root: SExprNode) -> list[SExprNode]:
    """Return every ``(rule ...)`` node from the supplied ``(rules ...)`` tree."""
    return [child for child in root[1:] if isinstance(child, list) and child and child[0] == "rule"]


def rule_name(rule: SExprNode) -> str:
    """Return the name of a parsed ``(rule ...)`` node."""
    if len(rule) < 2 or isinstance(rule[1], list):
        raise ValueError("Rule nodes must include a quoted name.")
    return rule[1]


def find_rule(root: SExprNode, name: str) -> SExprNode | None:
    """Look up a rule by name."""
    return next((rule for rule in iter_rule_nodes(root) if rule_name(rule) == name), None)


def upsert_rule(root: SExprNode, rule: SExprNode) -> SExprNode:
    """Insert or replace a rule inside the parsed ``(rules ...)`` tree."""
    name = rule_name(rule)
    for index, child in enumerate(root[1:], start=1):
        if isinstance(child, list) and child and child[0] == "rule" and rule_name(child) == name:
            root[index] = rule
            return root
    root.append(rule)
    return root


def delete_rule(root: SExprNode, name: str) -> bool:
    """Delete a rule by name, returning ``True`` when one was removed."""
    for index, child in enumerate(root[1:], start=1):
        if isinstance(child, list) and child and child[0] == "rule" and rule_name(child) == name:
            del root[index]
            return True
    return False


def _top_level_spans(content: str) -> list[tuple[int, int]]:
    """(start, end) of each top-level ``( ... )`` form, skipping strings and comments."""
    spans: list[tuple[int, int]] = []
    depth = 0
    start = 0
    index = 0
    while index < len(content):
        char = content[index]
        if char == '"':
            index += 1
            while index < len(content) and content[index] != '"':
                index += 2 if content[index] == "\\" else 1
        elif char == "#" and depth == 0 and _starts_line(content, index):
            newline = content.find("\n", index)
            index = len(content) if newline < 0 else newline
        elif char == "(":
            if depth == 0:
                start = index
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                spans.append((start, index + 1))
            elif depth < 0:
                raise ValueError("Unbalanced parentheses in .kicad_dru content.")
        index += 1
    if depth != 0:
        raise ValueError("Unbalanced parentheses in .kicad_dru content.")
    return spans


def _kicad_form(content: str) -> str:
    """``content`` in KiCad's form: the legacy wrapper rewritten, a version ensured."""
    if not content.strip():
        return "(version 1)\n"
    forms = _parse_forms(content)
    if _is_legacy_wrapper(forms):
        # Only the wrapper is rewritten; comments around it stay where they were.
        (start, end), *_ = _top_level_spans(content)
        return (
            content[:start] + dump_dru(parse_dru(content[start:end])) + content[end:].lstrip("\n")
        )
    parse_dru(content)  # refuse anything KiCad would not read
    if not any(isinstance(form, list) and form[:1] == ["version"] for form in forms):
        return "(version 1)\n" + content
    return content


def _rule_span(content: str, name: str) -> tuple[int, int] | None:
    for start, end in _top_level_spans(content):
        form = _parse_forms(content[start:end])[0]
        if isinstance(form, list) and form[:1] == ["rule"] and rule_name(form) == name:
            return start, end
    return None


def set_rule_text(content: str, name: str, rule_text: str) -> str:
    """``content`` with rule ``name`` replaced by ``rule_text``, or ``rule_text`` added.

    The rest of the file is kept as written. A legacy ``(rules ...)`` file is first
    rewritten in KiCad's form, and a missing ``(version 1)`` is added.
    """
    content = _kicad_form(content)
    span = _rule_span(content, name)
    if span is not None:
        return content[: span[0]] + rule_text.strip() + content[span[1] :]
    return content.rstrip() + "\n" + rule_text.strip() + "\n"


def remove_rule_text(content: str, name: str) -> tuple[str, bool]:
    """``content`` without rule ``name``, and whether it was there."""
    content = _kicad_form(content)
    span = _rule_span(content, name)
    if span is None:
        return content, False
    before = content[: span[0]].rstrip(" \t")
    after = content[span[1] :]
    return before + after.lstrip(" \t").removeprefix("\n"), True


def rule_texts(text: str) -> list[tuple[str, str]]:
    """(name, text) of each ``(rule ...)`` form in ``text``, in order."""
    found: list[tuple[str, str]] = []
    for start, end in _top_level_spans(text):
        form = _parse_forms(text[start:end])[0]
        if not isinstance(form, list) or form[:1] != ["rule"]:
            raise ValueError("Expected only (rule ...) forms.")
        found.append((rule_name(form), text[start:end]))
    return found
