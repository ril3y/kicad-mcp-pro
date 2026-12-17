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
