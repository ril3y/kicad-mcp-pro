"""Via resizing on a copy of a board file, judged by KiCad's own DRC.

The pure half of pcb_resize_vias: write new via sizes into a board file's text by
UUID, and find which DRC findings are new after a change and which vias they
involve. KiCad itself runs the DRC (kicad-cli) and makes the real change (IPC).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import Any


def _skip_string(text: str, at: int) -> int:
    """Index just after the quoted string starting at ``text[at] == '"'``."""
    i = at + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == '"':
            return i + 1
        i += 1
    raise ValueError("the board file ends inside a quoted string")


def child_spans(text: str, start: int = 0) -> list[tuple[int, int]]:
    """``(start, end)`` of each list directly inside the list that opens at ``start``."""
    if text[start] != "(":
        raise ValueError("not a list")
    spans: list[tuple[int, int]] = []
    depth = 0
    opened = -1
    i = start
    while i < len(text):
        char = text[i]
        if char == '"':
            i = _skip_string(text, i)
            continue
        if char == "(":
            depth += 1
            if depth == 2:
                opened = i
        elif char == ")":
            if depth == 2:
                spans.append((opened, i + 1))
            depth -= 1
            if depth == 0:
                return spans
        i += 1
    raise ValueError("the board file ends inside a list")


def _head(text: str, span: tuple[int, int]) -> str:
    body = text[span[0] + 1 : span[1]]
    return body.split(None, 1)[0].rstrip(")") if body.strip() else ""


def _uuid(text: str, spans: list[tuple[int, int]]) -> str | None:
    for span in spans:
        if _head(text, span) == "uuid":
            value = text[span[0] + 1 : span[1] - 1].split(None, 1)[1].strip()
            return value.strip('"')
    return None


def _mm(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".")


def set_via_sizes(text: str, sizes: dict[str, tuple[float, float]]) -> tuple[str, set[str]]:
    """The board text with each listed via's ``(size)`` and ``(drill)`` replaced.

    ``sizes`` maps a via's UUID to ``(diameter_mm, drill_mm)``. Only plain vias are
    changed: one with a ``padstack`` (sizes per layer) is left as it is. Returns the
    new text and the UUIDs that were changed.
    """
    root = text.index("(")
    edits: list[tuple[int, int, str]] = []
    done: set[str] = set()
    for span in child_spans(text, root):
        if _head(text, span) != "via":
            continue
        inner = child_spans(text, span[0])
        uuid = _uuid(text, inner)
        if uuid not in sizes:
            continue
        heads = {_head(text, s): s for s in inner}
        if "padstack" in heads or "size" not in heads or "drill" not in heads:
            continue
        diameter, drill = sizes[uuid]
        edits.append((*heads["size"], f"(size {_mm(diameter)})"))
        edits.append((*heads["drill"], f"(drill {_mm(drill)})"))
        done.add(uuid)
    for begin, end, replacement in sorted(edits, reverse=True):
        text = text[:begin] + replacement + text[end:]
    return text, done


def _entries(report: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for key in ("violations", "unconnected_items"):
        entries = report.get(key)
        if isinstance(entries, list):
            found += [e for e in entries if isinstance(e, dict)]
    return found


def _key(entry: dict[str, Any]) -> tuple[str, frozenset[str]]:
    items = entry.get("items") or []
    uuids = frozenset(str(i.get("uuid", "")) for i in items if isinstance(i, dict))
    return str(entry.get("type", "")), uuids


def new_findings(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """DRC findings (violations and unconnected items) in ``after`` but not ``before``.

    A finding is its type and the UUIDs of its items; a finding that was there
    already (as often as before) is not new.
    """
    seen = Counter(_key(entry) for entry in _entries(before))
    new: list[dict[str, Any]] = []
    for entry in _entries(after):
        key = _key(entry)
        if seen[key] > 0:
            seen[key] -= 1
        else:
            new.append(entry)
    return new


def describe(entry: dict[str, Any], about: str) -> str:
    """One finding, said from the side of the item ``about``: what, and against what."""
    others = [
        str(item.get("description", "?"))
        for item in entry.get("items") or []
        if isinstance(item, dict) and item.get("uuid") != about
    ]
    what = str(entry.get("description") or entry.get("type") or "DRC finding")
    return f"{what}" + (f" with {'; '.join(others)}" if others else "")


def blame(findings: Iterable[dict[str, Any]], watched: set[str]) -> dict[str, list[str]]:
    """For each watched UUID, the new findings that involve it, described."""
    out: dict[str, list[str]] = {}
    for entry in findings:
        for item in entry.get("items") or []:
            uuid = item.get("uuid") if isinstance(item, dict) else None
            if uuid in watched:
                out.setdefault(str(uuid), []).append(describe(entry, str(uuid)))
    return out
