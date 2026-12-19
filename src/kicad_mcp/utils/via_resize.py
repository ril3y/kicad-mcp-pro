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


def _mm(nm: int) -> str:
    return f"{nm / 1_000_000:.6f}".rstrip("0").rstrip(".")


def set_via_sizes(text: str, sizes: dict[str, tuple[int, int]]) -> tuple[str, set[str]]:
    """The board text with each listed via's ``(size)`` and ``(drill)`` replaced.

    ``sizes`` maps a via's UUID to ``(diameter, drill)`` in nm. Only plain vias are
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


def check_report(report: dict[str, Any]) -> dict[str, Any]:
    """The report, if both finding lists are there and well formed; else ValueError."""
    for key in ("violations", "unconnected_items"):
        entries = report.get(key)
        if not isinstance(entries, list):
            raise ValueError(f"KiCad's DRC report has no {key} list")
        for entry in entries:
            items = entry.get("items") if isinstance(entry, dict) else None
            if (
                not isinstance(entry, dict)
                or not isinstance(entry.get("type"), str)
                or not isinstance(items, list)
                or not all(isinstance(i, dict) and isinstance(i.get("uuid"), str) for i in items)
            ):
                raise ValueError(f"KiCad's DRC report has a {key} entry that cannot be read")
    return report


def _entries(report: dict[str, Any]) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for key in ("violations", "unconnected_items"):
        entries = report.get(key)
        if isinstance(entries, list):
            found += [e for e in entries if isinstance(e, dict)]
    return found


def _key(entry: dict[str, Any]) -> tuple[str, str, str, tuple[tuple[str, str], ...]]:
    """A finding as compared: its type, severity, text (rule and measured gap) and
    items (UUID and description, which has the layer). A gap that got smaller, a
    different rule or a different layer is a different finding."""
    items = tuple(
        sorted(
            (str(i.get("uuid", "")), str(i.get("description", "")))
            for i in entry.get("items") or []
            if isinstance(i, dict)
        )
    )
    return (
        str(entry.get("type", "")),
        str(entry.get("severity", "")),
        str(entry.get("description", "")),
        items,
    )


def new_findings(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    """DRC findings (violations and unconnected items) in ``after`` but not ``before``.

    Findings are compared whole (see ``_key``), as often as they occur: one that
    changed in any way is new.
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


def blame(
    findings: Iterable[dict[str, Any]], watched: set[str], order: list[str] | None = None
) -> dict[str, list[str]]:
    """For each watched UUID, the findings that involve it, described.

    With ``order``, a finding that names several watched UUIDs is blamed on the
    last of them in that order only (the earlier one keeps its size).
    """
    rank = {uuid: i for i, uuid in enumerate(order or [])}
    out: dict[str, list[str]] = {}
    for entry in findings:
        named = [
            str(item.get("uuid"))
            for item in entry.get("items") or []
            if isinstance(item, dict) and item.get("uuid") in watched
        ]
        if order and named:
            named = [max(named, key=lambda u: rank.get(u, -1))]
        for uuid in dict.fromkeys(named):
            out.setdefault(uuid, []).append(describe(entry, uuid))
    return out
