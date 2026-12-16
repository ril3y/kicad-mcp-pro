"""Placement analysis behind the PCB placement gate and score."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import cast

from .export_support import _get_pcb_file
from .gates import GateOutcome


@dataclass(slots=True)
class PlacementAnalysis:
    """Detailed placement scoring used by both the gate and the score tool."""

    footprint_count: int
    board_width_mm: float
    board_height_mm: float
    board_area_mm2: float
    footprint_area_mm2: float
    density_pct: float
    score: int
    hard_failures: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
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


def _nearest_edge_distance(
    entry: dict[str, object],
    frame: tuple[float, float, float, float],
) -> float | None:
    if entry["x_mm"] is None or entry["y_mm"] is None:
        return None
    min_x, min_y, max_x, max_y = frame
    x_mm = float(cast(float, entry["x_mm"]))
    y_mm = float(cast(float, entry["y_mm"]))
    width_mm = float(cast(float, entry["width_mm"]))
    height_mm = float(cast(float, entry["height_mm"]))
    return min(
        x_mm - (width_mm / 2) - min_x,
        max_x - (x_mm + (width_mm / 2)),
        y_mm - (height_mm / 2) - min_y,
        max_y - (y_mm + (height_mm / 2)),
    )


def _entry_center(entry: dict[str, object]) -> tuple[float, float] | None:
    if entry["x_mm"] is None or entry["y_mm"] is None:
        return None
    return float(cast(float, entry["x_mm"])), float(cast(float, entry["y_mm"]))


def _bbox_gap_mm(left_entry: dict[str, object], right_entry: dict[str, object]) -> float | None:
    left_center = _entry_center(left_entry)
    right_center = _entry_center(right_entry)
    if left_center is None or right_center is None:
        return None
    left_x, left_y = left_center
    right_x, right_y = right_center
    left_w = float(cast(float, left_entry["width_mm"]))
    left_h = float(cast(float, left_entry["height_mm"]))
    right_w = float(cast(float, right_entry["width_mm"]))
    right_h = float(cast(float, right_entry["height_mm"]))
    gap_x = abs(left_x - right_x) - ((left_w + right_w) / 2.0)
    gap_y = abs(left_y - right_y) - ((left_h + right_h) / 2.0)
    return max(max(gap_x, 0.0), max(gap_y, 0.0))


def _group_spread_mm(
    refs: list[str],
    footprints: dict[str, dict[str, object]],
) -> tuple[float, list[str]]:
    present_refs = [
        reference
        for reference in refs
        if reference in footprints and _entry_center(footprints[reference]) is not None
    ]
    if len(present_refs) < 2:
        return 0.0, present_refs
    max_spread = 0.0
    for index, left_ref in enumerate(present_refs):
        left_center = _entry_center(footprints[left_ref])
        if left_center is None:
            continue
        for right_ref in present_refs[index + 1 :]:
            right_center = _entry_center(footprints[right_ref])
            if right_center is None:
                continue
            max_spread = max(
                max_spread,
                math.hypot(left_center[0] - right_center[0], left_center[1] - right_center[1]),
            )
    return max_spread, present_refs


def _manhattan_mst_length(points: list[tuple[float, float]]) -> float:
    """Approximate a ratsnest length using Manhattan-distance MST wiring."""
    if len(points) < 2:
        return 0.0

    visited = {0}
    total = 0.0
    while len(visited) < len(points):
        best_distance: float | None = None
        best_index: int | None = None
        for left_index in visited:
            left_point = points[left_index]
            for right_index, right_point in enumerate(points):
                if right_index in visited:
                    continue
                distance = abs(left_point[0] - right_point[0]) + abs(left_point[1] - right_point[1])
                if best_distance is None or distance < best_distance:
                    best_distance = distance
                    best_index = right_index
        if best_distance is None or best_index is None:
            break
        visited.add(best_index)
        total += best_distance
    return total


def _placement_analysis() -> tuple[PlacementAnalysis | None, GateOutcome | None]:
    from .board_file import (
        _board_frame_mm,
        _normalize_board_content,
        _parse_board_footprint_blocks,
        _placement_boxes_overlap,
    )
    from .design_intent_state import ProjectDesignIntent, resolve_design_intent

    try:
        content = _normalize_board_content(
            _get_pcb_file().read_text(encoding="utf-8", errors="ignore")
        )
    except OSError as exc:
        return None, GateOutcome(
            name="Placement",
            status="BLOCKED",
            summary=f"PCB file could not be read ({exc}).",
        )

    footprints = _parse_board_footprint_blocks(content)
    if not footprints:
        return None, GateOutcome(
            name="Placement",
            status="BLOCKED",
            summary="No PCB footprints were found to evaluate.",
        )

    try:
        intent = resolve_design_intent().resolved
    except ValueError:
        intent = ProjectDesignIntent()

    min_x, min_y, max_x, max_y = _board_frame_mm(content, footprints)
    frame = (min_x, min_y, max_x, max_y)
    board_width_mm = max_x - min_x
    board_height_mm = max_y - min_y
    board_area_mm2 = max(board_width_mm * board_height_mm, 1.0)

    missing_position = [
        reference
        for reference, entry in footprints.items()
        if entry["x_mm"] is None or entry["y_mm"] is None
    ]
    overlaps: list[str] = []
    outside: list[str] = []
    connector_edge_violations: list[str] = []
    decoupling_distance_violations: list[str] = []
    keepout_violations: list[str] = []
    power_tree_violations: list[str] = []
    sensor_cluster_violations: list[str] = []
    analog_digital_violations: list[str] = []
    warnings: list[str] = []

    items = sorted(footprints.items())
    footprint_area_mm2 = sum(
        float(entry["width_mm"]) * float(entry["height_mm"]) for entry in footprints.values()
    )
    density_pct = round((footprint_area_mm2 / board_area_mm2) * 100.0, 2)
    board_diagonal = math.hypot(board_width_mm, board_height_mm)

    for index, (left_ref, left_entry) in enumerate(items):
        if left_entry["x_mm"] is None or left_entry["y_mm"] is None:
            continue
        left_x = float(left_entry["x_mm"])
        left_y = float(left_entry["y_mm"])
        left_w = float(left_entry["width_mm"])
        left_h = float(left_entry["height_mm"])
        if (
            left_x - (left_w / 2) < min_x
            or left_x + (left_w / 2) > max_x
            or left_y - (left_h / 2) < min_y
            or left_y + (left_h / 2) > max_y
        ):
            outside.append(left_ref)
        for right_ref, right_entry in items[index + 1 :]:
            if right_entry["x_mm"] is None or right_entry["y_mm"] is None:
                continue
            if _placement_boxes_overlap(
                left_x,
                left_y,
                left_w,
                left_h,
                float(right_entry["x_mm"]),
                float(right_entry["y_mm"]),
                float(right_entry["width_mm"]),
                float(right_entry["height_mm"]),
                0.0,
            ):
                overlaps.append(f"{left_ref}/{right_ref}")

    checked_connectors = 0
    for reference in intent.connector_refs:
        entry = footprints.get(reference)
        if entry is None:
            connector_edge_violations.append(f"Connector intent ref '{reference}' is missing.")
            continue
        checked_connectors += 1
        distance = _nearest_edge_distance(entry, frame)
        if distance is None:
            connector_edge_violations.append(
                f"Connector '{reference}' has no resolved placement to evaluate."
            )
            continue
        if distance > 5.0:
            connector_edge_violations.append(
                f"Connector '{reference}' is {distance:.2f} mm from the nearest edge."
            )

    checked_decoupling_pairs = 0
    for pair in intent.decoupling_pairs:
        ic_entry = footprints.get(pair.ic_ref)
        if ic_entry is None:
            decoupling_distance_violations.append(
                f"Decoupling IC ref '{pair.ic_ref}' is missing on the board."
            )
            continue
        if ic_entry["x_mm"] is None or ic_entry["y_mm"] is None:
            decoupling_distance_violations.append(
                f"Decoupling IC ref '{pair.ic_ref}' has no resolved placement."
            )
            continue
        checked_decoupling_pairs += 1
        cap_distances: list[float] = []
        missing_caps: list[str] = []
        for cap_ref in pair.cap_refs:
            cap_entry = footprints.get(cap_ref)
            if cap_entry is None:
                missing_caps.append(cap_ref)
                continue
            if cap_entry["x_mm"] is None or cap_entry["y_mm"] is None:
                missing_caps.append(cap_ref)
                continue
            cap_distances.append(
                math.hypot(
                    float(ic_entry["x_mm"]) - float(cap_entry["x_mm"]),
                    float(ic_entry["y_mm"]) - float(cap_entry["y_mm"]),
                )
            )
        if missing_caps:
            decoupling_distance_violations.append(
                f"{pair.ic_ref}: missing or unresolved decoupling caps -> "
                + ", ".join(missing_caps[:12])
            )
        if cap_distances and min(cap_distances) > pair.max_distance_mm:
            decoupling_distance_violations.append(
                f"{pair.ic_ref}: nearest decoupling cap is {min(cap_distances):.2f} mm away "
                f"(limit {pair.max_distance_mm:.2f} mm)."
            )

    checked_keepouts = 0
    for region in intent.rf_keepout_regions:
        checked_keepouts += 1
        for reference, entry in footprints.items():
            if entry["x_mm"] is None or entry["y_mm"] is None:
                continue
            if _placement_boxes_overlap(
                float(entry["x_mm"]),
                float(entry["y_mm"]),
                float(entry["width_mm"]),
                float(entry["height_mm"]),
                region.x_mm,
                region.y_mm,
                region.w_mm,
                region.h_mm,
                0.0,
            ):
                keepout_violations.append(f"{reference} overlaps RF keepout '{region.name}'.")

    checked_power_tree_refs = 0
    present_power_tree: list[str] = []
    for reference in intent.power_tree_refs:
        entry = footprints.get(reference)
        if entry is None:
            power_tree_violations.append(f"Power-tree intent ref '{reference}' is missing.")
            continue
        if _entry_center(entry) is None:
            power_tree_violations.append(
                f"Power-tree intent ref '{reference}' has no resolved placement."
            )
            continue
        checked_power_tree_refs += 1
        present_power_tree.append(reference)
    for left_ref, right_ref in zip(present_power_tree, present_power_tree[1:], strict=False):
        left_center = _entry_center(footprints[left_ref])
        right_center = _entry_center(footprints[right_ref])
        if left_center is None or right_center is None:
            continue
        step_distance = math.hypot(
            left_center[0] - right_center[0],
            left_center[1] - right_center[1],
        )
        if step_distance > board_diagonal * 0.75:
            power_tree_violations.append(
                f"Power-tree step '{left_ref} -> {right_ref}' spans {step_distance:.2f} mm."
            )
        elif step_distance > board_diagonal * 0.5:
            warnings.append(
                f"Power-tree step '{left_ref} -> {right_ref}' spans {step_distance:.2f} mm."
            )

    checked_sensor_cluster_refs = 0
    missing_sensor_refs = [
        reference
        for reference in intent.sensor_cluster_refs
        if reference not in footprints or _entry_center(footprints[reference]) is None
    ]
    if missing_sensor_refs:
        sensor_cluster_violations.append(
            "Sensor-cluster refs missing or unresolved: " + ", ".join(missing_sensor_refs[:12])
        )
    sensor_cluster_spread, present_sensor_refs = _group_spread_mm(
        intent.sensor_cluster_refs,
        footprints,
    )
    checked_sensor_cluster_refs = len(present_sensor_refs)
    if checked_sensor_cluster_refs >= 2:
        if sensor_cluster_spread > board_diagonal * 0.6:
            sensor_cluster_violations.append(
                f"Sensor cluster spreads {sensor_cluster_spread:.2f} mm across the board."
            )
        elif sensor_cluster_spread > board_diagonal * 0.35:
            warnings.append(
                f"Sensor cluster spreads {sensor_cluster_spread:.2f} mm across the board."
            )

    analog_refs = [
        reference
        for reference in intent.analog_refs
        if reference in footprints and _entry_center(footprints[reference]) is not None
    ]
    digital_refs = [
        reference
        for reference in intent.digital_refs
        if reference in footprints and _entry_center(footprints[reference]) is not None
    ]
    checked_analog_refs = len(analog_refs)
    checked_digital_refs = len(digital_refs)
    nearest_mixed_gap: tuple[float, str, str] | None = None
    for analog_ref in analog_refs:
        analog_entry = footprints[analog_ref]
        for digital_ref in digital_refs:
            digital_entry = footprints[digital_ref]
            gap = _bbox_gap_mm(analog_entry, digital_entry)
            if gap is None:
                continue
            candidate = (gap, analog_ref, digital_ref)
            if nearest_mixed_gap is None or candidate[0] < nearest_mixed_gap[0]:
                nearest_mixed_gap = candidate
    if nearest_mixed_gap is not None:
        gap, analog_ref, digital_ref = nearest_mixed_gap
        if gap < 1.0:
            analog_digital_violations.append(
                "Analog ref "
                f"'{analog_ref}' is only {gap:.2f} mm away from digital ref "
                f"'{digital_ref}'."
            )
        elif gap < 3.0:
            warnings.append(
                "Analog ref "
                f"'{analog_ref}' is only {gap:.2f} mm away from digital ref "
                f"'{digital_ref}'."
            )

    if density_pct > 70.0:
        warnings.append(f"Footprint density is high ({density_pct:.2f}%).")
    elif density_pct < 5.0 and len(footprints) >= 6:
        warnings.append(f"Footprint density is sparse ({density_pct:.2f}%).")

    placed_x = [float(entry["x_mm"]) for entry in footprints.values() if entry["x_mm"] is not None]
    placed_y = [float(entry["y_mm"]) for entry in footprints.values() if entry["y_mm"] is not None]
    if len(placed_x) >= 2 and len(placed_y) >= 2:
        footprint_span_x = max(placed_x) - min(placed_x)
        footprint_span_y = max(placed_y) - min(placed_y)
        if len(footprints) >= 6 and (
            footprint_span_x > board_width_mm * 0.7 or footprint_span_y > board_height_mm * 0.7
        ):
            warnings.append("Placement spans most of the board; clustering looks weak.")

    critical_net_proxy_mm = 0.0
    for net_name in intent.critical_nets:
        refs = sorted(
            reference
            for reference, entry in footprints.items()
            if net_name in cast(list[str], entry.get("net_names", []))
            and entry["x_mm"] is not None
            and entry["y_mm"] is not None
        )
        if len(refs) < 2:
            continue
        points = [
            (
                float(cast(float, footprints[reference]["x_mm"])),
                float(cast(float, footprints[reference]["y_mm"])),
            )
            for reference in refs
        ]
        critical_net_proxy_mm += _manhattan_mst_length(points)
        max_spread = 0.0
        for index, left_ref in enumerate(refs):
            left_entry = footprints[left_ref]
            for right_ref in refs[index + 1 :]:
                right_entry = footprints[right_ref]
                max_spread = max(
                    max_spread,
                    math.hypot(
                        float(left_entry["x_mm"]) - float(right_entry["x_mm"]),
                        float(left_entry["y_mm"]) - float(right_entry["y_mm"]),
                    ),
                )
        if max_spread > board_diagonal * 0.6:
            warnings.append(
                f"Critical net '{net_name}' spans {max_spread:.2f} mm across the board."
            )

    critical_net_proxy_density = round(
        critical_net_proxy_mm / max(board_area_mm2 / 1000.0, 1.0),
        2,
    )
    if critical_net_proxy_density > 80.0:
        warnings.append(
            "Critical nets require a long Manhattan ratsnest relative to board area "
            f"({critical_net_proxy_density:.2f} mm per 1000 mm^2)."
        )

    thermal_hotspot_refs = [
        reference
        for reference in intent.thermal_hotspots
        if reference in footprints and _entry_center(footprints[reference]) is not None
    ]
    thermal_proximity_sum = 0.0
    for index, left_ref in enumerate(thermal_hotspot_refs):
        left_center = _entry_center(footprints[left_ref])
        if left_center is None:
            continue
        for right_ref in thermal_hotspot_refs[index + 1 :]:
            right_center = _entry_center(footprints[right_ref])
            if right_center is None:
                continue
            distance = max(
                math.hypot(left_center[0] - right_center[0], left_center[1] - right_center[1]),
                0.5,
            )
            thermal_proximity_sum += 1.0 / distance
    if thermal_hotspot_refs and thermal_proximity_sum > max(len(thermal_hotspot_refs) - 1, 1) * 0.2:
        warnings.append(
            f"Thermal hotspots are clustered tightly (proximity sum {thermal_proximity_sum:.3f})."
        )

    hard_failures: list[str] = []
    if missing_position:
        hard_failures.append("Missing positions: " + ", ".join(missing_position[:20]))
    if overlaps:
        hard_failures.append("Overlap refs: " + ", ".join(overlaps[:20]))
    if outside:
        hard_failures.append("Outside-board refs: " + ", ".join(outside[:20]))
    hard_failures.extend(connector_edge_violations)
    hard_failures.extend(decoupling_distance_violations)
    hard_failures.extend(keepout_violations)
    hard_failures.extend(power_tree_violations)
    hard_failures.extend(sensor_cluster_violations)
    hard_failures.extend(analog_digital_violations)

    score = 100
    score -= min(len(overlaps) * 20, 40)
    score -= min(len(outside) * 20, 40)
    score -= min(len(connector_edge_violations) * 15, 30)
    score -= min(len(decoupling_distance_violations) * 15, 30)
    score -= min(len(keepout_violations) * 15, 30)
    score -= min(len(power_tree_violations) * 15, 30)
    score -= min(len(sensor_cluster_violations) * 15, 30)
    score -= min(len(analog_digital_violations) * 15, 30)
    score -= min(len(warnings) * 5, 20)
    score -= min(int(round(thermal_proximity_sum * 10.0)), 10)
    score -= min(int(critical_net_proxy_density // 20), 10)

    return (
        PlacementAnalysis(
            footprint_count=len(footprints),
            board_width_mm=board_width_mm,
            board_height_mm=board_height_mm,
            board_area_mm2=board_area_mm2,
            footprint_area_mm2=footprint_area_mm2,
            density_pct=density_pct,
            score=max(score, 0),
            hard_failures=hard_failures,
            warnings=warnings,
            checked_connectors=checked_connectors,
            checked_decoupling_pairs=checked_decoupling_pairs,
            checked_keepouts=checked_keepouts,
            checked_power_tree_refs=checked_power_tree_refs,
            checked_analog_refs=checked_analog_refs,
            checked_digital_refs=checked_digital_refs,
            checked_sensor_cluster_refs=checked_sensor_cluster_refs,
            critical_net_proxy_mm=round(critical_net_proxy_mm, 2),
            critical_net_proxy_density=critical_net_proxy_density,
            checked_thermal_hotspot_refs=len(thermal_hotspot_refs),
            thermal_proximity_sum=round(thermal_proximity_sum, 4),
        ),
        None,
    )


def _format_placement_score(analysis: PlacementAnalysis) -> str:
    lines = [
        f"Placement score: {analysis.score}/100",
        f"- Footprints analysed: {analysis.footprint_count}",
        f"- Board frame: {analysis.board_width_mm:.2f} x {analysis.board_height_mm:.2f} mm",
        f"- Density: {analysis.density_pct:.2f}%",
        f"- Connector checks: {analysis.checked_connectors}",
        f"- Decoupling pair checks: {analysis.checked_decoupling_pairs}",
        f"- RF keepout checks: {analysis.checked_keepouts}",
        f"- Power-tree refs checked: {analysis.checked_power_tree_refs}",
        f"- Analog refs checked: {analysis.checked_analog_refs}",
        f"- Digital refs checked: {analysis.checked_digital_refs}",
        f"- Sensor-cluster refs checked: {analysis.checked_sensor_cluster_refs}",
        f"- Critical-net Manhattan proxy: {analysis.critical_net_proxy_mm:.2f} mm",
        f"- Critical-net proxy density: {analysis.critical_net_proxy_density:.2f} mm per 1000 mm^2",
        f"- Thermal hotspot refs checked: {analysis.checked_thermal_hotspot_refs}",
        f"- Thermal hotspot proximity: {analysis.thermal_proximity_sum:.4f}",
        f"- Hard failures: {len(analysis.hard_failures)}",
        f"- Warnings: {len(analysis.warnings)}",
    ]
    lines.extend(f"- FAIL: {item}" for item in analysis.hard_failures[:12])
    lines.extend(f"- WARN: {item}" for item in analysis.warnings[:12])
    return "\n".join(lines)
