"""pcb_resize_vias: via sizes edited by UUID, judged by (here a scripted) DRC."""

from __future__ import annotations

import contextlib
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from kipy.board_types import Via
from kipy.proto.board import board_types_pb2 as b

from kicad_mcp.utils.via_resize import blame, new_findings, set_via_sizes

_BOARD = """(kicad_pcb (version 20250316)
\t(gr_text "a (via) \\"quoted\\" (size 9)" (at 0 0) (layer "F.SilkS") (uuid "t1"))
\t(via (at 1 1) (size 0.46) (drill 0.2) (layers "F.Cu" "B.Cu") (net "A") (uuid "a"))
\t(via (at 2 1) (size 0.46) (drill 0.2) (layers "F.Cu" "B.Cu") (net "B") (uuid "b"))
\t(via (at 3 1) (size 0.46) (drill 0.2) (layers "F.Cu" "B.Cu") (net "C") (uuid "c")
\t\t(padstack (mode front_inner_back) (layer "Inner" (size 0.4))))
)
"""


def _sizes(text: str) -> dict[str, tuple[str, str]]:
    found = re.findall(r'\(size ([\d.]+)\) \(drill ([\d.]+)\).*?\(uuid "(\w+)"\)', text, re.S)
    return {u: (s, d) for s, d, u in found}


def test_only_the_listed_plain_vias_get_new_sizes() -> None:
    text, done = set_via_sizes(_BOARD, {"a": (0.6, 0.3), "c": (0.6, 0.3), "zz": (1, 0.5)})
    assert done == {"a"}  # c has per-layer sizes, zz is not there
    assert _sizes(text) == {"a": ("0.6", "0.3"), "b": ("0.46", "0.2"), "c": ("0.46", "0.2")}
    assert '"a (via) \\"quoted\\" (size 9)"' in text  # text inside a string is untouched


def test_new_findings_are_counted_and_blamed_on_the_vias_they_name() -> None:
    def finding(kind: str, *uuids: str) -> dict[str, Any]:
        return {
            "type": kind,
            "description": f"{kind} found",
            "items": [{"uuid": u, "description": f"Item {u}"} for u in uuids],
        }

    before = {"violations": [finding("clearance", "a", "t9")], "unconnected_items": []}
    after = {
        "violations": [finding("clearance", "a", "t9"), finding("clearance", "a", "t9")],
        "unconnected_items": [finding("unconnected_items", "b", "p1")],
    }
    new = new_findings(before, after)
    assert [e["type"] for e in new] == ["clearance", "unconnected_items"]  # one repeat is new
    assert blame(new, {"a", "b"}) == {
        "a": ["clearance found with Item t9"],
        "b": ["unconnected_items found with Item p1"],
    }


def _via(uuid: str, net: str, x_mm: float, mode: int = b.PST_NORMAL) -> Via:
    via = Via()
    via.proto.id.value = uuid
    via.proto.net.name = net
    via.proto.position.x_nm = int(x_mm * 1e6)
    stack = via.proto.pad_stack
    stack.type = mode
    layer = stack.copper_layers.add()
    layer.layer = b.BL_F_Cu
    layer.size.x_nm = layer.size.y_nm = 460_000
    stack.drill.diameter.x_nm = stack.drill.diameter.y_nm = 200_000
    return via


class _Board:
    def __init__(self, vias: list[Via]) -> None:
        self.vias = vias
        self.updated: list[Via] = []

    def get_vias(self) -> list[Via]:
        return self.vias

    def save_as(self, path: str, overwrite: bool, include_project: bool) -> None:
        Path(path).write_text(_BOARD, encoding="utf-8")

    def update_items(self, items: list[Via]) -> list[Via]:
        self.updated += items
        return items

    def get_items_by_id(self, ids: list[Any]) -> list[Via]:
        wanted = {i.value for i in ids}
        return [v for v in self.updated if v.id.value in wanted]


def _scripted_drc(rules: dict[tuple[str, str], str]) -> Any:  # noqa: ANN401
    """A DRC that reports a clearance finding for via ``u`` when its size is ``s``."""

    def drc(board_file: Path, name: str) -> dict[str, Any]:
        sizes = _sizes(board_file.read_text(encoding="utf-8"))
        found = [
            {
                "type": "clearance",
                "description": f"Clearance violation ({why})",
                "items": [{"uuid": u, "description": "Via"}, {"uuid": "t", "description": why}],
            }
            for (u, size), why in rules.items()
            if sizes.get(u, ("", ""))[0] == size
        ]
        return {"violations": found, "unconnected_items": []}

    return drc


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, _Board]]:
    from kicad_mcp.server import build_server
    from kicad_mcp.tools import pcb_via_tools

    board = _Board([_via("a", "A", 1), _via("b", "B", 2), _via("c", "C", 3, b.PST_CUSTOM)])
    monkeypatch.setattr(pcb_via_tools, "get_board", lambda: board)

    @contextlib.contextmanager
    def transaction() -> Iterator[_Board]:
        yield board

    monkeypatch.setattr(pcb_via_tools, "board_transaction", transaction)
    yield build_server("full"), board


