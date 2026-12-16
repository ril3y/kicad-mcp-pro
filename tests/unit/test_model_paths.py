"""3D model path remapping and resolution."""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_mcp.utils import model_paths

_OLD = "X:/Dropbox/Kicad/easyeda2kicad/easyeda2kicad.3dshapes"
_NEW = "${KIPRJMOD}/libs/easyeda_models.3dshapes"


@pytest.mark.parametrize(
    ("path", "old", "new", "match", "expected"),
    [
        (f"{_OLD}/R0603.wrl", _OLD, _NEW, "prefix", f"{_NEW}/R0603.wrl"),
        # Windows separators in the board still match a forward-slash prefix.
        (r"X:\Dropbox\Kicad\easyeda2kicad\easyeda2kicad.3dshapes\R0603.wrl", _OLD, _NEW,
         "prefix", f"{_NEW}/R0603.wrl"),
        # A prefix only matches whole path parts.
        (f"{_OLD}_extra/R0603.wrl", _OLD, _NEW, "prefix", None),
        ("${KICAD9_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603_1608Metric.wrl",
         "R_0603_1608Metric.wrl", "R_0603_1608Metric.step", "suffix",
         "${KICAD9_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603_1608Metric.step"),
        ("${KICAD9_3DMODEL_DIR}/X.3dshapes/AR_0603_1608Metric.wrl",
         "R_0603_1608Metric.wrl", "R_0603_1608Metric.step", "suffix", None),
        ("a/b.step", "a/b.step", "c/d.step", "prefix", "c/d.step"),
    ],
)  # fmt: skip
def test_remap(path: str, old: str, new: str, match: str, expected: str | None) -> None:
    assert model_paths.remap(path, old, new, match) == expected  # type: ignore[arg-type]


def test_resolve_expands_project_user_and_bundled_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    board_dir = tmp_path / "board"
    (board_dir / "libs" / "m.3dshapes").mkdir(parents=True)
    (board_dir / "libs" / "m.3dshapes" / "a.step").write_text("x")
    bundled = tmp_path / "KiCad.app" / "Contents" / "SharedSupport" / "3dmodels"
    (bundled / "R.3dshapes").mkdir(parents=True)
    (bundled / "R.3dshapes" / "r.step").write_text("x")
    cli = tmp_path / "KiCad.app" / "Contents" / "MacOS" / "kicad-cli"
    user = tmp_path / "user3d"
    (user / "Q.3dshapes").mkdir(parents=True)
    (user / "Q.3dshapes" / "q.step").write_text("x")
    monkeypatch.setattr(model_paths, "_user_variables", lambda: {"KICAD9_3DMODEL_DIR": str(user)})

    def resolves(path: str) -> bool:
        return model_paths.resolve(path, board_dir, cli, kicad_major=11) is not None

    assert resolves("${KIPRJMOD}/libs/m.3dshapes/a.step")
    assert resolves("${KICAD11_3DMODEL_DIR}/R.3dshapes/r.step")
    assert resolves("${KICAD9_3DMODEL_DIR}/Q.3dshapes/q.step")
    assert not resolves("${KICAD10_3DMODEL_DIR}/R.3dshapes/r.step")  # not defined
    assert not resolves("${KIPRJMOD}/libs/m.3dshapes/missing.step")
    assert not resolves("X:/Dropbox/a.step")
    assert resolves("libs/m.3dshapes/a.step")  # relative to the board


_BOARD = """(kicad_pcb
\t(version 20250114)
\t(footprint "Lib:R"
\t\t(property "Reference" "R1" (at 0 0 0))
\t\t(model "X:/Dropbox/Kicad/easyeda2kicad/easyeda2kicad.3dshapes/R0603.wrl"
\t\t\t(offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))
\t)
\t(footprint "Lib:C"
\t\t(property "Reference" "C1" (at 0 0 0))
\t\t(model "${KICAD9_3DMODEL_DIR}/C.3dshapes/C_0603.step")
\t\t(model "X:/Dropbox/Kicad/easyeda2kicad/easyeda2kicad.3dshapes/C0603.wrl")
\t)
\t(footprint "Lib:J"
\t\t(property "Reference" "J1" (at 0 0 0))
\t)
)
"""


