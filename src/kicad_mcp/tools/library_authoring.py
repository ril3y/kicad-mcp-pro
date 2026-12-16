"""Library authoring tools: pins, custom and derived symbols, generated footprints."""

from __future__ import annotations

import json
import re
from typing import Any

from mcp.server.fastmcp import FastMCP

from ..config import get_config
from ..utils import symbol_library
from ..utils.sexpr import _sexpr_string
from ..utils.sym_lib_editor import (
    dump_sym_lib,
    find_pin,
    find_symbol,
    load_sym_lib,
    set_pin_name,
    set_pin_type,
    validate_via_kicad_cli,
)
from . import _schematic_hardening as hardening
from .library_index import _library_text, _resolve_symbol_library_path
from .metadata import headless_compatible


def register(mcp: FastMCP) -> None:
    """Register the library authoring tools."""

    @mcp.tool()
    @headless_compatible
    def lib_set_pin_types(
        symbol_name: str,
        pin_types: dict[str, str],
        library: str = "",
        library_path: str = "",
    ) -> str:
        """Set the electrical type of many pins of a library symbol in one call.

        For symbols brought in with lib_import_lcsc_part, whose pins are all
        "unspecified": ERC then warns on every connection and cannot tell a driven
        net from an undriven one. Place the symbol after this, or delete and place
        it again, so the schematic holds the corrected copy.

        Args:
            symbol_name: Symbol in the library, e.g. "LT3964RUHE-1".
            pin_types: Pin number to type, e.g. {"5": "power_out", "7": "input"}.
                Types: input, output, bidirectional, tri_state, passive, free,
                unspecified, power_in, power_out, open_collector, open_emitter,
                no_connect.
            library: Library name from the project's sym-lib-table.
            library_path: Or the path of a .kicad_sym file.
        """
        try:
            lib_file = _resolve_symbol_library_path(library, library_path)
            tree = load_sym_lib(lib_file)
        except (FileNotFoundError, ValueError) as exc:
            return f"Could not read the library: {exc}"
        symbol_node = find_symbol(tree, symbol_name)
        if symbol_node is None:
            return f"Symbol '{symbol_name}' was not found in {lib_file.name}."
        allowed = {
            "input", "output", "bidirectional", "tri_state", "passive", "free", "unspecified",
            "power_in", "power_out", "open_collector", "open_emitter", "no_connect",
        }  # fmt: skip
        unknown = sorted(set(pin_types.values()) - allowed)
        if unknown:
            return f"Unknown pin type(s): {', '.join(unknown)}. Nothing changed."
        missing = [number for number in pin_types if find_pin(symbol_node, number) is None]
        if missing:
            return f"No such pin(s) on '{symbol_name}': {', '.join(missing)}. Nothing changed."
        changed = 0
        try:
            for number, pin_type in pin_types.items():
                changed += bool(set_pin_type(find_pin(symbol_node, number), pin_type))
        except ValueError as exc:
            return f"{exc} Nothing changed."
        if not changed:
            return f"No change: all {len(pin_types)} pin(s) already have these types."
        new_text = dump_sym_lib(tree)
        cfg = get_config()
        ok, msg = validate_via_kicad_cli(new_text, cfg.kicad_cli)
        if not ok:
            return f"Refusing to write: kicad-cli validation failed.\n  {msg}"
        try:
            hardening.raise_if_locked(lib_file, None)
            backup_path = hardening.create_backup(lib_file, "lib_set_pin_types")
        except hardening.HardeningError as exc:
            return json.dumps(exc.to_payload(), ensure_ascii=False)
        try:
            lib_file.write_text(new_text, encoding="utf-8", newline="")
        except OSError as exc:
            hardening.restore_backup(backup_path, lib_file)
            return f"Could not write the library; restored it: {exc}"
        return f"Set the type of {changed} pin(s) on '{symbol_name}' in {lib_file.name}."

    @mcp.tool()
    @headless_compatible
    def lib_set_pin_name(
        symbol_name: str,
        pin_number: str,
        new_name: str,
        library: str = "",
        library_path: str = "",
        new_type: str = "",
        dry_run: bool = False,
    ) -> str:
        """Rename a pin (and optionally retype it) inside a .kicad_sym file.

        Edits the library file directly through an S-expression parser
        (no regex on raw bytes) and validates the result with
        ``kicad-cli sym upgrade --force`` before persisting, so the
        file always remains structurally valid for KiCad. Targets
        easyeda2kicad-imported symbols whose pin names default to bare
        numerics (``"1"`` ... ``"8"``); after renaming the schematic
        instances will pick up the new names on next reload.

        Supply either ``library`` (name, resolved via the project
        sym-lib-table with env-var expansion) or ``library_path``
        (absolute path to a .kicad_sym file). ``new_type`` is optional
        and accepts the KiCad pin types (``passive``, ``input``,
        ``output``, ``power_in``, ``power_out``, etc.). ``dry_run=True``
        validates the rewrite without writing.

        A ``<file>.bak-pre-rename`` backup is written next to the
        library before any mutation; restoring is a single file copy.
        """
        try:
            lib_file = _resolve_symbol_library_path(library, library_path)
        except (FileNotFoundError, ValueError) as exc:
            return f"Could not resolve library: {exc}"

        try:
            tree = load_sym_lib(lib_file)
        except (FileNotFoundError, ValueError) as exc:
            return f"Library parse failed: {exc}"

        symbol_node = find_symbol(tree, symbol_name)
        if symbol_node is None:
            return f"Symbol '{symbol_name}' was not found in {lib_file.name}."

        pin_node = find_pin(symbol_node, pin_number)
        if pin_node is None:
            return (
                f"Pin '{pin_number}' was not found in symbol '{symbol_name}'. "
                "Confirm the pin number against the datasheet."
            )

        changed_name = set_pin_name(pin_node, new_name)
        changed_type = False
        if new_type:
            changed_type = set_pin_type(pin_node, new_type)

        if not (changed_name or changed_type):
            return (
                f"No change: pin {pin_number} on '{symbol_name}' already has "
                f"name='{new_name}'" + (f", type='{new_type}'" if new_type else "") + "."
            )

        new_text = dump_sym_lib(tree)

        cfg = get_config()
        ok, msg = validate_via_kicad_cli(new_text, cfg.kicad_cli)
        if not ok:
            return (
                f"Refusing to write: kicad-cli validation failed.\n  {msg}\nLibrary file untouched."
            )

        if dry_run:
            return (
                f"dry-run OK: pin {pin_number} on '{symbol_name}' would be "
                f"renamed to '{new_name}'"
                + (f" and retyped to '{new_type}'" if changed_type else "")
                + f". Validated via kicad-cli ({msg or 'no output'})."
            )

        # Hardening — refuse to mutate if the symbol editor (or any KiCad
        # editor that locks the library file) is holding it open, and
        # create a timestamped backup so we can restore on a failed
        # post-write validation pass.  Mirrors the schematic-write
        # hardening added after the 2026-05-19 incident.
        try:
            hardening.raise_if_locked(lib_file, None)
            backup_path = hardening.create_backup(lib_file, "lib_set_pin_name")
        except hardening.HardeningError as exc:
            return json.dumps(exc.to_payload(), ensure_ascii=False)

        try:
            lib_file.write_text(new_text, encoding="utf-8", newline="")
        except OSError as exc:
            hardening.restore_backup(backup_path, lib_file)
            return f"Refusing to leave a half-written library file: {exc}"

        # kicad-cli already validated the in-memory text above; we still
        # re-run a sym-upgrade pass against the persisted file to catch
        # any disk-side surprises.  On failure restore from the backup.
        re_ok, re_msg = validate_via_kicad_cli(
            lib_file.read_text(encoding="utf-8"),
            cfg.kicad_cli,
        )
        if not re_ok:
            hardening.restore_backup(backup_path, lib_file)
            return (
                "Post-write kicad-cli validation failed; restored from "
                f"backup {backup_path.name}.\n  {re_msg}"
            )

        summary = (
            f"Renamed pin {pin_number} on '{symbol_name}' to '{new_name}'"
            + (f" (type='{new_type}')" if changed_type else "")
            + f" in {lib_file.name}. Backup: {backup_path.name}."
        )
        return summary

    @mcp.tool()
    @headless_compatible
    def lib_create_custom_symbol(name: str, pins: list[dict[str, Any]]) -> str:
        """Create a simple custom symbol in the active project directory."""
        cfg = get_config()
        if cfg.project_dir is None:
            return "No active project is configured."

        library_file = cfg.project_dir / "custom_symbols.kicad_sym"
        if library_file.exists():
            content = library_file.read_text(encoding="utf-8", errors="ignore")
        else:
            content = '(kicad_symbol_lib (version 20250316) (generator "kicad-mcp-pro"))\n'

        pin_blocks = []
        x = 0.0
        y = 0.0
        for index, pin in enumerate(pins, start=1):
            pin_number = str(pin.get("number", index))
            pin_name = str(pin.get("name", f"PIN{index}"))
            pin_blocks.append(
                "\t\t(pin passive line\n"
                f"\t\t\t(at {x} {y} 180)\n"
                "\t\t\t(length 2.54)\n"
                f"\t\t\t(name {_sexpr_string(pin_name)} "
                "(effects (font (size 1.27 1.27))))\n"
                f"\t\t\t(number {_sexpr_string(pin_number)} "
                "(effects (font (size 1.27 1.27))))\n"
                "\t\t)\n"
            )
            y -= 2.54

        symbol_block = (
            f"\t(symbol {_sexpr_string(name)}\n"
            '\t\t(property "Reference" "U" (id 0) (at 0 5.08 0) '
            "(effects (font (size 1.27 1.27))))\n"
            f'\t\t(property "Value" {_sexpr_string(name)} (id 1) (at 0 -5.08 0) '
            "(effects (font (size 1.27 1.27))))\n" + "".join(pin_blocks) + "\t)\n"
        )
        if content.rstrip().endswith(")"):
            content = content.rstrip()[:-1] + f"\n{symbol_block})\n"
        else:
            content += symbol_block
        library_file.write_text(content, encoding="utf-8")
        return f"Created custom symbol '{name}' in {library_file}."

    @mcp.tool()
    @headless_compatible
    def lib_generate_footprint_ipc7351(
        package: str,
        density: str = "B",
        pin_count: int | None = None,
        pitch_mm: float | None = None,
        body_l_mm: float | None = None,
        body_w_mm: float | None = None,
        rows: int = 1,
        exposed_pad_mm: float | None = None,
        ball_diameter_mm: float | None = None,
        output_path: str = "",
    ) -> str:
        """Generate an IPC-7351B compliant KiCad footprint (.kicad_mod) and save it.

        Supported packages: 0201, 0402, 0603, 0805, 1206, 1210, 2512 (chip passives),
        SOT-23, SOIC, SOP, SSOP, TSSOP (dual SMD), QFP, LQFP, TQFP (quad flat),
        QFN, DFN (no-lead), BGA (ball grid array), PinHeader (through-hole).

        Args:
            package: Package family name (case-insensitive).
            density: IPC-7351B density level: A (generous), B (nominal), C (compact).
            pin_count: Number of leads / balls (required for multi-lead packages).
            pitch_mm: Lead pitch in mm.
            body_l_mm: Body length in mm.
            body_w_mm: Body width in mm (QFP only; defaults to body_l_mm).
            rows: BGA rows or PinHeader row count (1 or 2).
            exposed_pad_mm: Exposed pad size for QFN in mm.
            ball_diameter_mm: BGA ball diameter in mm.
            output_path: Optional relative path inside output_dir. Defaults to
                ``footprints/<package>.kicad_mod``.

        Returns:
            Confirmation with the saved file path, or an error message.
        """
        from ..utils.footprint_gen import generate_footprint

        if density not in ("A", "B", "C"):
            return f"Invalid density '{density}'. Must be A, B, or C."

        try:
            sexpr = generate_footprint(
                package,
                pin_count=pin_count,
                pitch_mm=pitch_mm,
                body_l_mm=body_l_mm,
                body_w_mm=body_w_mm,
                density=density,  # type: ignore[arg-type]
                rows=rows,
                exposed_pad_mm=exposed_pad_mm,
                ball_diameter_mm=ball_diameter_mm,
            )
        except ValueError as exc:
            return f"Footprint generation failed: {exc}"

        cfg = get_config()
        if output_path:
            out_file = cfg.resolve_within_project(output_path)
        else:
            out_dir = (cfg.output_dir or cfg.project_dir / "output") / "footprints"  # type: ignore[operator]
            out_dir.mkdir(parents=True, exist_ok=True)
            safe_name = package.upper().replace("/", "_").replace(" ", "_")
            if pin_count:
                safe_name += f"-{pin_count}"
            out_file = out_dir / f"{safe_name}.kicad_mod"

        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(sexpr, encoding="utf-8")
        return (
            f"Footprint saved to {out_file}\n"
            f"Package: {package}, Density: {density}"
            + (f", {pin_count} pins" if pin_count else "")
            + (f", {pitch_mm:.2f}mm pitch" if pitch_mm else "")
        )

    @mcp.tool()
    @headless_compatible
    def lib_generate_symbol_from_pintable(
        name: str,
        pins: list[dict[str, Any]],
        reference_prefix: str = "U",
        description: str = "",
        datasheet: str = "",
        footprint_hint: str = "",
        output_path: str = "",
        library: str = "",
        fields: dict[str, str] | None = None,
    ) -> str:
        """Generate a KiCad symbol (.kicad_sym) from a pin table and save it.

        Pass ``library`` to make the symbol placeable: it is then added to the project
        library ``<project>/libs/<library>.kicad_sym`` (replacing an older symbol of the
        same name) and the library is listed in the project's ``sym-lib-table``, so
        ``sch_add_symbol(library, name, ...)`` finds it. KiCad reads that table when it
        opens the project; reopen the project after the first symbol of a new library.

        Each pin dict must contain:
            ``number`` (str | int), ``name`` (str).
        Optional per-pin keys:
            ``pin_type`` (input/output/bidirectional/passive/power_in/power_out/…),
            ``side`` (left/right/top/bottom), ``unit`` (int ≥ 1).

        Args:
            name: Symbol name, used as both the library entry and the default value.
            pins: List of pin specification dicts.
            reference_prefix: Ref-des prefix (U, J, Q, R, …).
            description: Short human description.
            datasheet: Datasheet URL or path.
            footprint_hint: Default footprint (e.g. "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm").
            output_path: Optional relative path inside output_dir. Defaults to
                ``symbols/<name>.kicad_sym``. Ignored when ``library`` is given.
            library: Project library name to add the symbol to (letters, digits, . _ + -).
            fields: Extra hidden fields for the part, e.g. {"MPN": "...", "Manufacturer": "..."}.

        Returns:
            Confirmation with the saved file path, or an error message.
        """
        from ..utils import project_library
        from ..utils.symbol_gen import PinSpec, generate_symbol

        pin_specs: list[PinSpec] = []
        for raw in pins:
            try:
                pin_specs.append(
                    PinSpec(
                        number=raw["number"],
                        name=raw["name"],
                        pin_type=raw.get("pin_type", "bidirectional"),
                        side=raw.get("side", "left"),
                        unit=int(raw.get("unit", 1)),
                    )
                )
            except (KeyError, ValueError) as exc:
                return f"Invalid pin specification: {exc} — raw: {raw}"

        try:
            sexpr = generate_symbol(
                name,
                pin_specs,
                reference_prefix=reference_prefix,
                description=description,
                datasheet=datasheet,
                footprint_hint=footprint_hint,
            )
        except Exception as exc:
            return f"Symbol generation failed: {exc}"
        if fields:
            sexpr = project_library.set_symbol_fields(sexpr, fields)

        cfg = get_config()
        if library:
            if cfg.project_dir is None:
                return "No active project is configured."
            try:
                lib_file = project_library.add_symbol(cfg.project_dir, library, name, sexpr)
            except ValueError as exc:
                return f"Symbol was not saved: {exc}"
            return (
                f"Symbol {library}:{name} saved to {lib_file}\n"
                f"Pins: {len(pin_specs)}, Ref prefix: {reference_prefix}\n"
                "The library is listed in the project sym-lib-table. If KiCad already had "
                "the project open before this library existed, reopen the project."
            )
        if output_path:
            out_file = cfg.resolve_within_project(output_path)
        else:
            out_dir = (cfg.output_dir or cfg.project_dir / "output") / "symbols"  # type: ignore[operator]
            out_dir.mkdir(parents=True, exist_ok=True)
            safe_name = name.replace(" ", "_").replace("/", "_")
            out_file = out_dir / f"{safe_name}.kicad_sym"

        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(sexpr, encoding="utf-8")
        return (
            f"Symbol saved to {out_file}\n"
            f"Name: {name}, Pins: {len(pin_specs)}, Ref prefix: {reference_prefix}"
        )

    @mcp.tool()
    @headless_compatible
    def lib_derive_part(
        base_library: str,
        base_symbol: str,
        name: str,
        library: str,
        value: str = "",
        footprint: str = "",
        mpn: str = "",
        manufacturer: str = "",
        description: str = "",
        datasheet: str = "",
        fields: dict[str, str] | None = None,
    ) -> str:
        """Make a ready-to-place part in a project library from a stock symbol.

        Copies a stock symbol (for example Device:C) under a new name with its value,
        footprint and part number already filled in, so the placed part needs no
        changes. Prefer this to passing ``value`` or ``footprint`` to
        ``sch_add_symbol``: on KiCad 11, changing those on a placed symbol over IPC
        makes KiCad replace the part's library link with a private copy ("C_1"), which
        ERC then reports.

        Args:
            base_library: Stock library of the symbol to copy, e.g. "Device".
            base_symbol: Symbol to copy, e.g. "C". It must not itself be a derived symbol.
            name: Name of the new part (letters, digits, . _ + -), e.g. "C_100nF_100V_0603".
            library: Project library to put it in; created and listed in the project's
                ``sym-lib-table`` when needed. Place it as ``library:name``.
            value: Value text shown on the schematic. Defaults to ``name``.
            footprint: Footprint as ``library:name``.
            mpn: Manufacturer part number, stored in the field "MPN".
            manufacturer: Stored in the field "Manufacturer".
            description: Replaces the symbol description when given.
            datasheet: Datasheet link.
            fields: Any further hidden fields, name to text.

        Returns:
            The part's ``library:name`` and where it was saved, or an error message.
        """
        from ..utils import project_library

        cfg = get_config()
        if cfg.project_dir is None:
            return "No active project is configured."
        content = _library_text(base_library)
        if content is None:
            return f"Symbol library '{base_library}' was not found."
        try:
            chain = symbol_library.base_chain(content, base_symbol)
        except KeyError as exc:
            if exc.args[0] == base_symbol:
                return f"Symbol '{base_library}:{base_symbol}' was not found."
            return f"'{base_symbol}' derives from {exc.args[0]!r}, which is missing."
        # A derived stock symbol holds only properties; graphics and pins are in its base.
        base_symbol_used = chain[-1]
        base_block = symbol_library.symbol_block(content, base_symbol_used) or ""
        inherited: dict[str, str] = {}
        for link in reversed(chain[:-1]):
            link_block = symbol_library.symbol_block(content, link) or ""
            for prop in ("Description", "Datasheet", "ki_keywords", "ki_fp_filters"):
                found = re.search(rf'\(property\s+"{prop}"\s+"((?:\\.|[^"\\])*)"', link_block)
                if found and found.group(1):
                    inherited[prop] = found.group(1)

        wanted = {**inherited, "Value": value or name}
        for field, text in (
            ("Footprint", footprint),
            ("Datasheet", datasheet),
            ("Description", description),
            ("MPN", mpn),
            ("Manufacturer", manufacturer),
        ):
            if text:
                wanted[field] = text
        wanted.update(fields or {})
        try:
            block = project_library.derive_symbol_block(base_block, base_symbol_used, name)
            block = project_library.set_symbol_fields(block, wanted)
            lib_file = project_library.add_symbol_block(cfg.project_dir, library, name, block)
        except ValueError as exc:
            return f"Part was not created: {exc}"
        summary = ", ".join(
            f"{field}={text}" for field, text in wanted.items() if not field.startswith("ki_")
        )
        via = f", base symbol {base_symbol_used}" if base_symbol_used != base_symbol else ""
        return (
            f"Part {library}:{name} saved to {lib_file} (from {base_library}:{base_symbol}{via})\n"
            f"{summary}\n"
            "If KiCad had the project open before this library existed, reopen the project."
        )

    @mcp.tool()
    @headless_compatible
    def lib_generate_footprint_from_pads(
        name: str,
        pads: list[dict[str, Any]],
        body_w_mm: float,
        body_h_mm: float,
        library: str,
        description: str = "",
        tags: str = "",
        paste_apertures: list[dict[str, Any]] | None = None,
        courtyard_margin_mm: float = 0.25,
    ) -> str:
        """Create a surface-mount footprint from a table of pad rectangles.

        For packages whose land pattern is not a regular row or grid, such as TI's
        VQFN-HR. Take the numbers from the datasheet's land pattern drawing.

        Coordinates are in mm from the package centre, seen from the top of the board,
        x to the right and y DOWN. A datasheet drawing that shows pin 1 at the top left
        with y up needs its y values negated.

        Args:
            name: Footprint name (letters, digits, . _ + -).
            pads: One dict per rectangle: ``number``, ``x_mm``, ``y_mm`` (centre),
                ``w_mm``, ``h_mm``; optional ``corner_radius_mm`` and ``paste`` (default
                true). Rectangles that share a number and overlap form one L- or
                T-shaped land. List pin 1 first: the pin 1 mark goes beside it.
            body_w_mm: Package body size along x.
            body_h_mm: Package body size along y.
            library: Project footprint library. The footprint is written to
                ``<project>/libs/<library>.pretty/<name>.kicad_mod`` and the library is
                listed in the project's ``fp-lib-table``; use it as ``library:name``.
            description: Text for the footprint description; cite the datasheet page.
            tags: Search keywords.
            paste_apertures: Extra stencil openings (``x_mm``, ``y_mm``, ``w_mm``,
                ``h_mm``) for lands whose paste pattern differs from the copper. Give
                those lands ``paste: false``.
            courtyard_margin_mm: Clearance from pads and body to the courtyard.

        Returns:
            The saved path and a summary, or an error message.
        """
        from ..utils import project_library
        from ..utils.footprint_gen import generate_footprint_from_pads

        cfg = get_config()
        if cfg.project_dir is None:
            return "No active project is configured."
        try:
            sexpr = generate_footprint_from_pads(
                name,
                pads,
                body_w_mm,
                body_h_mm,
                description=description,
                tags=tags,
                paste_apertures=paste_apertures,
                courtyard_margin_mm=courtyard_margin_mm,
            )
            fp_file = project_library.add_footprint(cfg.project_dir, library, name, sexpr)
        except (ValueError, TypeError) as exc:
            return f"Footprint generation failed: {exc}"
        numbers = sorted({str(pad["number"]) for pad in pads}, key=lambda n: (len(n), n))
        return (
            f"Footprint {library}:{name} saved to {fp_file}\n"
            f"Pad numbers: {', '.join(numbers)} ({len(pads)} rectangles, "
            f"{len(paste_apertures or [])} extra paste openings)\n"
            "The library is listed in the project fp-lib-table."
        )
