"""The project design spec (design intent): load, save, infer, merge, validate, render.

Importing this module installs resolve_design_intent as the design-intent resolver.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import structlog

from ..config import get_config
from ..models.component_contracts import find_component_contract
from .design_intent_state import (
    ProjectDesignIntent,
    ProjectSpecResolution,
    ProjectSpecSource,
    set_design_intent_resolver,
)

logger = structlog.get_logger(__name__)


PROJECT_SPEC_DIRNAME = ".kicad-mcp"


PROJECT_SPEC_FILENAME = "project_spec.json"


LEGACY_DESIGN_INTENT_FILENAME = "design_intent.json"


DEFAULT_INFERRED_DECOUPLING_DISTANCE_MM = 6.0


_REPORTED_LEGACY_INTENT_PATHS: set[Path] = set()


def _project_spec_dir() -> Path:
    cfg = get_config()
    if cfg.project_dir is None:
        raise ValueError(
            "No project is configured. "
            "Call kicad_set_project() or kicad_create_new_project() first."
        )
    return cfg.project_dir / PROJECT_SPEC_DIRNAME


def _project_spec_path() -> Path:
    return _project_spec_dir() / PROJECT_SPEC_FILENAME


def _legacy_design_intent_path() -> Path:
    cfg = get_config()
    if cfg.project_dir is None:
        raise ValueError(
            "No project is configured. "
            "Call kicad_set_project() or kicad_create_new_project() first."
        )
    output_dir = cfg.output_dir or (cfg.project_dir / "output")
    return output_dir / LEGACY_DESIGN_INTENT_FILENAME


def _normalized_unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        cleaned = item.strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        ordered.append(cleaned)
    return ordered


def _normalize_design_intent(intent: ProjectDesignIntent) -> ProjectDesignIntent:
    return ProjectDesignIntent.model_validate(
        {
            # v1 fields
            "connector_refs": _normalized_unique(intent.connector_refs),
            "decoupling_pairs": [
                {
                    "ic_ref": pair.ic_ref.strip(),
                    "cap_refs": _normalized_unique(pair.cap_refs),
                    "max_distance_mm": pair.max_distance_mm,
                }
                for pair in intent.decoupling_pairs
            ],
            "critical_nets": _normalized_unique(intent.critical_nets),
            "power_tree_refs": _normalized_unique(intent.power_tree_refs),
            "analog_refs": _normalized_unique(intent.analog_refs),
            "digital_refs": _normalized_unique(intent.digital_refs),
            "sensor_cluster_refs": _normalized_unique(intent.sensor_cluster_refs),
            "rf_keepout_regions": [region.model_dump() for region in intent.rf_keepout_regions],
            "manufacturer": intent.manufacturer.strip(),
            "manufacturer_tier": intent.manufacturer_tier.strip(),
            "functional_spacing_mm": intent.functional_spacing_mm,
            "thermal_hotspots": _normalized_unique(intent.thermal_hotspots),
            "critical_frequencies_mhz": intent.critical_frequencies_mhz,
            # v2 fields — pass through as-is (already validated by Pydantic)
            "power_rails": [rail.model_dump() for rail in intent.power_rails],
            "interfaces": [iface.model_dump() for iface in intent.interfaces],
            "mechanical": intent.mechanical.model_dump(),
            "compliance": [c.model_dump() for c in intent.compliance],
            "cost": intent.cost.model_dump(),
            "thermal": intent.thermal.model_dump(),
        }
    )


def _load_design_intent_from_path(path: Path) -> ProjectDesignIntent:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("design_intent_load_failed", path=str(path), error=str(exc))
        return ProjectDesignIntent()
    return _normalize_design_intent(ProjectDesignIntent.model_validate(payload))


def _load_saved_design_intent() -> tuple[
    ProjectDesignIntent,
    Path | None,
    ProjectSpecSource,
    list[str],
]:
    notes: list[str] = []
    path = _project_spec_path()
    if path.exists():
        return _load_design_intent_from_path(path), path, "project_spec", notes

    legacy_path = _legacy_design_intent_path()
    if legacy_path.exists():
        if legacy_path not in _REPORTED_LEGACY_INTENT_PATHS:
            _REPORTED_LEGACY_INTENT_PATHS.add(legacy_path)
            logger.info("legacy_design_intent_loaded", path=str(legacy_path))
        notes.append(
            "Loaded legacy output/design_intent.json. "
            "Run project_set_design_intent() to migrate it into .kicad-mcp/project_spec.json."
        )
        return (
            _load_design_intent_from_path(legacy_path),
            legacy_path,
            "legacy_design_intent",
            notes,
        )

    return ProjectDesignIntent(), None, "none", notes


def load_design_intent() -> ProjectDesignIntent:
    """Load the explicitly saved project design intent/spec, if any."""
    intent, _, _, _ = _load_saved_design_intent()
    return intent


def _persist_project_spec(intent: ProjectDesignIntent) -> Path:
    """Persist the normalized project spec to the canonical project_spec.json path."""
    path = _project_spec_path()
    normalized = _normalize_design_intent(intent)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(normalized.model_dump(), indent=2), encoding="utf-8")
    return path


def save_design_intent(intent: ProjectDesignIntent) -> Path:
    """Persist the normalized project design spec inside the project root."""
    return _persist_project_spec(intent)


def _render_design_intent(intent: ProjectDesignIntent) -> str:
    lines = ["Project design spec:"]
    lines.append(
        "- Connector refs: "
        + (", ".join(intent.connector_refs) if intent.connector_refs else "(none)")
    )
    lines.append(
        "- Critical nets: "
        + (", ".join(intent.critical_nets) if intent.critical_nets else "(none)")
    )
    lines.append(
        "- Power-tree refs: "
        + (", ".join(intent.power_tree_refs) if intent.power_tree_refs else "(none)")
    )
    lines.append(
        "- Analog refs: " + (", ".join(intent.analog_refs) if intent.analog_refs else "(none)")
    )
    lines.append(
        "- Digital refs: " + (", ".join(intent.digital_refs) if intent.digital_refs else "(none)")
    )
    lines.append(
        "- Sensor cluster refs: "
        + (", ".join(intent.sensor_cluster_refs) if intent.sensor_cluster_refs else "(none)")
    )
    lines.append(
        "- Manufacturer: "
        + (
            f"{intent.manufacturer} / {intent.manufacturer_tier}"
            if intent.manufacturer or intent.manufacturer_tier
            else "(none)"
        )
    )
    lines.append(f"- Functional spacing: {intent.functional_spacing_mm:.2f} mm")
    lines.append(
        "- Thermal hotspots: "
        + (", ".join(intent.thermal_hotspots) if intent.thermal_hotspots else "(none)")
    )
    lines.append(
        "- Critical frequencies: "
        + (
            ", ".join(f"{frequency:.2f} MHz" for frequency in intent.critical_frequencies_mhz)
            if intent.critical_frequencies_mhz
            else "(none)"
        )
    )
    lines.append(f"- Decoupling pairs: {len(intent.decoupling_pairs)}")
    for pair in intent.decoupling_pairs[:10]:
        lines.append(
            f"  {pair.ic_ref} <- {', '.join(pair.cap_refs)} (max {pair.max_distance_mm:.2f} mm)"
        )
    lines.append(f"- RF keepout regions: {len(intent.rf_keepout_regions)}")
    for region in intent.rf_keepout_regions[:10]:
        lines.append(
            f"  {region.name}: center=({region.x_mm:.2f}, {region.y_mm:.2f}) "
            f"size=({region.w_mm:.2f} x {region.h_mm:.2f}) mm"
        )

    # v2 fields
    if intent.power_rails:
        lines.append(f"- Power rails: {len(intent.power_rails)}")
        for rail in intent.power_rails[:12]:
            lines.append(
                f"  {rail.name}: {rail.voltage_v}V / {rail.current_max_a}A"
                + (f" via {rail.source_ref}" if rail.source_ref else "")
            )
    if intent.interfaces:
        lines.append(f"- Interfaces: {len(intent.interfaces)}")
        for iface in intent.interfaces[:10]:
            impedance = (
                f"  {iface.impedance_target_ohm}ohm" + (" diff" if iface.differential else "")
                if iface.impedance_target_ohm is not None
                else ""
            )
            lines.append(f"  {iface.kind}{impedance}")
    if intent.compliance:
        lines.append("- Compliance: " + ", ".join(c.kind for c in intent.compliance))
    if intent.cost.unit_cost_usd_max is not None:
        lines.append(f"- Cost target: <${intent.cost.unit_cost_usd_max:.2f}/unit")
    if intent.mechanical.max_height_mm is not None:
        lines.append(f"- Max height: {intent.mechanical.max_height_mm:.1f} mm")
    lines.append(
        f"- Thermal: {intent.thermal.ambient_c}°C ambient, "
        f"max {intent.thermal.max_component_c}°C component"
    )
    return "\n".join(lines)


def _entry_center(entry: dict[str, Any]) -> tuple[float, float] | None:
    x_mm = entry.get("x_mm")
    y_mm = entry.get("y_mm")
    if x_mm is None or y_mm is None:
        return None
    return float(x_mm), float(y_mm)


def _distance_mm(left: dict[str, Any], right: dict[str, Any]) -> float:
    left_center = _entry_center(left)
    right_center = _entry_center(right)
    if left_center is None or right_center is None:
        return math.inf
    return math.hypot(left_center[0] - right_center[0], left_center[1] - right_center[1])


def _critical_nets_from_entries(entries: dict[str, dict[str, Any]]) -> list[str]:
    priority_tokens = ("USB", "CLK", "ETH", "PCIE", "HDMI", "RF", "ANT", "DDR")
    critical: set[str] = set()
    for entry in entries.values():
        for net_name in entry.get("net_names", []):
            candidate = str(net_name).strip()
            if candidate and any(token in candidate.upper() for token in priority_tokens):
                critical.add(candidate)
    return sorted(critical)


def _component_category(reference: str, entry: dict[str, Any]) -> str:
    footprint_name = str(entry.get("name", "")).strip()
    value_name = str(entry.get("value", "")).strip()
    contract = find_component_contract(footprint=footprint_name)
    if contract is not None:
        category = contract.category
        if category in {"mcu", "mcu_module"}:
            return "mcu"
        if category == "sensor":
            return "sensor"
        if category == "connector":
            return "connector"
        if category == "regulator":
            return "regulator"
        if category == "analog":
            return "analog"
        if category in {"memory", "interface"}:
            return "digital"

    upper_ref = reference.upper()
    upper_name = footprint_name.upper()
    upper_value = value_name.upper()
    if upper_ref.startswith("J") or "CONNECTOR" in upper_name or "USB" in upper_name:
        return "connector"
    if upper_ref.startswith("C") or "CAPACITOR" in upper_name:
        return "capacitor"
    if "SENSOR" in upper_name or "SENSOR" in upper_value:
        return "sensor"
    if any(token in upper_name for token in ("BME280", "ADXL", "MPU6050", "LIS3DH")):
        return "sensor"
    if any(token in upper_name for token in ("ESP32", "RP2040", "STM32", "NRF")):
        return "mcu"
    if "MCU" in upper_value:
        return "mcu"
    if "REGULATOR" in upper_name or "BUCK" in upper_value or "LDO" in upper_value:
        return "regulator"
    if upper_ref.startswith("U") and any(
        token in upper_name
        for token in ("QFP", "QFN", "BGA", "SOIC", "DFN", "LGA", "MODULE", "DIP")
    ):
        return "ic"
    return ""


def _infer_design_intent_from_board() -> tuple[ProjectDesignIntent, list[str]]:
    from .board_file import _normalize_board_content, _parse_board_footprint_blocks

    cfg = get_config()
    if cfg.pcb_file is None or not cfg.pcb_file.exists():
        return ProjectDesignIntent(), ["No PCB file was available for design-spec inference."]

    try:
        content = _normalize_board_content(
            cfg.pcb_file.read_text(encoding="utf-8", errors="ignore")
        )
    except OSError as exc:
        return ProjectDesignIntent(), [f"PCB file could not be read for inference ({exc})."]

    footprints = _parse_board_footprint_blocks(content)
    if not footprints:
        return (
            ProjectDesignIntent(),
            ["No PCB footprints were available for design-spec inference."],
        )

    categories = {
        reference: _component_category(reference, entry) for reference, entry in footprints.items()
    }
    connector_refs = sorted(
        reference for reference, category in categories.items() if category == "connector"
    )
    sensor_cluster_refs = sorted(
        reference for reference, category in categories.items() if category == "sensor"
    )
    analog_refs = sorted(
        reference for reference, category in categories.items() if category == "analog"
    )
    digital_refs = sorted(
        reference for reference, category in categories.items() if category in {"digital", "mcu"}
    )
    power_tree_refs = sorted(
        (
            reference
            for reference, category in categories.items()
            if category in {"connector", "regulator", "mcu"}
        ),
        key=lambda reference: (
            float(footprints[reference].get("x_mm", 0.0) or 0.0),
            reference,
        ),
    )

    capacitor_refs = [
        reference for reference, category in categories.items() if category == "capacitor"
    ]
    ic_candidates = [
        reference
        for reference, category in categories.items()
        if category in {"analog", "digital", "ic", "mcu", "regulator", "sensor"}
        or reference.upper().startswith("U")
    ]
    decoupling_pairs: list[dict[str, Any]] = []
    for reference in sorted(ic_candidates):
        if not capacitor_refs:
            continue
        nearest_caps = sorted(
            capacitor_refs,
            key=lambda capacitor_ref: _distance_mm(
                footprints[reference], footprints[capacitor_ref]
            ),
        )[:1]
        if nearest_caps:
            decoupling_pairs.append(
                {
                    "ic_ref": reference,
                    "cap_refs": nearest_caps,
                    "max_distance_mm": DEFAULT_INFERRED_DECOUPLING_DISTANCE_MM,
                }
            )

    notes = [
        f"Inferred {len(connector_refs)} connector refs from PCB footprints.",
        f"Inferred {len(decoupling_pairs)} decoupling pair candidates from PCB placement.",
        f"Inferred {len(sensor_cluster_refs)} sensor refs from PCB footprints.",
        f"Inferred {len(power_tree_refs)} power-tree refs from PCB placement order.",
    ]
    return (
        _normalize_design_intent(
            ProjectDesignIntent(
                connector_refs=connector_refs,
                decoupling_pairs=decoupling_pairs,
                critical_nets=_critical_nets_from_entries(footprints),
                power_tree_refs=power_tree_refs,
                analog_refs=analog_refs,
                digital_refs=digital_refs,
                sensor_cluster_refs=sensor_cluster_refs,
            )
        ),
        notes,
    )


def _merge_design_intent(
    explicit: ProjectDesignIntent,
    inferred: ProjectDesignIntent,
) -> ProjectDesignIntent:
    return _normalize_design_intent(
        ProjectDesignIntent(
            # v1 — explicit wins, fall back to inferred
            connector_refs=explicit.connector_refs or inferred.connector_refs,
            decoupling_pairs=explicit.decoupling_pairs or inferred.decoupling_pairs,
            critical_nets=explicit.critical_nets or inferred.critical_nets,
            power_tree_refs=explicit.power_tree_refs or inferred.power_tree_refs,
            analog_refs=explicit.analog_refs or inferred.analog_refs,
            digital_refs=explicit.digital_refs or inferred.digital_refs,
            sensor_cluster_refs=explicit.sensor_cluster_refs or inferred.sensor_cluster_refs,
            rf_keepout_regions=explicit.rf_keepout_regions or inferred.rf_keepout_regions,
            manufacturer=explicit.manufacturer or inferred.manufacturer,
            manufacturer_tier=explicit.manufacturer_tier or inferred.manufacturer_tier,
            functional_spacing_mm=explicit.functional_spacing_mm,
            thermal_hotspots=explicit.thermal_hotspots,
            critical_frequencies_mhz=explicit.critical_frequencies_mhz,
            # v2 — explicit only (inference does not produce these)
            power_rails=explicit.power_rails,
            interfaces=explicit.interfaces,
            mechanical=explicit.mechanical,
            compliance=explicit.compliance,
            cost=explicit.cost,
            thermal=explicit.thermal,
        )
    )


def resolve_design_intent() -> ProjectSpecResolution:
    """Resolve the saved and inferred design spec into a single view."""
    explicit, path, source, notes = _load_saved_design_intent()
    inferred, inference_notes = _infer_design_intent_from_board()
    resolved = _merge_design_intent(explicit, inferred)
    return ProjectSpecResolution(
        source=source,
        path=str(path) if path is not None else "",
        explicit=explicit,
        inferred=inferred,
        resolved=resolved,
        notes=[*notes, *inference_notes],
    )


set_design_intent_resolver(resolve_design_intent)


def validate_design_intent(intent: ProjectDesignIntent | None = None) -> list[str]:
    """Validate explicit or resolved design-spec references against the active board."""
    from .board_file import _normalize_board_content, _parse_board_footprint_blocks

    cfg = get_config()
    if cfg.pcb_file is None or not cfg.pcb_file.exists():
        return []

    try:
        board_text = _normalize_board_content(
            cfg.pcb_file.read_text(encoding="utf-8", errors="ignore")
        )
    except OSError as exc:
        return [f"PCB file could not be read while validating the design spec ({exc})."]

    references = set(_parse_board_footprint_blocks(board_text))
    candidate = intent or resolve_design_intent().resolved
    issues: list[str] = []
    for reference in candidate.connector_refs:
        if reference not in references:
            issues.append(f"Connector ref '{reference}' is not present on the PCB.")
    for reference in candidate.power_tree_refs:
        if reference not in references:
            issues.append(f"Power-tree ref '{reference}' is not present on the PCB.")
    for reference in candidate.analog_refs:
        if reference not in references:
            issues.append(f"Analog ref '{reference}' is not present on the PCB.")
    for reference in candidate.digital_refs:
        if reference not in references:
            issues.append(f"Digital ref '{reference}' is not present on the PCB.")
    for reference in candidate.sensor_cluster_refs:
        if reference not in references:
            issues.append(f"Sensor-cluster ref '{reference}' is not present on the PCB.")
    for pair in candidate.decoupling_pairs:
        if pair.ic_ref not in references:
            issues.append(f"Decoupling IC ref '{pair.ic_ref}' is not present on the PCB.")
        for reference in pair.cap_refs:
            if reference not in references:
                issues.append(f"Decoupling capacitor ref '{reference}' is not present on the PCB.")
    return issues


def _render_project_spec_resolution(resolution: ProjectSpecResolution) -> str:
    source_label = {
        "project_spec": ".kicad-mcp/project_spec.json",
        "legacy_design_intent": "legacy output/design_intent.json",
        "none": "(none)",
    }[resolution.source]
    lines = ["Project design spec resolution:"]
    lines.append(f"- Explicit source: {source_label}")
    lines.append(f"- Explicit path: {resolution.path or '(none)'}")
    if resolution.source == "none":
        lines.append(
            "- Warning: No design intent set. Call project_set_design_intent() "
            "to unlock full scoring."
        )
    lines.append(
        f"- Inferred connectors / decoupling / sensors: "
        f"{len(resolution.inferred.connector_refs)} / "
        f"{len(resolution.inferred.decoupling_pairs)} / "
        f"{len(resolution.inferred.sensor_cluster_refs)}"
    )
    for note in resolution.notes[:8]:
        lines.append(f"- Note: {note}")
    lines.append("")
    lines.append(_render_design_intent(resolution.resolved))
    return "\n".join(lines)
