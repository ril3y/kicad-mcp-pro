"""Project setup and discovery tools."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import structlog
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from .. import __version__
from ..config import get_config
from ..connection import KiCadConnectionError, get_kicad, reset_connection
from ..discovery import find_kicad_version, find_recent_projects, scan_project_dir
from ..models.intent import (
    ComplianceTarget,
    CostTarget,
    InterfaceSpec,
    MechanicalConstraint,
    PowerRailSpec,
    ThermalEnvelope,
)
from ..path_safety import assert_within
from ..prompts.workflows import render_professional_circuit_design_prompt
from ..utils.cache import clear_ttl_cache, ttl_cache
from . import project_workflow
from .design_intent_state import (
    DecouplingPairIntent,
    ProjectDesignIntent,
    ProjectDesignSpec,
    ProjectSpecResolution,
    ProjectSpecSource,
    RFKeepoutIntent,
)
from .metadata import headless_compatible
from .project_spec import (
    _infer_design_intent_from_board,
    _normalize_design_intent,
    _render_design_intent,
    resolve_design_intent,
    save_design_intent,
    validate_design_intent,
)
from .project_spec import (
    _render_project_spec_resolution as _render_project_spec_resolution,
)
from .project_spec import (
    load_design_intent as load_design_intent,
)
from .project_workflow import (  # re-exports: these lived in tools.project before
    AutoFixAction as AutoFixAction,
)
from .project_workflow import AutoFixLoopPayload as AutoFixLoopPayload
from .project_workflow import DesignReportPayload as DesignReportPayload
from .project_workflow import ProjectNextActionPayload as ProjectNextActionPayload
from .project_workflow import _next_action_payload as _next_action_payload  # re-export
from .router import TOOL_CATEGORIES, available_profiles

logger = structlog.get_logger(__name__)
__all__ = [
    "DecouplingPairIntent",
    "ProjectDesignIntent",
    "ProjectDesignSpec",
    "ProjectSpecResolution",
    "ProjectSpecSource",
    "RFKeepoutIntent",
    "resolve_design_intent",
]


class ScanDirectoryInput(BaseModel):
    """Directory scan parameters."""

    path: str = Field(min_length=1, max_length=1000)


class CreateProjectInput(BaseModel):
    """New project creation parameters."""

    path: str = Field(min_length=1, max_length=1000)
    name: str = Field(min_length=1, max_length=120)


class ProjectSpecPayload(BaseModel):
    """Structured design-spec payload returned to capable MCP clients."""

    text: str
    source: ProjectSpecSource = "none"
    path: str = ""
    explicit: ProjectDesignSpec = Field(default_factory=ProjectDesignSpec)
    inferred: ProjectDesignSpec = Field(default_factory=ProjectDesignSpec)
    resolved: ProjectDesignSpec = Field(default_factory=ProjectDesignSpec)
    notes: list[str] = Field(default_factory=list)


class ProjectSpecValidationPayload(BaseModel):
    """Structured project-spec validation payload."""

    text: str
    valid: bool
    issues: list[str] = Field(default_factory=list)


def _render_project_info() -> str:
    cfg = get_config()
    cli_status = "found" if cfg.kicad_cli.exists() else "missing"
    return "\n".join(
        [
            "Current project configuration:",
            f"- Project directory: {cfg.project_dir or '(not set)'}",
            f"- Project file: {cfg.project_file or '(not set)'}",
            f"- Resolved project: {cfg.project_file or '(not set)'}",
            f"- PCB file: {cfg.pcb_file or '(not set)'}",
            f"- Schematic file: {cfg.sch_file or '(not set)'}",
            f"- Output directory: {cfg.output_dir or '(not set)'}",
            f"- KiCad CLI: {cfg.kicad_cli} ({cli_status})",
            f"- Server profile: {cfg.profile}",
            f"- Experimental tools: {cfg.enable_experimental_tools}",
        ]
    )


def _new_project_files(project_dir: Path, name: str) -> tuple[Path, Path, Path]:
    project_file = project_dir / f"{name}.kicad_pro"
    pcb_file = project_dir / f"{name}.kicad_pcb"
    sch_file = project_dir / f"{name}.kicad_sch"
    return project_file, pcb_file, sch_file


def register(mcp: FastMCP) -> None:
    """Register project management tools."""

    @mcp.tool()
    @headless_compatible
    def kicad_set_project(
        project_dir: str,
        pcb_file: str = "",
        sch_file: str = "",
        output_dir: str = "",
    ) -> str:
        """Set the active KiCad project directory and file paths."""
        cfg = get_config()
        project_path = Path(project_dir).expanduser().resolve()
        if not project_path.exists() or not project_path.is_dir():
            return "Project directory does not exist or is not a directory."

        scan = scan_project_dir(project_path)
        selected_pcb = Path(pcb_file).expanduser().resolve() if pcb_file else scan.get("pcb")
        selected_sch = Path(sch_file).expanduser().resolve() if sch_file else scan.get("schematic")
        selected_project = scan.get("project")
        if selected_project is not None and selected_pcb is None and selected_sch is None:
            return (
                "E_PROJECT_SCAN_INCOMPLETE: Found a .kicad_pro file but no matching "
                ".kicad_pcb or .kicad_sch file in the selected directory. "
                "Add at least one board or schematic file before activating this project."
            )
        selected_output = (
            Path(output_dir).expanduser().resolve() if output_dir else project_path / "output"
        )

        cfg.apply_project(
            project_path,
            project_file=selected_project,
            pcb_file=selected_pcb,
            sch_file=selected_sch,
            output_dir=selected_output,
        )
        clear_ttl_cache()
        reset_connection()
        return _render_project_info()

    @mcp.tool()
    @headless_compatible
    def kicad_get_project_info() -> str:
        """Show the currently configured KiCad project paths."""
        return _render_project_info()

    @mcp.tool()
    @headless_compatible
    def project_set_design_intent(
        connector_refs: list[str] | None = None,
        decoupling_pairs: list[dict[str, Any]] | None = None,
        critical_nets: list[str] | None = None,
        power_tree_refs: list[str] | None = None,
        analog_refs: list[str] | None = None,
        digital_refs: list[str] | None = None,
        sensor_cluster_refs: list[str] | None = None,
        rf_keepout_regions: list[dict[str, Any]] | None = None,
        manufacturer: str = "",
        manufacturer_tier: str = "",
        functional_spacing_mm: float | None = None,
        thermal_hotspots: list[str] | None = None,
        critical_frequencies_mhz: list[float] | None = None,
        # v2 parameters
        power_rails: list[dict[str, Any]] | None = None,
        interfaces: list[dict[str, Any]] | None = None,
        mechanical: dict[str, Any] | None = None,
        compliance: list[dict[str, Any]] | None = None,
        cost: dict[str, Any] | None = None,
        thermal: dict[str, Any] | None = None,
    ) -> str:
        """Call this FIRST to store design intent for placement, routing, and gates.

        v1 parameters (all boards): connector_refs, decoupling_pairs, critical_nets,
        power_tree_refs, analog_refs, digital_refs, sensor_cluster_refs, rf_keepout_regions,
        manufacturer, manufacturer_tier.

        v2 parameters (professional projects): power_rails (list of PowerRailSpec dicts),
        interfaces (list of InterfaceSpec dicts), mechanical (MechanicalConstraint dict),
        compliance (list of ComplianceTarget dicts), cost (CostTarget dict),
        thermal (ThermalEnvelope dict).
        """
        existing = load_design_intent()
        updated = ProjectDesignIntent(
            connector_refs=existing.connector_refs if connector_refs is None else connector_refs,
            decoupling_pairs=(
                existing.decoupling_pairs if decoupling_pairs is None else decoupling_pairs
            ),
            critical_nets=existing.critical_nets if critical_nets is None else critical_nets,
            power_tree_refs=(
                existing.power_tree_refs if power_tree_refs is None else power_tree_refs
            ),
            analog_refs=existing.analog_refs if analog_refs is None else analog_refs,
            digital_refs=existing.digital_refs if digital_refs is None else digital_refs,
            sensor_cluster_refs=(
                existing.sensor_cluster_refs if sensor_cluster_refs is None else sensor_cluster_refs
            ),
            rf_keepout_regions=(
                existing.rf_keepout_regions if rf_keepout_regions is None else rf_keepout_regions
            ),
            manufacturer=existing.manufacturer if not manufacturer else manufacturer,
            manufacturer_tier=(
                existing.manufacturer_tier if not manufacturer_tier else manufacturer_tier
            ),
            functional_spacing_mm=(
                existing.functional_spacing_mm
                if functional_spacing_mm is None
                else functional_spacing_mm
            ),
            thermal_hotspots=(
                existing.thermal_hotspots if thermal_hotspots is None else thermal_hotspots
            ),
            critical_frequencies_mhz=(
                existing.critical_frequencies_mhz
                if critical_frequencies_mhz is None
                else critical_frequencies_mhz
            ),
            # v2 fields
            power_rails=(
                existing.power_rails
                if power_rails is None
                else [PowerRailSpec.model_validate(r) for r in power_rails]
            ),
            interfaces=(
                existing.interfaces
                if interfaces is None
                else [InterfaceSpec.model_validate(i) for i in interfaces]
            ),
            mechanical=(
                existing.mechanical
                if mechanical is None
                else MechanicalConstraint.model_validate(mechanical)
            ),
            compliance=(
                existing.compliance
                if compliance is None
                else [ComplianceTarget.model_validate(c) for c in compliance]
            ),
            cost=(existing.cost if cost is None else CostTarget.model_validate(cost)),
            thermal=(
                existing.thermal if thermal is None else ThermalEnvelope.model_validate(thermal)
            ),
        )
        path = save_design_intent(updated)
        return (
            f"Stored project design spec at {path}.\n"
            f"{_render_design_intent(_normalize_design_intent(updated))}"
        )

    @mcp.tool()
    @headless_compatible
    @ttl_cache(ttl_seconds=2)
    def project_get_design_intent() -> str:
        """Show the persisted project design intent used by placement and release gates."""
        intent = load_design_intent()
        if intent == ProjectDesignIntent():
            return (
                "No explicit project design intent is stored yet.\n"
                "Use `project_get_design_spec()` to inspect the resolved "
                "explicit + inferred view.\n"
                f"{_render_design_intent(intent)}"
            )
        return _render_design_intent(intent)

    @mcp.tool()
    @headless_compatible
    def project_get_design_spec() -> ProjectSpecPayload:
        """Return the resolved project design spec with explicit and inferred fields."""
        resolution = resolve_design_intent()
        text = _render_project_spec_resolution(resolution)
        return ProjectSpecPayload(
            text=text,
            source=resolution.source,
            path=resolution.path,
            explicit=resolution.explicit,
            inferred=resolution.inferred,
            resolved=resolution.resolved,
            notes=resolution.notes,
        )

    @mcp.tool()
    @headless_compatible
    def project_infer_design_spec() -> ProjectSpecPayload:
        """Infer a design spec from the active PCB without writing it to disk."""
        inferred, notes = _infer_design_intent_from_board()
        resolution = ProjectSpecResolution(
            source="none",
            explicit=ProjectDesignIntent(),
            inferred=inferred,
            resolved=inferred,
            notes=notes,
        )
        return ProjectSpecPayload(
            text=_render_project_spec_resolution(resolution),
            source=resolution.source,
            path=resolution.path,
            explicit=resolution.explicit,
            inferred=resolution.inferred,
            resolved=resolution.resolved,
            notes=resolution.notes,
        )

    @mcp.tool()
    @headless_compatible
    def project_validate_design_spec() -> ProjectSpecValidationPayload:
        """Validate the resolved design spec against the active project PCB."""
        issues = validate_design_intent()
        lines = ["Project design spec validation:"]
        lines.append(f"- Valid: {'yes' if not issues else 'no'}")
        if issues:
            lines.extend(f"- {issue}" for issue in issues[:20])
        else:
            lines.append("- No reference mismatches were found.")
        return ProjectSpecValidationPayload(
            text="\n".join(lines),
            valid=not issues,
            issues=issues,
        )

    @mcp.tool()
    @headless_compatible
    def project_generate_design_prompt(
        circuit_description: str = "",
        target_fab: str = "",
    ) -> str:
        """Generate a professional workflow prompt tailored to the resolved project spec."""
        resolution = resolve_design_intent()
        intent = resolution.resolved
        mechanical = intent.mechanical
        board_size = (
            f"{mechanical.board_width_mm:g}x{mechanical.board_height_mm:g}"
            if mechanical.board_width_mm is not None and mechanical.board_height_mm is not None
            else "100x80"
        )
        fab = target_fab.strip()
        if not fab:
            manufacturer = (intent.manufacturer or "jlcpcb").strip().lower()
            tier = (intent.manufacturer_tier or "standard").strip().lower()
            fab = f"{manufacturer}_{tier}"
        notes = [
            "- Critical nets: "
            + (", ".join(intent.critical_nets) if intent.critical_nets else "(none)"),
            "- Power rails: "
            + (
                ", ".join(
                    f"{rail.name} {rail.voltage_v:g}V/{rail.current_max_a:g}A"
                    for rail in intent.power_rails
                )
                if intent.power_rails
                else "(none)"
            ),
            "- Interfaces: "
            + (
                ", ".join(
                    f"{iface.kind}"
                    + (
                        f" {iface.impedance_target_ohm:g}ohm"
                        if iface.impedance_target_ohm is not None
                        else ""
                    )
                    for iface in intent.interfaces
                )
                if intent.interfaces
                else "(none)"
            ),
            "- Thermal hotspots: "
            + (", ".join(intent.thermal_hotspots) if intent.thermal_hotspots else "(none)"),
        ]
        return render_professional_circuit_design_prompt(
            circuit_description=circuit_description or "KiCad project",
            board_size_mm=board_size,
            layer_count="2",
            target_fab=fab,
            design_notes="\n".join(notes),
        )

    project_workflow.register(mcp)

    @mcp.tool()
    @headless_compatible
    def kicad_list_recent_projects() -> str:
        """List recently opened KiCad projects from KiCad's config files."""
        projects = find_recent_projects()
        if not projects:
            return "No recent KiCad projects were found on this machine."

        lines = [f"Found {len(projects)} recent project(s):"]
        for index, project in enumerate(projects, start=1):
            lines.append(f"{index}. {project}")
        lines.append("")
        lines.append("Call `kicad_set_project()` with one of these paths to activate it.")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def kicad_scan_directory(path: str) -> str:
        """Scan a directory and report any KiCad project files it contains."""
        payload = ScanDirectoryInput(path=path)
        directory = Path(payload.path).expanduser().resolve()
        if not directory.exists() or not directory.is_dir():
            return "The supplied path is not a directory."

        scan = scan_project_dir(directory)
        lines = [f"Scan results for {directory}:"]
        lines.append(f"- Project file: {scan['project'] or '(none)'}")
        lines.append(f"- PCB file: {scan['pcb'] or '(none)'}")
        lines.append(f"- Schematic file: {scan['schematic'] or '(none)'}")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def kicad_create_new_project(path: str, name: str, confirm_overwrite: bool = False) -> str:
        """Create a new minimal KiCad project structure and activate it.

        The project is created in ``<path>/<name>/``: pass the parent folder as ``path``.
        """
        payload = CreateProjectInput(path=path, name=name)
        cfg = get_config()
        base_dir = Path(payload.path).expanduser().resolve()
        if cfg.workspace_root is not None:
            assert_within(cfg.workspace, base_dir)
        project_dir = base_dir / payload.name
        if project_dir.exists() and any(project_dir.iterdir()) and not confirm_overwrite:
            return (
                "Refusing to create a project over an existing non-empty directory.\n"
                f"- Directory: {project_dir}\n"
                "Choose a new name/path or rerun with confirm_overwrite=true."
            )
        project_dir.mkdir(parents=True, exist_ok=True)

        project_file, pcb_file, sch_file = _new_project_files(project_dir, payload.name)
        project_file.write_text(
            json.dumps(
                {
                    "board": {"design_settings": {}},
                    "meta": {"filename": project_file.name, "version": 1},
                    "schematic": {"legacy_lib_dir": "", "page_layout_descr_file": ""},
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        pcb_file.write_text(
            '(kicad_pcb (version 20250316) (generator "kicad-mcp-pro"))\n',
            encoding="utf-8",
        )
        # Have KiCad rewrite the stub as a complete empty board (layers, setup, stackup).
        # Tools and KiCad itself then edit a well-formed file instead of a one-line stub.
        cli = getattr(cfg, "kicad_cli", None)
        if cli is not None and Path(cli).exists():
            import subprocess  # noqa: S404 - runs the configured kicad-cli only

            subprocess.run(  # noqa: S603
                [str(cli), "pcb", "upgrade", "--force", str(pcb_file)],
                capture_output=True,
                timeout=120,
                check=False,
            )
        sch_file.write_text(
            (
                "(kicad_sch\n"
                "\t(version 20250316)\n"
                '\t(generator "kicad-mcp-pro")\n'
                f'\t(uuid "{uuid.uuid4()}")\n'
                '\t(paper "A4")\n'
                "\t(lib_symbols)\n"
                '\t(sheet_instances (path "/" (page "1")))\n'
                "\t(embedded_fonts no)\n"
                ")\n"
            ),
            encoding="utf-8",
        )

        cfg.apply_project(
            project_dir,
            project_file=project_file,
            pcb_file=pcb_file,
            sch_file=sch_file,
            output_dir=project_dir / "output",
        )
        reset_connection()
        return "\n".join(
            [
                f"Created project '{payload.name}' at {project_dir}.",
                f"- Project file: {project_file}",
                f"- PCB file: {pcb_file}",
                f"- Schematic file: {sch_file}",
            ]
        )

    @mcp.tool()
    @headless_compatible
    def kicad_get_version() -> str:
        """Get KiCad version information and current connection status."""
        cfg = get_config()
        lines = [f"# KiCad MCP Pro Server v{__version__}", f"CLI path: {cfg.kicad_cli}"]

        cli_version = find_kicad_version(cfg.kicad_cli)
        lines.append(f"CLI version: {cli_version or 'unavailable'}")

        try:
            from kipy.proto.common.types.base_types_pb2 import DocumentType

            kicad = get_kicad()
            lines.append(f"IPC version: {kicad.get_version()}")
            pcb_docs = kicad.get_open_documents(DocumentType.DOCTYPE_PCB)
            sch_docs = kicad.get_open_documents(DocumentType.DOCTYPE_SCHEMATIC)
            lines.append(f"Open PCB documents: {len(pcb_docs)}")
            lines.append(f"Open schematic documents: {len(sch_docs)}")
        except KiCadConnectionError as exc:
            lines.append(f"IPC connection: unavailable ({exc})")
        except Exception as exc:
            logger.debug("kicad_version_ipc_probe_failed", error=str(exc))
            lines.append("IPC connection: unavailable")

        lines.append("")
        lines.append("Use `kicad_set_project()` to configure an active project.")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def kicad_help() -> str:
        """Show a concise startup guide and all tool categories."""
        lines = [
            "# KiCad MCP Pro Quick Start",
            "",
            "1. Call `kicad_get_version()` to verify the runtime.",
            "2. Call `kicad_set_project()` or `kicad_create_new_project()`.",
            "3. Inspect `kicad://project/info` and `kicad://board/summary`.",
            "4. Call `kicad_list_tool_categories()` to discover the right tool family.",
            "",
            "Available categories:",
        ]
        for category, info in TOOL_CATEGORIES.items():
            lines.append(f"- `{category}`: {info['description']}")
        lines.append("")
        lines.append("Profiles:")
        lines.extend(f"- `{profile}`" for profile in available_profiles())
        return "\n".join(lines)
