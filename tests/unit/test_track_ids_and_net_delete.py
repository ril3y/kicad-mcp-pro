"""Track and via ids are given whole, copper is deleted by net, and the router never
draws a 0 mm track (golfcart's routing blockers)."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from kipy.proto.common.commands.editor_commands_pb2 import ItemDeletionStatus
from kipy.proto.common.types import DocumentSpecifier
from kipy.proto.common.types.base_types_pb2 import ItemRequestStatus

from kicad_mcp.server import build_server
from tests.conftest import call_tool_text

_UUID = "12a72b7e-0c1d-4e2f-9a3b-5c6d7e8f9a0b"


class _Point:
    def __init__(self, x_mm: float, y_mm: float) -> None:
        self.x, self.y = int(x_mm * 1e6), int(y_mm * 1e6)


class _Id:
    def __init__(self, value: str) -> None:
        self.value = value


class _Net:
    def __init__(self, name: str) -> None:
        self.name = name


class _Track:
    def __init__(
        self, ident: str, net: str, a: tuple[float, float], b: tuple[float, float]
    ) -> None:
        self.id = _Id(ident)
        self.net = _Net(net)
        self.start, self.end = _Point(*a), _Point(*b)
        self.layer = 3  # BL_F_Cu
        self.width = 250_000


class _Via:
    def __init__(self, ident: str, net: str, at: tuple[float, float]) -> None:
        self.id = _Id(ident)
        self.net = _Net(net)
        self.position = _Point(*at)
        self.diameter, self.drill_diameter = 600_000, 300_000
        self.type = 1


class _Board:
    def __init__(self) -> None:
        self.removed: list[str] = []
        self.immutable: set[str] = set()  # ids KiCad refuses to delete
        self.silent: set[str] = set()  # ids KiCad does not answer for
        self.document = DocumentSpecifier()
        self.client = self
        self.tracks = [
            _Track(_UUID, "48V_KEY_START", (10, 10), (20, 10)),
            _Track("t-key-far", "48V_KEY_START", (60, 10), (70, 10)),
            _Track("t-key-crossing", "48V_KEY_START", (20, 10), (60, 10)),
            _Track("t-coil", "COIL_RTN", (10, 20), (20, 20)),
            _Track("t-gnd", "GND", (10, 30), (20, 30)),
        ]
        self.vias = [
            _Via("v-key", "48V_KEY_START", (15, 10)),
            _Via("v-coil", "COIL_RTN", (15, 20)),
            _Via("v-gnd", "GND", (15, 30)),
        ]

    def get_tracks(self) -> list[_Track]:
        return self.tracks

    def get_vias(self) -> list[_Via]:
        return self.vias

    def get_nets(self) -> list[_Net]:
        names = {"48V_KEY_START", "COIL_RTN", "GND", "CONTACTOR_NEG"}
        return [_Net(name) for name in sorted(names | {track.net.name for track in self.tracks})]

    def send(self, command: Any, response_cls: type) -> Any:  # noqa: ANN401
        """Answer DeleteItems for each id, as KiCad does."""
        response = response_cls()
        response.status = ItemRequestStatus.IRS_OK
        self.removed = []
        for kiid in command.item_ids:
            if kiid.value in self.silent:
                continue
            result = response.deleted_items.add()
            result.id.value = kiid.value
            if kiid.value in self.immutable:
                result.status = ItemDeletionStatus.IDS_IMMUTABLE
            else:
                result.status = ItemDeletionStatus.IDS_OK
                self.removed.append(kiid.value)
        return response


@pytest.fixture
def board(sample_project: Path, monkeypatch: pytest.MonkeyPatch) -> _Board:
    fake = _Board()

    @contextmanager
    def transaction():  # noqa: ANN202
        yield fake

    for module in ("pcb", "pcb_read_tools", "pcb_placement_tools", "pcb_route_tools"):
        monkeypatch.setattr(f"kicad_mcp.tools.{module}.get_board", lambda: fake, raising=False)
    for module in ("pcb_placement_tools", "pcb_route_tools"):
        monkeypatch.setattr(
            f"kicad_mcp.tools.{module}.board_transaction", transaction, raising=False
        )
    return fake


@pytest.mark.anyio
async def test_tracks_and_vias_are_listed_with_their_whole_id(board: _Board) -> None:
    """An id cut to "12a72b7e..." cannot be given to pcb_delete_items."""
    server = build_server("full")
    tracks = await call_tool_text(server, "pcb_get_tracks", {"filter_net": "48V_KEY_START"})
    assert f"id={_UUID}" in tracks and "..." not in tracks
    vias = await call_tool_text(server, "pcb_get_vias", {})
    assert "id=v-key" in vias and "id=v-gnd" in vias
    one = await call_tool_text(server, "pcb_get_vias", {"filter_net": "coil_rtn"})
    assert "id=v-coil" in one and "v-key" not in one and "Vias (1 total)" in one


@pytest.mark.anyio
async def test_copper_is_deleted_by_net(board: _Board) -> None:
    server = build_server("full")
    done = await call_tool_text(
        server, "pcb_delete_net_copper", {"nets": ["48V_KEY_START", "COIL_*", "NOPE"]}
    )
    assert "Deleted 4 track(s) and 2 via(s) of 2 net(s)" in done
    assert "- 48V_KEY_START: 3 track(s), 1 via(s)" in done
    assert "- COIL_RTN: 1 track(s), 1 via(s)" in done
    assert "No tracks or vias found for: NOPE." in done
    assert "pcb_save" in done
    assert set(board.removed) == {_UUID, "t-key-far", "t-key-crossing", "t-coil", "v-key", "v-coil"}


@pytest.mark.anyio
async def test_a_rectangle_limits_what_is_deleted(board: _Board) -> None:
    server = build_server("full")
    box = {"x1_mm": 25, "y1_mm": 5, "x2_mm": 5, "y2_mm": 15}  # corners in any order
    planned = await call_tool_text(
        server, "pcb_delete_net_copper", {"nets": ["48V_KEY_START"], **box, "dry_run": True}
    )
    assert "Would delete 1 track(s) and 1 via(s)" in planned and board.removed == []
    assert "pcb_save" not in planned
    done = await call_tool_text(server, "pcb_delete_net_copper", {"nets": ["48V_KEY_START"], **box})
    assert "Deleted 1 track(s) and 1 via(s)" in done
    assert "Kept 2 piece(s) of those nets not wholly inside the rectangle" in done
    assert set(board.removed) == {_UUID, "v-key"}

    half = await call_tool_text(
        server, "pcb_delete_net_copper", {"nets": ["GND"], "x1_mm": 0, "y1_mm": 0}
    )
    assert "all four" in half


@pytest.mark.anyio
async def test_tracks_or_vias_alone(board: _Board) -> None:
    server = build_server("full")
    await call_tool_text(server, "pcb_delete_net_copper", {"nets": ["GND"], "vias": False})
    assert board.removed == ["t-gnd"]
    await call_tool_text(server, "pcb_delete_net_copper", {"nets": ["GND"], "tracks": False})
    assert board.removed == ["v-gnd"]
    nothing = await call_tool_text(server, "pcb_delete_net_copper", {"nets": ["XYZ"]})
    assert "Nothing to delete" in nothing and "pcb_save" not in nothing


@pytest.mark.anyio
async def test_a_net_name_is_matched_as_written(board: _Board) -> None:
    """Brackets are not a character class and case counts: "D[0]" is one net only."""
    board.tracks = [
        _Track("t-bracket", "D[0]", (10, 10), (20, 10)),
        _Track("t-plain", "D0", (10, 20), (20, 20)),
        _Track("t-lower", "d0", (10, 30), (20, 30)),
        _Track("t-star", "D*", (10, 40), (20, 40)),
    ]
    board.vias = []
    server = build_server("full")
    planned = await call_tool_text(
        server, "pcb_delete_net_copper", {"nets": ["D[0]"], "dry_run": True}
    )
    assert "Would delete 1 track(s) and 0 via(s) of 1 net(s)" in planned and "- D[0]:" in planned
    await call_tool_text(server, "pcb_delete_net_copper", {"nets": ["D[0]"]})
    assert board.removed == ["t-bracket"]
    await call_tool_text(server, "pcb_delete_net_copper", {"nets": ["d0"]})
    assert board.removed == ["t-lower"]
    # "?" and "*" are the wildcards.
    await call_tool_text(server, "pcb_delete_net_copper", {"nets": ["D?"]})
    assert set(board.removed) == {"t-plain", "t-star"}
    # A name that is a net of the board is that net alone, even with a "*" in it.
    await call_tool_text(server, "pcb_delete_net_copper", {"nets": ["D*"]})
    assert board.removed == ["t-star"]
    await call_tool_text(server, "pcb_delete_net_copper", {"nets": ["D*", "D[*"]})
    assert set(board.removed) == {"t-star", "t-bracket"}


@pytest.mark.anyio
async def test_only_what_kicad_confirms_is_reported_as_deleted(board: _Board) -> None:
    board.immutable = {"t-key-far"}
    board.silent = {"v-key"}
    server = build_server("full")
    done = await call_tool_text(server, "pcb_delete_net_copper", {"nets": ["48V_KEY_START"]})
    assert "Deleted 2 track(s) and 0 via(s) of 1 net(s)" in done
    assert "Refused by KiCad (1): t-key-far (IDS_IMMUTABLE)." in done
    assert "Not confirmed either way, check the board (1): v-key." in done
    assert "pcb_save" in done


def _router(monkeypatch: pytest.MonkeyPatch, net_width_mm: float) -> dict[str, list[float]]:
    """Stand in for KiCad's planner and router; record the widths they are given."""
    seen: dict[str, list[float]] = {"planned": [], "drawn": []}

    def plan_connection(net: str, first: object, last: object, **kwargs: float) -> dict[str, Any]:
        seen["planned"].append(kwargs["width_mm"])
        return {
            "ok": True,
            "reason": "",
            "waypoints": [],
            "through": [],
            "length_mm": 10.0,
            "vias": 0,
            "width": kwargs["width_mm"] or net_width_mm,
        }

    def route_track(start: object, end: object, layer: str, **kwargs: float) -> dict[str, Any]:
        seen["drawn"].append(kwargs["width_mm"])
        return {"tracks": [{"width": kwargs["width_mm"]}], "vias": [], "reached_end": True}

    monkeypatch.setattr("kicad_mcp.ipc.route.plan_connection", plan_connection)
    monkeypatch.setattr("kicad_mcp.ipc.route.route_track", route_track)
    return seen


