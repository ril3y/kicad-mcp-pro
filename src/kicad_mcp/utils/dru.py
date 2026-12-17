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
from dataclasses import dataclass
from typing import cast

from .sexpr import _sexpr_string

type SExprAtom = str
type SExprNode = list[SExprValue]
type SExprValue = SExprAtom | SExprNode

_SAFE_ATOM = re.compile(r"^[A-Za-z0-9_+./:-]+$")


@dataclass(frozen=True)
class _Token:
    kind: str  # "(", ")", "atom" or "string"
    text: str
    start: int
    end: int


def _starts_line(content: str, index: int) -> bool:
    """Whether only blanks precede ``index`` on its line (a ``#`` there is a comment)."""
    line_start = content.rfind("\n", 0, index) + 1
    return not content[line_start:index].strip()


def _lex(content: str) -> list[_Token]:
    """The file's tokens with their positions; the one lexer for every reader here.

    As in KiCad's lexer, a line whose first non-blank character is ``#`` is a comment
    at any depth, so parentheses in it count for nothing. A quoted atom stays an atom,
    even "(" or ")".
    """
    tokens: list[_Token] = []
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
            tokens.append(_Token(char, char, index, index + 1))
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
                    tokens.append(_Token("string", "".join(buffer), index, cursor + 1))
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
            and content[cursor] not in {"(", ")"}
        ):
            cursor += 1
        tokens.append(_Token("atom", content[index:cursor], index, cursor))
        index = cursor
    return tokens


def _parse_expression(tokens: list[_Token], start_index: int = 0) -> tuple[SExprValue, int]:
    token = tokens[start_index]
    if token.kind == ")":
        raise ValueError("Unbalanced parentheses in .kicad_dru content.")
    if token.kind != "(":
        return token.text, start_index + 1

    index = start_index + 1
    result: SExprNode = []
    while index < len(tokens):
        if tokens[index].kind == ")":
            return result, index + 1
        child, index = _parse_expression(tokens, index)
        result.append(child)
    raise ValueError("Unbalanced parentheses in .kicad_dru content.")


def _top_level(content: str) -> list[tuple[int, int, SExprValue]]:
    """(start, end, form) of each top-level form, from one pass of the lexer."""
    tokens = _lex(content)
    found: list[tuple[int, int, SExprValue]] = []
    index = 0
    while index < len(tokens):
        form, after = _parse_expression(tokens, index)
        found.append((tokens[index].start, tokens[after - 1].end, form))
        index = after
    return found


def _parse_forms(content: str) -> list[SExprValue]:
    return [form for _, _, form in _top_level(content)]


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


# Constraint names KiCad's rules parser knows (pcbnew/drc/drc_rule_parser.cpp).
KICAD_CONSTRAINTS = frozenset(
    """assertion clearance hole_clearance edge_clearance physical_clearance
    physical_hole_clearance courtyard_clearance silk_clearance hole_size hole_to_hole
    track_width track_angle track_segment_length annular_width disallow zone_connection
    thermal_relief_gap thermal_spoke_width min_resolved_spokes microvia_stack_depth
    hole_aspect_ratio solder_mask_expansion solder_mask_sliver solder_paste_abs_margin
    solder_paste_rel_margin length net_chain_length skew via_count via_dangling
    via_diameter diff_pair_gap diff_pair_uncoupled bridged_mask""".split()
)

# Values KiCad reads without units; track_angle takes a bare number as degrees.
UNITLESS_CONSTRAINTS = frozenset(
    {
        "hole_aspect_ratio",
        "via_count",
        "min_resolved_spokes",
        "microvia_stack_depth",
        "via_dangling",
        "bridged_mask",
        "track_angle",
    }
)

_BARE_NUMBER = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)$")


def _children(rule: SExprNode, head: str) -> list[SExprNode]:
    return [c for c in rule[2:] if isinstance(c, list) and c[:1] == [head]]


def _with_units(constraint: SExprNode) -> SExprNode:
    """``constraint`` with "mm" on bare min/opt/max numbers where KiCad needs a unit."""
    if constraint[1:2] and constraint[1] in UNITLESS_CONSTRAINTS:
        return constraint
    fixed: SExprNode = []
    for part in constraint:
        if (
            isinstance(part, list)
            and part[:1] in (["min"], ["opt"], ["max"])
            and len(part) == 2
            and isinstance(part[1], str)
            and _BARE_NUMBER.fullmatch(part[1])
        ):
            fixed.append([part[0], f"{part[1]}mm"])
        else:
            fixed.append(part)
    return fixed


