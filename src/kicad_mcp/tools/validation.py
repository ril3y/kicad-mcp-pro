"""Validation and design-check tools."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from ..config import get_config
from ..connection import KiCadConnectionError, get_board
from ..models.component_contracts import find_component_contract
from . import drc_rules
from .export_support import _get_pcb_file, _get_sch_file
from .gates import GateOutcome, GateStatus, _combined_status
from .metadata import headless_compatible
from .schematic_transfer import _collect_schematic_components, _export_schematic_net_map
from .validation_placement import PlacementAnalysis as PlacementAnalysis  # re-export
from .validation_placement import (
    _format_placement_score as _format_placement_score,
)
from .validation_placement import (
    _placement_analysis as _placement_analysis,
)
from .validation_reports import (
    _entries as _entries,
)
from .validation_reports import (
    _erc_violations,
    _format_grouped,
    _format_violations,
    _mentions,
    _run_erc_report,
    _type_breakdown,
)
from .validation_reports import (
    _item_texts as _item_texts,
)
from .validation_reports import (
    _run_drc_report as _run_drc_report,
)


class GateOutcomePayload(BaseModel):
    """Machine-readable gate outcome for MCP clients that support structured output."""

    name: str
    status: GateStatus
    summary: str
    details: list[str] = Field(default_factory=list)


class ProjectGateReportPayload(BaseModel):
    """Structured project-quality-gate report."""

    text: str
    status: GateStatus
    summary: str
    outcomes: list[GateOutcomePayload] = Field(default_factory=list)


class PlacementGateReportPayload(BaseModel):
    """Structured placement analysis payload."""

    text: str
    status: GateStatus
    summary: str
    score: int | None = None
    footprint_count: int | None = None
    checked_connectors: int = 0
    checked_decoupling_pairs: int = 0
    checked_keepouts: int = 0
    checked_power_tree_refs: int = 0
    checked_analog_refs: int = 0
    checked_digital_refs: int = 0
    checked_sensor_cluster_refs: int = 0
    critical_net_proxy_mm: float = 0.0
    critical_net_proxy_density: float = 0.0
    checked_thermal_hotspot_refs: int = 0
    thermal_proximity_sum: float = 0.0
    hard_failures: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


def _pcb_transfer_helpers() -> tuple[
    Callable[[], tuple[list[dict[str, Any]], list[str]]],
    Callable[[], tuple[dict[tuple[str, str], str], str]],
]:
    """Return transfer helpers while honoring the legacy pcb monkeypatch path."""
    pcb_module = sys.modules.get("kicad_mcp.tools.pcb")
    if pcb_module is None:
        return _collect_schematic_components, _export_schematic_net_map

    collect = getattr(pcb_module, "_collect_schematic_components", _collect_schematic_components)
    export = getattr(pcb_module, "_export_schematic_net_map", _export_schematic_net_map)
    return cast(Callable[[], tuple[list[dict[str, Any]], list[str]]], collect), cast(
        Callable[[], tuple[dict[tuple[str, str], str], str]],
        export,
    )


def _format_gate(outcome: GateOutcome) -> str:
    lines = [f"{outcome.name} quality gate: {outcome.status}", f"- {outcome.summary}"]
    for detail in outcome.details:
        lines.append(f"- {detail}")
    return "\n".join(lines)


def _gate_outcome_payload(outcome: GateOutcome) -> GateOutcomePayload:
    return GateOutcomePayload(
        name=outcome.name,
        status=outcome.status,
        summary=outcome.summary,
        details=outcome.details,
    )


def _board_footprint_references() -> tuple[set[str], str, str | None]:
    try:
        return (
            {
                footprint.reference_field.text.value
                for footprint in get_board().get_footprints()
                if footprint.reference_field.text.value
            },
            "IPC",
            None,
        )
    except (KiCadConnectionError, OSError):
        from .board_file import _parse_board_footprint_blocks

        try:
            board_text = _get_pcb_file().read_text(encoding="utf-8", errors="ignore")
        except OSError as exc:
            return set(), "file", str(exc)
        return set(_parse_board_footprint_blocks(board_text)), "file", None


def _footprint_parity_outcome() -> GateOutcome:
    from .schematic import parse_schematic_file, project_schematic_files

    cfg = get_config()
    if cfg.sch_file is None or cfg.pcb_file is None:
        return GateOutcome(
            name="Footprint parity",
            status="BLOCKED",
            summary="Both schematic and PCB files must be configured first.",
        )

    schematic_files = project_schematic_files()
    schematic_refs: set[str] = set()
    for sch_file in schematic_files:
        schematic = parse_schematic_file(sch_file)
        schematic_refs.update(
            str(symbol["reference"])
            for symbol in schematic["symbols"]
            if str(symbol["reference"]).strip()
            and not str(symbol["reference"]).startswith("#")
            and str(symbol["footprint"]).strip()
        )
    board_refs, source, error = _board_footprint_references()
    if error is not None:
        return GateOutcome(
            name="Footprint parity",
            status="BLOCKED",
            summary=f"PCB references were unavailable via {source} mode ({error}).",
        )

    missing_on_board = sorted(schematic_refs - board_refs)
    missing_in_schematic = sorted(board_refs - schematic_refs)
    status: GateStatus = "PASS" if not missing_on_board and not missing_in_schematic else "FAIL"
    details = [
        f"Schematic files scanned: {len(schematic_files)}",
        f"Schematic refs with footprints: {len(schematic_refs)}",
        f"PCB footprint refs ({source}): {len(board_refs)}",
        f"Missing on board: {len(missing_on_board)}",
        f"Missing in schematic: {len(missing_in_schematic)}",
    ]
    if missing_on_board:
        details.append("Missing on board refs: " + ", ".join(missing_on_board[:20]))
    if missing_in_schematic:
        details.append("Missing in schematic refs: " + ", ".join(missing_in_schematic[:20]))
    return GateOutcome(
        name="Footprint parity",
        status=status,
        summary="PCB and schematic references are aligned."
        if status == "PASS"
        else "Schematic and PCB references are out of sync.",
        details=details,
    )


def _evaluate_pcb_transfer_gate() -> GateOutcome:
    from .board_file import _parse_board_footprint_blocks

    collect_schematic_components, export_schematic_net_map = _pcb_transfer_helpers()

    cfg = get_config()
    if cfg.sch_file is None or cfg.pcb_file is None:
        return GateOutcome(
            name="PCB transfer",
            status="BLOCKED",
            summary="Both schematic and PCB files must be configured first.",
        )

    try:
        components, issues = collect_schematic_components()
    except ValueError as exc:
        return GateOutcome(
            name="PCB transfer",
            status="BLOCKED",
            summary=str(exc),
        )
    if issues:
        return GateOutcome(
            name="PCB transfer",
            status="FAIL",
            summary="Schematic component metadata is not stable enough for pad-net transfer.",
            details=issues[:12],
        )

    expected_map, note = export_schematic_net_map()
    if note:
        return GateOutcome(
            name="PCB transfer",
            status="BLOCKED",
            summary=note,
        )
    if not expected_map:
        return GateOutcome(
            name="PCB transfer",
            status="BLOCKED",
            summary="The schematic did not export any named pad nets to compare against the PCB.",
        )

    try:
        board_text = cfg.pcb_file.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        return GateOutcome(
            name="PCB transfer",
            status="BLOCKED",
            summary=f"Could not read the PCB file ({exc}).",
        )

    footprints = _parse_board_footprint_blocks(board_text)
    component_refs = {str(component["reference"]) for component in components}
    missing_refs: list[str] = []
    mismatches: list[str] = []
    matched_pads = 0
    total_expected_pads = 0

    for reference in sorted(component_refs):
        expected_for_ref = sorted(
            (pad_number, net_name)
            for (ref, pad_number), net_name in expected_map.items()
            if ref == reference and net_name
        )
        if not expected_for_ref:
            continue
        entry = footprints.get(reference)
        if entry is None:
            missing_refs.append(reference)
            total_expected_pads += len(expected_for_ref)
            continue

        actual_pad_nets = cast(dict[str, str], entry.get("pad_nets", {}))
        for pad_number, expected_net in expected_for_ref:
            total_expected_pads += 1
            actual_net = actual_pad_nets.get(pad_number, "")
            if not actual_net:
                mismatches.append(f"{reference}.{pad_number}: missing net '{expected_net}' on PCB.")
                continue
            if actual_net != expected_net:
                mismatches.append(
                    f"{reference}.{pad_number}: PCB has '{actual_net}', expected '{expected_net}'."
                )
                continue
            matched_pads += 1

    if total_expected_pads == 0:
        return GateOutcome(
            name="PCB transfer",
            status="BLOCKED",
            summary="No expected named pads were available for transfer comparison.",
        )

    coverage_pct = round((matched_pads / total_expected_pads) * 100, 1)
    status: GateStatus = "PASS" if not missing_refs and not mismatches else "FAIL"
    details = [
        f"Expected named pad nets: {total_expected_pads}",
        f"Matched pad nets on PCB: {matched_pads}",
        f"Transfer coverage: {coverage_pct}%",
        f"Missing footprint refs on PCB: {len(missing_refs)}",
        f"Pad-net mismatches: {len(mismatches)}",
    ]
    if missing_refs:
        details.append("Missing footprint refs: " + ", ".join(missing_refs[:20]))
    details.extend(f"FAIL: {item}" for item in mismatches[:12])
    return GateOutcome(
        name="PCB transfer",
        status=status,
        summary="Named schematic pad nets match the PCB footprint pads."
        if status == "PASS"
        else "Named schematic pad nets did not transfer cleanly to the PCB.",
        details=details,
    )


def _evaluate_schematic_gate() -> GateOutcome:
    from .schematic import _build_connectivity_groups, parse_schematic_file

    _, report, error = _run_erc_report("schematic_quality_gate.json")
    if report is None:
        return GateOutcome(
            name="Schematic",
            status="BLOCKED",
            summary=f"ERC report was unavailable ({error or 'unknown error'}).",
        )

    violations = _erc_violations(report)
    cfg = get_config()
    details = [f"ERC violations: {len(violations)}"]
    if cfg.sch_file is not None:
        try:
            data = parse_schematic_file(cfg.sch_file)
            groups = _build_connectivity_groups(cfg.sch_file)
            orphan_groups = [
                group
                for group in groups
                if len(cast(list[dict[str, object]], group["pins"])) == 1
                and not cast(list[str], group["names"])
            ]
            details.extend(
                [
                    f"Symbols: {len(data['symbols'])}",
                    f"Power symbols: {len(data['power_symbols'])}",
                    f"Wires: {len(data['wires'])}",
                    f"Labels: {len(data['labels'])}",
                    f"Connectivity groups: {len(groups)}",
                    f"Unnamed single-pin groups: {len(orphan_groups)}",
                ]
            )
        except (OSError, ValueError) as exc:
            details.append(f"Connectivity summary unavailable ({exc})")

    status: GateStatus = "PASS" if not violations else "FAIL"
    if violations:
        details.append(f"Violation types: {_type_breakdown(violations)}")
    return GateOutcome(
        name="Schematic",
        status=status,
        summary="ERC is clean." if status == "PASS" else "ERC reported blocking issues.",
        details=details,
    )


def _sheet_contracts(sch_file: Path) -> list[dict[str, object]]:
    from ..utils.sexpr import _extract_block, _unescape_sexpr_string

    content = sch_file.read_text(encoding="utf-8", errors="ignore")
    contracts: list[dict[str, object]] = []
    for match in re.finditer(r"\(sheet(?=\s)", content):
        block, _ = _extract_block(content, match.start())
        if not block:
            continue
        name_match = re.search(r'\(property\s+"Sheetname"\s+"((?:\\.|[^"\\])*)"', block)
        file_match = re.search(r'\(property\s+"Sheetfile"\s+"((?:\\.|[^"\\])*)"', block)
        if file_match is None:
            continue
        pin_names = [
            _unescape_sexpr_string(value)
            for value in re.findall(r'\(pin\s+"((?:\\.|[^"\\])*)"\s+\w+', block)
        ]
        contracts.append(
            {
                "name": _unescape_sexpr_string(name_match.group(1))
                if name_match is not None
                else Path(_unescape_sexpr_string(file_match.group(1))).stem,
                "filename": _unescape_sexpr_string(file_match.group(1)),
                "pins": sorted(pin_names),
            }
        )
    return contracts


def _hierarchical_labels(sch_file: Path) -> set[str]:
    from ..utils.sexpr import _unescape_sexpr_string

    content = sch_file.read_text(encoding="utf-8", errors="ignore")
    return {
        _unescape_sexpr_string(match.group(1))
        for match in re.finditer(r'\(hierarchical_label\s+"((?:\\.|[^"\\])*)"', content)
    }


def _evaluate_schematic_connectivity_gate() -> GateOutcome:
    from .schematic import _build_connectivity_groups, parse_schematic_file

    try:
        top_file = _get_sch_file()
    except ValueError as exc:
        return GateOutcome(
            name="Schematic connectivity",
            status="BLOCKED",
            summary=str(exc),
        )

    pages: list[tuple[str, Path]] = [("Top level", top_file)]
    blocked: list[str] = []
    failures: list[str] = []
    page_summaries: list[str] = []
    try:
        contracts = _sheet_contracts(top_file)
    except OSError as exc:
        return GateOutcome(
            name="Schematic connectivity",
            status="BLOCKED",
            summary=f"Top-level sheet contract data was unavailable ({exc}).",
        )

    for contract in contracts:
        child_path = top_file.parent / str(contract["filename"])
        pages.append((str(contract["name"]), child_path))
        if not child_path.exists():
            blocked.append(f"Child sheet '{contract['name']}' is missing: {child_path.name}.")
            continue
        try:
            child_labels = _hierarchical_labels(child_path)
        except OSError as exc:
            blocked.append(
                f"Child sheet '{contract['name']}' could not be read for contract checks ({exc})."
            )
            continue

        top_pins = set(cast(list[str], contract["pins"]))
        if top_pins != child_labels:
            missing_on_top = sorted(child_labels - top_pins)
            missing_in_child = sorted(top_pins - child_labels)
            mismatch = [f"Hierarchy contract mismatch for '{contract['name']}'."]
            if missing_on_top:
                mismatch.append("top missing " + ", ".join(missing_on_top[:12]))
            if missing_in_child:
                mismatch.append("child missing " + ", ".join(missing_in_child[:12]))
            failures.append("; ".join(mismatch))

    dangling_labels = 0
    zero_wire_pages = 0
    unnamed_single_pin_groups = 0
    isolated_footprint_symbols = 0
    matched_component_contracts = 0
    contract_violations = 0

    for page_name, page_path in pages:
        if not page_path.exists():
            continue
        try:
            data = parse_schematic_file(page_path)
            groups = _build_connectivity_groups(page_path)
        except (OSError, RuntimeError, ValueError) as exc:
            blocked.append(f"{page_name}: connectivity data was unavailable ({exc}).")
            continue

        symbol_count = len(data["symbols"]) + len(data["power_symbols"])
        label_count = len(data["labels"])
        wire_count = len(data["wires"])
        page_summaries.append(
            f"{page_name}: {symbol_count} symbol(s), {label_count} label(s), {wire_count} wire(s)"
        )

        if wire_count == 0 and (symbol_count >= 2 or label_count >= 3):
            zero_wire_pages += 1
            failures.append(
                f"{page_name}: has {symbol_count} symbol(s) and {label_count} label(s) but 0 wires."
            )

        label_only_groups = [
            group
            for group in groups
            if group["names"] and not group["pins"] and len(group["points"]) == 1
        ]
        dangling_labels += len(label_only_groups)
        for group in label_only_groups[:8]:
            failures.append(
                f"{page_name}: unattached label/group at {group['points'][0]} -> "
                + ", ".join(group["names"][:4])
            )

        unnamed_groups = [
            group for group in groups if not group["names"] and len(group["pins"]) == 1
        ]
        unnamed_single_pin_groups += len(unnamed_groups)
        for group in unnamed_groups[:8]:
            pin = cast(dict[str, str], group["pins"][0])
            failures.append(
                f"{page_name}: unnamed single-pin group at {group['points'][0]} -> "
                f"{pin['reference']}:{pin['pin']}"
            )

        for symbol in cast(list[dict[str, object]], data["symbols"]):
            footprint = str(symbol.get("footprint", "")).strip()
            lib_id = str(symbol.get("lib_id", "")).strip()
            if not footprint:
                continue
            reference = str(symbol.get("reference", "")).strip()
            component_contract = find_component_contract(lib_id=lib_id, footprint=footprint)
            if component_contract is not None:
                matched_component_contracts += 1
            relevant_groups = [
                group
                for group in groups
                if any(
                    str(pin["reference"]) == reference
                    for pin in cast(list[dict[str, object]], group["pins"])
                )
            ]
            meaningful = any(group["names"] or len(group["pins"]) > 1 for group in relevant_groups)
            if not meaningful:
                isolated_footprint_symbols += 1
                failures.append(
                    f"{page_name}: {reference} has footprint '{footprint}' but no meaningful "
                    "net/power connectivity."
                )
            if component_contract is None:
                continue
            group_names_upper = {
                str(name).upper()
                for group in relevant_groups
                for name in cast(list[str], group["names"])
            }
            missing_groups = [
                "/".join(options)
                for options in component_contract.required_net_groups
                if not any(option.upper() in group_names_upper for option in options)
            ]
            if missing_groups:
                contract_violations += 1
                failures.append(
                    f"{page_name}: {reference} matched contract '{component_contract.key}' "
                    f"but is missing required nets: {', '.join(missing_groups)}."
                )

    hierarchy_mismatches = sum("Hierarchy contract mismatch" in item for item in failures)
    details = [f"Pages analysed: {len(pages)}"]
    details.extend(page_summaries[:12])
    details.extend(
        [
            f"Dangling label groups: {dangling_labels}",
            f"Zero-wire pages: {zero_wire_pages}",
            f"Unnamed single-pin groups: {unnamed_single_pin_groups}",
            f"Isolated footprint symbols: {isolated_footprint_symbols}",
            f"Hierarchy contract mismatches: {hierarchy_mismatches}",
            f"Matched component contracts: {matched_component_contracts}",
            f"Component contract violations: {contract_violations}",
        ]
    )
    if blocked:
        details.extend(f"BLOCKED: {item}" for item in blocked[:12])
        return GateOutcome(
            name="Schematic connectivity",
            status="BLOCKED",
            summary="Connectivity checks could not complete for every sheet.",
            details=details,
        )
    if failures:
        details.extend(f"FAIL: {item}" for item in failures[:20])
        return GateOutcome(
            name="Schematic connectivity",
            status="FAIL",
            summary=(
                "Connectivity smells suggest the schematic is not ready for PCB or release work."
            ),
            details=details,
        )
    return GateOutcome(
        name="Schematic connectivity",
        status="PASS",
        summary="Connectivity structure looks consistent across the active schematic set.",
        details=details,
    )


def _evaluate_pre_sync_gate() -> GateOutcome:
    """Validate that schematic state is safe to transfer into PCB footprints."""
    outcomes = [_evaluate_schematic_gate(), _evaluate_schematic_connectivity_gate()]
    blocking = [outcome for outcome in outcomes if outcome.status != "PASS"]
    if blocking:
        details: list[str] = []
        for outcome in blocking:
            details.append(f"{outcome.name} quality gate: {outcome.status}")
            details.append(outcome.summary)
            details.extend(outcome.details[:6])
        return GateOutcome(
            name="Pre-sync",
            status="FAIL",
            summary=(
                "Schematic checks must pass before PCB sync to avoid transferring "
                "a stale or broken netlist."
            ),
            details=details,
        )
    return GateOutcome(
        name="Pre-sync",
        status="PASS",
        summary="Schematic is ready for PCB sync.",
        details=["ERC/connectivity blockers: 0"],
    )


def _evaluate_pcb_gate() -> GateOutcome:
    _, report, error = _run_drc_report("pcb_quality_gate.json")
    if report is None:
        return GateOutcome(
            name="PCB",
            status="BLOCKED",
            summary=f"DRC report was unavailable ({error or 'unknown error'}).",
        )

    violations = _entries(report, "violations")
    unconnected = _entries(report, "unconnected_items")
    courtyard = _entries(report, "items_not_passing_courtyard")
    blocking_count = len(violations) + len(unconnected) + len(courtyard)
    status: GateStatus = "PASS" if blocking_count == 0 else "FAIL"
    details = [
        f"DRC violations: {len(violations)}",
        f"Unconnected items: {len(unconnected)}",
        f"Courtyard issues: {len(courtyard)}",
    ]
    if violations:
        details.append(f"DRC types: {_type_breakdown(violations)}")
    return GateOutcome(
        name="PCB",
        status=status,
        summary="PCB passes DRC, unconnected, and courtyard checks."
        if status == "PASS"
        else "PCB still has blocking physical-rule issues.",
        details=details,
    )


def _evaluate_pcb_placement_gate() -> GateOutcome:
    analysis, blocked = _placement_analysis()
    if blocked is not None:
        return blocked
    if analysis is None:
        raise RuntimeError("Placement analysis unexpectedly returned no result.")

    status: GateStatus = "PASS" if not analysis.hard_failures else "FAIL"
    details = [
        f"Footprints analysed: {analysis.footprint_count}",
        f"Board frame: {analysis.board_width_mm:.2f} x {analysis.board_height_mm:.2f} mm",
        f"Density: {analysis.density_pct:.2f}%",
        f"Connector checks: {analysis.checked_connectors}",
        f"Decoupling pair checks: {analysis.checked_decoupling_pairs}",
        f"RF keepout checks: {analysis.checked_keepouts}",
        f"Power-tree refs checked: {analysis.checked_power_tree_refs}",
        f"Analog refs checked: {analysis.checked_analog_refs}",
        f"Digital refs checked: {analysis.checked_digital_refs}",
        f"Sensor-cluster refs checked: {analysis.checked_sensor_cluster_refs}",
        f"Critical-net Manhattan proxy: {analysis.critical_net_proxy_mm:.2f} mm",
        f"Critical-net proxy density: {analysis.critical_net_proxy_density:.2f} mm per 1000 mm^2",
        f"Thermal hotspot refs checked: {analysis.checked_thermal_hotspot_refs}",
        f"Thermal hotspot proximity: {analysis.thermal_proximity_sum:.4f}",
        f"Placement score: {analysis.score}/100",
    ]
    details.extend(f"FAIL: {item}" for item in analysis.hard_failures[:12])
    details.extend(f"WARN: {item}" for item in analysis.warnings[:12])
    return GateOutcome(
        name="Placement",
        status=status,
        summary="Footprint placement is geometrically and contextually sane."
        if status == "PASS"
        else "Footprint placement still violates hard physical or intent-aware checks.",
        details=details,
    )


def _evaluate_manufacturing_gate(
    *,
    manufacturer: str | None = None,
    tier: str | None = None,
) -> GateOutcome:
    from .design_intent_state import resolve_design_intent
    from .dfm import _dfm_check_lines, _load_profile, _selected_profile

    if manufacturer is None or tier is None:
        try:
            intent = resolve_design_intent().resolved
        except ValueError:
            intent = None
        if intent is not None:
            manufacturer = manufacturer or intent.manufacturer or None
            tier = tier or intent.manufacturer_tier or None
    profile = (
        _load_profile(manufacturer, tier)
        if manufacturer and tier
        else cast(dict[str, object], _selected_profile())
    )
    lines = _dfm_check_lines(
        cast(dict[str, object], profile),
        heading="Manufacturing quality gate:",
    )
    fail_lines = [line[8:] for line in lines if line.startswith("- FAIL: ")]
    warn_lines = [line[8:] for line in lines if line.startswith("- WARN: ")]
    status: GateStatus = "PASS" if not fail_lines else "FAIL"
    details = [f"Profile: {profile['manufacturer']} / {profile['tier']}"]
    details.extend(f"FAIL: {line}" for line in fail_lines[:12])
    details.extend(f"WARN: {line}" for line in warn_lines[:12])
    return GateOutcome(
        name="Manufacturing",
        status=status,
        summary="DFM checks passed."
        if status == "PASS"
        else f"DFM reported {len(fail_lines)} failing checks.",
        details=details,
    )


def _evaluate_project_gate(
    *,
    manufacturer: str | None = None,
    tier: str | None = None,
) -> list[GateOutcome]:
    return [
        _evaluate_schematic_gate(),
        _evaluate_schematic_connectivity_gate(),
        _evaluate_pre_sync_gate(),
        _evaluate_pcb_gate(),
        _evaluate_pcb_placement_gate(),
        _evaluate_pcb_transfer_gate(),
        _evaluate_manufacturing_gate(manufacturer=manufacturer, tier=tier),
        _footprint_parity_outcome(),
    ]


def _render_project_gate_report(
    outcomes: list[GateOutcome],
    *,
    summary: str | None = None,
) -> str:
    status = _combined_status(outcomes)
    lines = [
        f"Project quality gate: {status}",
        summary
        or (
            "- This project is ready for the next stage."
            if status == "PASS"
            else "- Blocking issues remain. Do not treat this design as production-ready yet."
        ),
    ]
    if _design_intent_warning():
        lines.append("WARN: Design intent not set - placement scoring will use defaults.")
    lines.extend(_format_gate(outcome) for outcome in outcomes)
    return "\n\n".join(lines)


def _design_intent_warning() -> bool:
    try:
        from .design_intent_state import resolve_design_intent

        return resolve_design_intent().source == "none"
    except Exception:
        return False


def _project_gate_report_payload(
    outcomes: list[GateOutcome],
    *,
    summary: str | None = None,
) -> ProjectGateReportPayload:
    text = _render_project_gate_report(outcomes, summary=summary)
    status = _combined_status(outcomes)
    headline = summary or (
        "This project is ready for the next stage."
        if status == "PASS"
        else "Blocking issues remain. Do not treat this design as production-ready yet."
    )
    return ProjectGateReportPayload(
        text=text,
        status=status,
        summary=headline.lstrip("- ").strip(),
        outcomes=[_gate_outcome_payload(outcome) for outcome in outcomes],
    )


def _placement_gate_report_payload() -> PlacementGateReportPayload:
    analysis, blocked = _placement_analysis()
    if blocked is not None:
        return PlacementGateReportPayload(
            text=_format_gate(blocked),
            status=blocked.status,
            summary=blocked.summary,
            hard_failures=blocked.details,
        )
    if analysis is None:
        raise RuntimeError("Placement analysis unexpectedly returned no result.")
    outcome = _evaluate_pcb_placement_gate()
    return PlacementGateReportPayload(
        text=_format_gate(outcome),
        status=outcome.status,
        summary=outcome.summary,
        score=analysis.score,
        footprint_count=analysis.footprint_count,
        checked_connectors=analysis.checked_connectors,
        checked_decoupling_pairs=analysis.checked_decoupling_pairs,
        checked_keepouts=analysis.checked_keepouts,
        checked_power_tree_refs=analysis.checked_power_tree_refs,
        checked_analog_refs=analysis.checked_analog_refs,
        checked_digital_refs=analysis.checked_digital_refs,
        checked_sensor_cluster_refs=analysis.checked_sensor_cluster_refs,
        hard_failures=analysis.hard_failures,
        warnings=analysis.warnings,
    )


def render_gate_by_name(
    gate_name: str,
    *,
    manufacturer: str | None = None,
    tier: str | None = None,
) -> str:
    """Render a single named gate or the full project gate as text."""
    normalized = gate_name.strip().lower().replace("-", "_")
    if normalized in {"project", "project_quality", "project_quality_gate"}:
        return _render_project_gate_report(
            _evaluate_project_gate(manufacturer=manufacturer, tier=tier)
        )
    if normalized in {"schematic", "schematic_quality", "schematic_quality_gate"}:
        return _format_gate(_evaluate_schematic_gate())
    if normalized in {
        "schematic_connectivity",
        "schematic_connectivity_gate",
        "connectivity",
    }:
        return _format_gate(_evaluate_schematic_connectivity_gate())
    if normalized in {"pcb", "pcb_quality", "pcb_quality_gate"}:
        return _format_gate(_evaluate_pcb_gate())
    if normalized in {"placement", "pcb_placement", "pcb_placement_quality_gate"}:
        return _format_gate(_evaluate_pcb_placement_gate())
    if normalized in {"transfer", "pcb_transfer", "pcb_transfer_quality_gate"}:
        return _format_gate(_evaluate_pcb_transfer_gate())
    if normalized in {"manufacturing", "manufacturing_quality_gate"}:
        return _format_gate(_evaluate_manufacturing_gate(manufacturer=manufacturer, tier=tier))
    if normalized in {"footprint_parity", "parity"}:
        return _format_gate(_footprint_parity_outcome())
    raise ValueError(
        "Unknown gate name. Use one of: project, schematic, schematic_connectivity, "
        "pcb, placement, transfer, manufacturing, footprint_parity."
    )


def register(mcp: FastMCP) -> None:
    """Register validation tools."""

    drc_rules.register(mcp)

    @mcp.tool()
    @headless_compatible
    def run_drc(
        save_report: bool = False,
        group: bool = False,
        references: list[str] | None = None,
        types: list[str] | None = None,
    ) -> str:
        """Run PCB design rule checks.

        Args:
            save_report: Also say where the JSON report was written.
            group: List the results grouped by severity and type, each with the items
                it concerns, and list the unrouted connections. Without it only a flat
                list of descriptions is returned.
            references: Limit the grouped results to violations and unrouted
                connections that involve these reference designators, e.g. the parts
                of one block. Implies ``group``.
            types: Show only these violation types, every one of them, e.g.
                ["courtyards_overlap", "shorting_items"]; add "unrouted" to list the
                unrouted connections too. Implies ``group``.
        """
        path, report, error = _run_drc_report("drc_report.json")
        if report is None:
            return f"DRC failed: {error or 'unknown error'}"

        violations = _entries(report, "violations")
        unconnected = _entries(report, "unconnected_items")
        courtyard = _entries(report, "items_not_passing_courtyard")
        lines = [
            "DRC summary:",
            f"- Violations: {len(violations)}",
            f"- Unconnected items: {len(unconnected)}",
            f"- Courtyard issues: {len(courtyard)}",
        ]
        if group or references or types:
            wanted = {ref.strip() for ref in references or [] if ref.strip()}
            if wanted:
                violations = [entry for entry in violations if _mentions(entry, wanted)]
                unconnected = [entry for entry in unconnected if _mentions(entry, wanted)]
                lines.append(
                    f"Limited to {', '.join(sorted(wanted))}: {len(violations)} violation(s), "
                    f"{len(unconnected)} unrouted connection(s)."
                )
            only = {name.strip() for name in types or [] if name.strip()}
            if only:
                violations = [entry for entry in violations if str(entry.get("type")) in only]
                if "unrouted" not in only:
                    unconnected = []
            lines.append(
                _format_grouped(
                    "Violations",
                    [("", entry) for entry in violations],
                    max_per_type=10_000 if only else 6,
                )
            )
            if unconnected:
                lines.append(f"Unrouted connections ({len(unconnected)}):")
                for entry in unconnected[:40]:
                    lines.append("    " + " <-> ".join(_item_texts(entry)))
                if len(unconnected) > 40:
                    lines.append(f"    ... and {len(unconnected) - 40} more")
        elif violations:
            lines.append(_format_violations("Violations", violations))
        if save_report:
            lines.append(f"Saved report: {path}")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def run_erc(save_report: bool = False, group: bool = False) -> str:
        """Run schematic electrical rule checks.

        Args:
            save_report: Also say where the JSON report was written.
            group: List the results grouped by severity and type, each with its sheet
                and the items it concerns. Without it only a flat list of descriptions
                is returned.
        """
        path, report, error = _run_erc_report("erc_report.json")
        if report is None:
            return f"ERC failed: {error or 'unknown error'}"

        violations = _erc_violations(report)
        lines = ["ERC summary:", f"- Violations: {len(violations)}"]
        if group:
            located: list[tuple[str, dict[str, object]]] = [
                ("", entry) for entry in _entries(report, "violations")
            ]
            for sheet in cast(list[dict[str, object]], report.get("sheets", [])):
                where = str(sheet.get("path", ""))
                located.extend(
                    (where, entry)
                    for entry in cast(list[dict[str, object]], sheet.get("violations", []))
                )
            lines.append(_format_grouped("Violations", located))
        elif violations:
            lines.append(_format_violations("Violations", violations))
        if save_report:
            lines.append(f"Saved report: {path}")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def validate_design() -> str:
        """Run DRC and ERC and summarize readiness."""
        _, drc_report, drc_error = _run_drc_report("validate_drc.json")
        _, erc_report, erc_error = _run_erc_report("validate_erc.json")

        lines = ["Design validation summary:"]
        if drc_report is not None:
            lines.append(
                f"- DRC: {len(_entries(drc_report, 'violations'))} violations, "
                f"{len(_entries(drc_report, 'unconnected_items'))} unconnected items"
            )
        else:
            lines.append(f"- DRC: unavailable ({drc_error})")

        if erc_report is not None:
            lines.append(f"- ERC: {len(_erc_violations(erc_report))} violations")
        else:
            lines.append(f"- ERC: unavailable ({erc_error})")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def schematic_quality_gate() -> str:
        """Evaluate whether the schematic is clean enough to proceed."""
        return _format_gate(_evaluate_schematic_gate())

    @mcp.tool()
    @headless_compatible
    def pcb_quality_gate() -> str:
        """Evaluate whether the PCB is physically clean enough to proceed."""
        return _format_gate(_evaluate_pcb_gate())

    @mcp.tool()
    @headless_compatible
    def schematic_connectivity_gate() -> str:
        """Evaluate whether schematic structure and hierarchy look electrically meaningful."""
        return _format_gate(_evaluate_schematic_connectivity_gate())

    @mcp.tool()
    @headless_compatible
    def pcb_placement_quality_gate() -> str:
        """Evaluate whether footprint placement is overlap-free and inside the board frame."""
        return _format_gate(_evaluate_pcb_placement_gate())

    @mcp.tool()
    @headless_compatible
    def pcb_placement_quality_report() -> PlacementGateReportPayload:
        """Return a structured placement-quality report for capable MCP clients."""
        return _placement_gate_report_payload()

    @mcp.tool()
    @headless_compatible
    def pcb_transfer_quality_gate() -> str:
        """Evaluate whether named schematic pad nets transferred cleanly onto PCB pads."""
        return _format_gate(_evaluate_pcb_transfer_gate())

    @mcp.tool()
    @headless_compatible
    def pcb_score_placement() -> str:
        """Score PCB placement quality and explain both hard failures and softer warnings."""
        analysis, blocked = _placement_analysis()
        if blocked is not None:
            return "\n".join(
                [
                    "Placement score: BLOCKED",
                    f"- {blocked.summary}",
                    *[f"- {detail}" for detail in blocked.details],
                ]
            )
        if analysis is None:
            raise RuntimeError("Placement analysis unexpectedly returned no result.")
        return _format_placement_score(analysis)

    @mcp.tool()
    @headless_compatible
    def manufacturing_quality_gate(
        manufacturer: str = "",
        tier: str = "",
    ) -> str:
        """Evaluate manufacturing readiness against the active or requested DFM profile."""
        outcome = _evaluate_manufacturing_gate(
            manufacturer=manufacturer or None,
            tier=tier or None,
        )
        return _format_gate(outcome)

    @mcp.tool()
    @headless_compatible
    def project_quality_gate(
        manufacturer: str = "",
        tier: str = "",
    ) -> str:
        """Run the full project quality gate across schematic, PCB, DFM, and parity checks."""
        outcomes = _evaluate_project_gate(
            manufacturer=manufacturer or None,
            tier=tier or None,
        )
        return _render_project_gate_report(outcomes)

    @mcp.tool()
    @headless_compatible
    def project_quality_gate_report(
        manufacturer: str = "",
        tier: str = "",
    ) -> ProjectGateReportPayload:
        """Return the full project gate in structured form for capable MCP clients."""
        outcomes = _evaluate_project_gate(
            manufacturer=manufacturer or None,
            tier=tier or None,
        )
        return _project_gate_report_payload(outcomes)

    @mcp.tool()
    @headless_compatible
    def check_design_for_manufacture(jlcpcb: bool = True) -> str:
        """Run a lightweight DFM check using available DRC data."""
        from .dfm import _dfm_check_lines, _load_profile

        profile = _load_profile("JLCPCB" if jlcpcb else "PCBWay", "standard")
        heading = f"DFM check ({'JLCPCB' if jlcpcb else 'generic'} profile):"
        return "\n".join(_dfm_check_lines(profile, heading=heading))

    @mcp.tool()
    @headless_compatible
    def get_unconnected_nets() -> str:
        """Return only unconnected net issues from DRC."""
        _, report, error = _run_drc_report("unconnected.json")
        if report is None:
            return f"Unable to compute unconnected nets: {error or 'unknown error'}"

        entries = _entries(report, "unconnected_items")
        if not entries:
            return "No unconnected nets were reported."
        return _format_violations("Unconnected nets", entries)

    @mcp.tool()
    @headless_compatible
    def get_courtyard_violations() -> str:
        """Return only courtyard issues from DRC."""
        _, report, error = _run_drc_report("courtyard.json")
        if report is None:
            return f"Unable to compute courtyard issues: {error or 'unknown error'}"

        entries = _entries(report, "items_not_passing_courtyard")
        if not entries:
            return "No courtyard violations were reported."
        return _format_violations("Courtyard violations", entries)

    @mcp.tool()
    @headless_compatible
    def get_silk_to_pad_violations() -> str:
        """Return silkscreen overlap issues from DRC."""
        _, report, error = _run_drc_report("silk_to_pad.json")
        if report is None:
            return f"Unable to compute silk-to-pad issues: {error or 'unknown error'}"

        entries = [
            entry
            for entry in _entries(report, "violations")
            if "silk" in str(entry.get("description", "")).lower()
            and "pad" in str(entry.get("description", "")).lower()
        ]
        if not entries:
            return "No silk-to-pad violations were reported."
        return _format_violations("Silk-to-pad violations", entries)

    @mcp.tool()
    @headless_compatible
    def validate_footprints_vs_schematic() -> str:
        """Compare PCB footprint references against the schematic symbol references."""
        outcome = _footprint_parity_outcome()
        lines = [
            "Footprint versus schematic comparison:",
            f"- Status: {outcome.status}",
            f"- {outcome.summary}",
        ]
        lines.extend(f"- {detail}" for detail in outcome.details)
        return "\n".join(lines)
