"""Project workflow tools: next action, fix loops, gate trend, design report."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any, Literal

from mcp.server.fastmcp import Context, FastMCP
from pydantic import BaseModel, Field

from .design_intent_state import (
    ProjectSpecSource,
)
from .fixers import fixers_for_gate, sampling_prompt_for_gate
from .metadata import headless_compatible
from .project_spec import _render_design_intent, resolve_design_intent


class ProjectNextActionPayload(BaseModel):
    """Structured next-action recommendation derived from the project gate."""

    text: str
    status: str
    gate: str = ""
    reason: str = ""
    suggested_tool: str = ""


class AutoFixAction(BaseModel):
    """One step in the auto-fix loop action plan."""

    gate: str
    status: str
    auto_fixed: bool = False
    auto_fix_description: str = ""
    agent_tool: str = ""
    agent_description: str = ""
    sampling_guidance: str = ""


class AutoFixLoopPayload(BaseModel):
    """Structured result returned by project_auto_fix_loop."""

    text: str
    gate_status: str
    iterations_used: int = 0
    actions: list[AutoFixAction] = Field(default_factory=list)
    remaining_issues: int = 0
    ready_for_release: bool = False


class DesignReportPayload(BaseModel):
    """Comprehensive design-status report combining intent, gates, and recommended actions."""

    text: str
    gate_status: str
    intent_source: ProjectSpecSource = "none"
    power_rails_count: int = 0
    interfaces_count: int = 0
    compliance_count: int = 0
    has_mechanical_constraint: bool = False
    next_tool: str = ""


def _queue_reason_from_details(details: list[str], summary: str) -> str:
    ignored_prefixes = (
        "Footprints analysed:",
        "Board frame:",
        "Density:",
        "Connector checks:",
        "Decoupling pair checks:",
        "RF keepout checks:",
        "Power-tree refs checked:",
        "Analog refs checked:",
        "Digital refs checked:",
        "Sensor-cluster refs checked:",
        "Placement score:",
    )
    for detail in details:
        cleaned = detail.strip()
        if not cleaned or cleaned.startswith(ignored_prefixes):
            continue
        if cleaned.startswith("FAIL: "):
            return cleaned[6:]
        if cleaned.startswith("WARN: "):
            return cleaned[6:]
        if cleaned.startswith("BLOCKED: "):
            return cleaned[9:]
        return cleaned
    return summary


def _suggested_tool_for_gate(name: str) -> str:
    return {
        "Schematic": "run_erc()",
        "Schematic connectivity": "schematic_connectivity_gate()",
        "PCB": "run_drc()",
        "Placement": "pcb_score_placement()",
        "PCB transfer": "pcb_transfer_quality_gate()",
        "Manufacturing": "manufacturing_quality_gate()",
        "Footprint parity": "validate_footprints_vs_schematic()",
    }.get(name, "project_quality_gate()")


def _next_action_payload() -> ProjectNextActionPayload:
    from .validation import _evaluate_project_gate

    try:
        outcomes = _evaluate_project_gate()
    except Exception as exc:
        reason = f"Project quality gate could not be evaluated: {exc}"
        lines = [
            "Project next action:",
            "- Status: BLOCKED",
            "- Suggested tool: kicad_get_project_info()",
            f"- Reason: {reason}",
        ]
        return ProjectNextActionPayload(
            text="\n".join(lines),
            status="BLOCKED",
            reason=reason,
            suggested_tool="kicad_get_project_info()",
        )
    actionable = [outcome for outcome in outcomes if outcome.status != "PASS"]
    if not actionable:
        lines = [
            "Project next action:",
            "- Status: PASS",
            "- Suggested tool: export_manufacturing_package()",
            "- Reason: No blocking issues remain.",
        ]
        return ProjectNextActionPayload(
            text="\n".join(lines),
            status="PASS",
            reason="No blocking issues remain.",
            suggested_tool="export_manufacturing_package()",
        )

    actionable.sort(key=lambda outcome: (0 if outcome.status == "BLOCKED" else 1, outcome.name))
    target = actionable[0]
    reason = _queue_reason_from_details(target.details, target.summary)
    suggested_tool = _suggested_tool_for_gate(target.name)
    lines = [
        "Project next action:",
        f"- Status: {target.status}",
        f"- Gate: {target.name}",
        f"- Suggested tool: {suggested_tool}",
        f"- Reason: {reason}",
    ]
    return ProjectNextActionPayload(
        text="\n".join(lines),
        status=target.status,
        gate=target.name,
        reason=reason,
        suggested_tool=suggested_tool,
    )


def register(mcp: FastMCP) -> None:
    """Register the project workflow tools."""

    @mcp.tool()
    @headless_compatible
    def project_get_next_action() -> ProjectNextActionPayload:
        """Return the next high-priority action derived from the current project gate."""
        return _next_action_payload()

    @mcp.tool()
    @headless_compatible
    async def project_auto_fix_loop(
        max_iterations: int = 5,
        ctx: Context[Any, Any, Any] | None = None,
    ) -> AutoFixLoopPayload:
        """Run the project quality gate and automatically apply server-side fixes.

        Each iteration:
        1. Evaluates all project quality gates.
        2. For **auto-applicable** gates (annotation, zone refill) — calls the
           underlying fix implementation directly on the server, then re-evaluates.
        3. For gates requiring **agent action** — returns the tool name and
           description so the agent can call it, then the agent must call this
           tool again to continue.

        The loop runs up to ``max_iterations`` times applying auto-fixes.  It
        stops early when all gates pass or when no further auto-fix is possible
        without agent involvement.

        Args:
            max_iterations: Maximum number of auto-fix + re-evaluate cycles to
                attempt before returning control to the agent (1–20).
        """
        import importlib

        from .gates import GateOutcome, _combined_status
        from .validation import _evaluate_project_gate

        max_iterations = max(1, min(max_iterations, 20))
        iterations_used = 0
        auto_fix_log: list[str] = []

        # ------------------------------------------------------------------ #
        # Helper: resolve a "tools.module:function" import string to callable  #
        # ------------------------------------------------------------------ #
        def _resolve_callable(import_str: str) -> Callable[[], object] | None:
            if not import_str:
                return None
            try:
                mod_path, func_name = import_str.rsplit(":", 1)
                full_mod = f"kicad_mcp.{mod_path}"
                mod = importlib.import_module(full_mod)
                candidate = getattr(mod, func_name, None)
                return candidate if callable(candidate) else None
            except Exception:
                return None

        async def _sample_guidance(outcome: GateOutcome) -> str:
            if ctx is None:
                return ""
            sample = getattr(ctx, "sample", None)
            if not callable(sample):
                return ""
            try:
                result = await sample(
                    messages=[
                        {
                            "role": "user",
                            "content": sampling_prompt_for_gate(
                                outcome.name,
                                outcome.summary,
                                outcome.details,
                            ),
                        }
                    ],
                    max_tokens=256,
                    system_prompt="You are a KiCad expert. Reply briefly and directly.",
                )
            except Exception:
                return ""

            content = getattr(result, "content", None)
            if isinstance(content, list) and content:
                return str(getattr(content[0], "text", "") or "")
            return ""

        async def _report_progress(progress: float, total: float, message: str) -> None:
            if ctx is None:
                return
            try:
                await ctx.report_progress(progress, total, message)
            except ValueError:
                return

        await _report_progress(0, 100, "Project quality gate is being evaluated...")

        outcomes = _evaluate_project_gate()
        iterations_used += 1

        for _iter in range(max_iterations - 1):  # -1 because we already ran once above
            # Find the first failing gate that has an auto-applicable fixer
            applied_any = False
            for outcome in outcomes:
                if outcome.status == "PASS":
                    continue
                fixers = fixers_for_gate(outcome.name)
                auto_fixer = next((f for f in fixers if f.auto_applicable), None)
                if auto_fixer is None:
                    continue
                fn = _resolve_callable(auto_fixer.callable_import)
                if fn is None:
                    continue
                try:
                    fix_result = fn()
                    auto_fix_log.append(
                        f"[iter {iterations_used}] Auto-fixed '{outcome.name}' "
                        f"via {auto_fixer.tool}: {fix_result}"
                    )
                    applied_any = True
                except Exception as exc:
                    auto_fix_log.append(
                        f"[iter {iterations_used}] Auto-fix '{auto_fixer.tool}' "
                        f"for '{outcome.name}' raised: {exc}"
                    )

            if not applied_any:
                break  # Nothing left for the server to do — hand off to agent

            # Re-evaluate after applying fixes
            progress = min(90, 10 + (iterations_used * 15))
            await _report_progress(
                progress,
                100,
                f"Re-evaluating quality gates after iteration {iterations_used}...",
            )
            outcomes = _evaluate_project_gate()
            iterations_used += 1

            if all(o.status == "PASS" for o in outcomes):
                break  # All gates green — done

        # ------------------------------------------------------------------ #
        # Build the final action list for the agent                           #
        # ------------------------------------------------------------------ #
        actions: list[AutoFixAction] = []
        for outcome in outcomes:
            if outcome.status == "PASS":
                continue
            fixers = fixers_for_gate(outcome.name)
            auto_fixer = next((f for f in fixers if f.auto_applicable), None)
            agent_fixer = next((f for f in fixers if not f.auto_applicable), None)
            sampling_guidance = await _sample_guidance(outcome)
            actions.append(
                AutoFixAction(
                    gate=outcome.name,
                    status=outcome.status,
                    auto_fixed=False,
                    auto_fix_description=(auto_fixer.description if auto_fixer is not None else ""),
                    agent_tool=(
                        (agent_fixer.tool if agent_fixer is not None else "")
                        or (auto_fixer.tool if auto_fixer is not None else "")
                    ),
                    agent_description=(
                        (agent_fixer.description if agent_fixer is not None else "")
                        or (auto_fixer.description if auto_fixer is not None else "")
                    ),
                    sampling_guidance=sampling_guidance,
                )
            )

        remaining = sum(1 for a in actions if not a.auto_fixed)
        ready = len(actions) == 0

        lines = [f"project_auto_fix_loop: {iterations_used}/{max_iterations} iteration(s) used."]
        if auto_fix_log:
            lines.append("Server-side auto-fixes applied:")
            lines.extend(f"  {entry}" for entry in auto_fix_log)
        if ready:
            lines.append("Status: PASS — all gates pass. Ready for manufacturing release.")
        else:
            lines.append(
                f"Status: {len(actions)} gate(s) still failing ({remaining} require agent action)."
            )
            for action in actions:
                lines.append(
                    f"  [AGENT] {action.gate}: call {action.agent_tool}() "
                    f"— {action.agent_description}"
                )
                if action.sampling_guidance:
                    lines.append(f"    Sampling guidance: {action.sampling_guidance}")
            lines.append("After applying the recommended tool, call project_auto_fix_loop() again.")

        combined = _combined_status(
            [
                GateOutcome(
                    name=o.name,
                    status=o.status,
                    summary=o.summary,
                    details=o.details,
                )
                for o in outcomes
            ]
        )

        await _report_progress(100, 100, "Project auto-fix loop completed.")

        return AutoFixLoopPayload(
            text="\n".join(lines),
            gate_status=combined,
            iterations_used=iterations_used,
            actions=actions,
            remaining_issues=remaining,
            ready_for_release=ready,
        )

    @mcp.tool()
    @headless_compatible
    def project_full_validation_loop(
        max_iterations: int = 5,
        fix_tier: Literal["auto_only", "suggest"] = "auto_only",
    ) -> AutoFixLoopPayload:
        """Run ERC/DRC/project gates in a bounded fix-and-rerun validation loop."""
        import importlib

        from .gates import GateOutcome, _combined_status
        from .validation import _evaluate_project_gate

        max_iterations = max(1, min(max_iterations, 20))
        outcomes = _evaluate_project_gate()
        fix_log: list[str] = []
        iterations_used = 1

        def _resolve_callable(import_str: str) -> Callable[[], object] | None:
            if not import_str:
                return None
            try:
                mod_path, func_name = import_str.rsplit(":", 1)
                module = importlib.import_module(f"kicad_mcp.{mod_path}")
                candidate = getattr(module, func_name, None)
                return candidate if callable(candidate) else None
            except Exception:
                return None

        while iterations_used < max_iterations:
            if all(outcome.status == "PASS" for outcome in outcomes):
                break
            blocker = next((outcome for outcome in outcomes if outcome.status != "PASS"), None)
            if blocker is None:
                break
            fixers = fixers_for_gate(blocker.name)
            auto_fixer = next((fixer for fixer in fixers if fixer.auto_applicable), None)
            if auto_fixer is None or fix_tier == "suggest":
                break
            fn = _resolve_callable(auto_fixer.callable_import)
            if fn is None:
                break
            try:
                fix_result = fn()
                fix_log.append(
                    f"[iter {iterations_used}] {blocker.name}: {auto_fixer.tool} -> {fix_result}"
                )
            except Exception as exc:
                fix_log.append(
                    f"[iter {iterations_used}] {blocker.name}: {auto_fixer.tool} raised {exc}"
                )
                break
            outcomes = _evaluate_project_gate()
            iterations_used += 1

        actions: list[AutoFixAction] = []
        for outcome in outcomes:
            if outcome.status == "PASS":
                continue
            fixers = fixers_for_gate(outcome.name)
            agent_fixer = next((fixer for fixer in fixers if not fixer.auto_applicable), None)
            auto_fixer = next((fixer for fixer in fixers if fixer.auto_applicable), None)
            chosen = agent_fixer or auto_fixer
            actions.append(
                AutoFixAction(
                    gate=outcome.name,
                    status=outcome.status,
                    auto_fixed=False,
                    auto_fix_description=auto_fixer.description if auto_fixer else "",
                    agent_tool=chosen.tool if chosen else "project_quality_gate",
                    agent_description=chosen.description if chosen else outcome.summary,
                )
            )

        combined = _combined_status(
            [
                GateOutcome(
                    name=outcome.name,
                    status=outcome.status,
                    summary=outcome.summary,
                    details=outcome.details,
                )
                for outcome in outcomes
            ]
        )
        lines = [
            f"project_full_validation_loop: {iterations_used}/{max_iterations} iteration(s) used.",
        ]
        if fix_log:
            lines.append("Auto-fixes applied:")
            lines.extend(f"  {entry}" for entry in fix_log)
        if not actions:
            lines.append("PASS after validation loop.")
        elif fix_tier == "suggest":
            lines.append("Suggested fixes:")
            lines.extend(
                f"  [SUGGEST] {action.gate}: call {action.agent_tool}() "
                f"- {action.agent_description}"
                for action in actions
            )
        else:
            lines.append("PARTIAL: remaining issues require agent or manual action.")
            lines.extend(
                f"  [REMAINING] {action.gate}: call {action.agent_tool}() "
                f"- {action.agent_description}"
                for action in actions
            )
        return AutoFixLoopPayload(
            text="\n".join(lines),
            gate_status=combined,
            iterations_used=iterations_used,
            actions=actions,
            remaining_issues=len(actions),
            ready_for_release=not actions,
        )

    @mcp.tool()
    @headless_compatible
    def project_gate_trend(gate_name: str, last_n: int = 10) -> str:
        """Return persisted quality-gate trend history for one gate."""
        from ..resources.gate_history import GateHistory

        history = GateHistory.for_active_project()
        payload = {
            "gate_name": gate_name,
            "history": history.trend(gate_name, max(1, min(last_n, 100))),
            "regressions": history.regression_check(),
        }
        return json.dumps(payload, indent=2, sort_keys=True)

    @mcp.tool()
    @headless_compatible
    def project_design_report() -> DesignReportPayload:
        """Generate a comprehensive design-status report.

        Combines intent summary, v2 spec richness, project gate evaluation, and
        a prioritised list of next steps into a single structured report.
        This is the recommended first call after opening a project to understand
        its current state.
        """
        from .gates import GateOutcome, _combined_status
        from .validation import _evaluate_project_gate

        resolution = resolve_design_intent()
        intent = resolution.resolved

        outcomes = _evaluate_project_gate()
        combined = _combined_status(
            [
                GateOutcome(
                    name=o.name,
                    status=o.status,
                    summary=o.summary,
                    details=o.details,
                )
                for o in outcomes
            ]
        )
        failing = [o for o in outcomes if o.status != "PASS"]

        lines = [
            "# Project Design Report",
            "",
            "## Design Intent",
            _render_design_intent(intent),
            "",
            f"## Gate Status: {combined}",
        ]
        if failing:
            lines.append(f"Failing gates ({len(failing)}):")
            for outcome in failing:
                fixers = fixers_for_gate(outcome.name)
                hint = fixers[0].tool if fixers else "project_quality_gate"
                lines.append(f"- [{outcome.status}] {outcome.name}: {outcome.summary}")
                lines.append(f"  -> Suggested: {hint}()")
        else:
            lines.append("All gates PASS — ready for export_manufacturing_package().")

        lines += [
            "",
            "## Resolution Notes",
            *[f"- {n}" for n in resolution.notes[:8]],
        ]

        next_tool = failing[0].name if failing else "export_manufacturing_package"
        if failing:
            fixers = fixers_for_gate(failing[0].name)
            next_tool = fixers[0].tool if fixers else "project_quality_gate"

        return DesignReportPayload(
            text="\n".join(lines),
            gate_status=combined,
            intent_source=resolution.source,
            power_rails_count=len(intent.power_rails),
            interfaces_count=len(intent.interfaces),
            compliance_count=len(intent.compliance),
            has_mechanical_constraint=(
                bool(intent.mechanical.mount_holes)
                or bool(intent.mechanical.connector_placement)
                or intent.mechanical.max_height_mm is not None
            ),
            next_tool=next_tool,
        )
