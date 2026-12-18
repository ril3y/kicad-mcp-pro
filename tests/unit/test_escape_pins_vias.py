"""pcb_escape_pins: stubs and staggered vias, drawn exactly where the map was tested."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from kipy.board_types import Net, Track, Via, unwrap
from kipy.proto.board.board_types_pb2 import BoardLayer
from kipy.proto.common.commands.editor_commands_pb2 import ItemStatusCode
from kipy.proto.common.types import DocumentSpecifier
from kipy.proto.common.types.base_types_pb2 import ItemRequestStatus

from kicad_mcp.ipc.route import AreaNotSupportedError
from kicad_mcp.server import build_server
from tests.conftest import call_tool_text


def _point(x_mm: float, y_mm: float) -> SimpleNamespace:
    return SimpleNamespace(x=int(round(x_mm * 1e6)), y=int(round(y_mm * 1e6)))


def _pad(
    number: str,
    net: str,
    x: float,
    y: float,
    *,
    length: float = 1.5,
    layers: list[int] | None = None,
) -> SimpleNamespace:
    padstack = SimpleNamespace(copper_layers=[SimpleNamespace(size=_point(length, 0.3))])
    if layers is not None:
        padstack.layers = layers
    return SimpleNamespace(
        number=number, net=SimpleNamespace(name=net), position=_point(x, y), padstack=padstack
    )


class _Board:
    """Answers CreateItems as KiCad does; ``refuse`` names item types it turns down."""

    def __init__(self) -> None:
        self.created: list[Any] = []
        self.refuse: tuple[type, ...] = ()
        self.answer_first_only = False
        self.document = DocumentSpecifier()
        self.client = SimpleNamespace(send=self._send)

    def _send(self, command: Any, response_cls: type) -> Any:  # noqa: ANN401
        response = response_cls()
        response.status = ItemRequestStatus.IRS_OK
        for packed in command.items[: 1 if self.answer_first_only else None]:
            item = unwrap(packed)
            result = response.created_items.add()
            if isinstance(item, self.refuse):
                result.status.code = ItemStatusCode.ISC_INVALID_DATA
                result.status.error_message = "refused for the test"
                continue
            result.status.code = ItemStatusCode.ISC_OK
            result.item.CopyFrom(packed)
            self.created.append(item)
        return response

    def get_footprints(self) -> list[SimpleNamespace]:
        reference = SimpleNamespace(text=SimpleNamespace(value="U2"))
        return [SimpleNamespace(reference_field=reference, position=_point(50, 50))]

    def get_tracks(self) -> list[Any]:
        return []


_MODULE = "kicad_mcp.tools.pcb_route_tools"


def _board_with(pads: list[SimpleNamespace], monkeypatch: pytest.MonkeyPatch) -> _Board:
    fake = _Board()

    @contextmanager
    def transaction():  # noqa: ANN202
        yield fake

    monkeypatch.setattr(f"{_MODULE}.get_board", lambda: fake)
    monkeypatch.setattr(f"{_MODULE}.board_transaction", transaction)
    monkeypatch.setattr(
        f"{_MODULE}._iter_board_pads_with_refs", lambda: [(pad, "U2") for pad in pads]
    )
    monkeypatch.setattr(f"{_MODULE}._find_net", lambda name: Net())
    return fake


@pytest.fixture
def board(sample_project: Path, monkeypatch: pytest.MonkeyPatch) -> _Board:
    """Four pins of the right-hand side at 0.5 mm pitch, and one unconnected."""
    pads = [_pad(str(n), f"N{n}", 53.5, 49.0 + 0.5 * (n - 1)) for n in range(1, 5)]
    pads.append(_pad("5", "unconnected-(U2-Pad5)", 53.5, 51.0))
    return _board_with(pads, monkeypatch)


class _Cells:
    """A blocked-map that works each cell out when asked, and remembers the points."""

    def __init__(self, test: Callable[[float, float], bool], grid: dict[str, Any]) -> None:
        self.test, self.grid = test, grid
        self.asked: list[tuple[int, int]] = []

    def __len__(self) -> int:
        return int(self.grid["columns"] * self.grid["rows"])

    def __getitem__(self, index: int) -> int:
        row, column = divmod(index, self.grid["columns"])
        x = self.grid["origin_nm"][0] + column * self.grid["cell_nm"]
        y = self.grid["origin_nm"][1] + row * self.grid["cell_nm"]
        self.asked.append((x, y))
        return int(self.test(x / 1e6, y / 1e6))


class _Maps:
    """Stands in for KiCad's clearance map; records every request and answer."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        blocked: Callable[[float, float], bool] = lambda x, y: False,
        via_blocked: Callable[[float, float], bool] = lambda x, y: False,
        net_width: float = 0.2,
        via: tuple[float, float] = (0.6, 0.3),
        area_supported: bool = True,
        fail_on: str = "",
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.grids: list[dict[str, Any]] = []

        def clearance_map(net: str, layers: list[str], **kwargs: Any) -> dict[str, Any]:  # noqa: ANN401
            self.calls.append({"net": net, "layers": layers, **kwargs})
            if net == fail_on:
                raise RuntimeError("boom")
            area = kwargs.get("area")
            if area is not None and not area_supported:
                raise AreaNotSupportedError("no area")
            cell_nm = int(round(kwargs["cell_mm"] * 1e6))
            if area is not None:
                origin_nm = (int(round(area[0] * 1e6)), int(round(area[1] * 1e6)))
                side = int(round(area[2] * 1e6)) // cell_nm + 1
            else:
                origin_nm, side = (0, 0), 120_000_000 // cell_nm + 1
            grid: dict[str, Any] = {
                "origin_nm": origin_nm,
                "cell_nm": cell_nm,
                "origin": (origin_nm[0] / 1e6, origin_nm[1] / 1e6),
                "cell": cell_nm / 1e6,
                "columns": side,
                "rows": side,
                "track_width": kwargs.get("width_mm") or net_width,
                "via_diameter": via[0],
                "via_drill": via[1],
            }
            grid["blocked"] = {layers[0]: _Cells(blocked, grid)}
            grid["via_blocked"] = _Cells(via_blocked, grid)
            self.grids.append(grid)
            return grid

        monkeypatch.setattr("kicad_mcp.ipc.route.clearance_map", clearance_map)


