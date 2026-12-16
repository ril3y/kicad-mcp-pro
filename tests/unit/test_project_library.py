"""Project-local libraries and the pad-table footprint generator."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_mcp.utils import project_library
from kicad_mcp.utils.footprint_gen import generate_footprint_from_pads
from kicad_mcp.utils.symbol_gen import PinSpec, generate_symbol


def _symbol(name: str, pin_name: str = "IN") -> str:
    return generate_symbol(name, [PinSpec(number="1", name=pin_name)])


def test_add_symbol_creates_library_and_lists_it(tmp_path: Path) -> None:
    lib_file = project_library.add_symbol(tmp_path, "Parts", "ABC1", _symbol("ABC1"))

    assert lib_file == tmp_path / "libs" / "Parts.kicad_sym"
    text = lib_file.read_text(encoding="utf-8")
    assert text.count("(kicad_symbol_lib") == 1
    assert '(symbol "ABC1"' in text
    assert text.count("(") == text.count(")")
    table = (tmp_path / "sym-lib-table").read_text(encoding="utf-8")
    assert '(name "Parts")' in table
    assert "${KIPRJMOD}/libs/Parts.kicad_sym" in table


def test_add_symbol_appends_and_replaces(tmp_path: Path) -> None:
    project_library.add_symbol(tmp_path, "Parts", "ABC1", _symbol("ABC1", "OLD"))
    project_library.add_symbol(tmp_path, "Parts", "XYZ2", _symbol("XYZ2"))
    lib_file = project_library.add_symbol(tmp_path, "Parts", "ABC1", _symbol("ABC1", "NEW"))

    text = lib_file.read_text(encoding="utf-8")
    assert text.count('(symbol "ABC1"\n') == 1
    assert '(symbol "XYZ2"' in text
    assert '"NEW"' in text
    assert '"OLD"' not in text
    assert text.count("(") == text.count(")")
    table = (tmp_path / "sym-lib-table").read_text(encoding="utf-8")
    assert table.count('(name "Parts")') == 1


def test_register_library_keeps_existing_entries(tmp_path: Path) -> None:
    (tmp_path / "fp-lib-table").write_text(
        '(fp_lib_table\n\t(version 7)\n\t(lib (name "Other") (type "KiCad") (uri "x.pretty")'
        ' (options "") (descr ""))\n)\n',
        encoding="utf-8",
    )

    assert project_library.register_library(tmp_path, "footprint", "Parts", "y.pretty") is True
    assert project_library.register_library(tmp_path, "footprint", "Parts", "y.pretty") is False

    table = (tmp_path / "fp-lib-table").read_text(encoding="utf-8")
    assert '(name "Other")' in table
    assert table.count('(name "Parts")') == 1
    assert table.count("(") == table.count(")")


def test_bad_library_name_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Invalid library name"):
        project_library.add_symbol(tmp_path, "../escape", "ABC1", _symbol("ABC1"))


def test_footprint_from_pads_allows_shared_numbers_and_paste_openings(tmp_path: Path) -> None:
    text = generate_footprint_from_pads(
        "ODD-3",
        [
            {"number": 1, "x_mm": -0.8, "y_mm": -0.7, "w_mm": 0.75, "h_mm": 0.225},
            {"number": 1, "x_mm": -0.65, "y_mm": -0.9, "w_mm": 0.4, "h_mm": 0.575},
            {"number": 2, "x_mm": 0.9, "y_mm": 0.25, "w_mm": 0.6, "h_mm": 0.25,
             "corner_radius_mm": 0.05},
            {"number": 3, "x_mm": 0.0, "y_mm": -0.55, "w_mm": 0.35, "h_mm": 1.3, "paste": False},
        ],
        2.0,
        2.0,
        paste_apertures=[{"x_mm": 0.0, "y_mm": -0.925, "w_mm": 0.35, "h_mm": 0.55}],
    )  # fmt: skip

    assert text.count('(pad "1" smd rect') == 2
    assert '(pad "2" smd roundrect' in text
    assert "(roundrect_rratio 0.2000)" in text
    assert (
        '(pad "3" smd rect (at 0.0000 -0.5500) (size 0.3500 1.3000) (layers F.Cu F.Mask))' in text
    )
    assert '(pad "" smd rect (at 0.0000 -0.9250) (size 0.3500 0.5500) (layers F.Paste))' in text
    assert "F.CrtYd" in text
    assert text.count("(") == text.count(")")

    fp_file = project_library.add_footprint(tmp_path, "Parts", "ODD-3", text)
    assert fp_file == tmp_path / "libs" / "Parts.pretty" / "ODD-3.kicad_mod"
    assert "${KIPRJMOD}/libs/Parts.pretty" in (tmp_path / "fp-lib-table").read_text("utf-8")


def test_footprint_from_pads_courtyard_covers_pads_beyond_body() -> None:
    text = generate_footprint_from_pads(
        "WIDE",
        [{"number": 1, "x_mm": -1.0, "y_mm": 0.0, "w_mm": 0.6, "h_mm": 0.25}],
        1.0,
        1.0,
    )
    # Pad reaches x = -1.3; courtyard is 0.25 beyond that.
    assert "(start -1.5500 -0.7500)" in text


def test_footprint_from_pads_needs_complete_pads() -> None:
    with pytest.raises(ValueError, match="missing 'w_mm'"):
        generate_footprint_from_pads(
            "BAD", [{"number": 1, "x_mm": 0, "y_mm": 0, "h_mm": 1}], 1.0, 1.0
        )


def test_derived_part_carries_its_fields_and_renames_units() -> None:
    base = (
        '(symbol "C"\n\t\t(property "Reference" "C"\n\t\t\t(at 0 0 0)\n\t\t)\n'
        '\t\t(property "Value" "C"\n\t\t\t(at 0 0 0)\n\t\t)\n'
        '\t\t(property "Footprint" ""\n\t\t\t(at 0 0 0)\n\t\t)\n'
        '\t\t(symbol "C_0_1"\n\t\t\t(polyline)\n\t\t)\n'
        '\t\t(symbol "C_1_1"\n\t\t\t(pin passive line)\n\t\t)\n\t)'
    )

    block = project_library.derive_symbol_block(base, "C", "C_100nF")
    block = project_library.set_symbol_fields(
        block, {"Value": "100nF", "Footprint": "Lib:C_0603", "MPN": 'AB"C'}
    )

    assert block.startswith('(symbol "C_100nF"')
    assert '(symbol "C_100nF_0_1"' in block
    assert '(symbol "C_100nF_1_1"' in block
    assert '(property "Value" "100nF"' in block
    assert '(property "Footprint" "Lib:C_0603"' in block
    assert '(property "Reference" "C"' in block
    assert '(property "MPN" "AB\\"C"' in block
    # The added field sits with the other properties, before the unit sub-symbols.
    assert block.index('(property "MPN"') < block.index('(symbol "C_100nF_0_1"')
    assert block.count("(") == block.count(")")


def test_derived_symbols_are_refused_as_a_base() -> None:
    with pytest.raises(ValueError, match="derive from its parent"):
        project_library.derive_symbol_block('(symbol "B"\n\t(extends "A")\n)', "B", "NEW")


def test_generated_symbol_is_wide_enough_for_facing_pin_names() -> None:
    text = generate_symbol(
        "WIDE",
        [
            PinSpec(number="1", name="MODE/SYNC", side="left"),
            PinSpec(number="2", name="VOUT/BIAS", side="right"),
        ],
    )
    import re

    start_x, end_x = (
        float(v)
        for v in re.search(
            r"\(rectangle \(start (-?[\d.]+) [-\d.]+\) \(end (-?[\d.]+)", text
        ).groups()
    )
    # 18 characters of names need more than the old fixed 10.16 mm body.
    assert end_x - start_x >= 18 * 1.1
    # Pin ends stay on the 2.54 mm grid.
    pin_x = float(re.search(r"\(pin \w+ \w+\s*\(at (-?[\d.]+)", text).group(1))
    assert abs(pin_x / 2.54 - round(pin_x / 2.54)) < 1e-6


def test_imported_symbol_can_be_renamed_whatever_its_header_spacing() -> None:
    text = (
        '(kicad_symbol_lib\n  (symbol "AB#1"\n    (property\n      "Value"\n      "AB#1")\n'
        '    (symbol "AB#1_0_1"\n      (pin passive line)\n    )\n  )\n)\n'
    )
    name, block = project_library.first_symbol(text)
    assert name == "AB#1"
    renamed = project_library.rename_symbol_block(block, name, project_library.safe_name(name))
    assert renamed.startswith('(symbol "AB_1"')
    assert '(symbol "AB_1_0_1"' in renamed
    assert renamed.count("(") == renamed.count(")")


_TWO_UNIT_LIB = """(kicad_symbol_lib
\t(version 20250316)
\t(generator "test")
\t(symbol "Foo"
\t\t(property "Reference" "U" (at 0 0 0))
\t\t(symbol "Foo_1_1"
\t\t\t(pin passive line (at 0 0 0) (length 2.54) (name "A") (number "1"))
\t\t)
\t)
)
"""


def test_adding_a_symbol_named_like_a_unit_leaves_the_unit_alone(tmp_path: Path) -> None:
    lib_file = project_library.symbol_library_file(tmp_path, "Parts")
    lib_file.parent.mkdir(parents=True)
    lib_file.write_text(_TWO_UNIT_LIB, encoding="utf-8")

    block = '(symbol "Foo_1_1" (property "Reference" "R" (at 0 0 0)))'
    project_library.add_symbol_block(tmp_path, "Parts", "Foo_1_1", block)

    text = lib_file.read_text(encoding="utf-8")
    foo = project_library.first_symbol(text)[1]
    assert '(symbol "Foo_1_1"' in foo  # Foo's own unit is still inside Foo
    assert '(name "A")' in foo
    assert text.count('(symbol "Foo_1_1"') == 2  # and the new symbol sits beside it


def test_replacing_a_symbol_touches_only_the_top_level_one(tmp_path: Path) -> None:
    lib_file = project_library.symbol_library_file(tmp_path, "Parts")
    lib_file.parent.mkdir(parents=True)
    lib_file.write_text(_TWO_UNIT_LIB, encoding="utf-8")

    block = '(symbol "Foo" (property "Reference" "Q" (at 0 0 0)))'
    project_library.add_symbol_block(tmp_path, "Parts", "Foo", block)

    text = lib_file.read_text(encoding="utf-8")
    assert text.count('(symbol "Foo"') == 1
    assert '"Q"' in text
    assert '(name "A")' not in text


@pytest.mark.parametrize(
    "block",
    [
        '(symbol "Bar" (property "Reference" "R" (at 0 0 0))',  # unclosed
        '(symbol "Bar" (property "Reference" "R")) (symbol "Extra")',  # trailing extra
    ],
)
def test_a_malformed_symbol_block_is_refused_and_the_library_kept(
    tmp_path: Path, block: str
) -> None:
    lib_file = project_library.symbol_library_file(tmp_path, "Parts")
    lib_file.parent.mkdir(parents=True)
    lib_file.write_text(_TWO_UNIT_LIB, encoding="utf-8")

    with pytest.raises(ValueError):
        project_library.add_symbol_block(tmp_path, "Parts", "Bar", block)
    assert lib_file.read_text(encoding="utf-8") == _TWO_UNIT_LIB


def test_a_damaged_library_is_not_written_into(tmp_path: Path) -> None:
    lib_file = project_library.symbol_library_file(tmp_path, "Parts")
    lib_file.parent.mkdir(parents=True)
    damaged = _TWO_UNIT_LIB.rstrip()[:-1]  # drop the closing bracket
    lib_file.write_text(damaged, encoding="utf-8")

    with pytest.raises(ValueError, match="Parts.kicad_sym"):
        project_library.add_symbol_block(tmp_path, "Parts", "Bar", '(symbol "Bar")')
    assert lib_file.read_text(encoding="utf-8") == damaged


def test_a_failed_write_leaves_the_old_files_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_file = project_library.symbol_library_file(tmp_path, "Parts")
    lib_file.parent.mkdir(parents=True)
    lib_file.write_text(_TWO_UNIT_LIB, encoding="utf-8")
    table = tmp_path / "sym-lib-table"
    table_text = "(sym_lib_table\n\t(version 7)\n)\n"
    table.write_text(table_text, encoding="utf-8")

    def full_disk(src: object, dst: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(project_library.os, "replace", full_disk)
    with pytest.raises(OSError, match="No space"):
        project_library.add_symbol_block(tmp_path, "Parts", "Bar", '(symbol "Bar")')
    assert lib_file.read_text(encoding="utf-8") == _TWO_UNIT_LIB
    assert table.read_text(encoding="utf-8") == table_text
    leftovers = [p.name for p in lib_file.parent.iterdir()] + [p.name for p in tmp_path.iterdir()]
    assert not [name for name in leftovers if name.endswith(".tmp")]


@pytest.mark.parametrize("block", ['junk (symbol "Bar")', '(symbol "Bar") trailing'])
def test_text_outside_the_symbol_block_is_refused(tmp_path: Path, block: str) -> None:
    lib_file = project_library.symbol_library_file(tmp_path, "Parts")
    lib_file.parent.mkdir(parents=True)
    lib_file.write_text(_TWO_UNIT_LIB, encoding="utf-8")

    with pytest.raises(ValueError):
        project_library.add_symbol_block(tmp_path, "Parts", "Bar", block)
    assert lib_file.read_text(encoding="utf-8") == _TWO_UNIT_LIB


def test_a_failed_table_write_puts_the_library_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lib_file = project_library.symbol_library_file(tmp_path, "Parts")
    lib_file.parent.mkdir(parents=True)
    lib_file.write_text(_TWO_UNIT_LIB, encoding="utf-8")
    real_replace = project_library.os.replace

    def table_fails(src: str, dst: object) -> None:
        if Path(str(dst)).name == "sym-lib-table":
            raise OSError("No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(project_library.os, "replace", table_fails)
    with pytest.raises(OSError, match="No space"):
        project_library.add_symbol_block(tmp_path, "Parts", "Bar", '(symbol "Bar")')
    assert lib_file.read_text(encoding="utf-8") == _TWO_UNIT_LIB
    assert not (tmp_path / "sym-lib-table").exists()


def test_a_failed_table_write_removes_a_new_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_replace = project_library.os.replace

    def table_fails(src: str, dst: object) -> None:
        if Path(str(dst)).name == "sym-lib-table":
            raise OSError("No space left on device")
        real_replace(src, dst)

    monkeypatch.setattr(project_library.os, "replace", table_fails)
    with pytest.raises(OSError):
        project_library.add_symbol_block(tmp_path, "Parts", "Bar", '(symbol "Bar")')
    assert not project_library.symbol_library_file(tmp_path, "Parts").exists()


@pytest.mark.parametrize(
    "table_text",
    [
        "(sym_lib_table\n\t(version 7)\n",  # unclosed
        "(sym_lib_table\n\t(version 7)\n)\n(stray)\n",  # trailing garbage
        "(fp_lib_table\n\t(version 7)\n)\n",  # wrong kind of table
    ],
)
def test_a_bad_table_stops_the_change_before_anything_is_written(
    tmp_path: Path, table_text: str
) -> None:
    lib_file = project_library.symbol_library_file(tmp_path, "Parts")
    lib_file.parent.mkdir(parents=True)
    lib_file.write_text(_TWO_UNIT_LIB, encoding="utf-8")
    (tmp_path / "sym-lib-table").write_text(table_text, encoding="utf-8")

    with pytest.raises(ValueError, match="sym-lib-table"):
        project_library.add_symbol_block(tmp_path, "Parts", "Bar", '(symbol "Bar")')
    assert lib_file.read_text(encoding="utf-8") == _TWO_UNIT_LIB
    assert (tmp_path / "sym-lib-table").read_text(encoding="utf-8") == table_text


def test_a_library_that_is_not_utf8_is_refused(tmp_path: Path) -> None:
    lib_file = project_library.symbol_library_file(tmp_path, "Parts")
    lib_file.parent.mkdir(parents=True)
    raw = _TWO_UNIT_LIB.encode("utf-8").replace(b'"test"', b'"t\xffst"')
    lib_file.write_bytes(raw)

    with pytest.raises(ValueError, match="UTF-8"):
        project_library.add_symbol_block(tmp_path, "Parts", "Bar", '(symbol "Bar")')
    assert lib_file.read_bytes() == raw