def test_board_models_lists_each_model_with_its_footprint() -> None:
    found = model_paths.board_models(_BOARD)
    assert [(m.footprint, m.reference, m.index, m.path) for m in found] == [
        (0, "R1", 0, f"{_OLD}/R0603.wrl"),
        (1, "C1", 0, "${KICAD9_3DMODEL_DIR}/C.3dshapes/C_0603.step"),
        (1, "C1", 1, f"{_OLD}/C0603.wrl"),
    ]
    assert model_paths.footprint_references(_BOARD) == ["R1", "C1", "J1"]


def test_rewrite_board_models_changes_only_the_named_entries() -> None:
    new_text = model_paths.rewrite_board_models(
        _BOARD, {(0, 0): f"{_NEW}/R0603.wrl", (1, 1): f"{_NEW}/C0603.wrl"}
    )
    found = {(m.reference, m.index): m.path for m in model_paths.board_models(new_text)}
    assert found[("R1", 0)] == f"{_NEW}/R0603.wrl"
    assert found[("C1", 0)] == "${KICAD9_3DMODEL_DIR}/C.3dshapes/C_0603.step"
    assert found[("C1", 1)] == f"{_NEW}/C0603.wrl"
    assert new_text.count("(offset (xyz 0 0 0))") == 1  # the rest of the entry is kept
    assert new_text.replace(f"{_NEW}/", f"{_OLD}/") == _BOARD


def test_rewrite_board_models_can_add_a_model_to_a_footprint_without_one() -> None:
    new_text = model_paths.rewrite_board_models(_BOARD, {}, add={2: "${KIPRJMOD}/j.step"})
    found = [(m.reference, m.index, m.path) for m in model_paths.board_models(new_text)]
    assert ("J1", 0, "${KIPRJMOD}/j.step") in found


def test_a_damaged_board_is_refused() -> None:
    with pytest.raises(ValueError, match="brackets"):
        model_paths.board_models(_BOARD.rstrip()[:-1])


# ---------------------------------------------------------------------------
# The tools
# ---------------------------------------------------------------------------


def _no_open_board(monkeypatch: pytest.MonkeyPatch) -> None:
    from kicad_mcp.connection import KiCadConnectionError
    from kicad_mcp.tools import pcb_models

    def closed() -> object:
        raise KiCadConnectionError("no board")

    monkeypatch.setattr(pcb_models, "get_board", closed)


