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


def test_an_area_is_sent_and_the_answer_says_it_was_used() -> None:
    class Echo(_Client):
        def send(self, request: object, response_cls: type) -> object:
            response = super().send(request, response_cls)
            self.area = request.area  # type: ignore[attr-defined]
            response.origin.x_nm = request.area.position.x_nm  # type: ignore[attr-defined]
            response.origin.y_nm = request.area.position.y_nm  # type: ignore[attr-defined]
            return response

    client = Echo(limit_nm=0)
    grid = route.clearance_map(
        "N1",
        ["F_Cu"],
        cell_mm=0.025,
        area=(53.5, 49.035, 4.0, 2.0),
        client=client,  # type: ignore[arg-type]
    )
    assert (client.area.position.x_nm, client.area.position.y_nm) == (53_500_000, 49_035_000)
    assert (client.area.size.x_nm, client.area.size.y_nm) == (4_000_000, 2_000_000)
    assert grid["area_used"] is True and grid["origin"] == (53.5, 49.035)


def test_a_kicad_without_the_area_field_is_named_not_retried_coarser() -> None:
    """It maps the whole board at the fine cell and refuses that as too large."""
    client = _Client(limit_nm=100_000)
    with pytest.raises(route.AreaNotSupportedError):
        route.clearance_map(
            "N1",
            ["F_Cu"],
            cell_mm=0.025,
            area=(0.0, 0.0, 4.0, 4.0),
            client=client,  # type: ignore[arg-type]
        )
    assert client.cells == [25_000]


def test_without_an_area_the_answer_says_so() -> None:
    client = _Client(limit_nm=0)
    assert route.clearance_map("N1", ["F_Cu"], client=client)["area_used"] is False  # type: ignore[arg-type]