def _x(item: Any) -> float:  # noqa: ANN401 - kipy Track or Via
    point = item.end if isinstance(item, Track) else item.position
    return round(point.x / 1e6, 3)


async def _escape(**arguments: Any) -> str:  # noqa: ANN401
    server = build_server("full")
    return await call_tool_text(server, "pcb_escape_pins", {"references": ["U2"], **arguments})


@pytest.mark.anyio
async def test_stubs_end_in_vias_staggered_in_two_rows(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Maps(monkeypatch)
    done = await _escape(vias=True)
    assert "Escaped 4 pin(s)" in done and "4 stub(s) end in a via." in done
    assert "Run pcb_refill_zones() next" in done
    tracks = [item for item in board.created if isinstance(item, Track)]
    vias = [item for item in board.created if isinstance(item, Via)]
    assert len(tracks) == len(vias) == 4
    # Pad edge at 0.75 mm, stub 0.8 mm: the near row at 53.5 + 1.55, the far row one
    # via pitch (0.6 + 0.2) further out, pin by pin.
    assert [_x(via) for via in vias] == [55.05, 55.85, 55.05, 55.85]
    assert [_x(track) for track in tracks] == [_x(via) for via in vias]
    assert all(via.diameter == 600_000 and via.drill_diameter == 300_000 for via in vias)
    assert all(track.width == 200_000 for track in tracks)


@pytest.mark.anyio
async def test_a_pin_with_no_room_for_a_via_gets_the_plain_stub_and_is_named(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Maps(monkeypatch, via_blocked=lambda x, y: True)
    done = await _escape(vias=True)
    assert "0 stub(s) end in a via." in done and "pcb_refill_zones" not in done
    assert "No room for a via (plain stub only): U2.1, U2.2, U2.3, U2.4." in done
    assert [type(item) for item in board.created] == [Track] * 4
    assert {_x(item) for item in board.created} == {55.05}


@pytest.mark.anyio
async def test_without_vias_the_stubs_are_plain(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Maps(monkeypatch)
    done = await _escape()
    assert "Escaped 4 pin(s)" in done and "via" not in done
    assert [type(item) for item in board.created] == [Track] * 4
    assert {_x(item) for item in board.created} == {55.05}


def _neighbours(x: float, y: float) -> bool:
    """A via 0.5 mm to each side of the line y = 49.035, where a track needs its
    centre 0.48 mm away: it passes by 0.02 mm, on that exact line only."""
    return any(((x - 55.0) ** 2 + (y - oy) ** 2) ** 0.5 < 0.48 for oy in (48.535, 49.535))


@pytest.mark.anyio
async def test_a_stub_that_only_just_fits_is_tested_on_the_pins_own_line(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """golfcart's U2: pads 0.035 mm off the board's 0.1 mm grid, far-row vias refused."""
    board = _board_with([_pad("1", "N1", 53.5, 49.035)], monkeypatch)
    maps = _Maps(monkeypatch, blocked=_neighbours)
    done = await _escape()
    assert "Escaped 1 pin(s)" in done and "No room" not in done and "cannot map" not in done
    assert [_x(item) for item in board.created] == [55.05]
    # Every point tested lies on the pin's own line.
    assert {y for _, y in maps.grids[-1]["blocked"]["F_Cu"].asked} == {49_035_000}


@pytest.mark.anyio
async def test_an_older_kicad_is_tested_either_side_of_the_line_and_says_so(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = _board_with([_pad("1", "N1", 53.5, 49.035)], monkeypatch)
    maps = _Maps(monkeypatch, blocked=_neighbours, area_supported=False)
    done = await _escape()
    assert maps.calls[0]["area"] is not None and "area" not in maps.calls[1]
    assert "cannot map a part of the board" in done
    assert "not on their own line, and got no via. Run DRC to confirm them: U2.1." in done
    # The grid lines at y = 49.00 and 49.05 are both tested; one of them is too close
    # to a neighbour, so the stub stops short of it, at a point of the grid.
    assert {y for _, y in maps.grids[-1]["blocked"]["F_Cu"].asked} == {49_000_000, 49_050_000}
    (track,) = board.created
    assert track.end.x < 55_000_000 and track.end.x % 50_000 == 0
    assert track.end.y == 49_035_000


@pytest.mark.anyio
async def test_no_via_is_placed_on_a_line_the_map_did_not_test(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both grid lines either side can be clear while the point between is not."""
    board = _board_with([_pad("1", "N1", 53.5, 49.05)], monkeypatch)
    _Maps(
        monkeypatch,
        via_blocked=lambda x, y: ((x - 55.598) ** 2 + (y - 49.05) ** 2) ** 0.5 < 0.5,
        area_supported=False,
    )
    done = await _escape(vias=True, cell_mm=0.1)
    assert [type(item) for item in board.created] == [Track]
    assert "0 stub(s) end in a via." in done and "got no via" in done

    # On a line of the whole-board grid the pin is tested exactly, and may have a via.
    board = _board_with([_pad("1", "N1", 53.5, 49.0)], monkeypatch)
    _Maps(monkeypatch, area_supported=False)
    done = await _escape(vias=True, cell_mm=0.1)
    assert [type(item) for item in board.created] == [Track, Via]
    assert "Run DRC to confirm" not in done


@pytest.mark.anyio
async def test_the_via_is_put_at_the_very_point_that_was_tested(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 1.52 mm pad: the stub's full length (1.56 mm) is not a whole number of cells."""
    board = _board_with([_pad("1", "N1", 53.5, 49.012, length=1.52)], monkeypatch)
    maps = _Maps(monkeypatch)
    await _escape(vias=True)
    track, via = board.created
    # The first sample at or past 1.56 mm is 1.575 mm out, and that is where it goes.
    assert (via.position.x, via.position.y) == (55_075_000, 49_012_000)
    assert (track.end.x, track.end.y) == (via.position.x, via.position.y)
    assert (via.position.x, via.position.y) in maps.grids[-1]["via_blocked"].asked
    assert (track.end.x, track.end.y) in maps.grids[-1]["blocked"]["F_Cu"].asked

    # A via not allowed from 55.08 on is still placed at 55.075, which was tested.
    board.created.clear()
    _Maps(monkeypatch, via_blocked=lambda x, y: x > 55.08)
    await _escape(vias=True)
    assert board.created[1].position.x == 55_075_000

    # Not allowed at 55.075 either: no via, and a plain stub ending on a sample.
    board.created.clear()
    _Maps(monkeypatch, via_blocked=lambda x, y: x > 55.07)
    done = await _escape(vias=True)
    assert "No room for a via (plain stub only): U2.1." in done
    (track,) = board.created
    assert track.end.x == 55_050_000


@pytest.mark.anyio
async def test_copper_in_the_way_inside_the_pad_is_seen(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = _board_with([_pad("1", "N1", 53.5, 49.0)], monkeypatch)
    _Maps(monkeypatch, blocked=lambda x, y: 53.7 <= x <= 53.8)
    done = await _escape()
    assert "No room straight out for: U2.1." in done and board.created == []
    assert "pcb_save" not in done


@pytest.mark.anyio
async def test_the_map_is_asked_for_at_the_width_the_stub_will_have(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = _board_with([_pad("1", "N1", 53.5, 49.0)], monkeypatch)
    maps = _Maps(monkeypatch, net_width=0.0)  # KiCad has no width for the net
    await _escape()
    assert [call["width_mm"] for call in maps.calls] == [0.0, 0.2]
    assert board.created[0].width == 200_000

    board.created.clear()
    maps = _Maps(monkeypatch, net_width=0.8)  # a power net on a 0.3 mm pad
    await _escape()
    assert [call["width_mm"] for call in maps.calls] == [0.0, pytest.approx(0.3)]
    assert board.created[0].width == 300_000


@pytest.mark.anyio
async def test_a_pad_on_the_back_gets_its_stub_on_the_back(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pads = [
        _pad("1", "N1", 53.5, 49.0, layers=[BoardLayer.BL_B_Cu, BoardLayer.BL_B_Mask]),
        _pad("2", "N2", 53.5, 49.5, layers=[BoardLayer.BL_In1_Cu]),
    ]
    board = _board_with(pads, monkeypatch)
    maps = _Maps(monkeypatch)
    done = await _escape()
    assert maps.calls[0]["layers"] == ["B_Cu"]
    (track,) = board.created
    assert track.layer == BoardLayer.BL_B_Cu
    assert "No pad copper on the front or back: U2.2." in done


@pytest.mark.anyio
async def test_a_refused_via_is_not_counted(board: _Board, monkeypatch: pytest.MonkeyPatch) -> None:
    _Maps(monkeypatch)
    board.refuse = (Via,)
    done = await _escape(vias=True)
    assert "Escaped 4 pin(s)" in done and "0 stub(s) end in a via." in done
    assert "KiCad did not confirm every item for: U2.1 (refused for the test)" in done
    assert "pcb_refill_zones" not in done and "No room for a via" not in done
    assert [type(item) for item in board.created] == [Track] * 4


@pytest.mark.anyio
async def test_a_refused_track_is_not_an_escaped_pin_and_its_via_is_named(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Maps(monkeypatch)
    board.refuse = (Track,)
    done = await _escape(vias=True)
    assert "Escaped 0 pin(s)" in done and "0 stub(s) end in a via." in done
    assert "A via was created without its stub" in done and "U2.1, U2.2, U2.3, U2.4." in done
    assert "Run pcb_refill_zones() next" in done and "pcb_save" in done
    assert [type(item) for item in board.created] == [Via] * 4

    board.created.clear()
    done = await _escape()  # plain stubs, all refused
    assert "Escaped 0 pin(s)" in done and board.created == []


@pytest.mark.anyio
async def test_an_item_kicad_does_not_answer_for_is_not_counted(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Maps(monkeypatch)
    board.answer_first_only = True
    done = await _escape(vias=True)
    assert "Escaped 4 pin(s)" in done and "0 stub(s) end in a via." in done
    assert "U2.1 (1 item(s) not answered for)" in done


@pytest.mark.anyio
async def test_one_pads_width_is_not_carried_to_the_next_pad_of_the_net(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    narrow = _pad("1", "N1", 53.5, 49.0)
    narrow.padstack.copper_layers[0].size = _point(1.5, 0.15)
    for pads in ([narrow, _pad("2", "N1", 53.5, 49.5)], [_pad("2", "N1", 53.5, 49.5), narrow]):
        board = _board_with(pads, monkeypatch)
        _Maps(monkeypatch, net_width=0.3)
        await _escape()
        assert sorted(item.width for item in board.created) == [150_000, 300_000]


@pytest.mark.anyio
async def test_a_failure_part_way_reports_what_was_done(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    _Maps(monkeypatch, fail_on="N3")
    done = await _escape()
    assert "Escaped 2 pin(s)" in done and "Stopped at U2.3: boom" in done
    assert "pcb_save" in done and len(board.created) == 2


@pytest.mark.anyio
async def test_a_large_via_gets_a_map_that_reaches_its_place(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two pitches of a 1.5 mm via reach past the first map's 3 mm margin."""
    maps = _Maps(monkeypatch, via=(1.5, 0.8))
    await _escape(vias=True)
    sides = [call["area"][2] for call in maps.calls if call.get("area")]
    assert max(sides) > sides[0]
    vias = [item for item in board.created if isinstance(item, Via)]
    assert [_x(via) for via in vias] == [55.05, 56.75, 55.05, 56.75]
