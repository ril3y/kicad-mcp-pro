"""pcb_escape_pins can end each stub in a via, staggered in two rows (golfcart)."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from kipy.board_types import Net, Track, Via

from kicad_mcp.server import build_server
from tests.conftest import call_tool_text

_CELL = 0.05
_SIDE = 2400  # cells: a 120 mm square


def _point(x_mm: float, y_mm: float) -> SimpleNamespace:
    return SimpleNamespace(x=int(round(x_mm * 1e6)), y=int(round(y_mm * 1e6)))


def _pad(number: str, net: str, x: float, y: float) -> SimpleNamespace:
    size = _point(1.5, 0.3)
    return SimpleNamespace(
        number=number,
        net=SimpleNamespace(name=net),
        position=_point(x, y),
        padstack=SimpleNamespace(copper_layers=[SimpleNamespace(size=size)]),
    )


class _Board:
    def __init__(self) -> None:
        self.created: list[Any] = []

    def get_footprints(self) -> list[SimpleNamespace]:
        reference = SimpleNamespace(text=SimpleNamespace(value="U2"))
        return [SimpleNamespace(reference_field=reference, position=_point(50, 50))]

    def get_tracks(self) -> list[Any]:
        return []

    def create_items(self, items: list[Any]) -> None:
        self.created.extend(items)


@pytest.fixture
def board(sample_project: Path, monkeypatch: pytest.MonkeyPatch) -> _Board:
    fake = _Board()
    # Four pins of the right-hand side at 0.5 mm pitch, and one unconnected.
    pads = [(_pad(str(n), f"N{n}", 53.5, 49.0 + 0.5 * (n - 1)), "U2") for n in range(1, 5)]
    pads.append((_pad("5", "unconnected-(U2-Pad5)", 53.5, 51.0), "U2"))

    @contextmanager
    def transaction():  # noqa: ANN202
        yield fake

    module = "kicad_mcp.tools.pcb_route_tools"
    monkeypatch.setattr(f"{module}.get_board", lambda: fake)
    monkeypatch.setattr(f"{module}.board_transaction", transaction)
    monkeypatch.setattr(f"{module}._iter_board_pads_with_refs", lambda: pads)
    monkeypatch.setattr(f"{module}._find_net", lambda name: Net())
    return fake


def _map(monkeypatch: pytest.MonkeyPatch, *, vias_blocked: bool = False) -> None:
    def clearance_map(net: str, layers: list[str], **kwargs: object) -> dict[str, Any]:
        return {
            "origin": (0.0, 0.0),
            "cell": _CELL,
            "columns": _SIDE,
            "rows": _SIDE,
            "blocked": {"F_Cu": bytes(_SIDE * _SIDE)},
            "via_blocked": bytes([1 if vias_blocked else 0]) * (_SIDE * _SIDE),
            "track_width": 0.0,  # KiCad has no width for the net
            "via_diameter": 0.6,
            "via_drill": 0.3,
        }

    monkeypatch.setattr("kicad_mcp.ipc.route.clearance_map", clearance_map)


def _x(item: Any) -> float:  # noqa: ANN401 - kipy Track or Via
    point = item.end if isinstance(item, Track) else item.position
    return round(point.x / 1e6, 2)


@pytest.mark.anyio
async def test_stubs_end_in_vias_staggered_in_two_rows(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    _map(monkeypatch)
    server = build_server("full")
    done = await call_tool_text(server, "pcb_escape_pins", {"references": ["U2"], "vias": True})
    assert "Escaped 4 pin(s)" in done and "4 stub(s) end in a via." in done
    tracks = [item for item in board.created if isinstance(item, Track)]
    vias = [item for item in board.created if isinstance(item, Via)]
    assert len(tracks) == len(vias) == 4
    # Pad edge at 0.75 mm, stub 0.8 mm: the near row at 53.5 + 1.55, the far row one
    # via pitch (0.6 + 0.2) further out, pin by pin.
    assert [_x(via) for via in vias] == [55.05, 55.85, 55.05, 55.85]
    assert [_x(track) for track in tracks] == [_x(via) for via in vias]
    assert all(via.diameter == 600_000 and via.drill_diameter == 300_000 for via in vias)
    assert all(track.width == 200_000 for track in tracks)  # never 0 mm


@pytest.mark.anyio
async def test_a_pin_with_no_room_for_a_via_gets_the_plain_stub_and_is_named(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    _map(monkeypatch, vias_blocked=True)
    server = build_server("full")
    done = await call_tool_text(server, "pcb_escape_pins", {"references": ["U2"], "vias": True})
    assert "0 stub(s) end in a via." in done
    assert "No room for a via (plain stub only): U2.1, U2.2, U2.3, U2.4." in done
    assert [type(item) for item in board.created] == [Track] * 4
    assert {_x(item) for item in board.created} == {55.05}


@pytest.mark.anyio
async def test_without_vias_the_stubs_are_as_before(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    _map(monkeypatch)
    server = build_server("full")
    done = await call_tool_text(server, "pcb_escape_pins", {"references": ["U2"]})
    assert "Escaped 4 pin(s)" in done and "via" not in done
    assert [type(item) for item in board.created] == [Track] * 4
    assert {_x(item) for item in board.created} == {55.05}


class _Lazy:
    """A blocked-map that works each cell out when asked (stands in for bytes)."""

    def __init__(self, test: Any, origin: tuple[float, float], cell: float, columns: int) -> None:  # noqa: ANN401
        self.test, self.origin, self.cell, self.columns = test, origin, cell, columns

    def __getitem__(self, index: int) -> int:
        row, column = divmod(index, self.columns)
        return int(self.test(self.origin[0] + column * self.cell, self.origin[1] + row * self.cell))


def _tight_map(monkeypatch: pytest.MonkeyPatch, *, area_supported: bool) -> list[Any]:
    """A neighbour's via 0.5 mm to each side of pin 1's line, where a track needs its
    centre 0.48 mm away: it fits by 0.02 mm, on the pin's exact line only."""
    obstacles = [(55.0, 49.035 - 0.5), (55.0, 49.035 + 0.5)]
    areas: list[Any] = []

    def too_close(x: float, y: float) -> bool:
        return any(((x - ox) ** 2 + (y - oy) ** 2) ** 0.5 < 0.48 for ox, oy in obstacles)

    def clearance_map(net: str, layers: list[str], **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
        from kicad_mcp.ipc.route import AreaNotSupportedError

        area = kwargs.get("area")
        areas.append(area)
        if area is not None and not area_supported:
            raise AreaNotSupportedError("no area")
        origin = (area[0], area[1]) if area else (0.0, 0.0)
        cell = kwargs["cell_mm"] if area else 0.1
        columns = rows = int(round((area[2] if area else 120.0) / cell)) + 1
        return {
            "origin": origin,
            "cell": cell,
            "columns": columns,
            "rows": rows,
            "blocked": {"F_Cu": _Lazy(too_close, origin, cell, columns)},
            "via_blocked": _Lazy(lambda x, y: True, origin, cell, columns),
            "track_width": 0.2,
            "via_diameter": 0.46,
            "via_drill": 0.2,
        }

    monkeypatch.setattr("kicad_mcp.ipc.route.clearance_map", clearance_map)
    return areas


@pytest.fixture
def off_grid_pin(board: _Board, monkeypatch: pytest.MonkeyPatch) -> _Board:
    """One pin whose centre is 0.035 mm off a 0.1 mm grid, as on golfcart's U2."""
    pads = [(_pad("1", "N1", 53.5, 49.035), "U2")]
    monkeypatch.setattr("kicad_mcp.tools.pcb_route_tools._iter_board_pads_with_refs", lambda: pads)
    return board


@pytest.mark.anyio
async def test_a_stub_that_only_just_fits_is_drawn_on_the_pins_own_grid(
    off_grid_pin: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    areas = _tight_map(monkeypatch, area_supported=True)
    server = build_server("full")
    done = await call_tool_text(server, "pcb_escape_pins", {"references": ["U2"]})
    assert "Escaped 1 pin(s)" in done and "No room" not in done and "cannot map" not in done
    # The map is a square around the pin whose grid passes through the pin's centre.
    x, y, width, height = areas[0]
    assert width == height and ((53.5 - x) / 0.025) == pytest.approx(round((53.5 - x) / 0.025))
    assert ((49.035 - y) / 0.025) == pytest.approx(round((49.035 - y) / 0.025))
    assert [_x(item) for item in off_grid_pin.created] == [55.05]


@pytest.mark.anyio
async def test_an_older_kicad_falls_back_to_the_board_grid_and_says_so(
    off_grid_pin: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    areas = _tight_map(monkeypatch, area_supported=False)
    server = build_server("full")
    done = await call_tool_text(server, "pcb_escape_pins", {"references": ["U2"]})
    assert areas[0] is not None and areas[1] is None
    assert "cannot map a part of the board" in done
    # On the 0.1 mm board grid the stub is tested 0.035 mm to the side and refused
    # where it passes the neighbours: this is what golfcart saw.
    assert "No room straight out for: U2.1." in done or _x(off_grid_pin.created[0]) < 55.05
