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
