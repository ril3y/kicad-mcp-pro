"""Rules files written by the MCP tools must be accepted by KiCad's own DRC parser.

Older versions wrapped the rules in ``(rules ...)`` and wrote bare numbers, which
KiCad refuses ("Missing version statement", "Missing units"); kicad-cli pcb drc then
wrote no report at all. These tests run the real kicad-cli (skipped without one).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_mcp.config import reset_config
from tests.conftest import call_tool_text
from tests.integration.test_kicad_cli_smoke import (
    _combined_output,
    _run_kicad_cli,
    _write_minimal_project,
    kicad_cli_path,  # noqa: F401 - pytest fixture
)

_LEGACY = """(rules
  (rule inner_plane_domain_gap
    (condition "A.Type == 'Zone' && B.Type == 'Zone'")
    (constraint clearance
      (min 1.0mm))
    (severity error)))
"""


def _drc(cli: Path, board: Path) -> tuple[str, dict[str, object] | None]:
    report = board.parent / "drc.json"
    report.unlink(missing_ok=True)
    result = _run_kicad_cli(
        cli, "pcb", "drc", "--output", str(report), "--format", "json", str(board)
    )
    output = _combined_output(result)
    loaded = json.loads(report.read_text(encoding="utf-8")) if report.exists() else None
    return output, loaded


_INTERFACES = [{"kind": "usb2", "differential": True, "net_prefix": "USB_"}]


@pytest.mark.anyio
async def test_every_rule_tool_writes_a_file_kicad_accepts(
    kicad_cli_path: Path,  # noqa: F811 - the fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from kicad_mcp.server import build_server

    project = tmp_path / "project"
    board = _write_minimal_project(project)
    rules = project / f"{board.stem}.kicad_dru"
    rules.write_text(
        "# hand-written, keep me\n" + _LEGACY.replace("(rules", "(rules", 1), encoding="utf-8"
    )
    monkeypatch.setattr("kicad_mcp.tools.routing._list_board_net_names", lambda: {"USB_P", "USB_N"})
    for reader in ("_current_track_length_for_pattern_mm", "_current_track_length_mm"):
        monkeypatch.setattr(f"kicad_mcp.tools.routing.{reader}", lambda _net: 0.0)
    monkeypatch.setenv("KICAD_MCP_PROJECT_DIR", str(project))
    monkeypatch.setenv("KICAD_MCP_KICAD_CLI", str(kicad_cli_path))
    reset_config()
    server = build_server("full")

    # The legacy file is refused by KiCad as it stands, and run_drc says so
    # instead of returning an earlier report.
    output, report = _drc(kicad_cli_path, board)
    assert report is None and "Missing version statement" in output
    (project / "output").mkdir(exist_ok=True)
    (project / "output" / "drc_report.json").write_text('{"violations": []}', encoding="utf-8")
    refused = await call_tool_text(server, "run_drc", {})
    assert (
        "DRC failed" in refused
        and "CLI_UNAVAILABLE" not in refused
        and "Missing version statement" in refused
    ), refused

    for tool, args in (
        ("drc_rule_create", {"name": "gap", "constraint_type": "clearance", "min_value": 0.3}),
        ("drc_rule_create", {"name": "vias", "constraint_type": "via_count", "max_value": 4}),
        ("drc_rule_create", {"name": "angle", "constraint_type": "track_angle", "min_value": 45}),
        ("drc_rule_enable", {"rule_name": "gap", "enabled": False}),
        (
            "route_set_net_class_rules",
            {
                "net_class": "HV48",
                "width_mm": 1.0,
                "clearance_mm": 0.5,
                "via_diameter_mm": 0.8,
                "via_drill_mm": 0.4,
            },
        ),
        ("pcb_set_design_rules", {}),
        ("pcb_apply_manufacturer_profile", {"manufacturer": "jlcpcb"}),
        ("route_differential_pair", {"net_p": "USB_P", "net_n": "USB_N"}),
        ("route_tune_length", {"net_name": "USB_P", "target_mm": 20.0}),
        ("route_tune_time_domain", {"net_or_group": "USB_P", "target_delay_ps": 120.0}),
        (
            "tune_diff_pair_length",
            {"net_name_p": "USB_P", "net_name_n": "USB_N", "target_length_mm": 30.0},
        ),
        ("si_bind_interfaces_to_net_classes", {"interfaces": _INTERFACES, "dry_run": False}),
        ("drc_rule_delete", {"rule_name": "angle"}),
    ):
        text = await call_tool_text(server, tool, args)
        assert "rror" not in text.split("\n")[0] and "FAILED" not in text, f"{tool}: {text}"
        output, report = _drc(kicad_cli_path, board)
        assert report is not None, f"after {tool}, KiCad refused the rules file:\n{output}"
        assert "could not compile" not in output, f"after {tool}:\n{output}"

    written = rules.read_text(encoding="utf-8")
    accepted = await call_tool_text(server, "run_drc", {})
    assert accepted.startswith("DRC summary"), accepted
    assert written.startswith("# hand-written, keep me\n(version 1)\n")
    for rule in (
        "(rule gap",
        "(rule vias",
        '"Net class HV48 via drill"',
        '"Board minimum via geometry"',
        '"Differential pair USB_P USB_N"',
        '"Time-domain tune USB_P"',
        '"Length match USB_P USB_N"',
    ):
        assert rule in written, rule
    assert written.count("via drill") >= 6  # net classes from every writer, SI included
    assert "(rules" not in written
    assert "(min 0.3mm)" in written and "(max 4)" in written
    assert '"angle"' not in written and "(rule angle" not in written
    assert "inner_plane_domain_gap" in written  # the existing rule survived the repair
    for invalid in ("via_drill", "(constraint delay"):
        assert invalid not in written


_VIA = """  (net 0 "")
  (net 1 "N1")
  (via (at 10 10) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1)
    (uuid "11111111-2222-3333-4444-555555555555"))
)
"""

_CLASS = (
    "route_set_net_class_rules",
    {
        "net_class": "Default",
        "width_mm": 0.25,
        "clearance_mm": 0.2,
        "via_diameter_mm": 0.6,
        "via_drill_mm": 0.4,
    },
)
_FLOOR = ("pcb_set_design_rules", {"min_via_drill_mm": 0.25, "min_via_diameter_mm": 0.5})


@pytest.mark.anyio
@pytest.mark.parametrize(
    "calls",
    [(_CLASS, _FLOOR), (_FLOOR, _CLASS), (_CLASS, _FLOOR, _CLASS), (_CLASS, _FLOOR, _FLOOR)],
    ids=["class-then-floor", "floor-then-class", "class-again", "floor-again"],
)
async def test_a_board_minimum_does_not_silence_a_net_class_via_drill(
    kicad_cli_path: Path,  # noqa: F811 - the fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    calls: tuple[tuple[str, dict[str, object]], ...],
) -> None:
    """Codex High 2, on a board with a real via: its 0.30 mm drill breaks the class's
    0.40 mm, whichever tool wrote last. KiCad lets the later rule win."""
    from kicad_mcp.server import build_server

    project = tmp_path / "project"
    board = _write_minimal_project(project)
    text = board.read_text(encoding="utf-8").rstrip()
    assert text.endswith(")")
    board.write_text(text[:-1] + _VIA, encoding="utf-8")
    monkeypatch.setenv("KICAD_MCP_PROJECT_DIR", str(project))
    monkeypatch.setenv("KICAD_MCP_KICAD_CLI", str(kicad_cli_path))
    reset_config()
    server = build_server("full")

    def drill_violations() -> list[dict[str, object]]:
        output, report = _drc(kicad_cli_path, board)
        assert report is not None, output
        found = report["violations"]
        assert isinstance(found, list)
        return [v for v in found if v["type"] == "drill_out_of_range"]

    # The board minimum alone has nothing against this via.
    await call_tool_text(server, *_FLOOR)
    assert drill_violations() == []
    (project / f"{board.stem}.kicad_dru").unlink()

    for tool, args in calls:
        await call_tool_text(server, tool, args)
    found = drill_violations()
    assert len(found) == 1, (project / f"{board.stem}.kicad_dru").read_text(encoding="utf-8")
    assert "Via" in json.dumps(found[0]["items"])


_OLD_GENERATED = """(rules
  (rule "Net class Power"
    (condition "A.NetClass == 'Power'")
    (constraint track_width (min 0.5000mm) (opt 0.5000mm) (max 0.5000mm))
    (constraint via_drill (min 0.4000mm) (opt 0.4000mm) (max 0.4000mm)))
  (rule "Time-domain tune CLK"
    (condition "A.NetName == 'CLK'")
    (constraint length (min 19.0000mm) (opt 20.0000mm) (max 21.0000mm))
    (constraint delay (min 110.000ps) (opt 120.000ps) (max 130.000ps)))
  (rule gap
    (condition "A.Type != 'none'")
    (constraint clearance (min 0.3))))
"""


@pytest.mark.anyio
async def test_a_file_older_versions_generated_is_usable_after_one_edit(
    kicad_cli_path: Path,  # noqa: F811 - the fixture
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex Medium 5: via_drill, delay and bare numbers from older versions."""
    from kicad_mcp.server import build_server

    project = tmp_path / "project"
    board = _write_minimal_project(project)
    rules = project / f"{board.stem}.kicad_dru"
    rules.write_text(_OLD_GENERATED, encoding="utf-8")
    monkeypatch.setenv("KICAD_MCP_PROJECT_DIR", str(project))
    monkeypatch.setenv("KICAD_MCP_KICAD_CLI", str(kicad_cli_path))
    reset_config()
    server = build_server("full")

    await call_tool_text(
        server, "drc_rule_create", {"name": "x", "constraint_type": "hole_size", "min_value": 0.2}
    )
    output, report = _drc(kicad_cli_path, board)
    assert report is not None, f"{output}\n{rules.read_text(encoding='utf-8')}"
    refused = await call_tool_text(
        server, "drc_rule_create", {"name": "y", "constraint_type": "via_drill", "min_value": 0.2}
    )
    assert "KiCad has no 'via_drill' constraint" in refused
