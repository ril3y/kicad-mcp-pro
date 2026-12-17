"""Run kicad-cli DRC and ERC and read and format their JSON reports."""

from __future__ import annotations

import json
import re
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


def _run_check_report(
    label: str, variants: list[list[str]], out_file: Path
) -> tuple[Path, dict[str, object] | None, str | None]:
    """Run a kicad-cli check that writes ``out_file`` and load what this run wrote.

    The report of an earlier run is deleted first, so a failed run is an error and
    never a stale result. The messages say "KiCad", not "kicad-cli": the server files
    any error naming kicad-cli as "kicad-cli is not installed". The error carries
    kicad-cli's output from the first command form (the later forms are fallbacks
    for older kicad-cli versions).
    """
    out_file.unlink(missing_ok=True)
    attempts: list[tuple[int, str, str]] = []
    for variant in variants:
        attempts.append(_run_cli_variants([variant]))
        if out_file.exists():
            break
    code, stdout, stderr = attempts[0]
    first_output = "\n".join(text.strip() for text in (stderr, stdout) if text.strip())
    everything = "\n".join(f"{out}\n{err}" for _, out, err in attempts).lower()
    if any(marker in everything for marker in _INCOMPLETE_MARKERS):
        out_file.unlink(missing_ok=True)
        return (
            out_file,
            None,
            f"{label} did not run completely; KiCad said:\n{first_output}\n"
            "Fix the project's .kicad_dru file (drc_list_rules / pcb_get_design_rules "
            "show it), then run the check again.",
        )
    if not out_file.exists():
        detail = first_output or f"KiCad exited with code {code} and printed nothing."
        return out_file, None, f"KiCad wrote no {label} report.\n{detail}"
    return out_file, _load_report(out_file), None


def _run_drc_report(report_name: str) -> tuple[Path, dict[str, object] | None, str | None]:
    pcb_file = _get_pcb_file()
    out_file = _ensure_output_dir() / report_name
    return _run_check_report(
        "DRC",
        [
            [
                "pcb",
                "drc",
                "--output",
                str(out_file),
                "--format",
                "json",
                "--severity-all",
                "--exit-code-violations",
                str(pcb_file),
            ],
            [
                "pcb",
                "drc",
                "--input",
                str(pcb_file),
                "--output",
                str(out_file),
                "--format",
                "json",
                "--severity-all",
                "--exit-code-violations",
            ],
        ],
        out_file,
    )


def _run_erc_report(report_name: str) -> tuple[Path, dict[str, object] | None, str | None]:
    sch_file = _get_sch_file()
    out_file = _ensure_output_dir() / report_name
    return _run_check_report(
        "ERC",
        [
            [
                "sch",
                "erc",
                "--output",
                str(out_file),
                "--format",
                "json",
                "--severity-all",
                "--exit-code-violations",
                str(sch_file),
            ],
            [
                "sch",
                "erc",
                "--input",
                str(sch_file),
                "--output",
                str(out_file),
                "--format",
                "json",
                "--severity-all",
                "--exit-code-violations",
            ],
        ],
        out_file,
    )
