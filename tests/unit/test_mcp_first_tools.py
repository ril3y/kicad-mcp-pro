"""Tools that replace one-off scripts: symbol pins, grouped checks, reload."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_mcp.server import build_server
from kicad_mcp.tools import dev, validation
from kicad_mcp.utils import symbol_library
from tests.conftest import call_tool_text

LIBRARY = """(kicad_symbol_lib
\t(symbol "BASE"
\t\t(property "Description" "Base part")
\t\t(property "Footprint" "Lib:SOIC")
\t\t(symbol "BASE_1_1"
\t\t\t(pin power_in line
\t\t\t\t(at 0 5.08 270)
\t\t\t\t(length 2.54)
\t\t\t\t(name "VCC")
\t\t\t\t(number "8")
\t\t\t)
\t\t\t(pin input line
\t\t\t\t(at -5.08 0 0)
\t\t\t\t(length 2.54)
\t\t\t\t(hide yes)
\t\t\t\t(name "DI")
\t\t\t\t(number "4")
\t\t\t)
\t\t)
\t)
\t(symbol "MIDDLE"
\t\t(extends "BASE")
\t\t(property "Description" "Middle part")
\t)
\t(symbol "LEAF"
\t\t(extends "MIDDLE")
\t\t(property "Datasheet" "https://example.com/leaf.pdf")
\t)
)
"""


def test_base_chain_follows_every_link() -> None:
    assert symbol_library.base_chain(LIBRARY, "LEAF") == ["LEAF", "MIDDLE", "BASE"]
    assert symbol_library.base_chain(LIBRARY, "BASE") == ["BASE"]
    with pytest.raises(KeyError):
        symbol_library.base_chain(LIBRARY, "MISSING")


def test_symbol_pins_are_sorted_and_flag_hidden_pins() -> None:
    pins = symbol_library.symbol_pins(symbol_library.symbol_block(LIBRARY, "BASE") or "")
    assert [(pin["number"], pin["name"], pin["type"], pin["hidden"]) for pin in pins] == [
        ("4", "DI", "input", True),
        ("8", "VCC", "power_in", False),
    ]


@pytest.mark.anyio
async def test_symbol_info_and_derive_reach_the_base_symbol(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("kicad_mcp.tools.library_index._read_symbol_file", lambda library: LIBRARY)
    server = build_server("full")

    info = await call_tool_text(
        server, "lib_get_symbol_info", {"library": "Stock", "symbol_name": "LEAF"}
    )
    made = await call_tool_text(
        server,
        "lib_derive_part",
        {"base_library": "Stock", "base_symbol": "LEAF", "name": "MY_PART", "library": "Parts"},
    )
    mine = await call_tool_text(
        server, "lib_get_symbol_info", {"library": "Parts", "symbol_name": "MY_PART"}
    )

    assert "Derived from: MIDDLE -> BASE (base symbol: BASE)" in info
    assert "- Description: Middle part" in info
    assert "4 DI (input, hidden)" in info
    assert "base symbol BASE" in made
    assert "8 VCC (power_in)" in mine
    assert "- Description: Middle part" in mine
    assert "- Datasheet: https://example.com/leaf.pdf" in mine


def _entry(kind: str, severity: str, *items: str) -> dict[str, object]:
    return {
        "type": kind,
        "severity": severity,
        "description": f"about {kind}",
        "items": [{"description": text} for text in items],
    }


@pytest.mark.anyio
async def test_grouped_checks_show_items_and_filter_by_reference(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    drc: dict[str, object] = {
        "violations": [
            _entry("clearance", "error", "Pad 1 [GND] of C1 on F.Cu", "Track [VIN] on F.Cu"),
            _entry("silk_overlap", "warning", "Footprint R10"),
            _entry("silk_overlap", "warning", "Footprint R1"),
        ],
        "unconnected_items": [
            _entry("unconnected_items", "error", "Pad 2 [GND] of C1 on F.Cu", "Pad 9 of U2 on F.Cu")
        ],
    }
    erc: dict[str, object] = {
        "sheets": [
            {
                "path": "/Power/",
                "violations": [_entry("pin_not_driven", "error", "Symbol U1 Pin 4")],
            }
        ]
    }
    monkeypatch.setattr(validation, "_run_drc_report", lambda name: (Path("d.json"), drc, None))
    monkeypatch.setattr(validation, "_run_erc_report", lambda name: (Path("e.json"), erc, None))
    server = build_server("full")

    board = await call_tool_text(server, "run_drc", {"references": ["C1", "R1"]})
    schematic = await call_tool_text(server, "run_erc", {"group": True})
    flat = await call_tool_text(server, "run_drc", {})

    assert "Limited to C1, R1: 2 violation(s), 1 unrouted connection(s)." in board
    assert "[error] clearance x1" in board
    assert "Footprint R10" not in board  # R1 must not match R10
    assert "Pad 2 [GND] of C1 on F.Cu <-> Pad 9 of U2 on F.Cu" in board
    assert "[error] pin_not_driven x1: about pin_not_driven" in schematic
    assert "/Power/: Symbol U1 Pin 4" in schematic
    assert "- [error] about clearance" in flat

    only = await call_tool_text(server, "run_drc", {"types": ["silk_overlap"]})
    assert "silk_overlap x2" in only and "Footprint R10" in only
    assert "clearance x1" not in only and "Unrouted connections" not in only


@pytest.mark.anyio
async def test_dev_tools_are_off_by_default(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KICAD_MCP_DEV_TOOLS", raising=False)
    assert not dev.enabled()
    plain = build_server("full")
    assert not dev.TOOL_NAMES & {tool.name for tool in await plain.list_tools()}


_RELOAD_SCRIPT = """
import asyncio
from kicad_mcp.server import build_server

