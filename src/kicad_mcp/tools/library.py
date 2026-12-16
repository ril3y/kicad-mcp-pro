"""Symbol and footprint library tools."""

from __future__ import annotations

import re

from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..utils import symbol_library
from ..utils.cache import ttl_cache
from . import library_authoring, library_index, library_sourcing
from .library_index import (
    _footprint_file,
    _footprint_library_dir,
    _get_symbol_index,
    _library_text,
    _read_symbol_file,
    _symbol_library_dir,
)
from .library_sourcing import _schematic_component_rows as _schematic_component_rows  # re-export
from .metadata import headless_compatible
from .schematic import update_symbol_property


def register(mcp: FastMCP) -> None:
    """Register library tools."""

    @mcp.tool()
    @headless_compatible
    def lib_list_libraries() -> str:
        """List configured symbol and footprint libraries."""
        symbol_libs = symbol_library.library_names(_symbol_library_dir())
        footprint_libs = sorted(path.name for path in _footprint_library_dir().glob("*.pretty"))
        lines = [f"Symbol libraries ({len(symbol_libs)} total):"]
        lines.extend(f"- {name}" for name in symbol_libs[:50])
        lines.append("")
        lines.append(f"Footprint libraries ({len(footprint_libs)} total):")
        lines.extend(f"- {name}" for name in footprint_libs[:50])
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    @ttl_cache(ttl_seconds=60)
    def lib_search_symbols(query: str, library_filter: str = "") -> str:
        """Search symbol libraries by name, description, or keywords."""
        index = _get_symbol_index()
        query_lower = query.lower()
        results = []
        for item in index.values():
            if library_filter and item["library"].lower() != library_filter.lower():
                continue
            haystack = f"{item['name']} {item['description']} {item['keywords']}".lower()
            if query_lower in haystack:
                results.append(item)
        if not results:
            return f"No symbols matched '{query}'."
        lines = [f"Symbol matches for '{query}' ({len(results)} total):"]
        for item in results[: get_config().max_items_per_response]:
            suffix = f" - {item['description']}" if item["description"] else ""
            lines.append(f"- {item['library']}:{item['name']}{suffix}")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def lib_get_symbol_info(library: str, symbol_name: str) -> str:
        """Return a symbol's description, footprint and full pin list.

        Works for stock libraries and for project libraries made with lib_derive_part /
        lib_generate_symbol_from_pintable. A stock symbol that derives from another
        (most do) is followed to its base symbol, which is named in the answer, and the
        base's pins are listed: number, name, electrical type and whether hidden. Check
        this list against the datasheet's pin table before using a stock symbol; for
        positions on a sheet use sch_get_pin_positions.
        """
        content = _library_text(library)
        if content is None:
            return f"Symbol library '{library}' was not found."
        try:
            chain = symbol_library.base_chain(content, symbol_name)
        except KeyError as exc:
            if exc.args[0] == symbol_name:
                return f"Symbol '{library}:{symbol_name}' was not found."
            return (
                f"Symbol '{library}:{symbol_name}' derives from {exc.args[0]!r}, which is missing."
            )
        blocks = [symbol_library.symbol_block(content, name) or "" for name in chain]

        def field(name: str) -> str:
            for block in blocks:  # the symbol's own value first, then its parents'
                found = re.search(rf'\(property\s+"{name}"\s+"((?:\\.|[^"\\])*)"', block)
                if found and found.group(1):
                    return found.group(1)
            return ""

        lines = [f"Symbol: {library}:{symbol_name}"]
        if len(chain) > 1:
            lines.append(f"- Derived from: {' -> '.join(chain[1:])} (base symbol: {chain[-1]})")
        for label, name in (
            ("Description", "Description"),
            ("Keywords", "ki_keywords"),
            ("Default footprint", "Footprint"),
            ("Datasheet", "Datasheet"),
        ):
            text = field(name)
            if text:
                lines.append(f"- {label}: {text}")
        pins = symbol_library.symbol_pins(blocks[-1])
        lines.append(f"- Pins: {len(pins)}")
        for pin in pins:
            hidden = ", hidden" if pin["hidden"] else ""
            lines.append(f"  - {pin['number']} {pin['name']} ({pin['type']}{hidden})")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def lib_search_footprints(query: str, library_filter: str = "") -> str:
        """Search footprint libraries by footprint name."""
        root = _footprint_library_dir()
        results: list[str] = []
        for library in root.glob("*.pretty"):
            if library_filter and library_filter.lower() not in library.stem.lower():
                continue
            for footprint in library.glob("*.kicad_mod"):
                if query.lower() in footprint.stem.lower():
                    results.append(f"{library.stem}:{footprint.stem}")
        if not results:
            return f"No footprints matched '{query}'."
        lines = [f"Footprint matches for '{query}' ({len(results)} total):"]
        lines.extend(f"- {item}" for item in results[: get_config().max_items_per_response])
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def lib_list_footprints(library: str) -> str:
        """List footprints in a specific library."""
        library_dir = _footprint_library_dir() / f"{library}.pretty"
        if not library_dir.exists():
            return f"Footprint library '{library}' was not found."
        footprints = sorted(path.stem for path in library_dir.glob("*.kicad_mod"))
        lines = [f"Footprints in {library} ({len(footprints)} total):"]
        lines.extend(f"- {name}" for name in footprints[: get_config().max_items_per_response])
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def lib_rebuild_index() -> str:
        """Rebuild the in-memory symbol search index."""
        count = library_index.rebuild_symbol_index()
        return f"Rebuilt the symbol index with {count} entries."

    @mcp.tool()
    @headless_compatible
    def lib_get_footprint_info(library: str, footprint: str) -> str:
        """Return details for a single footprint."""
        path = _footprint_file(library, footprint)
        if not path.exists():
            return f"Footprint '{library}:{footprint}' was not found."
        content = path.read_text(encoding="utf-8", errors="ignore")
        model_match = re.search(r'\(model\s+"([^"]+)"', content)
        return "\n".join(
            [
                f"Footprint: {library}:{footprint}",
                f"- File: {path}",
                f"- 3D model: {model_match.group(1) if model_match else '(none)'}",
            ]
        )

    @mcp.tool()
    @headless_compatible
    def lib_get_footprint_3d_model(library: str, footprint: str) -> str:
        """Return the configured 3D model path for a footprint."""
        path = _footprint_file(library, footprint)
        if not path.exists():
            return f"Footprint '{library}:{footprint}' was not found."
        content = path.read_text(encoding="utf-8", errors="ignore")
        model_match = re.search(r'\(model\s+"([^"]+)"', content)
        if model_match is None:
            return f"Footprint '{library}:{footprint}' does not define a 3D model."
        return model_match.group(1)

    @mcp.tool()
    @headless_compatible
    def lib_assign_footprint(reference: str, library: str, footprint: str) -> str:
        """Assign a footprint property to a schematic symbol."""
        path = _footprint_file(library, footprint)
        if not path.exists():
            return f"Footprint '{library}:{footprint}' was not found."
        assignment = f"{library}:{footprint}"
        update_symbol_property(reference, "Footprint", assignment)
        return f"Assigned footprint '{assignment}' to '{reference}'."

    @mcp.tool()
    @headless_compatible
    def lib_number_footprint_pads(library: str, footprint: str, number: str) -> str:
        """Give the unnumbered pads of a project-library footprint a pad number.

        Footprints from lib_import_lcsc_part often carry thermal holes inside the
        exposed pad as pads with no number, which then have no net and fail the
        clearance check against the pad they sit in. Numbering them like the
        exposed pad (e.g. "37") puts them on its net. A footprint already on the
        board keeps its old copy: delete it there and import the netlist again.

        Args:
            library: Project footprint library, e.g. "SmartDock".
            footprint: Footprint name without ".kicad_mod".
            number: Pad number to give every pad that has none.
        """
        cfg = get_config()
        if cfg.project_dir is None:
            return "No project is configured. Call kicad_set_project() first."
        path = cfg.project_dir / "libs" / f"{library}.pretty" / f"{footprint}.kicad_mod"
        if not path.is_file():
            return f"Footprint not found: {path}"
        if not re.fullmatch(r"[A-Za-z0-9_+-]+", number):
            return "The pad number may hold letters, digits, _ + - only."
        text = path.read_text(encoding="utf-8")
        changed = text.count('(pad ""')
        if not changed:
            return f"'{footprint}' has no unnumbered pads."
        path.write_text(text.replace('(pad ""', f'(pad "{number}"'), encoding="utf-8", newline="")
        return f"Numbered {changed} pad(s) of '{library}:{footprint}' as {number}."

    library_authoring.register(mcp)

    @mcp.tool()
    @headless_compatible
    def lib_get_datasheet_url(library: str, symbol_name: str) -> str:
        """Return a datasheet URL from the symbol library when available."""
        content = _read_symbol_file(library)
        if content is None:
            return f"Symbol library '{library}' was not found."
        match = re.search(
            rf'\(symbol\s+"{re.escape(symbol_name)}".*?\(property\s+"Datasheet"\s+"([^"]*)"',
            content,
            re.DOTALL,
        )
        if match is None or not match.group(1):
            return f"No datasheet URL was found for '{library}:{symbol_name}'."
        return match.group(1)

    library_sourcing.register(mcp)
