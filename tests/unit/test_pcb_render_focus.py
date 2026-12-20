"""pcb_render_focus: close pictures of parts, nets and areas from the board in memory."""

from __future__ import annotations

import io
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from kicad_mcp.connection import KiCadConnectionError
from kicad_mcp.server import build_server
from kicad_mcp.tools import pcb_focus_tools as focus
from tests.conftest import call_tool_text

MM = 1_000_000


def _v(x_mm: float, y_mm: float) -> SimpleNamespace:
    return SimpleNamespace(x=round(x_mm * MM), y=round(y_mm * MM))


def _box2(x1: float, y1: float, x2: float, y2: float) -> SimpleNamespace:
    return SimpleNamespace(pos=_v(x1, y1), size=_v(x2 - x1, y2 - y1))


class Track:
    def __init__(self, start: tuple[float, float], end: tuple[float, float], width: float) -> None:
        self.start, self.end, self.width = _v(*start), _v(*end), round(width * MM)


class Via:
    def __init__(self, at: tuple[float, float], diameter: float) -> None:
        self.position = _v(*at)
        layer = SimpleNamespace(size=SimpleNamespace(x_nm=round(diameter * MM)))
        self.padstack = SimpleNamespace(proto=SimpleNamespace(copper_layers=[layer]))


class Pad:
    def __init__(self, box: tuple[float, float, float, float]) -> None:
        self.box = box


class Footprint:
    def __init__(self, ref: str, box: tuple[float, float, float, float]) -> None:
        self.reference_field = SimpleNamespace(text=SimpleNamespace(value=ref))
        self.box = box


class Board:
    def __init__(self, folder: Path | None = None) -> None:
        self.folder = folder or Path(".")
        self.unmeasurable: set[str] = set()
        self.unmeasurable_pads = False
        self.on_snapshot: Any = lambda n: None
        self.snapshots = 0
        self.footprints = [Footprint("U18", (40, 50, 50, 56)), Footprint("R1", (60, 50, 62, 51))]
        self.net_items: dict[str, list[Any]] = {
            "SIG": [
                Track((40, 40), (60, 40), 0.5),
                Via((60, 40), 0.6),
                Pad((39, 39, 41, 41)),
            ]
        }

    @property
    def document(self) -> Any:  # noqa: ANN401
        from kipy.proto.common.types import base_types_pb2

        doc = base_types_pb2.DocumentSpecifier()
        doc.board_filename = "pcb.kicad_pcb"
        doc.project.path = str(self.folder)
        doc.project.name = "pcb"
        return doc

    def get_footprints(self) -> list[Footprint]:
        return self.footprints

    def get_item_bounding_box(self, items: Any) -> Any:  # noqa: ANN401
        if isinstance(items, list):
            return [self.get_item_bounding_box(item) for item in items]
        if isinstance(items, Footprint) and _ref(items) in self.unmeasurable:
            return None
        if isinstance(items, Pad) and self.unmeasurable_pads:
            return None
        if isinstance(items, Track):
            xs = sorted((items.start.x, items.end.x))
            ys = sorted((items.start.y, items.end.y))
            half = items.width // 2
            return SimpleNamespace(
                pos=SimpleNamespace(x=xs[0] - half, y=ys[0] - half),
                size=SimpleNamespace(x=xs[1] - xs[0] + 2 * half, y=ys[1] - ys[0] + 2 * half),
            )
        if isinstance(items, Via):
            r = items.padstack.proto.copper_layers[0].size.x_nm // 2
            return SimpleNamespace(
                pos=SimpleNamespace(x=items.position.x - r, y=items.position.y - r),
                size=SimpleNamespace(x=2 * r, y=2 * r),
            )
        return _box2(*items.box)

    def get_nets(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=name) for name in self.net_items]

    def get_items_by_net(self, nets: list[Any], types: Any = None) -> list[Any]:  # noqa: ANN401
        return [item for net in nets for item in self.net_items[net.name]]

    def get_as_string(self) -> str:
        self.snapshots += 1
        self.on_snapshot(self.snapshots)
        return "(kicad_pcb (version 20261217))\n"

    def save_as(self, path: str, overwrite: bool, include_project: bool) -> None:
        raise AssertionError("save_as writes the user's project settings; never used")


def _ref(footprint: Footprint) -> str:
    return str(footprint.reference_field.text.value)