async def main():
    server = build_server("full")
    names = {tool.name for tool in await server.list_tools()}
    assert {"dev_reload_tools", "dev_call_tool"} <= names, "dev tools missing"
    def text(result):
        content = result[0] if isinstance(result, tuple) else result
        return " ".join(getattr(item, "text", "") for item in content)

    reloaded = text(await server.call_tool("dev_reload_tools", {}))
    assert "Reloaded." in reloaded, reloaded
    assert {tool.name for tool in await server.list_tools()} == names, "tool set changed"
    through = text(await server.call_tool(
        "dev_call_tool", {"name": "kicad_get_project_info", "arguments": {}}
    ))
    assert "Current project configuration" in through, through
    # A second reload must still reach the server the client talks to, not the copy
    # built by the first reload.
    import sys
    reloaded = text(await server.call_tool("dev_reload_tools", {}))
    assert "Reloaded." in reloaded, reloaded
    live_fn = server._tool_manager._tools["sch_draw"].fn
    current = sys.modules["kicad_mcp.tools.schematic_add_tools"]
    assert live_fn.__globals__ is current.__dict__, "second reload left stale tools in place"
    # One tool from every module split out of the large files must come from the
    # module now loaded under its name (decorators unwrapped).
    owners = {
        "drc_list_rules": "drc_rules", "project_auto_fix_loop": "project_workflow",
        "lib_search_components": "library_sourcing", "lib_derive_part": "library_authoring",
        "lib_search_symbols": "library", "sch_delete_items": "schematic_edit_tools",
        "sch_build_circuit": "schematic_circuit_tools",
        "sch_create_sheet": "schematic_sheet_tools", "sch_trace_net": "schematic_route_tools",
        "sch_set_sheet_size": "schematic_layout_tools",
        "sch_list_templates": "schematic_template_tools", "pcb_get_nets": "pcb_read_tools",
        "pcb_set_design_rules": "pcb_rules_tools", "pcb_add_track": "pcb_edit_tools",
        "pcb_route_connection": "pcb_route_tools", "pcb_save": "pcb_board_tools",
        "pcb_move_footprint": "pcb_placement_tools", "pcb_sync_from_schematic": "pcb_sync_tools",
        "pcb_align_footprints": "pcb_auto_place_tools", "pcb_add_zone": "pcb_feature_tools",
    }
    for tool, module in owners.items():
        fn = server._tool_manager._tools[tool].fn
        while hasattr(fn, "__wrapped__"):
            fn = fn.__wrapped__
        loaded = sys.modules[f"kicad_mcp.tools.{module}"]
        assert fn.__globals__ is loaded.__dict__, f"{tool} is not from the loaded {module}"
    # Shared state has one owner in each generation.
    import kicad_mcp.ipc as ipc
    gate = sys.modules["kicad_mcp.ipc.sch_gate"]
    facade = sys.modules["kicad_mcp.ipc.runtime_gate"]
    assert ipc.SchematicIPCRequiredError is facade.SchematicIPCRequiredError
    assert facade.SchematicIPCRequiredError is gate.SchematicIPCRequiredError
    assert facade.reset_runtime_gate_cache is gate.reset_runtime_gate_cache
    intent = sys.modules["kicad_mcp.tools.design_intent_state"]
    spec = sys.modules["kicad_mcp.tools.project_spec"]
    assert intent._resolver is spec.resolve_design_intent, "design-intent resolver not installed"
    print("RELOAD-OK")