def _repair_rule(rule: SExprNode, existing: set[str]) -> list[SExprNode]:
    """``rule`` as KiCad reads it, followed by any rule split out of it.

    Earlier versions of this server wrote ``via_drill`` (KiCad has none; a via's
    drill is ``hole_size`` limited to vias, in its own rule), a ``delay`` constraint
    next to the length it works out to (dropped), and bare numbers (given "mm").
    Constraints this server never wrote are left as they are: KiCad's list changes
    between versions, and run_drc reports what KiCad refuses in KiCad's own words.
    """
    name = rule_name(rule)
    kept: SExprNode = rule[:2]
    split: list[SExprNode] = []
    has_length = any(c[1:2] == ["length"] for c in _children(rule, "constraint"))
    for part in rule[2:]:
        if not (isinstance(part, list) and part[:1] == ["constraint"] and len(part) > 1):
            kept.append(part)
            continue
        kind = part[1]
        if kind == "via_drill":
            drill_name = f"{name} via drill"
            if drill_name not in existing:
                conditions = [c[1] for c in _children(rule, "condition") if len(c) > 1]
                if len(conditions) == 1 and isinstance(conditions[0], str):
                    condition = f"{conditions[0]} && A.Type == 'Via'"
                else:
                    condition = "A.Type == 'Via'"
                split.append(
                    [
                        "rule",
                        drill_name,
                        *_children(rule, "layer"),
                        ["condition", condition],
                        _with_units(["constraint", "hole_size", *part[2:]]),
                    ]
                )
            continue
        if kind == "delay" and has_length:
            continue
        kept.append(_with_units(part) if kind in KICAD_CONSTRAINTS else part)
    return [kept, *split]


def _kicad_form(content: str) -> str:
    """``content`` in KiCad's form.

    The legacy wrapper is unwrapped, a version is ensured, and rules that earlier
    versions of this server wrote are repaired (see ``_repair_rule``). Only the rules
    that change are rewritten; comments and everything else stay as written.
    """
    if not content.strip():
        return "(version 1)\n"
    found = _top_level(content)
    forms = [form for _, _, form in found]
    if _is_legacy_wrapper(forms):
        start, end, _ = found[0]
        content = (
            content[:start] + dump_dru(parse_dru(content[start:end])) + content[end:].lstrip("\n")
        )
        found = _top_level(content)
        forms = [form for _, _, form in found]
    parse_dru(content)  # refuse anything KiCad would not read at the top level
    if not any(isinstance(form, list) and form[:1] == ["version"] for form in forms):
        content = "(version 1)\n" + content
        found = _top_level(content)
    names = {rule_name(f) for _, _, f in found if isinstance(f, list) and f[:1] == ["rule"]}
    for start, end, form in reversed(found):
        if not (isinstance(form, list) and form[:1] == ["rule"]):
            continue
        repaired = _repair_rule(form, names)
        if repaired != [form]:
            text = "\n".join(dump_rule(rule) for rule in repaired)
            content = content[:start] + text + content[end:]
    return content


def _rule_span(content: str, name: str) -> tuple[int, int] | None:
    for start, end, form in _top_level(content):
        if isinstance(form, list) and form[:1] == ["rule"] and rule_name(form) == name:
            return start, end
    return None


def _after_version(content: str) -> int:
    """Where a rule goes to come before every other rule: after the version line."""
    for _, end, form in _top_level(content):
        if isinstance(form, list) and form[:1] == ["version"]:
            newline = content.find("\n", end)
            return len(content) if newline < 0 else newline + 1
    return 0


def set_rule_text(content: str, name: str, rule_text: str, *, first: bool = False) -> str:
    """``content`` with rule ``name`` replaced by ``rule_text``, or ``rule_text`` added.

    The rest of the file is kept as written. A legacy file is first put in KiCad's
    form (see ``_kicad_form``). KiCad lets a later rule override an earlier one, so a
    general default (a board minimum) is placed ``first``, ahead of every other rule,
    and the more specific rules after it win; an existing copy is moved there.
    """
    content = _kicad_form(content)
    text = rule_text.strip()
    if first:
        content, _ = remove_rule_text(content, name)
        at = _after_version(content)
        return content[:at] + text + "\n" + content[at:]
    span = _rule_span(content, name)
    if span is not None:
        return content[: span[0]] + text + content[span[1] :]
    return content.rstrip() + "\n" + text + "\n"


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
    for start, end, form in _top_level(text):
        if not isinstance(form, list) or form[:1] != ["rule"]:
            raise ValueError("Expected only (rule ...) forms.")
        found.append((rule_name(form), text[start:end]))
    return found


def check_dru_text(content: str) -> None:
    """Raise ``ValueError`` if ``content`` is not a rules file this module can read."""
    _top_level(content)