@pytest.mark.anyio
async def test_remap_tool_reports_then_rewrites_the_board_file(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    _no_open_board(monkeypatch)
    board = sample_project / "demo.kicad_pcb"
    board.write_text(_BOARD, encoding="utf-8")
    shapes = sample_project / "libs" / "easyeda_models.3dshapes"
    shapes.mkdir(parents=True)
    (shapes / "R0603.wrl").write_text("x")
    server = build_server("full")
    args = {"old_prefix": _OLD, "new_prefix": _NEW}

    preview = await call_tool_text(server, "pcb_remap_3d_models", args)
    assert "demo.kicad_pcb (file): 3 model reference(s)" in preview
    assert "2 reference(s) in 2 footprint(s), 2 model file(s)" in preview
    assert "Dry run" in preview
    # After the remap C0603.wrl is still missing, and so is the KICAD9 one.
    assert f"{_NEW}/C0603.wrl  (1)" in preview
    assert "KICAD9_3DMODEL_DIR" in preview
    assert board.read_text(encoding="utf-8") == _BOARD

    applied = await call_tool_text(server, "pcb_remap_3d_models", {**args, "dry_run": False})
    assert "Changed 2 model reference(s)" in applied
    paths = [m.path for m in model_paths.board_models(board.read_text(encoding="utf-8"))]
    assert paths == [
        f"{_NEW}/R0603.wrl",
        "${KICAD9_3DMODEL_DIR}/C.3dshapes/C_0603.step",
        f"{_NEW}/C0603.wrl",
    ]

    again = await call_tool_text(server, "pcb_remap_3d_models", {**args, "dry_run": False})
    assert "Nothing matched" in again


@pytest.mark.anyio
async def test_set_model_tool_replaces_adds_and_refuses(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    _no_open_board(monkeypatch)
    board = sample_project / "demo.kicad_pcb"
    board.write_text(_BOARD, encoding="utf-8")
    server = build_server("full")

    set_c = await call_tool_text(
        server,
        "pcb_set_footprint_model",
        {"reference": "C1", "path": "${KIPRJMOD}/c.step", "index": 1},
    )
    assert "model 1 set to ${KIPRJMOD}/c.step" in set_c
    assert "NOT found" in set_c
    add_j = await call_tool_text(
        server, "pcb_set_footprint_model", {"reference": "J1", "path": "${KIPRJMOD}/j.step"}
    )
    assert "added it" in add_j
    found = {
        (m.reference, m.index): m.path
        for m in model_paths.board_models(board.read_text(encoding="utf-8"))
    }
    assert found[("C1", 1)] == "${KIPRJMOD}/c.step"
    assert found[("J1", 0)] == "${KIPRJMOD}/j.step"

    for args, complaint in (
        ({"reference": "U9", "path": "x.step"}, "U9 is not on"),
        ({"reference": "R1", "path": "x.step", "index": 3}, "index must be 0-1"),
    ):
        before = board.read_text(encoding="utf-8")
        result = await call_tool_text(server, "pcb_set_footprint_model", args)
        assert complaint in result
        assert board.read_text(encoding="utf-8") == before


@pytest.mark.anyio
async def test_remap_tool_edits_the_open_board_over_ipc(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    from google.protobuf.any_pb2 import Any as AnyProto
    from kipy.board_types import FootprintInstance
    from kipy.proto.board import board_types_pb2

    from kicad_mcp.server import build_server
    from kicad_mcp.tools import pcb_models
    from tests.conftest import call_tool_text

    def footprint(reference: str, *paths: str) -> FootprintInstance:
        proto = board_types_pb2.FootprintInstance()
        proto.reference_field.text.text.text = reference
        for path in paths:
            packed = AnyProto()
            packed.Pack(board_types_pb2.Footprint3DModel(filename=path, opacity=1.0))
            proto.definition.items.append(packed)
        return FootprintInstance(proto)

    footprints = [footprint("R1", f"{_OLD}/R0603.wrl"), footprint("J1")]
    sent: list[object] = []

    class Board:
        name = "demo.kicad_pcb"

        def get_footprints(self) -> list[FootprintInstance]:
            return footprints

        def update_items(self, items: list[object]) -> list[object]:
            sent.extend(items)
            return list(items)

    board = Board()

    @contextmanager
    def transaction():  # noqa: ANN202
        yield board

    monkeypatch.setattr(pcb_models, "get_board", lambda: board)
    monkeypatch.setattr(pcb_models, "board_transaction", transaction)
    file_before = (sample_project / "demo.kicad_pcb").read_text(encoding="utf-8")
    server = build_server("full")

    result = await call_tool_text(
        server, "pcb_remap_3d_models", {"old_prefix": _OLD, "new_prefix": _NEW, "dry_run": False}
    )
    assert "demo.kicad_pcb (open in KiCad)" in result
    assert "Changed 1 model reference(s)" in result
    assert len(sent) == 1
    model = board_types_pb2.Footprint3DModel()
    sent[0].proto.definition.items[0].Unpack(model)  # type: ignore[attr-defined]
    assert model.filename == f"{_NEW}/R0603.wrl"

    sent.clear()
    added = await call_tool_text(
        server, "pcb_set_footprint_model", {"reference": "J1", "path": "${KIPRJMOD}/j.step"}
    )
    assert "added it" in added
    model = board_types_pb2.Footprint3DModel()
    sent[0].proto.definition.items[0].Unpack(model)  # type: ignore[attr-defined]
    assert (model.filename, model.scale.x_nm, model.opacity) == ("${KIPRJMOD}/j.step", 1.0, 1.0)
    # The file on disk is left alone when the board is open in KiCad.
    assert (sample_project / "demo.kicad_pcb").read_text(encoding="utf-8") == file_before