_ROUTE = {"start": "10,40", "end": "20,40", "net": "CONTACTOR_NEG"}


@pytest.mark.anyio
async def test_a_net_without_a_width_is_routed_at_a_real_width(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KiCad's width for the net was 0 and nothing was passed on: 0 mm tracks."""
    seen = _router(monkeypatch, net_width_mm=0.0)
    server = build_server("full")
    done = await call_tool_text(server, "pcb_route_connection", _ROUTE)
    assert "Routed CONTACTOR_NEG" in done
    assert "no track width; drawn at 0.2 mm" in done
    assert seen == {"planned": [0.0, 0.2], "drawn": [0.2]}


@pytest.mark.anyio
async def test_a_width_is_stated_to_the_router_only_when_one_was_chosen(
    board: _Board, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The map's width for a net is not forced on the router, which reads the net's
    own from the start pad (0 = the router decides)."""
    seen = _router(monkeypatch, net_width_mm=0.5)
    server = build_server("full")
    done = await call_tool_text(server, "pcb_route_connection", _ROUTE)
    assert "no track width" not in done
    assert seen == {"planned": [0.0], "drawn": [0.0]}
    seen["planned"].clear()
    seen["drawn"].clear()
    await call_tool_text(server, "pcb_route_connection", {**_ROUTE, "width_mm": 0.8})
    assert seen == {"planned": [0.8], "drawn": [0.8]}


@pytest.mark.anyio
async def test_a_keep_box_keeps_what_lies_wholly_inside(board: _Board) -> None:
    server = build_server("full")
    keep = {"keep_x1_mm": 25, "keep_y1_mm": 5, "keep_x2_mm": 5, "keep_y2_mm": 15}
    planned = await call_tool_text(
        server, "pcb_delete_net_copper", {"nets": ["48V_KEY_START"], **keep, "dry_run": True}
    )
    assert "Would delete 2 track(s) and 0 via(s)" in planned
    assert "Kept 2 piece(s) of those nets wholly inside the keep box." in planned
    assert board.removed == [] and "pcb_save" not in planned
    done = await call_tool_text(
        server, "pcb_delete_net_copper", {"nets": ["48V_KEY_START"], **keep}
    )
    assert "Deleted 2 track(s) and 0 via(s)" in done
    assert set(board.removed) == {"t-key-far", "t-key-crossing"}  # the crossing one goes

    half = await call_tool_text(
        server, "pcb_delete_net_copper", {"nets": ["GND"], "keep_x1_mm": 0, "keep_y1_mm": 0}
    )
    assert "keep_x1_mm, keep_y1_mm, keep_x2_mm, keep_y2_mm" in half
    bad = await call_tool_text(
        server,
        "pcb_delete_net_copper",
        {"nets": ["GND"], **keep, "keep_x2_mm": float("nan")},
    )
    assert bad == "Box corners must be finite numbers."


@pytest.mark.anyio
async def test_a_keep_box_inside_a_rectangle(board: _Board) -> None:
    server = build_server("full")
    box = {"x1_mm": 0, "y1_mm": 0, "x2_mm": 1000, "y2_mm": 1000}
    keep = {"keep_x1_mm": 25, "keep_y1_mm": 5, "keep_x2_mm": 5, "keep_y2_mm": 15}
    done = await call_tool_text(
        server, "pcb_delete_net_copper", {"nets": ["48V_KEY_START"], **box, **keep}
    )
    assert "Kept 2 piece(s) of those nets wholly inside the keep box." in done
    assert set(board.removed) <= {"t-key-far", "t-key-crossing"}
