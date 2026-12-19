"""Board copper read from file text, compared, and pcb_diff_copper against a git revision."""

from __future__ import annotations

import math
import shutil
import subprocess
from pathlib import Path

import pytest

from kicad_mcp.utils.board_copper import arc_length, diff_copper, duplicates, parse_copper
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
    assert lines[1].startswith("INCOMPLETE: 1 item(s) at HEAD and 1 in the saved file")
    assert lines[2] == (
        "GND: added 0 track(s) 0.00 mm, 0 via(s); removed 0 track(s) 0.00 mm, 0 via(s); changed 1"
    )
    assert lines[3] == "  changed: t1"
    assert lines[-1] == "Total: 0 added, 0 removed, 1 changed, on 1 net(s)."

    none = await call_tool_text(mcp, "pcb_diff_copper", {"source": "file", "nets": ["SIG"]})
    assert "No changes on those nets among the items read." in none
    missing = await call_tool_text(mcp, "pcb_diff_copper", {"revision": "nosuch", "source": "file"})
    assert missing == "Could not read the board at nosuch: the repository has no commit 'nosuch'"
    option = await call_tool_text(mcp, "pcb_diff_copper", {"revision": "--all", "source": "file"})
    assert option == "Could not read the board at --all: '--all' is not a revision name."


def _board(*items: str) -> str:
    return "(kicad_pcb (version 20250316)\n" + "\n".join(items) + "\n)\n"


def test_only_an_items_own_fields_are_read() -> None:
    via = (
        '(via (at 1 2) (size 0.6) (drill 0.3)\n  (backdrill (size 0.4) (layers "B.Cu" "In2.Cu"))'
        '\n  (layers "F.Cu" "B.Cu") (net "test (uuid decoy)") (uuid "v1"))'
    )
    items, unreadable = parse_copper(_board(via))
    assert unreadable == 0
    (item,) = items
    assert (item.uuid, item.net, item.layer) == ("v1", "test (uuid decoy)", "F.Cu,B.Cu")
    assert item.backdrills == (("backdrill", 0.4, "B.Cu", "In2.Cu"),)
    other, _ = parse_copper(_board(via.replace('"B.Cu" "In2.Cu"', '"B.Cu" "In1.Cu"')))
    assert sorted(diff_copper(items, other)) == ["test (uuid decoy)"]


def test_a_change_of_inner_via_copper_is_a_change() -> None:
    def via(inner: str) -> str:
        return (
            '(via (at 1 2) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net "GND")'
            f' (padstack (mode front_inner_back) (layer "Inner" (size {inner}))'
            ' (layer "B.Cu" (size 0.6))) (uuid "v1"))'
        )

    old, _ = parse_copper(_board(via("0.5")))
    new, _ = parse_copper(_board(via("0.8")))
    assert old[0].sizes == (("B.Cu", 0.6), ("inner", 0.5))
    assert [n.uuid for _o, n in diff_copper(old, new)["GND"].changed] == ["v1"]


def test_a_repeated_uuid_and_a_non_board_are_found() -> None:
    seg = '(segment (start 0 0) (end 1 0) (width 0.2) (layer "F.Cu") (net "A") (uuid "u"))'
    items, _ = parse_copper(_board(seg, seg))
    assert duplicates(items) == ["u"]
    with pytest.raises(ValueError, match="not a KiCad board"):
        parse_copper("(kicad_sch (version 20250101))")


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_a_name_that_is_both_a_branch_and_a_tag_is_refused(tmp_path: Path) -> None:
    from kicad_mcp.tools.pcb_diff_tools import revision_text

    # Versions 0..3, each with its own content. Tag "review" is 1, branch "review"
    # is 2 and branch "review@home" (a literal @ is allowed in a name) is 3.
    board = tmp_path / "b.kicad_pcb"
    _git(tmp_path, "init", "-q")
    for version in range(4):
        board.write_text(_board(f"(version_mark {version})"), encoding="utf-8")
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-qm", f"v{version}")
        if version == 1:
            _git(tmp_path, "tag", "review")
        if version == 2:
            _git(tmp_path, "branch", "review")
    _git(tmp_path, "branch", "review@home")

    def version(name: str) -> int:
        text, _ = revision_text(board, name)
        return int(text.split("(version_mark ")[1].split(")")[0])

    for warn in ("true", "false"):  # whether or not this git warns
        _git(tmp_path, "config", "core.warnAmbiguousRefs", warn)
        for name, suffix in (("review", ""), ("review~0", "~0"), ("review~1", "~1")):
            with pytest.raises(ValueError) as refused:
                revision_text(board, name)
            assert f"refs/heads/review{suffix} or refs/tags/review{suffix}" in str(refused.value)
        assert version("review@home") == 3
    # The suggested names give the boards they say.
    assert version("refs/heads/review") == 2 and version("refs/tags/review") == 1
    assert version("refs/heads/review~1") == 1 and version("refs/tags/review~1") == 0
    with pytest.raises(ValueError, match="both a branch and a tag"):
        revision_text(board, "review~5")  # refused by name, not "no such commit"


def test_open_board_via_reads_like_the_file() -> None:
    from kipy.board_types import Via
    from kipy.geometry import Vector2
    from kipy.proto.board import board_types_pb2 as b

    from kicad_mcp.tools.pcb_diff_tools import _ipc_backdrills, _ipc_sizes

    via = Via()
    stack = via.padstack.proto
    stack.type = b.PST_FRONT_INNER_BACK
    for layer, size in ((b.BL_F_Cu, 600_000), (b.BL_In1_Cu, 500_000), (b.BL_B_Cu, 600_000)):
        entry = stack.copper_layers.add()
        entry.layer = layer
        entry.size.CopyFrom(Vector2.from_xy(size, size).proto)
    stack.secondary_drill.diameter.CopyFrom(Vector2.from_xy(400_000, 400_000).proto)
    stack.secondary_drill.start_layer, stack.secondary_drill.end_layer = b.BL_B_Cu, b.BL_In2_Cu
    text = (
        '(via (at 1 2) (size 0.6) (drill 0.3) (backdrill (size 0.4) (layers "B.Cu" "In2.Cu"))'
        ' (layers "F.Cu" "B.Cu") (padstack (mode front_inner_back) (layer "Inner" (size 0.5))'
        ' (layer "B.Cu" (size 0.6))) (uuid "v"))'
    )
    (item,), _ = parse_copper(_board(text))
    assert _ipc_sizes(via.padstack, {"F.Cu", "In1.Cu", "In2.Cu", "B.Cu"}) == (0.6, item.sizes)
    assert _ipc_backdrills(via.padstack) == item.backdrills
