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
    def __init__(self) -> None:
        self.footprints = [Footprint("U18", (40, 50, 50, 56)), Footprint("R1", (60, 50, 62, 51))]
        self.net_items: dict[str, list[Any]] = {
            "SIG": [
                Track((40, 40), (60, 40), 0.5),
                Via((60, 40), 0.6),
                Pad((39, 39, 41, 41)),
            ]
        }
        self.saved: list[str] = []
        self.move_after_save = False

    def get_footprints(self) -> list[Footprint]:
        return self.footprints

    def get_item_bounding_box(self, items: Any) -> Any:  # noqa: ANN401
        if isinstance(items, list):
            return [self.get_item_bounding_box(item) for item in items]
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

    def save_as(self, path: str, overwrite: bool, include_project: bool) -> None:
        assert overwrite and include_project
        Path(path).write_text("(kicad_pcb)\n", encoding="utf-8")
        self.saved.append(path)
        if self.move_after_save:
            self.footprints[0].box = (41, 50, 51, 56)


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


def _use_board(monkeypatch: pytest.MonkeyPatch, board: Board | None) -> None:
    def fake_get_board() -> Board:
        if board is None:
            raise KiCadConnectionError("no board open")
        return board

    monkeypatch.setattr(focus, "get_board", fake_get_board)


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


def test_arc_points_follow_the_arc_through_its_mid_point() -> None:
    arc = SimpleNamespace(start=_v(-1, 0), mid=_v(0, -1), end=_v(1, 0))
    points = focus._arc_points(arc)
    assert points[0] == pytest.approx((-1, 0), abs=1e-6)
    assert points[-1] == pytest.approx((1, 0), abs=1e-6)
    assert all(math.hypot(x, y) == pytest.approx(1, abs=1e-6) for x, y in points)
    assert all(y <= 1e-9 for _, y in points)  # the side the mid point is on
    other = focus._arc_points(SimpleNamespace(start=_v(-1, 0), mid=_v(0, 1), end=_v(1, 0)))
    assert all(y >= -1e-9 for _, y in other)


@pytest.mark.anyio
async def test_references_draw_the_board_in_memory_with_a_margin(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, plotted: list[list[str]]
) -> None:
    board = Board()
    _use_board(monkeypatch, board)
    server = build_server("full")

    text, png = await _call(server, {"references": ["U18"], "margin_mm": 2})

    assert "Area drawn (x1,y1,x2,y2 mm): 38.000,48.000,52.000,58.000" in text
    assert "unsaved edits included" in text
    assert board.saved and plotted[0][-1] == board.saved[0]  # the private copy was plotted
    assert "--bg-color" in plotted[0] and "#001023" in plotted[0]
    picture = Path(text.split("Picture: ")[1].splitlines()[0])
    assert picture.is_file() and picture.read_bytes() == png
    assert not Path(board.saved[0]).exists()  # the private copy is removed

    second, _ = await _call(server, {"references": ["U18"], "margin_mm": 2})
    assert second.split("Picture: ")[1].splitlines()[0] != str(picture)


@pytest.mark.anyio
async def test_net_area_and_highlight_are_drawn_where_the_copper_is(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, plotted: list[list[str]]
) -> None:
    from PIL import Image as PILImage

    _use_board(monkeypatch, Board())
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
    _use_board(monkeypatch, None)
    server = build_server("full")

    refused = await call_tool_text(server, "pcb_render_focus", {"references": ["U18"]})
    assert "needs this project's board open in KiCad (no board open)" in refused
    assert not plotted

    text, png = await _call(server, {"area": "20,20,60,50"})
    assert png is not None
    assert "unsaved edits are not shown (no board open)" in text
    assert plotted[0][-1].endswith(".kicad_pcb") and "kicad-mcp-focus-" not in plotted[0][-1]


@pytest.mark.anyio
async def test_notes_and_refusals(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, plotted: list[list[str]]
) -> None:
    board = Board()
    _use_board(monkeypatch, board)
    server = build_server("full")

    board.move_after_save = True
    moved, _ = await _call(server, {"references": ["U18"]})
    assert "The board changed while the picture was made" in moved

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
        ({"references": ["U18"], "margin_mm": 60}, "margin_mm"),
        ({"references": ["U18"], "pixels_per_mm": -1}, "pixels_per_mm"),
        ({"references": ["U18"], "background": "blue"}, "background"),
        ({"references": ["U18"], "layers": " , "}, "at least one layer"),
    ]:
        assert message in await call_tool_text(server, "pcb_render_focus", args), args
