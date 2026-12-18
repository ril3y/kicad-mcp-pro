"""Board copper read from file text, compared, and pcb_diff_copper against a git revision."""

from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path

import pytest

from kicad_mcp.utils.board_copper import arc_length, diff_copper, parse_copper
from tests.conftest import call_tool_text

_NEW_STYLE = """(kicad_pcb
\t(version 20250316)
\t(footprint "R"
\t\t(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Cu") (net "GND")
\t\t\t(uuid "pad-in-footprint"))
\t)
\t(segment (start 0 0) (end 3 4) (width 0.25) (layer "F.Cu") (net "GND") (uuid "t1"))
\t(arc (start 0 0) (mid 1 1) (end 2 0) (width 0.2) (layer "In1.Cu") (net "SIG") (uuid "a1"))
\t(via (at 5 5) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "GND") (uuid "v1"))
\t(segment (start 0 0) (end 1 0) (width 0.25) (layer "F.Cu") (net "GND"))
)
"""

_OLD_STYLE = """(kicad_pcb
\t(net 0 "")
\t(net 1 "GND")
\t(net 2 "/Sheet \\"A\\"/X")
\t(segment (start 0 0) (end 1 0) (width 0.25) (layer "B.Cu") (net 2) (tstamp t9))
)
"""


def test_board_level_tracks_arcs_and_vias_are_read_and_footprints_are_not() -> None:
    items, unreadable = parse_copper(_NEW_STYLE)
    assert [(i.kind, i.uuid, i.net, i.layer) for i in items] == [
        ("track", "t1", "GND", "F.Cu"),
        ("arc", "a1", "SIG", "In1.Cu"),
        ("via", "v1", "GND", "F.Cu,B.Cu"),
    ]
    assert unreadable == 1  # the segment without a UUID
    assert items[0].length == pytest.approx(5.0)
    assert items[1].length == pytest.approx(math.pi)  # half of a radius-1 circle
    assert items[2].width == 0.6 and items[2].drill == 0.3


def test_numbered_nets_and_tstamps_are_read() -> None:
    items, unreadable = parse_copper(_OLD_STYLE)
    assert unreadable == 0
    assert [(i.uuid, i.net) for i in items] == [("t9", '/Sheet "A"/X')]


def test_arc_length_takes_the_way_round_through_mid() -> None:
    assert arc_length((1, 0), (0, 1), (-1, 0)) == pytest.approx(math.pi)
    assert arc_length((1, 0), (0, -1), (-1, 0)) == pytest.approx(math.pi)
    assert arc_length((1, 0), (-1, 0.0001), (0, -1)) == pytest.approx(1.5 * math.pi, rel=1e-3)
    assert arc_length((0, 0), (1, 0), (2, 0)) == pytest.approx(2.0)


def test_diff_lists_added_removed_and_changed_per_net() -> None:
    old, _ = parse_copper(_NEW_STYLE)
    new_text = (
        _NEW_STYLE.replace("(end 3 4)", "(end 3 5)")  # t1 moved
        .replace('(net "SIG") (uuid "a1")', '(net "GND") (uuid "a1")')  # a1 changed net
        .replace("(at 5 5) (size 0.6)", "(at 6 6) (size 0.6)")
        .replace('(net "GND") (uuid "v1")', '(net "VCC") (uuid "v2")')
    )
    new, _ = parse_copper(new_text)
    changes = diff_copper(old, new)
    assert sorted(changes) == ["GND", "SIG", "VCC"]
    assert [i.uuid for i in changes["VCC"].added] == ["v2"]
    assert [i.uuid for i in changes["GND"].removed] == ["v1"]
    assert sorted(new.uuid for _old, new in changes["GND"].changed) == ["a1", "t1"]
    assert [i.uuid for i in changes["SIG"].removed] == ["a1"]
    assert diff_copper(old, old) == {}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],  # noqa: S607
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.mark.anyio
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
async def test_pcb_diff_copper_compares_the_saved_file_with_a_revision(
    sample_project: Path,
) -> None:
    from kicad_mcp.server import build_server

    board = sample_project / "demo.kicad_pcb"
    board.write_text(_NEW_STYLE, encoding="utf-8")
    _git(sample_project, "init", "-q")
    _git(sample_project, "add", "demo.kicad_pcb")
    _git(sample_project, "commit", "-qm", "base")
    board.write_text(_NEW_STYLE.replace("(end 3 4)", "(end 6 8)"), encoding="utf-8")
    mcp = build_server("full")

    answer = await call_tool_text(mcp, "pcb_diff_copper", {"source": "file"})
    lines = answer.splitlines()
    assert lines[0].startswith("Copper changes from HEAD (") and lines[0].endswith(
        "to the saved file:"
    )
    assert lines[1] == (
        "GND: added 0 track(s) 0.00 mm, 0 via(s); removed 0 track(s) 0.00 mm, 0 via(s); changed 1"
    )
    assert lines[2] == "  changed: t1"
    assert lines[-2] == "Total: 0 added, 0 removed, 1 changed, on 1 net(s)."
    assert lines[-1].startswith("Not read: 1 item(s) at HEAD and 1 in the saved file")

    none = await call_tool_text(mcp, "pcb_diff_copper", {"source": "file", "nets": ["SIG"]})
    assert "No changes on those nets." in none
    missing = await call_tool_text(mcp, "pcb_diff_copper", {"revision": "nosuch", "source": "file"})
    assert missing == "Could not read the board at nosuch: the repository has no commit 'nosuch'"
    option = await call_tool_text(mcp, "pcb_diff_copper", {"revision": "--all", "source": "file"})
    assert option == "Could not read the board at --all: '--all' is not a revision name."