asyncio.run(main())
"""


def test_dev_tools_reload_and_call_in_a_fresh_process(tmp_path: Path) -> None:
    """Run in a subprocess: a reload swaps the server's modules, which must not leak
    into the other tests of this run."""
    import os
    import subprocess
    import sys

    env = {**os.environ, "KICAD_MCP_DEV_TOOLS": "1", "KICAD_MCP_PROJECT_DIR": str(tmp_path)}
    env.pop("KICAD_MCP_HEADLESS", None)
    done = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", _RELOAD_SCRIPT],
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
        check=False,
    )
    assert "RELOAD-OK" in done.stdout, done.stdout[-600:] + done.stderr[-1200:]


@pytest.mark.anyio
async def test_lib_set_pin_types_sets_many_and_refuses_bad_input(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = sample_project / "parts.kicad_sym"
    library.write_text(LIBRARY, encoding="utf-8")
    monkeypatch.setattr(
        "kicad_mcp.tools.library_authoring.validate_via_kicad_cli",
        lambda text, cli, **kw: (True, ""),
    )
    server = build_server("full")
    args = {"symbol_name": "BASE", "library_path": str(library)}

    bad_type = await call_tool_text(
        server, "lib_set_pin_types", {**args, "pin_types": {"4": "sideways"}}
    )
    bad_pin = await call_tool_text(
        server, "lib_set_pin_types", {**args, "pin_types": {"9": "input"}}
    )
    done = await call_tool_text(
        server, "lib_set_pin_types", {**args, "pin_types": {"4": "output", "8": "power_in"}}
    )

    assert "Unknown pin type(s): sideways" in bad_type
    assert "No such pin(s) on 'BASE': 9" in bad_pin
    assert "Set the type of 1 pin(s)" in done
    pins = symbol_library.symbol_pins(
        symbol_library.symbol_block(library.read_text(encoding="utf-8"), "BASE") or ""
    )
    assert [(pin["number"], pin["type"]) for pin in pins] == [("4", "output"), ("8", "power_in")]


class _Point:
    def __init__(self, x_mm: float, y_mm: float) -> None:
        self.x, self.y = int(x_mm * 1e6), int(y_mm * 1e6)


class _Thing:
    def __init__(self, ident: str, *points: tuple[float, float]) -> None:
        self.id = ident
        self.start = self.position = _Point(*points[0])
        self.end = _Point(*points[-1])


@pytest.mark.anyio
async def test_block_tools_take_only_what_lies_inside(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pcb_move_block and pcb_delete_block_copper act on a rectangle of layout."""
    from contextlib import contextmanager

    class Board:
        def __init__(self) -> None:
            self.updated: list[object] = []
            self.removed: list[object] = []
            self.footprints = [_Thing("fp-in", (60, 60)), _Thing("fp-out", (110, 80))]
            self.tracks = [_Thing("t-in", (56, 56), (62, 56)), _Thing("t-half", (62, 56), (90, 56))]
            self.vias = [_Thing("v-in", (58, 58))]

        def get_footprints(self) -> list[_Thing]:
            return self.footprints

        def get_tracks(self) -> list[_Thing]:
            return self.tracks

        def get_vias(self) -> list[_Thing]:
            return self.vias

        def get_zones(self) -> list[_Thing]:
            return []

        def update_items(self, items: list[object]) -> None:
            self.updated = list(items)

        def remove_items_by_id(self, ids: list[object]) -> None:
            self.removed = list(ids)

    board = Board()

    @contextmanager
    def transaction():  # noqa: ANN202
        yield board

    for _module in ("pcb", "pcb_placement_tools", "pcb_edit_tools"):
        monkeypatch.setattr(f"kicad_mcp.tools.{_module}.get_board", lambda: board)
    for _module in ("pcb_placement_tools", "pcb_edit_tools"):
        monkeypatch.setattr(f"kicad_mcp.tools.{_module}.board_transaction", transaction)
    server = build_server("full")
    box = {"x1_mm": 54, "y1_mm": 54, "x2_mm": 72, "y2_mm": 71}

    moved = await call_tool_text(server, "pcb_move_block", {**box, "dx_mm": 50, "dy_mm": 40})
    assert "Moved 1 footprints, 1 tracks, 1 vias, 0 zones" in moved
    assert {item.id for item in board.updated} == {"fp-in", "t-in", "v-in"}

    class _Field:
        def __init__(self, value: str) -> None:
            self.text = type("T", (), {"value": value})()

    board.footprints[0].reference_field = _Field("U5")
    board.footprints[1].reference_field = _Field("R1")
    gone = await call_tool_text(server, "pcb_delete_footprints", {"references": ["U5", "X9"]})
    assert "Deleted U5. Not on the board: X9." in gone
    assert board.removed == ["fp-in"]

    box = {"x1_mm": 104, "y1_mm": 94, "x2_mm": 122, "y2_mm": 111}
    deleted = await call_tool_text(server, "pcb_delete_block_copper", box)
    assert "Deleted 1 tracks, 1 vias, 0 zones" in deleted
    assert set(board.removed) == {"t-in", "v-in"}