@pytest.mark.anyio
async def test_a_dry_run_lists_fitting_fallback_and_blocked_vias(
    server: tuple[Any, _Board], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb_via_tools
    from tests.conftest import call_tool_text

    mcp, board = server
    monkeypatch.setattr(pcb_via_tools, "_drc", _scripted_drc({("b", "0.6"): "Track [X] on F.Cu"}))
    args = {"new_diameter_mm": 0.6, "new_drill_mm": 0.3, "match_drill_mm": 0.2}
    text = await call_tool_text(mcp, "pcb_resize_vias", args)
    assert text.startswith("Dry run, nothing changed: 2 via(s) to 0.6/0.3 mm; fit 1, blocked 1")
    assert "C at (3, 0) c: sizes per layer" in text  # left alone
    assert "B at (2, 0) b: at 0.6/0.3 mm: Clearance violation (Track [X] on F.Cu)" in text
    assert board.updated == []

    text = await call_tool_text(
        mcp, "pcb_resize_vias", {**args, "fallback_diameter_mm": 0.55, "fallback_drill_mm": 0.3}
    )
    assert "fit 1, fit at fallback 0.55/0.3 mm 1, blocked 0" in text


@pytest.mark.anyio
async def test_a_real_run_resizes_only_the_fitting_vias_in_place(
    server: tuple[Any, _Board], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb_via_tools
    from tests.conftest import call_tool_text

    mcp, board = server
    monkeypatch.setattr(pcb_via_tools, "_drc", _scripted_drc({("b", "0.6"): "Pad [Y]"}))
    text = await call_tool_text(
        mcp,
        "pcb_resize_vias",
        {"new_diameter_mm": 0.6, "new_drill_mm": 0.3, "match_drill_mm": 0.2, "dry_run": False},
    )
    assert "Resized 1 via(s)." in text
    assert [v.id.value for v in board.updated] == ["a"]
    stack = board.updated[0].proto.pad_stack
    assert stack.copper_layers[0].size.x_nm == 600_000 and stack.drill.diameter.x_nm == 300_000


@pytest.mark.anyio
async def test_a_new_finding_naming_no_resized_via_stops_a_real_run(
    server: tuple[Any, _Board], monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb_via_tools
    from tests.conftest import call_tool_text

    mcp, board = server

    def drc(board_file: Path, name: str) -> dict[str, Any]:
        grown = _sizes(board_file.read_text(encoding="utf-8"))["a"][0] == "0.6"
        isolated = {"type": "unconnected_items", "description": "Missing connection",
                    "items": [{"uuid": "p1", "description": "Pad 3 of U1"}]}  # fmt: skip
        return {"violations": [], "unconnected_items": [isolated] if grown else []}

    monkeypatch.setattr(pcb_via_tools, "_drc", drc)
    text = await call_tool_text(
        mcp,
        "pcb_resize_vias",
        {"new_diameter_mm": 0.6, "new_drill_mm": 0.3, "uuids": ["a"], "dry_run": False},
    )
    assert "Nothing was changed" in text and "Missing connection with Pad 3 of U1" in text
    assert board.updated == []


@pytest.mark.anyio
async def test_bad_requests_are_refused_before_reading_the_board(
    server: tuple[Any, _Board],
) -> None:
    from tests.conftest import call_tool_text

    mcp, _board = server
    for args, answer in (
        ({"new_diameter_mm": 0.6, "new_drill_mm": 0.3}, "Say which vias"),
        ({"new_diameter_mm": 0.3, "new_drill_mm": 0.3, "nets": ["A"]}, "does not fit"),
        ({"new_diameter_mm": float("nan"), "new_drill_mm": 0.3, "nets": ["A"]}, "above 0"),
        (
            {"new_diameter_mm": 0.6, "new_drill_mm": 0.3, "nets": ["A"],
             "fallback_diameter_mm": 0.5},
            "Give both",
        ),
    ):  # fmt: skip
        assert answer in await call_tool_text(mcp, "pcb_resize_vias", args)
