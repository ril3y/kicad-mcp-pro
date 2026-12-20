"""pcb_resize_vias: via sizes edited by UUID, judged by (here a scripted) DRC."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from kipy.board_types import Via
from kipy.proto.board import board_types_pb2 as b
from kipy.proto.common.types import base_types_pb2

from kicad_mcp.utils.via_resize import blame, check_report, new_findings, set_via_sizes

_BOARD = """(kicad_pcb (version 20250316)
\t(gr_text "a (via) \\"quoted\\" (size 9)" (at 0 0) (layer "F.SilkS") (uuid "t1"))
\t(via (at 1 1) (size 0.46) (drill 0.2) (layers "F.Cu" "B.Cu") (net "A") (uuid "a"))
\t(via (at 2 1) (size 0.46) (drill 0.2) (layers "F.Cu" "B.Cu") (net "B") (uuid "b"))
\t(via (at 3 1) (size 0.46) (drill 0.2) (layers "F.Cu" "B.Cu") (net "C") (uuid "c")
\t\t(padstack (mode front_inner_back) (layer "Inner" (size 0.4))))
)
"""
_RULES = "(version 1)\n(rule tight (constraint clearance (min 0.15mm)))\n"


def _sizes(text: str) -> dict[str, tuple[str, str]]:
    found = re.findall(r'\(size ([\d.]+)\) \(drill ([\d.]+)\).*?\(uuid "(\w+)"\)', text, re.S)
    return {u: (s, d) for s, d, u in found}


def _finding(kind: str, text: str, *uuids: str) -> dict[str, Any]:
    return {
        "type": kind,
        "severity": "error",
        "description": text,
        "items": [{"uuid": u, "description": f"Item {u}"} for u in uuids],
    }


def test_only_the_listed_plain_vias_get_new_sizes() -> None:
    text, done = set_via_sizes(
        _BOARD, {"a": (600_000, 300_000), "c": (600_000, 300_000), "zz": (1, 5)}
    )
    assert done == {"a"}  # c has per-layer sizes, zz is not there
    assert _sizes(text) == {"a": ("0.6", "0.3"), "b": ("0.46", "0.2"), "c": ("0.46", "0.2")}
    assert '"a (via) \\"quoted\\" (size 9)"' in text  # text inside a string is untouched


def test_a_finding_that_got_worse_is_new_and_blamed_on_the_later_via() -> None:
    before = {
        "violations": [_finding("clearance", "Clearance (min 0.2; actual 0.15)", "a", "t9")],
        "unconnected_items": [],
    }
    after = {
        "violations": [
            _finding("clearance", "Clearance (min 0.2; actual 0.08)", "a", "t9"),  # worse
            _finding("clearance", "Clearance (min 0.2; actual 0.1)", "a", "b"),
        ],
        "unconnected_items": [_finding("unconnected_items", "Missing", "b", "p1")],
    }
    new = new_findings(before, after)
    assert len(new) == 3
    assert blame(new, {"a", "b"}, ["a", "b"]) == {
        "a": ["Clearance (min 0.2; actual 0.08) with Item t9"],
        "b": ["Clearance (min 0.2; actual 0.1) with Item a", "Missing with Item p1"],
    }


def test_a_report_without_its_lists_is_refused() -> None:
    with pytest.raises(ValueError, match="no violations list"):
        check_report({})
    with pytest.raises(ValueError, match="cannot be read"):
        check_report({"violations": [{"type": "x", "items": "no"}], "unconnected_items": []})


def _via(uuid: str, net: str, x_mm: float, mode: int = b.PST_NORMAL, drill: int = 200_000) -> Via:
    via = Via()
    via.proto.id.value = uuid
    via.proto.net.name = net
    via.proto.position.x_nm = int(x_mm * 1e6)
    stack = via.proto.pad_stack
    stack.type = mode
    layer = stack.copper_layers[0] if stack.copper_layers else stack.copper_layers.add()
    layer.layer = b.BL_F_Cu
    layer.size.x_nm = layer.size.y_nm = 460_000
    stack.drill.diameter.x_nm = stack.drill.diameter.y_nm = drill
    return via


def _copy(via: Via) -> Via:
    out = Via()
    out.proto.CopyFrom(via.proto)
    return out


class _Board:
    def __init__(self, vias: list[Via], folder: Path) -> None:
        self.vias = {v.id.value: v for v in vias}
        self.updated: list[str] = []
        self.saves = 0
        self.folder = folder
        (folder / "pcb.kicad_dru").write_text(_RULES, encoding="utf-8")
        self.on_save: Callable[[int], None] = lambda n: None
        self.fail_readback = False
        self.fail_update = False
        self.readback_empty = False
        self.project = "{}"

    @property
    def document(self) -> Any:  # noqa: ANN401
        doc = base_types_pb2.DocumentSpecifier()
        doc.board_filename = "pcb.kicad_pcb"
        doc.project.path = str(self.folder)
        doc.project.name = "pcb"
        return doc

    @property
    def project(self) -> str:
        return (self.folder / "pcb.kicad_pro").read_text(encoding="utf-8")

    @project.setter
    def project(self, text: str) -> None:
        (self.folder / "pcb.kicad_pro").write_text(text, encoding="utf-8")

    def get_vias(self) -> list[Via]:
        return [_copy(v) for v in self.vias.values()]

    def get_as_string(self) -> str:
        self.saves += 1
        self.on_save(self.saves)
        return _BOARD

    def save_as(self, path: str, overwrite: bool, include_project: bool) -> None:
        raise AssertionError("save_as writes the user's project settings; never used")

    def update_items(self, items: list[Via]) -> list[Via]:
        for item in items:
            self.vias[item.id.value] = _copy(item)
            self.updated.append(item.id.value)
        if self.fail_update:
            raise ConnectionError("IPC exchange failed: timeout")
        return items

    def get_items_by_id(self, ids: list[Any]) -> list[Via]:
        if self.fail_readback and self.updated:
            raise ConnectionError("IPC exchange failed: timeout")
        if self.readback_empty and self.updated:
            return []
        return [_copy(self.vias[i.value]) for i in ids if i.value in self.vias]


def _scripted_drc(rules: dict[tuple[str, str], str]) -> Any:  # noqa: ANN401
    """A DRC that reports a clearance finding for via ``u`` when its size is ``s``."""

    def drc(board_file: Path, name: str) -> dict[str, Any]:
        sizes = _sizes(board_file.read_text(encoding="utf-8"))
        found = [
            {
                "type": "clearance",
                "severity": "error",
                "description": f"Clearance violation ({why})",
                "items": [{"uuid": u, "description": "Via"}, {"uuid": "t", "description": why}],
            }
            for (u, size), why in rules.items()
            if sizes.get(u, ("", ""))[0] == size
        ]
        return {"violations": found, "unconnected_items": []}

    return drc


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[Any, _Board]]:
    from kicad_mcp.server import build_server
    from kicad_mcp.tools import pcb_via_tools

    board = _Board(
        [
            _via("a", "A", 1),
            _via("b", "B", 2),
            _via("c", "C", 3, b.PST_CUSTOM),
            _via("d", "D", 4, drill=450_000),
        ],
        tmp_path,
    )
    monkeypatch.setattr(pcb_via_tools, "get_board", lambda: board)

    @contextlib.contextmanager
    def transaction() -> Iterator[_Board]:
        yield board

    monkeypatch.setattr(pcb_via_tools, "board_transaction", transaction)
    yield build_server("full"), board


_ARGS = {"new_diameter_mm": 0.6, "new_drill_mm": 0.3, "match_drill_mm": 0.2}


@pytest.mark.anyio
async def test_a_dry_run_lists_fitting_fallback_and_blocked_vias(
    server: tuple[Any, _Board], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb_via_tools
    from tests.conftest import call_tool_text

    mcp, board = server
    monkeypatch.setattr(pcb_via_tools, "_drc", _scripted_drc({("b", "0.6"): "Track [X] on F.Cu"}))
    text = await call_tool_text(mcp, "pcb_resize_vias", _ARGS)
    assert text.startswith("Dry run, nothing changed: 2 via(s) to 0.6/0.3 mm; fit 1, blocked 1")
    assert "C at (3, 0) c: sizes per layer" in text  # left alone
    assert "B at (2, 0) b: at 0.6/0.3 mm: Clearance violation (Track [X] on F.Cu)" in text
    assert board.updated == []

    fallback = {**_ARGS, "fallback_diameter_mm": 0.55, "fallback_drill_mm": 0.3}
    text = await call_tool_text(mcp, "pcb_resize_vias", fallback)
    assert "fit 1, fit at fallback 0.55/0.3 mm 1, blocked 0" in text


@pytest.mark.anyio
async def test_a_real_run_resizes_only_the_fitting_vias_in_place(
    server: tuple[Any, _Board], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb_via_tools
    from tests.conftest import call_tool_text

    mcp, board = server
    monkeypatch.setattr(pcb_via_tools, "_drc", _scripted_drc({("b", "0.6"): "Pad [Y]"}))
    # A fallback that is the via's own size changes nothing: b stays blocked.
    args = {**_ARGS, "dry_run": False, "fallback_diameter_mm": 0.46, "fallback_drill_mm": 0.2}
    text = await call_tool_text(mcp, "pcb_resize_vias", args)
    assert "Resized 1 via(s), each read back." in text and "blocked 1" in text
    assert board.updated == ["a"]
    stack = board.vias["a"].proto.pad_stack
    assert stack.copper_layers[0].size.x_nm == 600_000 and stack.drill.diameter.x_nm == 300_000


@pytest.mark.anyio
async def test_a_via_moved_during_the_check_stops_the_run(
    server: tuple[Any, _Board], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb_via_tools
    from tests.conftest import call_tool_text

    mcp, board = server
    monkeypatch.setattr(pcb_via_tools, "_drc", _scripted_drc({}))

    def move(saves: int) -> None:
        if saves == 2:  # the check before writing
            board.vias["a"].proto.position.x_nm = 9_000_000

    board.on_save = move
    text = await call_tool_text(mcp, "pcb_resize_vias", {**_ARGS, "dry_run": False})
    assert text.startswith("Nothing changed: via a changed while the board was checked")
    assert board.updated == []
    assert board.vias["a"].proto.position.x_nm == 9_000_000


@pytest.mark.anyio
async def test_a_lost_readback_reports_the_vias_as_unknown(
    server: tuple[Any, _Board], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb_via_tools
    from tests.conftest import call_tool_text

    mcp, board = server
    monkeypatch.setattr(pcb_via_tools, "_drc", _scripted_drc({}))
    board.fail_readback = True
    text = await call_tool_text(mcp, "pcb_resize_vias", {**_ARGS, "dry_run": False})
    assert "Stopped: the vias could not be read back (IPC exchange failed: timeout)" in text
    assert "Not known whether changed (2):" in text
    assert "A at (1, 0) a (to 0.6/0.3 mm)" in text


@pytest.mark.anyio
async def test_a_new_finding_naming_no_resized_via_stops_a_real_run(
    server: tuple[Any, _Board], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb_via_tools
    from tests.conftest import call_tool_text

    mcp, board = server

    def drc(board_file: Path, name: str) -> dict[str, Any]:
        grown = _sizes(board_file.read_text(encoding="utf-8"))["a"][0] == "0.6"
        isolated = _finding("unconnected_items", "Missing connection", "p1")
        return {"violations": [], "unconnected_items": [isolated] if grown else []}

    monkeypatch.setattr(pcb_via_tools, "_drc", drc)
    text = await call_tool_text(mcp, "pcb_resize_vias", {**_ARGS, "uuids": ["a"], "dry_run": False})
    assert "Nothing was changed" in text and "Missing connection with Item p1" in text
    assert board.updated == []


@pytest.mark.anyio
async def test_the_copy_uses_the_saved_project_and_rules_and_writes_none_of_them(
    server: tuple[Any, _Board], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from kicad_mcp.tools import pcb_via_tools
    from tests.conftest import call_tool_text

    mcp, _board = server
    seen: dict[str, bytes] = {}

    def drc(board_file: Path, name: str) -> dict[str, Any]:
        seen.setdefault("rules", board_file.with_suffix(".kicad_dru").read_bytes())
        seen.setdefault("project", board_file.with_suffix(".kicad_pro").read_bytes())
        return {"violations": [], "unconnected_items": []}

    monkeypatch.setattr(pcb_via_tools, "_drc", drc)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()}
    text = await call_tool_text(mcp, "pcb_resize_vias", _ARGS)
    assert "unsaved Board Setup changes are not included" in text
    assert seen == {"rules": _RULES.encode(), "project": b"{}"}
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir() if p.is_file()} == before

    (tmp_path / "pcb.kicad_pro").unlink()
    text = await call_tool_text(mcp, "pcb_resize_vias", _ARGS)
    assert "project file is missing or not saved yet" in text


@pytest.mark.anyio
async def test_bad_requests_are_refused_before_reading_the_board(
    server: tuple[Any, _Board],
) -> None:
    from tests.conftest import call_tool_text

    mcp, board = server
    for args, answer in (
        ({"new_diameter_mm": 0.6, "new_drill_mm": 0.3}, "Say which vias"),
        ({"new_diameter_mm": 0.3, "new_drill_mm": 0.3, "nets": ["A"]}, "no copper ring"),
        ({"new_diameter_mm": 0.6, "new_drill_mm": 0.0000004, "nets": ["A"]}, "0.001 to 20"),
        ({**_ARGS, "match_drill_mm": float("nan")}, "match_drill_mm must be a number"),
        ({**_ARGS, "match_drill_mm": 1e308}, "match_drill_mm must be from 0.001 to 20 mm"),
        ({**_ARGS, "nets": ["A"], "match_diameter_mm": float("inf")}, "must be a number"),
        ({**_ARGS, "fallback_diameter_mm": 0.5}, "give both"),
        ({**_ARGS, "fallback_diameter_mm": 0.6, "fallback_drill_mm": 0.3}, "is the new size"),
    ):
        text = await call_tool_text(mcp, "pcb_resize_vias", {**args, "dry_run": False})
        assert answer in text, (args, text)
    assert board.saves == 0 and board.updated == []


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["rules", "new rules", "no rules", "project"])
async def test_rules_or_settings_changed_during_the_check_stop_the_run(
    server: tuple[Any, _Board], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, change: str
) -> None:
    from kicad_mcp.tools import pcb_via_tools
    from tests.conftest import call_tool_text

    mcp, board = server
    monkeypatch.setattr(pcb_via_tools, "_drc", _scripted_drc({}))
    rules = tmp_path / "pcb.kicad_dru"
    if change == "new rules":
        rules.unlink()

    def edit(saves: int) -> None:
        if saves != 2:  # the check before writing
            return
        if change == "rules":
            rules.write_text(_RULES + "(rule wide (constraint clearance (min 1mm)))\n")
        elif change == "new rules":
            rules.write_text(_RULES)
        elif change == "no rules":
            rules.unlink()
        else:
            board.project = '{"board": {"design_settings": {"rules": {"min_clearance": 1}}}}'

    board.on_save = edit
    text = await call_tool_text(mcp, "pcb_resize_vias", {**_ARGS, "dry_run": False})
    assert text.startswith(
        "Nothing changed: the board, its project settings or its rules changed"
    ), text
    assert board.updated == []


@pytest.mark.anyio
async def test_a_via_not_read_back_is_unknown_and_a_lost_reply_with_good_readback_is_done(
    server: tuple[Any, _Board], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb_via_tools
    from tests.conftest import call_tool_text

    mcp, board = server
    monkeypatch.setattr(pcb_via_tools, "_drc", _scripted_drc({}))
    board.readback_empty = True
    text = await call_tool_text(mcp, "pcb_resize_vias", {**_ARGS, "uuids": ["a"], "dry_run": False})
    assert "Not known whether changed (1):" in text and "another size" not in text

    board.readback_empty, board.fail_update = False, True
    board.updated.clear()
    board.vias["b"] = _via("b", "B", 2)
    text = await call_tool_text(mcp, "pcb_resize_vias", {**_ARGS, "uuids": ["b"], "dry_run": False})
    assert "Resized 1 via(s), each read back (KiCad's answer to the update was lost" in text
    assert "Stopped" not in text