class _Arc(_Thing):
    def __init__(self, ident: str, *points: tuple[float, float]) -> None:
        super().__init__(ident, points[0], points[2])
        self.mid = _Point(*points[1])


@pytest.mark.anyio
async def test_block_tools_judge_arcs_by_their_curve(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An arc moves with its midpoint and counts as inside only if its bulge is."""
    from contextlib import contextmanager

    # Ends at y=0, bulging to y=5: inside a box spanning y -1..1 by its ends only.
    bulging = _Arc("arc-out", (0, 0), (5, 5), (10, 0))
    # Ends at y=0, bulging to y=0.5: wholly inside the same box.
    shallow = _Arc("arc-in", (0, 0), (5, 0.5), (10, 0))

    class Board:
        def __init__(self) -> None:
            self.updated: list[object] = []
            self.removed: list[object] = []

        def get_footprints(self) -> list[object]:
            return []

        def get_tracks(self) -> list[object]:
            return [bulging, shallow]

        def get_vias(self) -> list[object]:
            return []

        def get_zones(self) -> list[object]:
            return []

        def update_items(self, items: list[object]) -> None:
            self.updated = list(items)

        def remove_items_by_id(self, ids: list[object]) -> None:
            self.removed = list(ids)

    board = Board()

    @contextmanager
    def transaction():  # noqa: ANN202
        yield board

    for _module in ("pcb", "pcb_placement_tools"):
        monkeypatch.setattr(f"kicad_mcp.tools.{_module}.get_board", lambda: board)
    monkeypatch.setattr("kicad_mcp.tools.pcb_placement_tools.board_transaction", transaction)
    server = build_server("full")
    box = {"x1_mm": -1, "y1_mm": -1, "x2_mm": 11, "y2_mm": 1}

    deleted = await call_tool_text(server, "pcb_delete_block_copper", box)
    assert "Deleted 1 tracks" in deleted
    assert board.removed == ["arc-in"]

    moved = await call_tool_text(server, "pcb_move_block", {**box, "dx_mm": 20, "dy_mm": 0})
    assert "1 tracks" in moved
    assert [item.id for item in board.updated] == ["arc-in"]
    assert (shallow.start.x, shallow.mid.x, shallow.end.x) == (20_000_000, 25_000_000, 30_000_000)
    assert shallow.mid.y == 500_000
    assert bulging.mid.x == 5_000_000


def test_track_geometry_uses_the_arc_not_its_chord() -> None:
    from kicad_mcp.tools import pcb

    arc = _Arc("a", (0, 0), (5, 5), (10, 0))
    straight = _Thing("t", (0, 0), (10, 0))
    # 0.5 mm above the chord, 4.5 mm from the curve.
    assert pcb._track_distance_mm(arc, 5.0, 0.5) == pytest.approx(4.5)
    assert pcb._track_distance_mm(straight, 5.0, 0.5) == pytest.approx(0.5)
    assert pcb._track_bounds_mm(arc) == pytest.approx((0.0, 0.0, 10.0, 5.0))
    points = pcb._track_points_mm(arc)
    assert len(points) > 2
    assert max(y for _x, y in points) == pytest.approx(5.0, abs=0.05)
    assert pcb._track_points_mm(straight) == [(0.0, 0.0), (10.0, 0.0)]


def test_only_parentless_headless_servers_count_as_orphans() -> None:
    from kicad_mcp.ipc import headless

    listing = """
  100     1 /K/kicad-cli api-server --socket /tmp/kmcp-old1/board.sock /p/a.kicad_pcb
  101   900 /K/kicad-cli api-server --socket /tmp/kmcp-live/board.sock /p/a.kicad_pcb
  102     1 /K/kicad /p/a.kicad_pro
  103     1 /usr/bin/python other --socket /tmp/kmcp-x/board.sock
"""
    expected = Path("/tmp/kmcp-old1")  # noqa: S108 - a path in test text, nothing is created
    assert headless.orphaned_servers(listing) == [(100, expected)]


@pytest.mark.anyio
async def test_lib_number_footprint_pads_numbers_only_the_unnumbered(sample_project: Path) -> None:
    folder = sample_project / "libs" / "Parts.pretty"
    folder.mkdir(parents=True)
    footprint = folder / "QFN.kicad_mod"
    footprint.write_text(
        '(footprint "QFN" (pad "" thru_hole circle (at 0 0)) (pad "37" smd rect (at 0 0)))',
        encoding="utf-8",
    )
    server = build_server("full")
    args = {"library": "Parts", "footprint": "QFN", "number": "37"}

    first = await call_tool_text(server, "lib_number_footprint_pads", args)
    again = await call_tool_text(server, "lib_number_footprint_pads", args)

    assert "Numbered 1 pad(s)" in first
    assert footprint.read_text(encoding="utf-8").count('(pad "37"') == 2
    assert "no unnumbered pads" in again


def test_parse_ses_gives_tracks_and_vias_in_board_millimetres() -> None:
    from kicad_mcp.utils.freerouting import parse_ses

    ses = """(session board.ses (base_design board.dsn)
      (routes (resolution um 10)
        (library_out
          (padstack "Via[0-3]_600:300_um"
            (shape (circle F.Cu 6000 0 0)) (shape (circle B.Cu 6000 0 0)) (attach off)))
        (network_out
          (net "/LED_EN"
            (wire (path F.Cu 2000 1040000 -850000 1060000 -850000 1060000 -870000))
            (via "Via[0-3]_600:300_um" 1060000 -870000))
          (net GND (wire (path B.Cu 5000 0 0 10000 0))))))"""
    tracks, vias = parse_ses(ses)

    assert tracks[0] == {
        "net": "/LED_EN", "layer": "F.Cu", "width": 0.2,
        "x1": 104.0, "y1": 85.0, "x2": 106.0, "y2": 85.0,
    }  # fmt: skip
    assert (tracks[1]["x2"], tracks[1]["y2"]) == (106.0, 87.0)
    assert tracks[2]["net"] == "GND" and tracks[2]["width"] == 0.5
    assert vias == [
        {
            "net": "/LED_EN", "x": 106.0, "y": 87.0, "diameter": 0.6, "drill": 0.3,
            "layers": ["F.Cu", "B.Cu"],
        }
    ]  # fmt: skip


_SES = """(session board.ses
  (routes (resolution um 10)
    (library_out {library})
    (network_out (net GND {body}))))"""
_VIA_STACK = '(padstack "V1" (shape (circle F.Cu 4000 0 0)) (shape (circle B.Cu 4000 0 0)))'


def test_parse_ses_takes_via_size_from_its_padstack_not_its_name() -> None:
    from kicad_mcp.utils.freerouting import parse_ses

    # The name says 600/300 um; the padstack's circles say 400 um. The padstack wins.
    library = (
        '(padstack "Via[0-1]_600:200_um" (shape (circle F.Cu 4000 0 0))'
        " (shape (circle B.Cu 4000 0 0)))"
    )
    _tracks, vias = parse_ses(_SES.format(library=library, body='(via "Via[0-1]_600:200_um" 0 0)'))
    assert (vias[0]["diameter"], vias[0]["drill"]) == (0.4, 0.2)


@pytest.mark.parametrize(
    ("library", "body", "complaint"),
    [
        # A via whose padstack the session does not define.
        ("", '(via "Via[0-1]_600:300_um" 0 0)', "padstack"),
        # A padstack name with no drill in it: the drill cannot be known.
        (_VIA_STACK, '(via "V1" 0 0)', "drill"),
        # A square via.
        ('(padstack "Via[0-1]_600:300_um" (shape (rect F.Cu 0 0 10 10)))',
         '(via "Via[0-1]_600:300_um" 0 0)', "circle"),
        # A path with a dangling coordinate.
        ("", "(wire (path F.Cu 2000 0 0 10000))", "coordinate"),
        # An unclosed session.
        (_VIA_STACK, '(via "V1" 0 0', "unbalanced"),
    ],
)  # fmt: skip
def test_parse_ses_refuses_what_it_cannot_read_exactly(
    library: str, body: str, complaint: str
) -> None:
    from kicad_mcp.utils.freerouting import parse_ses

    text = _SES.format(library=library, body=body)
    if complaint == "unbalanced":
        text = text[:-1]
    with pytest.raises(ValueError, match=complaint):
        parse_ses(text)


def test_parse_ses_makes_one_via_per_position() -> None:
    from kicad_mcp.utils.freerouting import parse_ses

    library = (
        '(padstack "Via[0-1]_600:200_um" (shape (circle F.Cu 6000 0 0))'
        " (shape (circle B.Cu 6000 0 0)))"
    )
    body = '(via "Via[0-1]_600:200_um" 0 0 10000 20000 (type protect))'
    _tracks, vias = parse_ses(_SES.format(library=library, body=body))
    assert [(via["x"], via["y"]) for via in vias] == [(0.0, 0.0), (1.0, -2.0)]

    with pytest.raises(ValueError, match="coordinate"):
        parse_ses(_SES.format(library=library, body='(via "Via[0-1]_600:200_um" 0 0 10000)'))


def test_parse_ses_refuses_a_via_with_different_sizes_per_layer() -> None:
    from kicad_mcp.utils.freerouting import parse_ses

    library = (
        '(padstack "Via[0-1]_600:200_um" (shape (circle F.Cu 6000 0 0))'
        " (shape (circle B.Cu 4000 0 0)))"
    )
    with pytest.raises(ValueError, match="different sizes"):
        parse_ses(_SES.format(library=library, body='(via "Via[0-1]_600:200_um" 0 0)'))


def test_parse_ses_refuses_unknown_units() -> None:
    from kicad_mcp.utils.freerouting import parse_ses

    text = _SES.format(library="", body="").replace("resolution um 10", "resolution furlong 1")
    with pytest.raises(ValueError, match="furlong"):
        parse_ses(text)


def test_route_track_request_carries_points_layers_and_mode() -> None:
    """pcb_route_track: the request built for KiCad's RouteTrack command."""
    from kicad_mcp._master_proto.mp.board import board_types_pb2 as board_types
    from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
        GetOpenDocumentsResponse,
    )
    from kicad_mcp.ipc import route

    sent: list[object] = []

    class Client:
        def send(self, command: object, response_cls: type) -> object:
            if type(command).__name__ == "GetOpenDocuments":
                reply = GetOpenDocumentsResponse()
                reply.documents.add().board_filename = "a.kicad_pcb"
                return reply
            sent.append(command)
            reply = response_cls()
            track = board_types.Track()
            track.start.x_nm, track.end.x_nm = 1_000_000, 3_000_000
            track.layer = board_types.BoardLayer.Value("BL_F_Cu")
            track.width.value_nm = 200_000
            reply.items.add().Pack(track)
            reply.reached_end = True
            return reply

    done = route.route_track(
        (104.6, 85.5),
        (110.5, 84.0),
        "F_Cu",
        waypoints=[{"x": 106, "y": 85}, {"x": 108, "y": 84, "layer": "B.Cu"}],
        shove=True,
        width_mm=0.5,
        client=Client(),  # type: ignore[arg-type]
    )

    request = sent[0]
    assert type(request).DESCRIPTOR.full_name == "kiapi.board.commands.RouteTrack"
    assert (request.start.x_nm, request.end.y_nm) == (104_600_000, 84_000_000)  # type: ignore[attr-defined]
    assert request.mode == 2 and request.width.value_nm == 500_000  # type: ignore[attr-defined]
    assert not request.waypoints[0].HasField("layer")  # type: ignore[attr-defined]
    assert request.waypoints[1].layer == board_types.BoardLayer.Value("BL_B_Cu")  # type: ignore[attr-defined]
    assert done["reached_end"] and done["tracks"][0]["x2"] == 3.0 and done["vias"] == []


