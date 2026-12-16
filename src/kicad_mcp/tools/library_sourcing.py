"""Component sourcing tools: search, LCSC import, BOM pricing, stock, part binding."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, cast

from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..utils.component_search import (
    ComponentRecord,
    ComponentSearchClient,
    DigiKeyClient,
    JLCSearchClient,
    NexarClient,
    normalize_lcsc_code,
)
from ..utils.sexpr import _extract_block
from .metadata import headless_compatible
from .schematic import get_schematic_backend, project_schematic_files, update_symbol_property


def _component_search_client(source: str) -> ComponentSearchClient:
    normalized = source.strip().casefold()
    if normalized == "jlcsearch":
        return JLCSearchClient()
    if normalized == "nexar":
        return NexarClient()
    if normalized == "digikey":
        return DigiKeyClient()
    raise ValueError("Unknown component source. Use 'jlcsearch', 'nexar', or 'digikey'.")


def _sort_component_results(
    results: list[ComponentRecord],
    *,
    sort_by: str,
) -> list[ComponentRecord]:
    if sort_by == "stock":
        return sorted(results, key=lambda item: (-item.stock, item.price or float("inf"), item.mpn))
    if sort_by == "mpn":
        return sorted(results, key=lambda item: (item.mpn.casefold(), item.price or float("inf")))
    return sorted(
        results,
        key=lambda item: (
            item.price is None,
            item.price if item.price is not None else float("inf"),
            -item.stock,
            item.mpn.casefold(),
        ),
    )


def _format_component_lines(
    heading: str,
    results: list[ComponentRecord],
    *,
    max_items: int | None = None,
) -> str:
    if not results:
        return f"{heading}\nNo live component matches were found."
    limit = max_items or get_config().max_items_per_response
    lines = [heading]
    for item in results[:limit]:
        stock = f"{item.stock:,}"
        price = f"${item.price:.6f}" if item.price is not None else "(n/a)"
        basic = "basic" if item.is_basic else "extended"
        preferred = " preferred" if item.is_preferred else ""
        description = f" - {item.description}" if item.description else ""
        lines.append(
            f"- {item.lcsc_code} | {item.mpn} | {item.package or '(no package)'} | "
            f"stock {stock} | {price} | {basic}{preferred}{description}"
        )
    if len(results) > limit:
        lines.append(f"... and {len(results) - limit} more matches")
    return "\n".join(lines)


def _active_schematic_file() -> Path:
    cfg = get_config()
    if cfg.sch_file is None or not cfg.sch_file.exists():
        raise FileNotFoundError(
            "No schematic file is configured. Call kicad_set_project() before requesting BOM data."
        )
    return cfg.sch_file


def _symbol_property(block: str, name: str) -> str:
    match = re.search(
        rf'\(property\s+"{re.escape(name)}"\s+"((?:\\.|[^"\\])*)"',
        block,
    )
    if match is None:
        return ""
    return match.group(1).replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")


def _schematic_component_rows() -> list[dict[str, str]]:
    _ = _active_schematic_file()
    rows_by_reference: dict[str, dict[str, str]] = {}

    for sch_file in project_schematic_files():
        parsed = get_schematic_backend().parse_schematic_file(sch_file)
        raw_content = sch_file.read_text(encoding="utf-8", errors="ignore")

        for symbol in parsed["symbols"]:
            reference = str(symbol["reference"])
            if reference.startswith("#"):
                continue
            rows_by_reference.setdefault(
                reference,
                {
                    "reference": reference,
                    "value": str(symbol["value"]),
                    "footprint": str(symbol.get("footprint", "")),
                    "lib_id": str(symbol.get("lib_id", "")),
                    "lcsc": "",
                },
            )

        search_start = 0
        while True:
            block_start = raw_content.find("(symbol", search_start)
            if block_start < 0:
                break
            block, consumed = _extract_block(raw_content, block_start)
            search_start = block_start + max(consumed, 1)
            if '(lib_id "' not in block:
                continue
            reference = _symbol_property(block, "Reference")
            if not reference or reference.startswith("#") or reference not in rows_by_reference:
                continue
            lcsc_code = _symbol_property(block, "LCSC") or _symbol_property(block, "LCSC Part")
            if lcsc_code:
                rows_by_reference[reference]["lcsc"] = normalize_lcsc_code(lcsc_code)
    return list(rows_by_reference.values())


def _lookup_component(
    client: ComponentSearchClient,
    *,
    lcsc_code: str,
    value: str,
) -> ComponentRecord | None:
    _ = value
    if not lcsc_code:
        return None
    return client.get_part(lcsc_code)


def _group_bom_rows(symbol_rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in symbol_rows:
        key = (row["lcsc"], row["value"], row["footprint"])
        entry = grouped.setdefault(
            key,
            {
                "lcsc": row["lcsc"],
                "value": row["value"],
                "footprint": row["footprint"],
                "references": [],
            },
        )
        cast(list[str], entry["references"]).append(row["reference"])
    return list(grouped.values())


def register(mcp: FastMCP) -> None:
    """Register the component sourcing tools."""

    @mcp.tool()
    @headless_compatible
    def lib_search_components(
        keyword: str,
        package: str = "",
        only_basic: bool = True,
        source: str = "jlcsearch",
        min_stock: int = 10,
        sort_by: str = "price",
    ) -> str:
        """Search live component sources for purchasable parts."""
        try:
            client = _component_search_client(source)
            results = client.search(
                keyword,
                package=package or None,
                only_basic=only_basic,
                limit=min(get_config().max_items_per_response, 20),
            )
        except (RuntimeError, ValueError, OSError) as exc:
            return f"Live component search failed: {exc}"

        filtered = [item for item in results if item.stock >= min_stock]
        if results and not filtered:
            ordered_below_stock = _sort_component_results(results, sort_by=sort_by)
            return _format_component_lines(
                (
                    f"Live component matches for '{keyword}' from {source} "
                    f"({len(ordered_below_stock)} total below min_stock={min_stock}):\n"
                    "Matches exist, but all are below the requested stock threshold."
                ),
                ordered_below_stock,
            )
        ordered = _sort_component_results(filtered, sort_by=sort_by)
        return _format_component_lines(
            f"Live component matches for '{keyword}' from {source} ({len(ordered)} total):",
            ordered,
        )

    @mcp.tool()
    @headless_compatible
    def lib_get_component_details(lcsc_code_or_mpn: str, source: str = "jlcsearch") -> str:
        """Return live component detail for a specific LCSC code or MPN."""
        try:
            client = _component_search_client(source)
            part = client.get_part(lcsc_code_or_mpn)
        except (RuntimeError, ValueError, OSError) as exc:
            return f"Component detail lookup failed: {exc}"
        if part is None:
            return f"No component details were found for '{lcsc_code_or_mpn}'."

        price = f"${part.price:.6f}" if part.price is not None else "(n/a)"
        lines = [
            f"Component details from {source}:",
            f"- LCSC: {part.lcsc_code}",
            f"- MPN: {part.mpn}",
            f"- Package: {part.package or '(none)'}",
            f"- Description: {part.description or '(none)'}",
            f"- Stock: {part.stock:,}" if part.stock else "- Stock: not reported",
            f"- Unit price: {price}",
            f"- Basic: {'yes' if part.is_basic else 'no'}",
            f"- Preferred: {'yes' if part.is_preferred else 'no'}",
        ]
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def lib_assign_lcsc_to_symbol(reference: str, lcsc_code: str) -> str:
        """Assign an LCSC part code to a schematic symbol property."""
        normalized = normalize_lcsc_code(lcsc_code)
        update_symbol_property(reference, "LCSC", normalized)
        return f"Assigned LCSC code '{normalized}' to '{reference}'."

    @mcp.tool()
    @headless_compatible
    def lib_get_bom_with_pricing(quantity: int = 1, source: str = "jlcsearch") -> str:
        """Generate a live BOM summary with unit and extended pricing."""
        if quantity < 1:
            return "Quantity must be at least 1."
        try:
            client = _component_search_client(source)
            grouped_rows = _group_bom_rows(_schematic_component_rows())
        except (RuntimeError, ValueError, FileNotFoundError, OSError) as exc:
            return f"Live BOM generation failed: {exc}"

        if not grouped_rows:
            return "No schematic symbols were available for BOM generation."

        lines = [f"Live BOM with pricing from {source}:"]
        total_cost = 0.0
        for row in grouped_rows[: get_config().max_items_per_response]:
            references = cast(list[str], row["references"])
            part = _lookup_component(
                client,
                lcsc_code=str(row["lcsc"]),
                value=str(row["value"]),
            )
            part_label = part.lcsc_code if part is not None else "(unresolved)"
            mpn = (
                part.mpn
                if part is not None
                else (f"{row['value']} (add LCSC field; value-only matching disabled)")
            )
            stock = f"{part.stock:,}" if part is not None else "n/a"
            price = part.price if part is not None else None
            unit_price = f"${price:.6f}" if price is not None else "(n/a)"
            extended = price * len(references) * quantity if price is not None else None
            if extended is not None:
                total_cost += extended
            extended_text = f"${extended:.6f}" if extended is not None else "(n/a)"
            total_quantity = len(references) * quantity
            lines.append(
                f"- {', '.join(references)} | {part_label} | {mpn} | qty {total_quantity} | "
                f"stock {stock} | unit {unit_price} | ext {extended_text}"
            )
        if total_cost > 0:
            lines.append(f"Estimated total: ${total_cost:.6f}")
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def lib_check_stock_availability(refs: list[str], source: str = "jlcsearch") -> str:
        """Check live stock availability for the requested schematic references."""
        wanted = {ref.strip().upper() for ref in refs if ref.strip()}
        if not wanted:
            return "No references were supplied."
        try:
            client = _component_search_client(source)
            rows = _schematic_component_rows()
        except (RuntimeError, ValueError, FileNotFoundError, OSError) as exc:
            return f"Stock availability check failed: {exc}"

        matches = [row for row in rows if row["reference"].upper() in wanted]
        if not matches:
            return "None of the requested references were found in the active schematic."

        lines = [f"Stock availability from {source}:"]
        for row in matches:
            part = _lookup_component(
                client,
                lcsc_code=row["lcsc"],
                value=row["value"],
            )
            if part is None:
                lines.append(
                    f"- {row['reference']}: unresolved ({row['value']}; add an LCSC field)"
                )
                continue
            price = f"${part.price:.6f}" if part.price is not None else "(n/a)"
            lines.append(
                f"- {row['reference']}: {part.lcsc_code} | {part.mpn} | "
                f"stock {part.stock:,} | {price}"
            )
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def lib_find_alternative_parts(
        lcsc_code: str,
        tolerance_percent: float = 10.0,
        source: str = "jlcsearch",
    ) -> str:
        """Find nearby alternative parts for the supplied LCSC code."""
        try:
            client = _component_search_client(source)
            base_part = client.get_part(lcsc_code)
        except (RuntimeError, ValueError, OSError) as exc:
            return f"Alternative part search failed: {exc}"
        if base_part is None:
            return f"No base component details were found for '{lcsc_code}'."

        try:
            candidates = client.search(
                base_part.mpn or base_part.lcsc_code,
                package=base_part.package or None,
                only_basic=base_part.is_basic,
                limit=20,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            return f"Alternative part search failed: {exc}"

        max_price = None
        if base_part.price is not None:
            max_price = base_part.price * (1.0 + tolerance_percent / 100.0)

        alternatives = [
            item
            for item in candidates
            if item.lcsc_code != base_part.lcsc_code
            and item.stock > 0
            and (max_price is None or item.price is None or item.price <= max_price)
        ]
        ordered = _sort_component_results(alternatives, sort_by="price")
        return _format_component_lines(
            f"Alternative parts for {base_part.lcsc_code} from {source} ({len(ordered)} total):",
            ordered,
            max_items=10,
        )

    @mcp.tool()
    @headless_compatible
    def lib_search_passives(
        kind: str,
        value: str,
        package: str = "",
        min_voltage: float = 0.0,
        max_tolerance_percent: float = 0.0,
        dielectric: str = "",
        max_results: int = 8,
    ) -> str:
        """Find a resistor or ceramic capacitor on LCSC / JLCPCB by its value.

        Use this instead of lib_search_components for passives: the keyword search
        rarely finds an exact value, this one looks the value up directly. JLCPCB
        basic parts are listed first, then by stock.

        Args:
            kind: "resistor" or "capacitor".
            value: The value, e.g. "100nF", "2.2uF", "715k", "30.1k", "10R".
            package: Package size, e.g. "0603", "1206". Empty for any.
            min_voltage: Lowest acceptable voltage rating (capacitors).
            max_tolerance_percent: Highest acceptable tolerance, e.g. 1 for 1 %.
            dielectric: Capacitor dielectric to require, e.g. "X7R".
            max_results: How many parts to list.

        Returns:
            One line per part: LCSC number, manufacturer part number, description,
            stock, basic or extended, unit price.
        """
        client = JLCSearchClient()
        try:
            matches = client.search_passives(
                kind.strip().casefold(),
                value,
                package=package,
                min_voltage=min_voltage,
                max_tolerance_percent=max_tolerance_percent,
                dielectric=dielectric,
                limit=max_results,
            )
        except ValueError as exc:
            return f"Search not run: {exc}"
        except OSError as exc:
            return f"The parts search service could not be reached: {exc}"
        if not matches:
            return f"No {kind} of {value} matched (package {package or 'any'})."
        lines = [f"{kind.capitalize()} matches for {value} ({len(matches)} shown):"]
        for record, _row in matches:
            stock = f"{record.stock:,}" if record.stock else "not reported"
            price = f"${record.price:.4f}" if record.price is not None else "n/a"
            lines.append(
                f"- {record.lcsc_code} | {record.mpn} | {record.description[:70]} | "
                f"stock {stock} | {'basic' if record.is_basic else 'extended'} | {price}"
            )
        return "\n".join(lines)

    @mcp.tool()
    @headless_compatible
    def lib_import_lcsc_part(lcsc_id: str, library: str, name: str = "") -> str:
        """Bring an LCSC part's symbol, footprint and 3D model into a project library.

        Uses easyeda2kicad to convert the part's EasyEDA drawing. The result is
        community-drawn data: check the symbol's pins and the footprint against the
        datasheet before relying on it (lib_get_symbol_info, ds_page_image).

        Args:
            lcsc_id: LCSC part number, e.g. "C2040".
            library: Project library to add to (letters, digits, . _ + -). The symbol goes
                in ``<project>/libs/<library>.kicad_sym``, footprints in
                ``libs/<library>.pretty`` and 3D models in ``libs/<library>.3dshapes``; the
                library is listed in the project's library tables.
            name: Symbol name to use. Defaults to the part's own name with characters KiCad
                names cannot hold replaced by "_".

        Returns:
            The symbol and footprint names to place, or an error message.
        """
        import shutil
        import subprocess  # noqa: S404 - runs the pinned easyeda2kicad and kicad-cli only
        import sys
        import tempfile

        from ..utils import project_library

        cfg = get_config()
        if cfg.project_dir is None:
            return "No active project is configured."
        code = lcsc_id.strip().upper()
        if not re.fullmatch(r"C\d+", code):
            return f"'{lcsc_id}' is not an LCSC part number (expected the form C12345)."
        try:
            project_library.check_library_name(library)
        except ValueError as exc:
            return str(exc)
        try:
            import easyeda2kicad  # noqa: F401
        except ImportError:
            return (
                "easyeda2kicad is not installed. Install it in the kicad-mcp environment: "
                "pip install 'kicad-mcp-pro[lcsc]'"
            )

        with tempfile.TemporaryDirectory(prefix="lcsc-import-") as tmp:
            base = Path(tmp) / "imp"
            try:
                run = subprocess.run(  # noqa: S603 - fixed argv, validated part number
                    [
                        sys.executable,
                        "-m",
                        "easyeda2kicad",
                        "--full",
                        "--lcsc_id",
                        code,
                        "--output",
                        str(base),
                    ],  # fmt: skip
                    capture_output=True,
                    text=True,
                    timeout=180,
                    cwd=tmp,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return f"easyeda2kicad could not be run: {exc}"
            sym_file = base.with_suffix(".kicad_sym")
            pretty = base.with_suffix(".pretty")
            if not sym_file.exists():
                detail = (run.stdout + run.stderr).strip().splitlines()[-3:]
                return f"No symbol was produced for {code}: " + " ".join(detail)

            # Let KiCad rewrite the older file formats easyeda2kicad emits.
            cli = cfg.kicad_cli
            if cli is not None and Path(cli).exists():
                for args in (["sym", "upgrade", str(sym_file)], ["fp", "upgrade", str(pretty)]):
                    subprocess.run(  # noqa: S603
                        [str(cli), *args], capture_output=True, timeout=120, check=False
                    )

            footprints = sorted(pretty.glob("*.kicad_mod")) if pretty.is_dir() else []
            models_dir = base.with_suffix(".3dshapes")
            model_target = cfg.project_dir / project_library.LIBS_DIRNAME / f"{library}.3dshapes"
            if models_dir.is_dir():
                model_target.mkdir(parents=True, exist_ok=True)
                for model in models_dir.iterdir():
                    shutil.copy2(model, model_target / model.name)

            footprint_names: list[str] = []
            try:
                for fp_file in footprints:
                    text = fp_file.read_text(encoding="utf-8", errors="ignore")
                    text = text.replace(
                        str(models_dir),
                        f"${{KIPRJMOD}}/{project_library.LIBS_DIRNAME}/{library}.3dshapes",
                    )
                    fp_name = project_library.safe_name(fp_file.stem)
                    text = re.sub(
                        r'^\((footprint|module)\s+(?:"[^"]*"|\S+)',
                        lambda match, n=fp_name: f'({match.group(1)} "{n}"',
                        text,
                        count=1,
                    )
                    project_library.add_footprint(cfg.project_dir, library, fp_name, text)
                    footprint_names.append(fp_name)

                source_name, block = project_library.first_symbol(
                    sym_file.read_text(encoding="utf-8", errors="ignore")
                )
                symbol_name = project_library.safe_name(name or source_name)
                block = project_library.rename_symbol_block(block, source_name, symbol_name)
                fields = {"LCSC": code}
                if footprint_names:
                    fields["Footprint"] = f"{library}:{footprint_names[0]}"
                block = project_library.set_symbol_fields(block, fields)
                lib_file = project_library.add_symbol_block(
                    cfg.project_dir, library, symbol_name, block
                )
            except ValueError as exc:
                return f"Import of {code} failed: {exc}"

        pins = len(re.findall(r"\(pin\s", block))
        footprint_text = (
            ", ".join(f"{library}:{fp}" for fp in footprint_names) or "none (not available)"
        )
        return (
            f"Imported {code} as {library}:{symbol_name} ({pins} pins) into {lib_file}\n"
            f"Footprint: {footprint_text}\n"
            "Check the pins and the footprint against the datasheet before use."
        )

    @mcp.tool()
    @headless_compatible
    def lib_recommend_part(
        category: str,
        requirements: dict[str, Any],
        package: str = "",
        only_basic: bool = True,
        source: str = "jlcsearch",
        max_results: int = 10,
    ) -> str:
        """Recommend a purchasable part given electrical requirements.

        Args:
            category: Component category keyword to search (e.g. "LDO regulator",
                "N-channel MOSFET", "ferrite bead", "ESD protection").
            requirements: Dict of electrical parameter hints used for post-search
                filtering. Common keys: ``voltage_v``, ``current_a``, ``vgs_v``,
                ``rds_on_mohm``, ``psrr_db``, ``capacitance_uf``, ``resistance_ohm``.
                Values can be numbers (min) or ``{"min": x, "max": y}`` dicts.
            package: Optional SMD package filter (e.g. "SOT-23", "SOIC-8").
            only_basic: Prefer JLCPCB basic parts (lower assembly cost).
            source: Parts source: ``"jlcsearch"``, ``"nexar"``, or ``"digikey"``.
            max_results: Maximum number of recommendations to return.

        Returns:
            Ranked list of part recommendations with LCSC code, MPN, package, price.
        """
        try:
            client = _component_search_client(source)
            results = client.search(
                category,
                package=package or None,
                only_basic=only_basic,
                limit=50,
            )
        except (RuntimeError, ValueError, OSError) as exc:
            return f"Part recommendation search failed: {exc}"

        filtered = [r for r in results if r.stock > 0]

        # Requirements filter — extract numbers from description and check constraints.
        # Keys follow a convention: suffix _v (voltage), _a (current), _db (decibels),
        # _mohm (milli-ohm), _uf (microfarad), _ohm (ohm), _mhz (MHz), _khz (kHz).
        # A value can be a scalar (treated as minimum) or {"min": x, "max": y}.
        import re as _re

        num_re = _re.compile(r"[-+]?\d+(?:\.\d+)?(?:e[-+]?\d+)?")

        def _extract_numbers(text: str) -> list[float]:
            return [float(m) for m in num_re.findall(text.lower())]

        def _unit_scale(key: str) -> float:
            """Convert requirement value to the same unit found in descriptions."""
            key = key.lower()
            if key.endswith("_mohm"):
                return 0.001  # milli-ohm -> ohm for description matching
            if key.endswith("_uf"):
                return 1.0
            if key.endswith("_nf"):
                return 0.001
            if key.endswith("_pf"):
                return 1e-6
            if key.endswith("_mhz"):
                return 1.0
            if key.endswith("_khz"):
                return 0.001
            return 1.0  # _v, _a, _db, _ohm need no scaling

        def _matches(r: ComponentRecord) -> bool:
            if not requirements:
                return True
            desc = (r.description or "").lower()
            nums = _extract_numbers(desc)
            for key, val in requirements.items():
                scale = _unit_scale(key)
                if isinstance(val, dict):
                    lo = float(val.get("min", float("-inf"))) * scale
                    hi = float(val.get("max", float("inf"))) * scale
                    # Pass if any number in the description falls within [lo, hi]
                    if not any(lo <= n <= hi for n in nums):
                        return False
                elif isinstance(val, int | float):
                    target = float(val) * scale
                    # Pass if any number in the description is >= target (treat as minimum)
                    if nums and not any(n >= target * 0.8 for n in nums):
                        # 20% tolerance to handle rounding in descriptions
                        return False
                # String values are ignored by numeric filter (let agent decide)
            return True

        matched = [r for r in filtered if _matches(r)]
        ordered = _sort_component_results(matched, sort_by="price")[:max_results]

        lines = [f"Part recommendations for '{category}' (source={source}):"]
        if requirements:
            req_str = ", ".join(f"{k}={v}" for k, v in list(requirements.items())[:5])
            lines.append(f"Requirements: {req_str}")
        if not ordered:
            lines.append("No matching parts found. Try broadening the category or requirements.")
        else:
            lines.extend(
                [
                    "",
                    "Use lib_bind_part_to_symbol() to assign the chosen part to a schematic ref.",
                ]
            )
        return _format_component_lines("\n".join(lines), ordered, max_items=max_results)

    @mcp.tool()
    @headless_compatible
    def lib_bind_part_to_symbol(
        sym_ref: str,
        lcsc_code_or_mpn: str,
        auto_assign_footprint: bool = True,
        source: str = "jlcsearch",
    ) -> str:
        """Assign a live part (LCSC/MPN) to a schematic symbol and optionally its footprint.

        This is the recommended tool for closing the part-selection loop after
        lib_recommend_part() or lib_search_components() returns a suitable part.

        Args:
            sym_ref: Schematic reference designator (e.g. "U1", "C4").
            lcsc_code_or_mpn: LCSC part code or manufacturer part number.
            auto_assign_footprint: If True, attempts to assign the footprint from
                the live part data to the symbol. Requires the schematic backend.
            source: Parts source for detail lookup.

        Returns:
            Confirmation of LCSC/MPN assignment and footprint status.
        """
        try:
            client = _component_search_client(source)
            part = client.get_part(lcsc_code_or_mpn)
        except (RuntimeError, ValueError, OSError) as exc:
            return f"Part lookup failed: {exc}"

        if part is None:
            return f"No part found for '{lcsc_code_or_mpn}' on {source}."

        # Assign LCSC code
        try:
            update_symbol_property(sym_ref, "LCSC", part.lcsc_code)
            update_symbol_property(sym_ref, "MPN", part.mpn or "")
        except Exception as exc:
            return f"Could not update schematic properties for '{sym_ref}': {exc}"

        lines = [
            f"Bound '{lcsc_code_or_mpn}' to {sym_ref}:",
            f"- LCSC: {part.lcsc_code}",
            f"- MPN: {part.mpn or '(n/a)'}",
            f"- Description: {part.description or '(n/a)'}",
            f"- Package: {part.package or '(n/a)'}",
        ]

        if auto_assign_footprint and part.package:
            # Try to find a matching footprint in the library index
            fp_assigned = False
            fp_assign_error = ""
            try:
                # Map common package strings to KiCad footprint search terms
                pkg_map = {
                    "SOT-23": "SOT-23",
                    "SOT-223": "SOT-223",
                    "SOIC-8": "SOIC-8_3.9x4.9mm_P1.27mm",
                    "SSOP-20": "SSOP-20_4.4x6.5mm_P0.65mm",
                }
                hint = pkg_map.get(part.package.upper(), part.package)
                update_symbol_property(sym_ref, "Footprint", hint)
                fp_assigned = True
            except Exception as exc:
                fp_assign_error = str(exc)

            if fp_assigned:
                lines.append(f"- Footprint hint: {part.package} (assigned to symbol)")
            else:
                error_suffix = (
                    f" (automatic assignment failed: {fp_assign_error})" if fp_assign_error else ""
                )
                lines.append(
                    f"- Footprint hint: {part.package} — "
                    "run lib_generate_footprint_ipc7351() or lib_assign_footprint() manually."
                    f"{error_suffix}"
                )
        elif auto_assign_footprint:
            lines.append(
                "- Footprint: package info unavailable — run lib_assign_footprint() manually."
            )

        return "\n".join(lines)
