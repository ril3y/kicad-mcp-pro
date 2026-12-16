"""sch_draw places a whole group of schematic items in one call."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from kicad_mcp.server import build_server
from tests.conftest import call_tool_text


def _fake_open_sheet(monkeypatch: pytest.MonkeyPatch, path: str) -> list[int]:
    """Answer sch_draw's 'which sheet' question without KiCad; return a call counter."""
    calls: list[int] = []

    def reader() -> SimpleNamespace:
        calls.append(1)
        return SimpleNamespace(
            document=SimpleNamespace(sheet_path=SimpleNamespace(path_human_readable=path))
        )

    # sch_draw imports the reader from runtime_gate when it runs.
    monkeypatch.setattr("kicad_mcp.ipc.runtime_gate._open_schematic_for_ipc", reader)
    return calls


@pytest.mark.anyio
async def test_sch_draw_places_everything_and_numbers_power_symbols(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    placed: list[dict[str, Any]] = []
    created: list[Any] = []

    def fake_place(**kwargs: Any) -> str:  # noqa: ANN401
        placed.append(kwargs)
        return "ok"

    def fake_create(items: list[Any]) -> str:
        created.extend(items)
        return "ok"

    monkeypatch.setattr(
        "kicad_mcp.tools.schematic_add_tools.route_schematic_place_symbol", fake_place
    )
    monkeypatch.setattr("kicad_mcp.tools.schematic_add_tools.route_schematic_create", fake_create)
    sheet_reads = _fake_open_sheet(monkeypatch, "/Drawn/")
    server = build_server("full")

    result = await call_tool_text(
        server,
        "sch_draw",
        {
            "symbols": [
                {"library": "Parts", "symbol": "R_10k", "ref": "R1", "x": 93.98, "y": 119.4}
            ],
            "power": [
                {"name": "GND", "x": 93.98, "y": 138.43},
                {"name": "PWR_FLAG", "x": 10, "y": 10},
            ],
            "wires": [[93.98, 123.19, 93.98, 128.27]],
            "junctions": [[93.98, 125.73]],
            "labels": [{"name": "MODE", "x": 88.9, "y": 125.73}],
            "hier_labels": [{"name": "PG", "x": 116.84, "y": 125.73}],
            "no_connects": [[50.8, 50.8]],
            "power_ref_start": 20,
        },
    )  # fmt: skip

    assert "Drew 1 symbol(s), 2 power symbol(s), 1 wire(s), 1 junction(s)" in result
    assert placed[0]["reference"] == "R1"
    assert placed[0]["y_mm"] == pytest.approx(119.38)  # snapped to the 1.27 mm grid
    assert [item["reference"] for item in placed[1:]] == ["#PWR020", "#FLG021"]
    assert len(created) == 5
    assert "on sheet /Drawn/, over IPC" in result and sheet_reads == [1]


@pytest.mark.anyio
async def test_sch_draw_stops_at_the_first_part_that_cannot_be_placed(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[Any] = []

    def failing_place(**kwargs: Any) -> str:  # noqa: ANN401
        raise RuntimeError("Symbol not found")

    monkeypatch.setattr(
        "kicad_mcp.tools.schematic_add_tools.route_schematic_place_symbol", failing_place
    )
    monkeypatch.setattr(
        "kicad_mcp.tools.schematic_add_tools.route_schematic_create",
        lambda items: created.extend(items),
    )
    server = build_server("full")

    result = await call_tool_text(
        server,
        "sch_draw",
        {
            "symbols": [{"library": "Nope", "symbol": "X", "ref": "U9", "x": 0, "y": 0}],
            "wires": [[0, 0, 2.54, 0]],
        },
    )

    assert "could not place Nope:X as U9" in result
    assert created == []


def _recording(monkeypatch: pytest.MonkeyPatch) -> tuple[list[Any], list[Any]]:
    placed: list[Any] = []
    created: list[Any] = []

    def fake_place(**kwargs: Any) -> str:  # noqa: ANN401
        placed.append(kwargs)
        return f"Placed as {kwargs['reference']}. KIID=id-{len(placed)}. hint"

    def fake_create(items: list[Any]) -> str:
        created.extend(items)
        return "ok"

    monkeypatch.setattr(
        "kicad_mcp.tools.schematic_add_tools.route_schematic_place_symbol", fake_place
    )
    monkeypatch.setattr("kicad_mcp.tools.schematic_add_tools.route_schematic_create", fake_create)
    return placed, created


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("args", "complaint"),
    [
        ({"wires": [[1, 2, 3]]}, "wires[0]"),
        ({"junctions": [[1]]}, "junctions[0]"),
        ({"labels": [{"x": 0, "y": 0}]}, "labels[0]"),
        ({"hier_labels": [{"name": "A", "x": 0}]}, "hier_labels[0]"),
        ({"no_connects": [[0, 0], [1]]}, "no_connects[1]"),
        ({"power": [{"name": "GND", "x": 0, "y": 0, "rotation": 45}]}, "power[0]"),
        ({"symbols": [{"library": "Device", "x": 0, "y": 0}]}, "symbols[0]"),
    ],
)
async def test_sch_draw_checks_the_whole_batch_before_drawing(
    sample_project: object,
    monkeypatch: pytest.MonkeyPatch,
    args: dict[str, Any],
    complaint: str,
) -> None:
    placed, created = _recording(monkeypatch)
    server = build_server("full")
    good_symbol = {"library": "Device", "symbol": "R", "ref": "R1", "x": 0, "y": 0}
    batch = {"symbols": [good_symbol], **args}
    if "symbols" in args:
        batch["symbols"] = [good_symbol, *args["symbols"]]
        complaint = "symbols[1]"
    result = await call_tool_text(server, "sch_draw", batch)
    assert result.startswith("Nothing was drawn")
    assert complaint in result
    assert placed == []
    assert created == []


@pytest.mark.anyio
async def test_sch_draw_reports_exactly_what_was_placed_when_it_stops(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    placed, created = _recording(monkeypatch)

    from kicad_mcp.ipc._master_client import ApiError

    def place_then_fail(**kwargs: Any) -> str:  # noqa: ANN401
        if kwargs["reference"] == "R2":
            raise ApiError("Symbol not found")
        placed.append(kwargs)
        return f"Placed. KIID=id-{kwargs['reference']}. hint"

    monkeypatch.setattr(
        "kicad_mcp.tools.schematic_add_tools.route_schematic_place_symbol", place_then_fail
    )
    server = build_server("full")
    result = await call_tool_text(
        server,
        "sch_draw",
        {
            "symbols": [
                {"library": "Device", "symbol": "R", "ref": "R1", "x": 0, "y": 0},
                {"library": "Device", "symbol": "R", "ref": "R2", "x": 10, "y": 0},
            ],
            "wires": [[0, 0, 2.54, 0]],
        },
    )
    assert "could not place Device:R as R2" in result
    assert "Already placed: R1 (id-R1)" in result
    assert "Do not run the whole batch again" in result
    assert "may or may not" not in result
    assert created == []


@pytest.mark.anyio
async def test_sch_draw_passes_on_a_verification_warning(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recording(monkeypatch)
    monkeypatch.setattr(
        "kicad_mcp.tools.schematic_add_tools.route_schematic_create",
        lambda items: "Added 1 schematic item(s) via IPC, but post-write verification failed: x",
    )
    sheet_reads = _fake_open_sheet(monkeypatch, "/Power/")
    server = build_server("full")
    result = await call_tool_text(server, "sch_draw", {"wires": [[0, 0, 2.54, 0]]})
    assert "post-write verification failed" in result
    assert "on sheet /Power/, over IPC" in result and sheet_reads == [1]


@pytest.mark.anyio
async def test_sch_draw_lists_what_kicad_created_when_it_refuses_part_of_a_batch(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.ipc.schematic import SchematicCreateIncompleteError

    _recording(monkeypatch)

    def partly(items: list[Any]) -> str:
        raise SchematicCreateIncompleteError(
            "KiCad confirmed 1 of 2 schematic item(s)",
            created_ids=["w-1"],
            failures=["item 2 (LocalLabel): ISC_INVALID_DATA bad"],
            requested=2,
        )

    monkeypatch.setattr("kicad_mcp.tools.schematic_add_tools.route_schematic_create", partly)
    server = build_server("full")
    result = await call_tool_text(
        server,
        "sch_draw",
        {"wires": [[0, 0, 2.54, 0]], "labels": [{"name": "A", "x": 0, "y": 0}]},
    )
    assert "KiCad confirmed 1 (ids: w-1), refused 1" in result
    assert "no answer" not in result
    assert "item 2 (LocalLabel)" in result
    assert "No wires" not in result


@pytest.mark.anyio
async def test_sch_draw_says_the_outcome_is_unknown_when_kicad_stops_answering(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recording(monkeypatch)

    def silent(items: list[Any]) -> str:
        raise TimeoutError("no reply from KiCad")

    monkeypatch.setattr("kicad_mcp.tools.schematic_add_tools.route_schematic_create", silent)
    server = build_server("full")
    result = await call_tool_text(server, "sch_draw", {"wires": [[0, 0, 2.54, 0]]})
    assert "may or may not" in result
    assert "check the sheet" in result


@pytest.mark.anyio
async def test_sch_draw_says_nothing_was_sent_when_the_gate_is_closed(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.ipc.runtime_gate import SchematicIPCRequiredError

    _recording(monkeypatch)

    def closed(items: list[Any]) -> str:
        raise SchematicIPCRequiredError("eeschema is not open")

    monkeypatch.setattr("kicad_mcp.tools.schematic_add_tools.route_schematic_create", closed)
    server = build_server("full")
    result = await call_tool_text(server, "sch_draw", {"wires": [[0, 0, 2.54, 0]]})
    assert "No wires, junctions, labels or no-connects were drawn" in result


@pytest.mark.anyio
async def test_sch_draw_counts_a_symbol_placed_without_its_fields(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.ipc.runtime_gate import SymbolPlacedButNotUpdatedError

    _recording(monkeypatch)

    def placed_badly(**kwargs: Any) -> str:  # noqa: ANN401
        raise SymbolPlacedButNotUpdatedError(
            "Placed but fields unconfirmed", placed_id="K-9", reference="R1"
        )

    monkeypatch.setattr(
        "kicad_mcp.tools.schematic_add_tools.route_schematic_place_symbol", placed_badly
    )
    server = build_server("full")
    result = await call_tool_text(
        server,
        "sch_draw",
        {"symbols": [{"library": "Device", "symbol": "R", "ref": "R1", "x": 0, "y": 0}]},
    )
    assert "Already placed: R1 (K-9)" in result


@pytest.mark.anyio
async def test_sch_draw_treats_an_empty_create_reply_as_unknown(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.ipc.schematic import SchematicCreateIncompleteError

    _recording(monkeypatch)

    def empty(items: list[Any]) -> str:
        raise SchematicCreateIncompleteError(
            "KiCad confirmed 0 of 2", created_ids=[], failures=[], requested=2
        )

    monkeypatch.setattr("kicad_mcp.tools.schematic_add_tools.route_schematic_create", empty)
    server = build_server("full")
    result = await call_tool_text(
        server,
        "sch_draw",
        {"wires": [[0, 0, 2.54, 0]], "labels": [{"name": "A", "x": 0, "y": 0}]},
    )
    assert "gave no answer for 2" in result
    assert "check the sheet" in result
    assert "Do not run the whole batch again" in result


@pytest.mark.anyio
async def test_sch_draw_treats_an_unreadable_placement_reply_as_unknown(
    sample_project: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.ipc.runtime_gate import SymbolPlacementUnconfirmedError

    _recording(monkeypatch)

    def unreadable(**kwargs: Any) -> str:  # noqa: ANN401
        raise SymbolPlacementUnconfirmedError("reply held no symbol")

    monkeypatch.setattr(
        "kicad_mcp.tools.schematic_add_tools.route_schematic_place_symbol", unreadable
    )
    server = build_server("full")
    result = await call_tool_text(
        server,
        "sch_draw",
        {"symbols": [{"library": "Device", "symbol": "R", "ref": "R1", "x": 0, "y": 0}]},
    )
    assert "R1 may or may not have been placed" in result
    assert "Do not run the whole batch again" in result