@pytest.fixture
def plotted(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    pytest.importorskip("pypdfium2")
    from tests.unit.test_datasheet_tools import _make_pdf

    calls: list[list[str]] = []

    def fake_run_cli_variants(variants: list[list[str]]) -> tuple[int, str, str]:
        args = variants[0]
        calls.append(args)
        _make_pdf(Path(args[args.index("--output") + 1]))
        return 0, "", ""

    monkeypatch.setattr("kicad_mcp.tools.export_support._run_cli_variants", fake_run_cli_variants)
    return calls


def _use_board(
    monkeypatch: pytest.MonkeyPatch, board: Board | None, relation: str = "closed"
) -> None:
    def fake_get_board() -> Board:
        if board is None:
            raise KiCadConnectionError("no board open")
        return board

    monkeypatch.setattr(focus, "get_board", fake_get_board)
    monkeypatch.setattr(focus, "open_board_relation", lambda: relation)


async def _call(server: Any, args: dict[str, Any]) -> tuple[str, bytes | None]:  # noqa: ANN401
    import base64

    result = await server.call_tool("pcb_render_focus", args)
    content = result[0] if isinstance(result, tuple) else result
    text = "\n".join(getattr(item, "text", "") for item in content if item.type == "text")
    images = [base64.b64decode(item.data) for item in content if item.type == "image"]
    return text, images[0] if images else None


def test_parse_area_normalises_and_refuses_bad_input() -> None:
    assert focus.parse_area("10,20,5,8") == (5.0, 8.0, 10.0, 20.0)
    for bad in ["1,2,3", "a,b,c,d", "nan,0,1,1", "inf,0,1,1", "0,0,1e308,1", "1,1,1,5"]:
        with pytest.raises(ValueError):
            focus.parse_area(bad)


def test_arc_points_follow_the_arc_through_its_mid_point_within_the_error() -> None:
    track = SimpleNamespace(start=_v(-1, 0), mid=_v(0, -1), end=_v(1, 0), width=200_000)
    arc = focus._arc(track)
    assert arc is not None
    points = focus.arc_points(arc, 0.001)
    assert points[0] == pytest.approx((-1, 0), abs=1e-6)
    assert points[-1] == pytest.approx((1, 0), abs=1e-6)
    assert all(math.hypot(x, y) == pytest.approx(1, abs=1e-6) for x, y in points)
    assert all(y <= 1e-9 for _, y in points)  # the side the mid point is on
    other = focus._arc(SimpleNamespace(start=_v(-1, 0), mid=_v(0, 1), end=_v(1, 0), width=1))
    assert other is not None and all(y >= -1e-9 for _, y in focus.arc_points(other, 0.001))

    # Codex's case: a 50 mm semicircle drawn at 1000 px/mm stays within a quarter pixel.
    big = focus._arc(SimpleNamespace(start=_v(40, 60), mid=_v(90, 10), end=_v(140, 60), width=1))
    assert big is not None
    error = 0.25 / 1000
    pts = focus.arc_points(big, error)
    for (ax, ay), (bx, by) in zip(pts, pts[1:], strict=False):
        mid = ((ax + bx) / 2, (ay + by) / 2)
        assert 50 - math.hypot(mid[0] - 90, mid[1] - 60) <= error + 1e-9


@pytest.mark.anyio
async def test_references_draw_the_board_in_memory_with_a_margin(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, plotted: list[list[str]]
) -> None:
    board = Board(sample_project)
    _use_board(monkeypatch, board)
    server = build_server("full")
    before = {p: p.read_bytes() for p in sample_project.rglob("*") if p.is_file()}

    text, png = await _call(server, {"references": ["U18"], "margin_mm": 2})

    assert "Area drawn (x1,y1,x2,y2 mm): 38.000,48.000,52.000,58.000" in text
    assert "unsaved edits included (nothing was saved)" in text
    args = plotted[0]
    assert "kicad-mcp-focus-" in args[-1] and args[-1].endswith("board.kicad_pcb")
    assert not Path(args[-1]).exists()  # the private copy is removed
    assert args[args.index("--scale") + 1] == "1" and "--mirror" not in args
    assert args[args.index("--bg-color") + 1] == "#001023"
    picture = Path(text.split("Picture: ")[1].splitlines()[0])
    assert picture.is_file() and picture.read_bytes() == png
    after = {p: p.read_bytes() for p in sample_project.rglob("*") if p.is_file()}
    assert {p: b for p, b in after.items() if p != picture} == before  # nothing else written

    second, _ = await _call(server, {"references": ["U18"], "margin_mm": 2})
    assert second.split("Picture: ")[1].splitlines()[0] != str(picture)


@pytest.mark.anyio
async def test_net_area_and_highlight_are_drawn_where_the_copper_is(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, plotted: list[list[str]]
) -> None:
    from PIL import Image as PILImage

    _use_board(monkeypatch, Board(sample_project))
    server = build_server("full")

    text, png = await _call(
        server,
        {"net": "SIG", "margin_mm": 1, "highlight_net": "SIG", "pixels_per_mm": 10},
    )

    assert "Area drawn (x1,y1,x2,y2 mm): 38.000,38.000,61.300,42.000" in text
    assert "Highlighted net SIG: 1 tracks, 1 vias, 1 pads." in text
    assert png is not None
    image = PILImage.open(io.BytesIO(png)).convert("RGB")
    assert image.size == (233, 40)
    _, plain_png = await _call(server, {"net": "SIG", "margin_mm": 1, "pixels_per_mm": 10})
    assert plain_png is not None
    plain = PILImage.open(io.BytesIO(plain_png)).convert("RGB")
    on_track = (round((50 - 38) * 10), round((40 - 38) * 10))
    off_track = (round((50 - 38) * 10), round((39 - 38) * 10) - 4)
    red, green, _ = image.getpixel(on_track)
    assert red > 200 and green < 200 and image.getpixel(on_track) != plain.getpixel(on_track)
    assert image.getpixel(off_track) == plain.getpixel(off_track)


@pytest.mark.anyio
async def test_without_an_open_board_only_an_area_of_the_saved_file_is_drawn(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, plotted: list[list[str]]
) -> None:
    _use_board(monkeypatch, None, relation="closed")
    server = build_server("full")

    refused = await call_tool_text(server, "pcb_render_focus", {"references": ["U18"]})
    assert "needs this project's board open in KiCad (no board open)" in refused
    assert not plotted

    text, png = await _call(server, {"area": "20,20,60,50"})
    assert png is not None
    assert "unsaved edits are not shown (no board open)" in text
    assert plotted[0][-1].endswith(".kicad_pcb") and "kicad-mcp-focus-" not in plotted[0][-1]


@pytest.mark.anyio
async def test_a_kicad_that_does_not_answer_is_not_taken_for_a_closed_board(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, plotted: list[list[str]]
) -> None:
    _use_board(monkeypatch, None, relation="unknown")
    server = build_server("full")

    refused = await call_tool_text(server, "pcb_render_focus", {"area": "20,20,60,50"})
    assert "may have this board open with unsaved edits" in refused and not plotted

    def never() -> Board:
        raise AssertionError("saved_file must not ask KiCad")

    monkeypatch.setattr(focus, "get_board", never)
    text, png = await _call(server, {"area": "20,20,60,50", "saved_file": True})
    assert png is not None and "unsaved edits are not shown (saved_file was asked for)" in text
    no = await call_tool_text(server, "pcb_render_focus", {"net": "SIG", "saved_file": True})
    assert "saved_file draws an area only" in no


@pytest.mark.anyio
async def test_notes_and_refusals(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, plotted: list[list[str]]
) -> None:
    board = Board(sample_project)
    _use_board(monkeypatch, board)
    server = build_server("full")

    def move_once(n: int) -> None:
        if n == 1:
            board.footprints[0].box = (41, 50, 51, 56)

    board.on_snapshot = move_once  # the first copy is taken again; the second is steady
    once, _ = await _call(server, {"references": ["U18"], "margin_mm": 0})
    assert "41.000,50.000,51.000,56.000" in once and "kept changing" not in once
    assert board.snapshots == 2

    def move_always(n: int) -> None:
        board.footprints[0].box = (40 + n, 50, 50 + n, 56)

    board.on_snapshot = move_always
    moving, _ = await _call(server, {"references": ["U18"]})
    assert "The board kept changing while the picture was made" in moving

    def reroute(n: int) -> None:  # the net keeps its bounds; its track moves
        board.net_items["SIG"][0] = Track((40, 40 + 0.1 * (n % 2)), (60, 40), 0.5)

    board.on_snapshot = reroute
    rerouted, _ = await _call(server, {"area": "30,30,70,50", "highlight_net": "SIG"})
    assert "kept changing" in rerouted
    board.on_snapshot = lambda n: None

    board.net_items["PADS"] = [Pad((1, 1, 2, 2))]
    board.unmeasurable_pads = True
    pads, _ = await _call(server, {"area": "30,30,70,50", "highlight_net": "PADS"})
    assert "1 pad(s) of net PADS could not be measured" in pads
    assert "has no tracks, vias or pads" not in pads
    board.unmeasurable_pads = False

    board.footprints.append(Footprint("R2", (70, 50, 72, 51)))
    board.unmeasurable = {"R2"}
    unsized = await call_tool_text(server, "pcb_render_focus", {"references": ["U18", "R2"]})
    assert "KiCad gave no size for R2." in unsized

    cut, _ = await _call(server, {"area": "200,270,230,300"})
    assert "Area drawn (x1,y1,x2,y2 mm): 200.000,270.000,215.900,279.400" in cut
    assert "cut to the drawing sheet" in cut

    for args, message in [
        ({}, "exactly one of"),
        ({"references": ["U18"], "net": "SIG"}, "exactly one of"),
        ({"references": ["U99"]}, "Not on the board: U99"),
        ({"net": "NOPE"}, "No net named 'NOPE'"),
        ({"area": "900,900,950,950"}, "outside the"),
        ({"area": "0,0,3000,10"}, "larger than 2000 mm"),
        ({"area": "10,10,110,10.01"}, "under 8 pixels"),
        ({"area": "10,10,11,11", "pixels_per_mm": 0.1}, "under 8 pixels"),
        ({"references": ["U18"], "margin_mm": 60}, "margin_mm"),
        ({"references": ["U18"], "pixels_per_mm": -1}, "pixels_per_mm"),
        ({"references": ["U18"], "background": "blue"}, "background"),
        ({"references": ["U18"], "layers": " , "}, "at least one layer"),
    ]:
        assert message in await call_tool_text(server, "pcb_render_focus", args), args
