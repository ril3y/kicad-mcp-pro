"""A clearance map too fine for the board is asked for again with a larger cell."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kicad_mcp.ipc import route


class _Client:
    def __init__(self, limit_nm: int) -> None:
        self.limit_nm = limit_nm
        self.cells: list[int] = []

    def send(self, request: object, response_cls: type) -> object:
        cell = request.cell.value_nm  # type: ignore[attr-defined]
        self.cells.append(cell)
        if cell < self.limit_nm:
            raise RuntimeError(
                "the grid would have more than four million cells; use a larger cell"
            )
        response = response_cls()
        response.cell.value_nm = cell
        response.layers.add()
        return response


@pytest.fixture(autouse=True)
def _document(monkeypatch: pytest.MonkeyPatch) -> None:
    document = SimpleNamespace(SerializeToString=lambda: b"")
    monkeypatch.setattr("kicad_mcp.ipc.board_setup._board_document", lambda client: document)


def test_the_cell_is_doubled_until_kicad_accepts_the_grid() -> None:
    client = _Client(limit_nm=100_000)
    grid = route.clearance_map("N1", ["F_Cu"], cell_mm=0.05, client=client)  # type: ignore[arg-type]
    assert client.cells == [50_000, 100_000]
    assert grid["cell"] == pytest.approx(0.1)


def test_other_refusals_are_not_retried() -> None:
    class Broken(_Client):
        def send(self, request: object, response_cls: type) -> object:
            self.cells.append(0)
            raise RuntimeError("no such net")

    client = Broken(0)
    with pytest.raises(RuntimeError, match="no such net"):
        route.clearance_map("N1", ["F_Cu"], client=client)  # type: ignore[arg-type]
    assert len(client.cells) == 1


class _AreaClient(_Client):
    """A KiCad with the area field: the grid it answers with is the one asked for."""

    def send(self, request: object, response_cls: type) -> object:
        response = super().send(request, response_cls)
        self.area = request.area  # type: ignore[attr-defined]
        cell = request.cell.value_nm  # type: ignore[attr-defined]
        response.origin.x_nm = self.area.position.x_nm
        response.origin.y_nm = self.area.position.y_nm
        response.columns = self.area.size.x_nm // cell + 1
        response.rows = self.area.size.y_nm // cell + 1
        return response


class _WholeBoardClient(_Client):
    """A KiCad without the area field on a small board: it maps all of it."""

    def __init__(self, origin_nm: tuple[int, int], cells: tuple[int, int]) -> None:
        super().__init__(limit_nm=0)
        self.origin_nm, self.size = origin_nm, cells

    def send(self, request: object, response_cls: type) -> object:
        response = super().send(request, response_cls)
        response.origin.x_nm, response.origin.y_nm = self.origin_nm
        response.columns, response.rows = self.size
        return response


def _area_map(client: object, area: tuple[float, float, float, float]) -> dict:  # type: ignore[type-arg]
    return route.clearance_map("N1", ["F_Cu"], cell_mm=0.025, area=area, client=client)  # type: ignore[arg-type]


def test_an_area_is_sent_and_the_grid_comes_back_in_whole_nanometres() -> None:
    client = _AreaClient(limit_nm=0)
    grid = _area_map(client, (53.5, 49.035, 4.0, 2.0))
    assert (client.area.position.x_nm, client.area.position.y_nm) == (53_500_000, 49_035_000)
    assert (client.area.size.x_nm, client.area.size.y_nm) == (4_000_000, 2_000_000)
    assert grid["origin_nm"] == (53_500_000, 49_035_000) and grid["cell_nm"] == 25_000
    assert (grid["columns"], grid["rows"]) == (161, 81)


def test_a_kicad_that_refuses_the_fitting_area_as_too_large_has_no_area_field() -> None:
    """It took the request for the whole board at the fine cell."""
    client = _Client(limit_nm=100_000)
    with pytest.raises(route.AreaNotSupportedError):
        _area_map(client, (0.0, 0.0, 4.0, 4.0))
    assert client.cells == [25_000]  # not asked again with a larger cell


def test_a_whole_board_answer_to_an_area_request_is_recognised() -> None:
    # Another origin.
    with pytest.raises(route.AreaNotSupportedError):
        _area_map(_WholeBoardClient((0, 0), (161, 161)), (53.5, 49.035, 4.0, 4.0))
    # The origin asked for, by chance, but another size.
    with pytest.raises(route.AreaNotSupportedError):
        _area_map(_WholeBoardClient((53_500_000, 49_035_000), (801, 801)), (53.5, 49.035, 4.0, 4.0))


def test_an_area_too_large_for_its_cell_is_refused_here_not_taken_for_an_old_kicad() -> None:
    client = _AreaClient(limit_nm=0)
    with pytest.raises(ValueError, match="four million cells"):
        _area_map(client, (0.0, 0.0, 50.0, 50.0))
    assert client.cells == []
    with pytest.raises(ValueError, match="above zero"):
        _area_map(client, (10.0, 10.0, -2.0, 2.0))


def test_the_layer_budget_refusal_is_retried_with_a_larger_cell_too() -> None:
    class Budget(_Client):
        def send(self, request: object, response_cls: type) -> object:
            if request.cell.value_nm < self.limit_nm:  # type: ignore[attr-defined]
                self.cells.append(request.cell.value_nm)  # type: ignore[attr-defined]
                raise RuntimeError(
                    "the layers together would need more than sixteen million cells; "
                    "use a larger cell or fewer layers"
                )
            return super().send(request, response_cls)

    client = Budget(limit_nm=100_000)
    grid = route.clearance_map("N1", ["F_Cu"], cell_mm=0.05, client=client)  # type: ignore[arg-type]
    assert client.cells == [50_000, 100_000] and grid["cell_nm"] == 100_000


def test_an_area_within_four_million_cells_but_over_the_layer_budget_is_refused_here() -> None:
    client = _AreaClient(limit_nm=0)
    with pytest.raises(ValueError, match="sixteen million"):
        route.clearance_map(
            "N1",
            ["F_Cu", "In1_Cu", "In2_Cu", "B_Cu"],
            cell_mm=0.025,
            area=(0.0, 0.0, 49.0, 49.0),
            client=client,  # type: ignore[arg-type]
        )
    assert client.cells == []


class _BudgetBoard:
    """A 180 mm board answered as KiCad does: at most four million cells a map and
    sixteen million over the layers and the via map."""

    def __init__(self, hard_at: tuple[int, int]) -> None:
        self.requests: list[tuple[int, bool]] = []
        self.hard_at = hard_at  # (column, row) of a pad, at a 0.2 mm cell

    def send(self, request: object, response_cls: type) -> object:
        cell = request.cell.value_nm  # type: ignore[attr-defined]
        side = 180_000_000 // cell + 1
        maps = len(request.layers) + (1 if request.include_vias else 0)  # type: ignore[attr-defined]
        if side * side > 4_000_000:
            raise RuntimeError("the grid would have more than four million cells")
        if side * side * maps > 16_000_000:
            raise RuntimeError("the layers together would need more than sixteen million cells")
        self.requests.append((cell, bool(request.ignore_tracks)))  # type: ignore[attr-defined]
        response = response_cls()
        response.cell.value_nm = cell
        response.columns = response.rows = side
        response.track_width.value_nm = 200_000
        scale = 200_000 // cell
        index = self.hard_at[1] * scale * side + self.hard_at[0] * scale
        for _ in request.layers:  # type: ignore[attr-defined]
            data = bytearray(side * side)
            data[index] = 1
            response.layers.add().blocked = bytes(data)
        if request.include_vias:  # type: ignore[attr-defined]
            response.via_blocked = bytes(side * side)
        return response


def test_the_two_maps_of_a_rip_up_plan_are_one_grid() -> None:
    """Four layers and vias need a 0.2 mm cell; the hard map alone would fit at 0.1."""
    client = _BudgetBoard(hard_at=(450, 500))
    costs = {name: 1.0 for name in ("F_Cu", "In1_Cu", "In2_Cu", "B_Cu")}
    plan = route.plan_connection(
        "N1",
        (80.0, 100.0, "F_Cu"),
        (100.0, 100.0, "F_Cu"),
        layer_costs=costs,
        rip_up=True,
        cell_mm=0.1,
        client=client,  # type: ignore[arg-type]
    )
    assert client.requests == [(200_000, False), (200_000, True)]
    # The pad at (90, 100) mm, on the straight line, is gone around and not ripped up.
    assert plan["ok"] and not plan["through"]
    assert plan["length_mm"] > 20.0


def test_a_rip_up_plan_stops_when_the_two_maps_differ() -> None:
    class Shifted(_BudgetBoard):
        def send(self, request: object, response_cls: type) -> object:
            response = super().send(request, response_cls)
            if request.ignore_tracks:  # type: ignore[attr-defined]
                response.origin.x_nm = 100_000
            return response

    with pytest.raises(RuntimeError, match="different grids"):
        route.plan_connection(
            "N1",
            (80.0, 100.0, "F_Cu"),
            (100.0, 100.0, "F_Cu"),
            layer_costs={"F_Cu": 1.0},
            rip_up=True,
            cell_mm=0.2,
            client=Shifted(hard_at=(450, 500)),  # type: ignore[arg-type]
        )
