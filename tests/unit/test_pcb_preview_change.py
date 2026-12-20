"""pcb_preview_change: unsaved edits compared with the saved file, with a DRC diff."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from kipy.proto.common.types import base_types_pb2

from kicad_mcp.utils.board_footprints import describe_change, diff_footprints, parse_footprints
from tests.conftest import call_tool_text

_SAVED = """(kicad_pcb
\t(version 20261217)
\t(footprint "R_0603"
\t\t(layer "F.Cu")
\t\t(uuid "fp-r1")
\t\t(transform (translate 10 20) (rotate 90) (scale 1 1))
\t\t(property "Reference" "R1" (at 0 -1.5 0) (layer "F.SilkS"))
\t\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "GND") (uuid "pad-1"))
\t)
\t(footprint "C_0603"
\t\t(layer "F.Cu")
\t\t(uuid "fp-c1")
\t\t(at 30 40 180)
\t\t(property "Reference" "C1" (at 0 -1.5 0) (layer "F.SilkS"))
\t)
\t(footprint "U_X"
\t\t(layer "F.Cu")
\t\t(uuid "fp-bad")
\t)
\t(segment (start 0 0) (end 3 4) (width 0.25) (layer "F.Cu") (net "GND") (uuid "t1"))
\t(via (at 5 5) (size 0.45) (drill 0.2) (layers "F.Cu" "B.Cu") (net "GND") (uuid "v1"))
\t(via (at 8 8) (size 0.45) (drill 0.2) (layers "F.Cu" "B.Cu") (net "SIG") (uuid "v2"))
)
"""

# The board in memory: v1 grown, t1 gone, a track added on SIG, R1 moved and turned,
# C1 flipped to the back. KiCad hands it over in its own (compact) formatting.
_V1_PAIRS = '(drill 0.2) (layers "F.Cu" "B.Cu") (net "GND")'
_T1 = '\t(segment (start 0 0) (end 3 4) (width 0.25) (layer "F.Cu") (net "GND") (uuid "t1"))\n'
_T2 = '\t(segment (start 8 8) (end 9 8) (width 0.2) (layer "B.Cu") (net "SIG") (uuid "t2"))\n'
_MEMORY = (
    _SAVED.replace("(at 5 5) (size 0.45)", "(at 5 5) (size 0.6)")
    .replace(_V1_PAIRS, _V1_PAIRS.replace("0.2", "0.3"))
    .replace(_T1, "")
    .replace("(translate 10 20) (rotate 90)", "(translate 12 20) (rotate 0)")
    .replace('(layer "F.Cu")\n\t\t(uuid "fp-c1")', '(layer "B.Cu")\n\t\t(uuid "fp-c1")')
    .replace("\t(via (at 8 8)", _T2 + "\t(via (at 8 8)")
)


def _finding(kind: str, text: str, uuid: str, x: float = 1.0) -> dict[str, Any]:
    return {
        "type": kind,
        "severity": "error",
        "description": text,
        "items": [{"uuid": uuid, "description": f"Item {uuid}", "pos": {"x": x, "y": 2.0}}],
    }


def test_footprints_are_read_from_transform_and_at() -> None:
    found, unreadable = parse_footprints(_SAVED)
    assert unreadable == 1  # fp-bad has no position
    r1, c1 = found
    assert (r1.reference, r1.x, r1.y, r1.rotation, r1.layer) == ("R1", 10, 20, 90, "F.Cu")
    assert (c1.reference, c1.x, c1.y, c1.rotation, c1.scale) == ("C1", 30, 40, 180, (1.0, 1.0))


def test_footprint_changes_are_described() -> None:
    old, _ = parse_footprints(_SAVED)
    new, _ = parse_footprints(_MEMORY.replace("(scale 1 1)", "(scale 1 2)"))
    changes = diff_footprints(old, new)
    assert not changes.added and not changes.removed
    said = [describe_change(a, b) for a, b in changes.changed]
    assert said == [
        "R1 (fp-r1): moved 2.000 mm from (10, 20) to (12, 20), turned from 90 to 0 degrees, "
        "scaled from 1 x 1 to 1 x 2",
        "C1 (fp-c1): flipped from F.Cu to B.Cu",
    ]
    assert diff_footprints(old, old).changed == []
    gone = diff_footprints(old, [p for p in new if p.reference != "C1"])
    assert [p.reference for p in gone.removed] == ["C1"]


class _Board:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.text = _MEMORY
        self.reads = 0
        self.on_read: Any = lambda n: None

    @property
    def document(self) -> Any:  # noqa: ANN401
        doc = base_types_pb2.DocumentSpecifier()
        doc.board_filename = "pcb.kicad_pcb"
        doc.project.path = str(self.folder)
        doc.project.name = "pcb"
        return doc

    def get_as_string(self) -> str:
        self.reads += 1
        self.on_read(self.reads)
        return self.text

    def save_as(self, *args: Any) -> None:  # noqa: ANN401
        raise AssertionError("save_as writes the user's project settings; never used")


@pytest.fixture
def preview(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Any, _Board, list[Path]]:
    from kicad_mcp.server import build_server
    from kicad_mcp.tools import pcb_preview_tools

    (tmp_path / "pcb.kicad_pcb").write_text(_SAVED, encoding="utf-8")
    (tmp_path / "pcb.kicad_pro").write_text("{}", encoding="utf-8")
    (tmp_path / "pcb.kicad_dru").write_text("(version 1)\n", encoding="utf-8")
    board = _Board(tmp_path)
    monkeypatch.setattr(pcb_preview_tools, "get_board", lambda: board)
    checked: list[Path] = []

    def drc(board_file: Path, name: str) -> dict[str, Any]:
        checked.append(board_file)
        assert board_file.with_suffix(".kicad_pro").read_text() == "{}"
        assert board_file.with_suffix(".kicad_dru").read_text() == "(version 1)\n"
        text = board_file.read_text(encoding="utf-8")
        grown = "(size 0.6)" in text
        violations = [_finding("hole_clearance", "Hole clearance (old)", "v9")]
        if grown:
            violations = [_finding("clearance", "Clearance violation (0.1 mm)", "v1", 5)]
        unconnected = [_finding("unconnected_items", "Missing connection", "pad-1")] * (
            2 if grown else 1
        )
        return {"violations": violations, "unconnected_items": unconnected}

    monkeypatch.setattr(pcb_preview_tools, "run_drc", drc)
    return build_server("full"), board, checked


@pytest.mark.anyio
async def test_the_preview_lists_copper_footprints_and_the_drc_difference(
    preview: tuple[Any, _Board, list[Path]], tmp_path: Path
) -> None:
    server, _board, checked = preview
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    text = await call_tool_text(server, "pcb_preview_change", {})

    assert "Copper: 1 added, 1 removed, 1 changed, on 2 net(s)." in text
    assert "Footprints: 0 added, 0 removed, 2 moved or changed." in text
    assert "~ via 0.45/0.2 mm F.Cu,B.Cu at (5, 5) -> via 0.6/0.3 mm F.Cu,B.Cu at (5, 5) v1" in text
    assert "- track 0.25 mm on F.Cu (0, 0)-(3, 4) t1" in text
    assert "+ track 0.2 mm on B.Cu (8, 8)-(9, 8) t2" in text
    assert "R1 (fp-r1): moved 2.000 mm from (10, 20) to (12, 20)" in text
    assert "C1 (fp-c1): flipped from F.Cu to B.Cu" in text
    assert 'pcb_render_focus(references=["C1", "R1"])' in text
    assert "INCOMPLETE: 1 item(s) of the saved file and 1 of the board in memory" in text
    assert (
        "Changed area (x1,y1,x2,y2 mm; copper and footprint anchors): -1.12,-1.12,31.00,41.00"
        in text
    )
    assert "3 NEW DRC finding(s)" not in text
    assert "2 NEW DRC finding(s): look before saving. 1 gone." in text
    assert "Unconnected: 1 saved, 2 with the edits." in text
    assert "[clearance, error] Clearance violation (0.1 mm) at (5, 2): Item v1" in text
    assert "Gone with the edits (1):\n  [hole_clearance, error] Hole clearance (old)" in text
    assert "unsaved Board Setup changes are not included" in text
    # Two copies were checked: the board in memory and the saved file.
    assert len(checked) == 2 and not any(p.exists() for p in checked)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


@pytest.mark.anyio
async def test_nets_filter_drc_off_and_no_changes(
    preview: tuple[Any, _Board, list[Path]],
) -> None:
    server, board, checked = preview

    text = await call_tool_text(server, "pcb_preview_change", {"nets": ["SIG"], "drc": False})
    assert "SIG: added 1 track(s) 1.00 mm" in text and "GND:" not in text
    assert "DRC" not in text and not checked

    board.text = _SAVED
    same = await call_tool_text(server, "pcb_preview_change", {})
    assert "Copper: 0 added, 0 removed, 0 changed, on 0 net(s)." in same
    assert "Changed area" not in same
    assert "No new DRC findings. 0 gone." in same


@pytest.mark.anyio
async def test_a_drc_that_fails_and_a_missing_saved_file_are_reported(
    preview: tuple[Any, _Board, list[Path]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kicad_mcp.tools import pcb_preview_tools

    server, _board, _checked = preview

    def broken(board_file: Path, name: str) -> dict[str, Any]:
        raise RuntimeError("KiCad wrote no DRC report")

    monkeypatch.setattr(pcb_preview_tools, "run_drc", broken)
    text = await call_tool_text(server, "pcb_preview_change", {})
    assert "DRC not compared: KiCad wrote no DRC report" in text
    assert "R1 (fp-r1): moved" in text

    (tmp_path / "pcb.kicad_pcb").unlink()
    gone = await call_tool_text(server, "pcb_preview_change", {})
    assert "is missing; there is nothing to compare" in gone
    assert "must be 0 or more" in await call_tool_text(
        server, "pcb_preview_change", {"max_listed": -1}
    )


@pytest.mark.anyio
async def test_a_drc_failure_without_a_message_or_on_one_side_gives_no_verdict(
    preview: tuple[Any, _Board, list[Path]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb_preview_tools

    server, _board, _checked = preview

    def silent(board_file: Path, name: str) -> dict[str, Any]:
        raise RuntimeError()

    monkeypatch.setattr(pcb_preview_tools, "run_drc", silent)
    text = await call_tool_text(server, "pcb_preview_change", {})
    assert "DRC not compared: RuntimeError" in text and "No new DRC findings" not in text

    def one_side(board_file: Path, name: str) -> dict[str, Any]:
        if name.startswith("memory"):
            raise OSError("kicad-cli crashed")
        return {"violations": [], "unconnected_items": []}

    monkeypatch.setattr(pcb_preview_tools, "run_drc", one_side)
    text = await call_tool_text(server, "pcb_preview_change", {})
    assert "DRC not compared: kicad-cli crashed" in text and "No new DRC" not in text


@pytest.mark.anyio
async def test_a_missing_project_file_gives_no_drc_verdict_but_still_the_changes(
    preview: tuple[Any, _Board, list[Path]], tmp_path: Path
) -> None:
    server, _board, checked = preview
    (tmp_path / "pcb.kicad_pro").unlink()
    text = await call_tool_text(server, "pcb_preview_change", {})
    assert "DRC not compared: the project file (.kicad_pro) is missing" in text
    assert "R1 (fp-r1): moved" in text and not checked


@pytest.mark.anyio
async def test_repeated_uuids_on_either_side_are_refused(
    preview: tuple[Any, _Board, list[Path]], tmp_path: Path
) -> None:
    server, board, _checked = preview
    twice = _SAVED.replace('(uuid "fp-c1")', '(uuid "fp-r1")')  # C1 and R1 share an ID
    (tmp_path / "pcb.kicad_pcb").write_text(twice, encoding="utf-8")
    board.text = twice.replace(_V1_PAIRS, _V1_PAIRS.replace("0.2", "0.3"))
    text = await call_tool_text(server, "pcb_preview_change", {})
    assert "in the saved file more than one item has the same UUID (fp-r1)" in text

    (tmp_path / "pcb.kicad_pcb").write_text(_SAVED, encoding="utf-8")
    board.text = _SAVED.replace('(uuid "t1")', '(uuid "v2")')
    text = await call_tool_text(server, "pcb_preview_change", {})
    assert "in the board in memory more than one item has the same UUID (v2)" in text


@pytest.mark.anyio
async def test_an_arc_change_is_described_and_its_whole_sweep_is_in_the_area(
    preview: tuple[Any, _Board, list[Path]], tmp_path: Path
) -> None:
    server, board, _checked = preview
    arc = (
        '\t(arc (start 10 20) (mid 20 10) (end 30 20) (width 0.2) (layer "F.Cu") (net "A")'
        ' (uuid "a1"))\n'
    )
    saved = _SAVED.replace("\t(via (at 8 8)", arc + "\t(via (at 8 8)")
    (tmp_path / "pcb.kicad_pcb").write_text(saved, encoding="utf-8")
    board.text = saved.replace("(mid 20 10)", "(mid 20 30)")
    text = await call_tool_text(server, "pcb_preview_change", {"drc": False})
    assert (
        "~ arc 0.2 mm on F.Cu (10, 20) through (20, 10) to (30, 20) -> "
        "arc 0.2 mm on F.Cu (10, 20) through (20, 30) to (30, 20) a1"
    ) in text
    assert "Changed area (x1,y1,x2,y2 mm; copper): 8.90,8.90,31.10,31.10" in text


@pytest.mark.anyio
async def test_a_change_during_the_check_marks_the_result_stale(
    preview: tuple[Any, _Board, list[Path]], tmp_path: Path
) -> None:
    server, board, _checked = preview

    def edit_during_drc(n: int) -> None:
        if n == 2:  # the read that confirms the result
            board.text = _MEMORY.replace("(at 8 8)", "(at 8 9)")

    board.on_read = edit_during_drc
    text = await call_tool_text(server, "pcb_preview_change", {})
    assert "STALE: the board, its saved file" in text
    assert "not trusted (stale)" in text and "look before saving" not in text

    board.reads, board.text, board.on_read = 0, _MEMORY, lambda n: None
    saves = iter(range(100))

    def saving(n: int) -> None:  # the saved file changes during every read
        (tmp_path / "pcb.kicad_pcb").write_text(_SAVED + f";{next(saves)}\n", encoding="utf-8")

    board.on_read = saving
    text = await call_tool_text(server, "pcb_preview_change", {})
    assert "kept changing while the board was read; nothing was compared" in text


@pytest.mark.anyio
async def test_the_configured_board_is_the_saved_file_and_a_different_name_is_refused(
    preview: tuple[Any, _Board, list[Path]], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    from kicad_mcp.tools import pcb_preview_tools

    server, _board, _checked = preview
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "pcb.kicad_pcb").write_text(_MEMORY, encoding="utf-8")  # same as memory
    monkeypatch.setattr(
        pcb_preview_tools, "get_config", lambda: SimpleNamespace(pcb_file=sub / "pcb.kicad_pcb")
    )
    text = await call_tool_text(server, "pcb_preview_change", {"drc": False})
    assert f"compared with {sub / 'pcb.kicad_pcb'}" in text and "Copper: 0 added" in text

    monkeypatch.setattr(
        pcb_preview_tools, "get_config", lambda: SimpleNamespace(pcb_file=sub / "other.kicad_pcb")
    )
    text = await call_tool_text(server, "pcb_preview_change", {"drc": False})
    assert "KiCad has pcb.kicad_pcb open, but the configured board is" in text
