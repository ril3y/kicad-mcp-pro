"""Run kicad-cli DRC and ERC and read and format their JSON reports."""

from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import cast

from ..config import get_config
from .export_support import _ensure_output_dir, _get_pcb_file, _get_sch_file, _run_cli_variants


def _load_report(path: Path) -> dict[str, object]:
    return cast(dict[str, object], json.loads(path.read_text(encoding="utf-8")))


def _entries(report: dict[str, object], key: str) -> list[dict[str, object]]:
    return cast(list[dict[str, object]], report.get(key, []))


def _erc_violations(report: dict[str, object]) -> list[dict[str, object]]:
    violations = list(_entries(report, "violations"))
    for sheet in cast(list[dict[str, object]], report.get("sheets", [])):
        violations.extend(cast(list[dict[str, object]], sheet.get("violations", [])))
    return violations


def _type_breakdown(entries: list[dict[str, object]]) -> str:
    counts: dict[str, int] = {}
    for entry in entries:
        issue_type = str(entry.get("type", "unknown"))
        counts[issue_type] = counts.get(issue_type, 0) + 1
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    return ", ".join(f"{name}={count}" for name, count in ordered[:8])


def _format_violations(title: str, entries: list[dict[str, object]]) -> str:
    if not entries:
        return f"{title}: none"
    lines = [f"{title} ({len(entries)} total):"]
    for entry in entries[: get_config().max_items_per_response]:
        severity = str(entry.get("severity", "?"))
        description = str(entry.get("description", "(no description)"))
        lines.append(f"- [{severity}] {description}")
    return "\n".join(lines)


def _item_texts(entry: dict[str, object]) -> list[str]:
    return [
        str(item.get("description", ""))
        for item in cast(list[dict[str, object]], entry.get("items", []))
    ]


def _mentions(entry: dict[str, object], references: set[str]) -> bool:
    """True when one of the entry's items names one of ``references``."""
    for text in _item_texts(entry):
        for reference in references:
            if re.search(rf"(?:\bof|\bFootprint|\bSymbol)\s+{re.escape(reference)}\b", text):
                return True
    return False


def _format_grouped(
    title: str,
    entries: list[tuple[str, dict[str, object]]],
    *,
    max_per_type: int = 6,
) -> str:
    """Group ``(where, entry)`` pairs by severity and type, with the items of each."""
    if not entries:
        return f"{title}: none"
    groups: dict[tuple[str, str], list[tuple[str, dict[str, object]]]] = {}
    for where, entry in entries:
        key = (str(entry.get("severity", "?")), str(entry.get("type", "unknown")))
        groups.setdefault(key, []).append((where, entry))
    rank = {"error": 0, "warning": 1}
    lines = [f"{title} ({len(entries)} total):"]
    for (severity, kind), members in sorted(
        groups.items(), key=lambda item: (rank.get(item[0][0], 2), -len(item[1]), item[0][1])
    ):
        description = str(members[0][1].get("description", ""))
        lines.append(f"- [{severity}] {kind} x{len(members)}: {description}")
        for where, entry in members[:max_per_type]:
            items = "; ".join(text for text in _item_texts(entry) if text) or "(no item)"
            prefix = f"{where}: " if where else ""
            lines.append(f"    {prefix}{items}")
        if len(members) > max_per_type:
            lines.append(f"    ... and {len(members) - max_per_type} more")
    return "\n".join(lines)


# kicad-cli runs the check without a file it cannot read and says so only in its
# output; a report from such a run would look complete.
_INCOMPLETE_MARKERS = ("could not compile custom design rules", "drc incomplete")

# Exit codes of a check that ran to the end: no violations, or violations found
# (KiCad include/cli/exit_codes.h, with --exit-code-violations).
_COMPLETED_EXIT_CODES = (0, 5)

_OUT = "{report}"  # stands for the report path in a command form


def _run_check_report(
    label: str, variants: list[list[str]], out_file: Path
) -> tuple[Path, dict[str, object] | None, str | None]:
    """Run a kicad-cli check and return the report that this run wrote.

    Each command form writes to a path of its own, and only a report from a run that
    completed (exit code 0 or 5) and holds a JSON object is taken and moved to
    ``out_file``. So a failed run is an error, never an earlier report, and two runs
    at once cannot read each other's file. After a failed run ``out_file`` is
    removed: a report left there would no longer describe the board.

    The messages say "KiCad", not "kicad-cli": the server files any error naming
    kicad-cli as "kicad-cli is not installed". The error carries the output of the
    first command form (the later forms are fallbacks for older kicad-cli versions).
    """
    attempts: list[tuple[int, str, str]] = []
    unreadable: str | None = None
    for variant in variants:
        scratch = out_file.with_name(f".{out_file.stem}.{uuid.uuid4().hex}.json")
        try:
            code, stdout, stderr = _run_cli_variants(
                [[str(scratch) if arg == _OUT else arg for arg in variant]]
            )
            attempts.append((code, stdout, stderr))
            if any(m in f"{stdout}\n{stderr}".lower() for m in _INCOMPLETE_MARKERS):
                break
            if code not in _COMPLETED_EXIT_CODES or not scratch.exists():
                continue
            try:
                report = json.loads(scratch.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                unreadable = f"KiCad wrote a {label} report that cannot be read ({exc})."
                continue
            if not isinstance(report, dict):
                unreadable = f"KiCad wrote a {label} report that is not a JSON object."
                continue
            os.replace(scratch, out_file)
            return out_file, cast(dict[str, object], report), None
        finally:
            scratch.unlink(missing_ok=True)

    out_file.unlink(missing_ok=True)
    code, stdout, stderr = attempts[0]
    first_output = "\n".join(text.strip() for text in (stderr, stdout) if text.strip())
    everything = "\n".join(f"{out}\n{err}" for _, out, err in attempts).lower()
    if any(marker in everything for marker in _INCOMPLETE_MARKERS):
        return (
            out_file,
            None,
            f"{label} did not run completely; KiCad said:\n{first_output}\n"
            "Fix the project's .kicad_dru file (drc_list_rules / pcb_get_design_rules "
            "show it), then run the check again.",
        )
    if unreadable is not None:
        return out_file, None, unreadable
    detail = first_output or "KiCad printed nothing."
    return out_file, None, f"KiCad wrote no {label} report (exit code {code}).\n{detail}"


def _run_drc_report(report_name: str) -> tuple[Path, dict[str, object] | None, str | None]:
    pcb_file = str(_get_pcb_file())
    out_file = _ensure_output_dir() / report_name
    flags = ["--output", _OUT, "--format", "json", "--severity-all", "--exit-code-violations"]
    return _run_check_report(
        "DRC",
        [["pcb", "drc", *flags, pcb_file], ["pcb", "drc", "--input", pcb_file, *flags]],
        out_file,
    )


def _run_erc_report(report_name: str) -> tuple[Path, dict[str, object] | None, str | None]:
    sch_file = str(_get_sch_file())
    out_file = _ensure_output_dir() / report_name
    flags = ["--output", _OUT, "--format", "json", "--severity-all", "--exit-code-violations"]
    return _run_check_report(
        "ERC",
        [["sch", "erc", *flags, sch_file], ["sch", "erc", "--input", sch_file, *flags]],
        out_file,
    )