def test_arc_exactly_on_the_box_edge_counts_as_inside() -> None:
    from types import SimpleNamespace

    from kicad_mcp.tools import pcb

    def nm(x: int, y: int) -> SimpleNamespace:
        return SimpleNamespace(x=x, y=y)

    # Real board coordinates: float error put max x at 50.20000000000337 mm.
    arc = SimpleNamespace(
        start=nm(49_800_000, 60_000_000),
        mid=nm(50_000_000, 60_200_000),
        end=nm(50_200_000, 60_000_000),
    )
    assert pcb._track_within_mm(arc, 49.8, 60.0, 50.2, 60.2)
    # One nanometre short on any side and it is outside.
    assert not pcb._track_within_mm(arc, 49.8, 60.0, 50.199999, 60.2)
    assert not pcb._track_within_mm(arc, 49.8, 60.0, 50.2, 60.199999)
    assert not pcb._track_within_mm(arc, 49.800001, 60.0, 50.2, 60.2)
    straight = SimpleNamespace(start=nm(49_800_000, 60_000_000), end=nm(50_200_000, 60_000_000))
    assert pcb._track_within_mm(straight, 49.8, 60.0, 50.2, 60.0)


@pytest.mark.anyio
async def test_import_routes_builds_through_vias_and_refuses_partial_spans(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    from kipy.board_types import Net

    created: list[object] = []

    class Board:
        def create_items(self, items: list[object]) -> None:
            created.extend(items)

    @contextmanager
    def transaction():  # noqa: ANN202
        yield Board()

    monkeypatch.setattr("kicad_mcp.tools.pcb_route_tools.board_transaction", transaction)
    monkeypatch.setattr("kicad_mcp.tools.pcb_route_tools._find_net", lambda name: Net())
    server = build_server("full")
    routing = sample_project / "output" / "routing"
    routing.mkdir(parents=True, exist_ok=True)

    def session(shapes: str, wire_layer: str = "F.Cu") -> str:
        return (
            "(session b (routes (resolution um 10)"
            f' (library_out (padstack "Via[0-1]_600:200_um" {shapes}))'
            f" (network_out (net GND (wire (path {wire_layer} 2000 0 0 10000 0))"
            ' (via "Via[0-1]_600:200_um" 10000 0)))))'
        )

    through = "(shape (circle F.Cu 4000 0 0)) (shape (circle B.Cu 4000 0 0))"
    (routing / "ok.ses").write_text(session(through), encoding="utf-8")
    result = await call_tool_text(
        server, "pcb_import_routes", {"ses_path": "output/routing/ok.ses"}
    )
    assert "Imported 1 track piece(s) and 1 via(s)" in result
    via = created[-1]
    assert (via.diameter, via.drill_diameter) == (400_000, 200_000)  # type: ignore[attr-defined]

    created.clear()
    partial = "(shape (circle F.Cu 4000 0 0)) (shape (circle In1.Cu 4000 0 0))"
    (routing / "blind.ses").write_text(session(partial), encoding="utf-8")
    result = await call_tool_text(
        server, "pcb_import_routes", {"ses_path": "output/routing/blind.ses"}
    )
    assert result.startswith("Routes not imported")
    assert "In1.Cu" in result
    assert created == []

    for shapes in (
        "(shape (circle Bogus.Cu 4000 0 0))",
        through + " (shape (circle Bogus.Cu 4000 0 0))",
    ):
        (routing / "badvia.ses").write_text(session(shapes), encoding="utf-8")
        result = await call_tool_text(
            server, "pcb_import_routes", {"ses_path": "output/routing/badvia.ses"}
        )
        assert result.startswith("Routes not imported"), result
        assert "Bogus.Cu" in result
        assert created == []

    (routing / "silk.ses").write_text(session(through, "F.SilkS"), encoding="utf-8")
    result = await call_tool_text(
        server, "pcb_import_routes", {"ses_path": "output/routing/silk.ses"}
    )
    assert result.startswith("Routes not imported"), result
    assert "F.SilkS" in result
    assert created == []

    (routing / "badlayer.ses").write_text(session(through, "Nowhere.Cu"), encoding="utf-8")
    result = await call_tool_text(
        server, "pcb_import_routes", {"ses_path": "output/routing/badlayer.ses"}
    )
    assert result.startswith("Routes not imported")
    assert created == []
