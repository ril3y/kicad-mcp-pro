"""Static coverage check for the PR #11 persistence-hint sweep.

Every IPC-mutating tool in ``src/kicad_mcp/tools/pcb.py`` and its tool modules
(``pcb_*_tools.py``) must reference
``_PERSISTENCE_HINT`` in its body so its success response tells the
caller to follow up with ``pcb_save()``. This test parses the production
files to confirm each named tool's definition contains the
constant — catches regressions where a refactor accidentally drops the
hint from one tool while leaving the others intact.

Pre-fix behavior was that mutating tools silently lost their changes if
pcbnew closed without saving. PR #10 added the hint to one tool
(``pcb_set_footprint_attributes``); PR #11 swept it across the rest and
hoisted the constant to ``connection.py`` so sibling modules
(``routing.py``, ``power_integrity.py``) can import it.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from kicad_mcp.connection import PERSISTENCE_HINT

# Tools that mutate pcbnew's in-memory board over IPC and never write to
# the .kicad_pcb file themselves. Each must call _PERSISTENCE_HINT in its
# success path. ``pcb_save`` is intentionally excluded (it IS the save).
# File-based tools (e.g. pcb_set_design_rules → .kicad_dru, pcb_block_place
# → _transactional_board_write) are also excluded; their persistence is
# different and out of this PR's scope.
#
# Exception: ``pcb_apply_manufacturer_profile`` writes to ``.kicad_dru``
# (file-based) but still carries the hint because pcbnew caches design
# rules in memory and the user typically wants to re-save the board to
# trigger a fresh rule reload. The hint reminds the agent to follow up.
_IPC_MUTATING_TOOLS = [
    "pcb_set_layer_stackup",
    "pcb_set_fab_rules",
    "pcb_tidy_text",
    "pcb_set_field_position",
    # pcb_place_reference_labels applies through pcb_set_field_position, whose answer
    # (returned whole) carries the hint.
    "pcb_refill_zones",
    "pcb_add_track",
    "pcb_add_tracks_bulk",
    "pcb_add_via",
    "pcb_add_blind_via",
    "pcb_add_microvia",
    "pcb_add_segment",
    "pcb_add_circle",
    "pcb_add_rectangle",
    "pcb_set_board_outline",
    "pcb_add_text",
    "pcb_delete_items",
    "pcb_move_footprint",
    "pcb_apply_placement_spec",
    "pcb_move_block",
    "pcb_route_connection",
    "pcb_escape_pins",
    "pcb_fanout_plane_nets",
    "pcb_route_open",
    "pcb_route_track",
    "pcb_import_routes",
    "pcb_set_net_classes",
    "pcb_delete_footprints",
    "pcb_delete_block_copper",
    "pcb_delete_net_copper",
    "pcb_set_footprint_layer",
    "pcb_set_footprint_attributes",
    "pcb_add_zone",
    "pcb_set_keepout_zone",
    "pcb_add_teardrops",
    "pcb_apply_manufacturer_profile",
]


_TOOLS_DIR = Path(__file__).resolve().parent.parent.parent / "src" / "kicad_mcp" / "tools"


def _pcb_sources() -> dict[str, str]:
    """pcb.py and the pcb tool modules split out of it, each parsed on its own."""
    paths = [_TOOLS_DIR / "pcb.py", *sorted(_TOOLS_DIR.glob("pcb_*_tools.py"))]
    return {path.name: path.read_text(encoding="utf-8") for path in paths}


def _is_tool(node: ast.AST) -> bool:
    """A function decorated with ``@mcp.tool(...)``."""
    return isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
        isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and decorator.func.attr == "tool"
        and isinstance(decorator.func.value, ast.Name)
        and decorator.func.value.id == "mcp"
        for decorator in node.decorator_list
    )


def _pcb_tool_definitions(name: str) -> list[tuple[str, str]]:
    """(file, source) of every decorated tool definition called ``name``."""
    found = []
    for file_name, source in _pcb_sources().items():
        for node in ast.walk(ast.parse(source)):
            if _is_tool(node) and node.name == name:  # type: ignore[attr-defined]
                found.append((file_name, ast.get_source_segment(source, node) or ""))
    return found


def _hint_users() -> list[str]:
    """Name of the tool (or module-level function) around each _PERSISTENCE_HINT use."""
    users: list[str] = []

    def visit(node: ast.AST, owner: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            child_owner = owner
            if _is_tool(child) or (
                isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and owner is None
            ):
                child_owner = child.name  # type: ignore[attr-defined]
            if (
                isinstance(child, ast.Name)
                and child.id == "_PERSISTENCE_HINT"
                and isinstance(child.ctx, ast.Load)
            ):
                users.append(owner or "<module>")
            visit(child, child_owner)

    for source in _pcb_sources().values():
        tree = ast.parse(source)
        for top in tree.body:
            if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and top.name != "register":
                visit(top, top.name)
            else:
                visit(top, None)
    return users


def _function_body(source: str, name: str) -> str:
    """Return the text of the named function's body up to the next ``def``
    (peer or ``@mcp.tool()``) so the static check is scoped to one tool."""
    # Anchor on ``def <name>(`` then capture until the next decorator or
    # function def at the same indentation. Tools live inside ``register``
    # so their indentation is one level deeper, but we don't need to be
    # precise — we just need the next ``def `` token at any indent.
    pattern = re.compile(
        rf"def {re.escape(name)}\b.*?(?=\n\s*@mcp\.tool|\n\s*def |\Z)",
        re.DOTALL,
    )
    match = pattern.search(source)
    if match is None:
        raise AssertionError(
            f"could not locate function ``{name}`` in pcb.py — has it been "
            "renamed or moved? Update _IPC_MUTATING_TOOLS."
        )
    return match.group(0)


def test_persistence_hint_constant_is_defined() -> None:
    """The ``PERSISTENCE_HINT`` constant must exist in ``connection.py``.

    Lives there (not in any single tool module) so siblings like
    ``routing.py`` and ``power_integrity.py`` can import it without
    crossing tool-package boundaries — see PR #11's E-audit fix.
    """
    src = (
        Path(__file__).resolve().parent.parent.parent / "src" / "kicad_mcp" / "connection.py"
    ).read_text(encoding="utf-8")
    assert re.search(r"^PERSISTENCE_HINT\s*=", src, re.MULTILINE), (
        "PERSISTENCE_HINT module-level constant is missing from connection.py"
    )


def test_persistence_hint_value_matches_import() -> None:
    """The text in ``connection.py`` must equal what's imported at runtime.
    Catches a refactor that splits the constant into two divergent strings."""
    src = (
        Path(__file__).resolve().parent.parent.parent / "src" / "kicad_mcp" / "connection.py"
    ).read_text(encoding="utf-8")
    match = re.search(
        r'PERSISTENCE_HINT\s*=\s*\(\s*"([^"]+)"\s*\n\s*"([^"]+)"\s*\)',
        src,
    )
    assert match is not None, "could not parse PERSISTENCE_HINT in connection.py"
    assembled = match.group(1) + match.group(2)
    assert assembled == PERSISTENCE_HINT


def test_persistence_hint_starts_with_call_pcb_save() -> None:
    """Lock the wording prefix so the assertion in integration tests
    (``'Call pcb_save() to persist' in result``) keeps matching after
    any future tweak. Mutation against the wording trips this AND every
    integration assertion in one shot."""
    assert PERSISTENCE_HINT.startswith("Call pcb_save() to persist"), (
        f"hint should lead with 'Call pcb_save() to persist'; got: {PERSISTENCE_HINT!r}"
    )


@pytest.mark.parametrize("tool_name", _IPC_MUTATING_TOOLS)
def test_ipc_mutator_references_persistence_hint(tool_name: str) -> None:
    """Every IPC mutator's body must reference ``_PERSISTENCE_HINT`` so its
    success response carries the persistence reminder. A regression that
    drops the suffix from any one tool fails this test for that tool."""
    definitions = _pcb_tool_definitions(tool_name)
    assert len(definitions) == 1, (
        f"expected exactly one @mcp.tool definition of {tool_name} in pcb.py and "
        f"pcb_*_tools.py, found {[file for file, _ in definitions]}"
    )
    body = definitions[0][1]
    assert "_PERSISTENCE_HINT" in body, (
        f"{tool_name} success path must reference _PERSISTENCE_HINT — "
        f"if this tool no longer mutates the IPC board, remove it from "
        "_IPC_MUTATING_TOOLS in this test file."
    )


# Module-level helpers (NOT MCP tools) that legitimately use the hint.
# These functions mutate the IPC board too but live outside ``register()``;
# the parametrize doesn't claim them. Listing them here keeps the
# orphaned-uses guard accurate without forcing them into the MCP tool set.
_NON_TOOL_HINT_USERS = ["run_auto_refill_zones"]

# Sibling modules (outside ``tools/pcb.py``) that also expose IPC-mutating
# MCP tools and import ``PERSISTENCE_HINT`` from ``connection.py``.
# Each entry is (module_path_relative_to_src, expected_tool_names).
_SIBLING_MODULE_TOOLS: list[tuple[str, list[str]]] = [
    (
        "kicad_mcp/tools/routing.py",
        ["route_single_track", "route_from_pad_to_pad"],
    ),
    (
        "kicad_mcp/tools/power_integrity.py",
        ["pdn_generate_power_plane"],
    ),
]


def _module_text(rel_path: str) -> str:
    return (Path(__file__).resolve().parent.parent.parent / "src" / rel_path).read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("rel_path", "tool_name"),
    [(rel_path, tool) for rel_path, tools in _SIBLING_MODULE_TOOLS for tool in tools],
)
def test_sibling_module_ipc_mutator_uses_persistence_hint(rel_path: str, tool_name: str) -> None:
    """Cross-module sweep guard. ``routing.py`` and ``power_integrity.py``
    each have IPC mutators that must carry the hint just like the
    ``pcb.py`` set, since they share the same data-loss class. Catches
    the gap Audit E found in PR #11: routing's pad-to-pad calls were
    missing the hint when the constant lived in ``pcb.py``."""
    src = _module_text(rel_path)
    body = _function_body(src, tool_name)
    assert "PERSISTENCE_HINT" in body, (
        f"{tool_name} (in {rel_path}) must reference PERSISTENCE_HINT"
    )


def test_no_unexpected_orphaned_persistence_hint_uses() -> None:
    """If someone adds a new IPC-mutating MCP tool, they must update
    _IPC_MUTATING_TOOLS. Every use of ``_PERSISTENCE_HINT`` in pcb.py and the
    pcb tool modules must sit in a listed tool or an allowed module helper,
    and every listed one must use it, so the test list stays in sync."""
    users = _hint_users()
    expected = set(_IPC_MUTATING_TOOLS) | set(_NON_TOOL_HINT_USERS)
    unexpected = sorted(set(users) - expected)
    missing = sorted(expected - set(users))
    assert not unexpected and not missing, (
        f"_PERSISTENCE_HINT used outside the lists: {unexpected}; listed but not "
        f"using it: {missing}. If a new tool was added, update "
        "_IPC_MUTATING_TOOLS or _NON_TOOL_HINT_USERS."
    )
