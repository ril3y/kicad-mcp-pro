"""3D model path remapping and resolution."""

from __future__ import annotations

from pathlib import Path
from typing import Any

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
    assert "model 1: path set to ${KIPRJMOD}/c.step" in set_c
    assert "NOT found" in set_c
    add_j = await call_tool_text(
        server, "pcb_set_footprint_model", {"reference": "J1", "path": "${KIPRJMOD}/j.step"}
    )
    assert "added ${KIPRJMOD}/j.step" in add_j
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
    from types import SimpleNamespace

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

    board = Board()

    board.client = SimpleNamespace(send=_update_answerer(footprints, sent))  # type: ignore[attr-defined]

    @contextmanager
    def transaction():  # noqa: ANN202
        yield board

    monkeypatch.setattr(pcb_models, "get_board", lambda: board)

    board.document = _document(sample_project)  # type: ignore[attr-defined]
    monkeypatch.setattr(
        "kicad_mcp.ipc.open_documents.open_documents",
        lambda kind, **_: [board.document],  # type: ignore[attr-defined]
    )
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
    assert "added ${KIPRJMOD}/j.step" in added
    model = board_types_pb2.Footprint3DModel()
    sent[0].proto.definition.items[0].Unpack(model)  # type: ignore[attr-defined]
    assert (model.filename, model.scale.x_nm, model.opacity) == ("${KIPRJMOD}/j.step", 1.0, 1.0)
    # The file on disk is left alone when the board is open in KiCad.
    assert (sample_project / "demo.kicad_pcb").read_text(encoding="utf-8") == file_before


def _document(project: Path) -> Any:  # noqa: ANN401 - kipy DocumentSpecifier
    from kipy.proto.common.types import DocumentSpecifier

    document = DocumentSpecifier(board_filename="demo.kicad_pcb")
    document.project.path = f"{project}/"
    document.project.name = "demo"
    return document


def _update_answerer(footprints: list[Any], sent: list[Any], refuse: tuple[str, ...] = ()) -> Any:  # noqa: ANN401
    """A client.send that answers UpdateItems as KiCad does."""
    from kipy.board_types import FootprintInstance
    from kipy.proto.board import board_types_pb2
    from kipy.proto.common.commands.editor_commands_pb2 import ItemStatusCode, UpdateItemsResponse
    from kipy.proto.common.types.base_types_pb2 import ItemRequestStatus

    def send(command: Any, response_cls: type) -> Any:  # noqa: ANN401
        response = UpdateItemsResponse()
        response.status = ItemRequestStatus.IRS_OK
        for packed in command.items:
            proto = board_types_pb2.FootprintInstance()
            packed.Unpack(proto)
            item = FootprintInstance(proto)
            result = response.updated_items.add()
            result.item.CopyFrom(packed)
            if item.reference_field.text.value in refuse:
                result.status.code = ItemStatusCode.ISC_NONEXISTENT
            else:
                result.status.code = ItemStatusCode.ISC_OK
                sent.append(item)
        return response

    return send


def _library(folder: Path, *files: str) -> Path:
    for name in files:
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text("step")
    return folder


@pytest.fixture
def installs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """KiCad 11 configured, with a KiCad 10 install and its library checkout beside it."""
    monkeypatch.setattr(model_paths, "_platform_candidates", lambda: [])
    monkeypatch.delenv(model_paths.LIBRARY_DIRS_ENV, raising=False)
    apps = tmp_path / "Applications"
    cli = apps / "KiCad-11" / "KiCad.app" / "Contents" / "MacOS" / "kicad-cli"
    cli.parent.mkdir(parents=True)
    cli.write_text("")
    bundled = _library(
        apps / "KiCad-11" / "KiCad.app" / "Contents" / "SharedSupport" / "3dmodels",
        "Resistor_SMD.3dshapes/R_0603_1608Metric.step",
    )
    checkout = _library(
        apps / "KiCad" / "libraries" / "kicad-packages3D",
        "Package_TO_SOT_SMD.3dshapes/SOT-23.step",
        "Resistor_SMD.3dshapes/R_0603_1608Metric.step",
    )
    (apps / "Other" / "x.3dshapes").mkdir(parents=True)  # not a KiCad folder: not searched
    (apps / "KiCad" / "3dmodels").mkdir()  # no .3dshapes inside: not a library
    return {"cli": cli, "bundled": bundled, "checkout": checkout, "root": tmp_path}


def test_model_libraries_include_kicad_installs_beside_the_configured_one(
    installs: dict[str, Path],
) -> None:
    assert model_paths.model_libraries(installs["cli"]) == (
        installs["bundled"],
        installs["checkout"],
    )


def test_model_libraries_put_listed_folders_first(
    installs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    extra = _library(installs["root"] / "mine", "Mine.3dshapes/a.step")
    monkeypatch.setenv(model_paths.LIBRARY_DIRS_ENV, str(extra))
    assert model_paths.model_libraries(installs["cli"])[0] == extra


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("${KICAD9_3DMODEL_DIR}/Package_TO_SOT_SMD.3dshapes/SOT-23.step", "checkout"),
        (r"${KICAD10_3DMODEL_DIR}\Resistor_SMD.3dshapes\R_0603_1608Metric.step", "bundled"),
        ("${KISYS3DMOD}/Package_TO_SOT_SMD.3dshapes/SOT-23.step", "checkout"),
        ("${KICAD9_3DMODEL_DIR}/Package_TO_SOT_SMD.3dshapes/SOT-223.step", None),
        ("${KIPRJMOD}/Package_TO_SOT_SMD.3dshapes/SOT-23.step", None),  # not a library path
    ],
)
def test_find_in_libraries_accepts_any_version_variable(
    installs: dict[str, Path], path: str, expected: str | None
) -> None:
    found = model_paths.find_in_libraries(path, model_paths.model_libraries(installs["cli"]))
    assert (found[0] if found else None) == (installs[expected] if expected else None)


def test_report_names_the_folder_and_suggests_a_remap_when_it_is_already_set(
    installs: dict[str, Path],
) -> None:
    from collections import Counter

    from kicad_mcp.tools import pcb_models

    resistor = "${KICAD9_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0603_1608Metric.step"
    missing = Counter({resistor: 3, "${KIPRJMOD}/libs/gone.step": 1})
    defined = {"KICAD11_3DMODEL_DIR": str(installs["bundled"])}

    def resolves(path: str) -> bool:
        return model_paths.resolve(path, installs["root"], installs["cli"], 11, defined) is not None

    def lines(board_paths: list[str]) -> str:
        located = pcb_models._located(missing, installs["cli"])
        return "\n".join(
            pcb_models._unresolved_lines(missing, located, defined, board_paths, resolves)
        )

    text = lines(list(missing))

    assert "not where KiCad looks: 1 model file(s), 3 reference(s)" in text
    assert (
        f"Set KICAD9_3DMODEL_DIR = {installs['bundled']} in Preferences > Configure Paths "
        "(1 file(s), 3 reference(s)); every path under it is then found."
    ) in text
    assert 'old_prefix="${KICAD9_3DMODEL_DIR}", new_prefix="${KICAD11_3DMODEL_DIR}"' in text
    assert "Still not found on this machine: 1 model file(s), 1 reference(s)" in text
    assert "${KIPRJMOD}/libs/gone.step  (1)" in text

    # SOT-23 is only in the other folder: a remap to KICAD11 would miss it, so none
    # is suggested.
    missing["${KICAD9_3DMODEL_DIR}/Package_TO_SOT_SMD.3dshapes/SOT-23.step"] = 2
    split = lines(list(missing))
    # Nor is one Preferences setting, which cannot serve two folders.
    assert "${KICAD9_3DMODEL_DIR} paths (2 file(s), 5 reference(s)) are in: " in split
    assert "No single setting covers them all" in split
    assert "Set KICAD9_3DMODEL_DIR" not in split
    assert 'new_prefix="${KICAD11_3DMODEL_DIR}")' not in split
    del missing["${KICAD9_3DMODEL_DIR}/Package_TO_SOT_SMD.3dshapes/SOT-23.step"]

    # Codex: a KICAD9 link that works today but is missing from the KICAD11 folder
    # would break, so no remap is suggested either.
    working = "${KICAD9_3DMODEL_DIR}/Package_TO_SOT_SMD.3dshapes/SOT-23.step"
    kept = lines([*missing, working])
    assert "pcb_remap_3d_models(" not in kept
    # Setting KICAD9 to the bundled folder would break that link the same way.
    assert "Set KICAD9_3DMODEL_DIR" not in kept


def test_report_asks_for_the_setting_when_no_variable_points_at_the_folder(
    installs: dict[str, Path],
) -> None:
    from collections import Counter

    from kicad_mcp.tools import pcb_models

    missing = Counter({"${KICAD9_3DMODEL_DIR}/Package_TO_SOT_SMD.3dshapes/SOT-23.step": 4})
    text = "\n".join(
        pcb_models._unresolved_lines(missing, pcb_models._located(missing, installs["cli"]), {})
    )
    assert (
        f"Set KICAD9_3DMODEL_DIR = {installs['checkout']} in Preferences > Configure Paths "
        "(1 file(s), 4 reference(s))"
    ) in text
    assert "Preferences > Configure Paths" in text
    assert "pcb_remap_3d_models(" not in text
    assert "Still not found" not in text


def _listing(folder: Path, name: str = "demo.kicad_pcb") -> object:
    from types import SimpleNamespace

    return SimpleNamespace(
        project=SimpleNamespace(path=f"{folder}/", name="demo"), board_filename=name
    )


def test_a_same_named_board_in_another_folder_is_not_the_open_one(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: archive/demo.kicad_pcb must not select the open root demo.kicad_pcb."""
    from kicad_mcp.tools import pcb_models

    archive = sample_project / "archive"
    archive.mkdir()
    (archive / "demo.kicad_pcb").write_text("(kicad_pcb)\n", encoding="utf-8")
    monkeypatch.setattr(
        "kicad_mcp.ipc.open_documents.open_documents",
        lambda kind, **_: [_listing(sample_project)],
    )
    monkeypatch.setattr(
        pcb_models, "get_board", lambda: pytest.fail("the open board must not be used")
    )

    assert pcb_models._open_board_for(archive / "demo.kicad_pcb") is None  # edit that file


@pytest.mark.parametrize("failure", ["unknown", "second_lookup", "not_configured"])
def test_the_model_tools_never_fall_back_to_the_file_when_the_board_may_be_open(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from kicad_mcp.connection import KiCadConnectionError
    from kicad_mcp.tools import pcb_models

    target = sample_project / "demo.kicad_pcb"
    listing = None if failure == "unknown" else [_listing(sample_project)]
    monkeypatch.setattr("kicad_mcp.ipc.open_documents.open_documents", lambda kind, **_: listing)

    def get_board() -> object:
        raise KiCadConnectionError("timed out")

    monkeypatch.setattr(pcb_models, "get_board", get_board)
    if failure == "not_configured":
        from types import SimpleNamespace

        monkeypatch.setattr(
            "kicad_mcp.config.get_config",
            lambda: SimpleNamespace(pcb_file=sample_project / "other.kicad_pcb"),
        )

    with pytest.raises(ValueError):
        pcb_models._open_board_for(target)


def test_preferences_advice_counts_backslash_paths_under_the_variable(tmp_path: Path) -> None:
    """Codex: ${VAR}\\b.step was skipped, so a setting that breaks it was suggested."""
    from kicad_mcp.tools import pcb_models

    (tmp_path / "a.step").write_text("", encoding="utf-8")
    paths = ["${KICAD9_3DMODEL_DIR}/a.step", "${KICAD9_3DMODEL_DIR}\\b.step"]

    assert not pcb_models._setting_keeps_everything("KICAD9_3DMODEL_DIR", tmp_path, paths)
    (tmp_path / "b.step").write_text("", encoding="utf-8")
    assert pcb_models._setting_keeps_everything("KICAD9_3DMODEL_DIR", tmp_path, paths)


_REAL_ENTRY = """(kicad_pcb
\t(version 20250114)
\t(footprint "easy:TO-252"
\t\t(property "Reference" "U6" (at 0 0 0))
\t\t(model "${KIPRJMOD}/libs/m.3dshapes/TO-252.wrl"
\t\t\t(offset
\t\t\t\t(xyz 4 -2.2 0)
\t\t\t)
\t\t\t(scale
\t\t\t\t(xyz 1 1 1)
\t\t\t)
\t\t\t(rotate
\t\t\t\t(xyz -0 -0 -90)
\t\t\t)
\t\t)
\t)
)
"""


def _transforms(text: str) -> dict[tuple[str, int], model_paths.Transform]:
    return {
        (m.reference, m.index): model_paths.model_transform(text[m.block_start : m.block_end])
        for m in model_paths.board_models(text)
    }


def test_rewrite_board_models_sets_the_placement_and_keeps_the_rest() -> None:
    assert _transforms(_REAL_ENTRY)[("U6", 0)] == {
        "offset": (4.0, -2.2, 0.0),
        "scale": (1.0, 1.0, 1.0),
        "rotate": (0.0, 0.0, -90.0),
    }
    new_text = model_paths.rewrite_board_models(
        _REAL_ENTRY, {}, transforms={(0, 0): {"offset": (0, 0, 0.25)}}
    )
    assert _transforms(new_text)[("U6", 0)] == {
        "offset": (0.0, 0.0, 0.25),
        "scale": (1.0, 1.0, 1.0),
        "rotate": (0.0, 0.0, -90.0),
    }
    assert "(xyz -0 -0 -90)" in new_text  # what was not named is not rewritten

    # An entry that states no placement gets the values written into it.
    bare = model_paths.rewrite_board_models(
        _BOARD, {}, transforms={(1, 1): {"rotate": (0, 0, 180), "scale": (2, 2, 2)}}
    )
    placed = _transforms(bare)
    assert placed[("C1", 1)] == {"rotate": (0.0, 0.0, 180.0), "scale": (2.0, 2.0, 2.0)}
    assert placed[("C1", 0)] == {} and placed[("R1", 0)]["offset"] == (0.0, 0.0, 0.0)

    added = model_paths.rewrite_board_models(
        _BOARD, {}, add={2: "j.step"}, transforms={(2, 0): {"offset": (1, 2, 3)}}
    )
    assert _transforms(added)[("J1", 0)] == {
        "offset": (1.0, 2.0, 3.0),
        "scale": (1.0, 1.0, 1.0),
        "rotate": (0.0, 0.0, 0.0),
    }
    with pytest.raises(ValueError, match="No such footprint model"):
        model_paths.rewrite_board_models(_BOARD, {}, transforms={(2, 0): {"offset": (1, 2, 3)}})


@pytest.mark.anyio
async def test_set_model_tool_sets_offset_rotation_and_scale_in_the_file(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.server import build_server
    from tests.conftest import call_tool_text

    _no_open_board(monkeypatch)
    board = sample_project / "demo.kicad_pcb"
    board.write_text(_REAL_ENTRY, encoding="utf-8")
    server = build_server("full")

    result = await call_tool_text(
        server, "pcb_set_footprint_model", {"reference": "U6", "offset_mm": [0, 0, 0]}
    )
    assert "model 0: offset (0, 0, 0) mm" in result
    text = board.read_text(encoding="utf-8")
    assert _transforms(text)[("U6", 0)]["offset"] == (0.0, 0.0, 0.0)
    assert _transforms(text)[("U6", 0)]["rotate"] == (0.0, 0.0, -90.0)
    assert model_paths.board_models(text)[0].path == "${KIPRJMOD}/libs/m.3dshapes/TO-252.wrl"

    both = await call_tool_text(
        server,
        "pcb_set_footprint_model",
        {"reference": "U6", "path": "x.step", "rotation_deg": [0, 0, 90], "scale": [1, 1, 1.5]},
    )
    assert "path set to x.step" in both and "rotation (0, 0, 90) deg" in both
    text = board.read_text(encoding="utf-8")
    assert _transforms(text)[("U6", 0)] == {
        "offset": (0.0, 0.0, 0.0),
        "scale": (1.0, 1.0, 1.5),
        "rotate": (0.0, 0.0, 90.0),
    }

    for args, complaint in (
        ({"reference": "U6", "offset_mm": [1, 2]}, "offset_mm needs three numbers"),
        ({"reference": "U6", "scale": [1, 0, 1]}, "scale of 0"),
        ({"reference": "U6", "scale": [1e-7, 1, 1]}, "too small to be stored"),
        ({"reference": "U6", "offset_mm": [float("nan"), 0, 0]}, "not a number"),
        ({"reference": "U6"}, "Give a path"),
        ({"reference": "U6", "index": 1, "offset_mm": [1, 1, 1]}, "give a path to add one"),
    ):
        before = board.read_text(encoding="utf-8")
        assert complaint in await call_tool_text(server, "pcb_set_footprint_model", args)
        assert board.read_text(encoding="utf-8") == before


@pytest.mark.anyio
async def test_set_model_tool_takes_the_model_from_the_library_footprint(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.server import build_server
    from kicad_mcp.tools import pcb_models
    from tests.conftest import call_tool_text

    _no_open_board(monkeypatch)
    board = sample_project / "demo.kicad_pcb"
    board.write_text(_REAL_ENTRY, encoding="utf-8")
    library = sample_project / "easy.pretty"
    library.mkdir()
    (library / "TO-252.kicad_mod").write_text(
        '(footprint "TO-252"\n\t(model "${KIPRJMOD}/lib.wrl"\n'
        "\t\t(offset (xyz 0 0 0))\n\t\t(scale (xyz 1 1 1))\n\t\t(rotate (xyz 0 0 -90))\n\t)\n)\n",
        encoding="utf-8",
    )
    (library / "Bare.kicad_mod").write_text('(footprint "Bare")\n', encoding="utf-8")
    monkeypatch.setattr(
        pcb_models, "_footprint_file", lambda lib, name: library / f"{name}.kicad_mod"
    )
    server = build_server("full")

    result = await call_tool_text(
        server, "pcb_set_footprint_model", {"reference": "U6", "from_library": True}
    )
    assert "model 0 from easy:TO-252" in result
    assert "path set to ${KIPRJMOD}/lib.wrl" in result and "offset (0, 0, 0) mm" in result
    text = board.read_text(encoding="utf-8")
    assert model_paths.board_models(text)[0].path == "${KIPRJMOD}/lib.wrl"
    assert _transforms(text)[("U6", 0)] == {
        "offset": (0.0, 0.0, 0.0),
        "scale": (1.0, 1.0, 1.0),
        "rotate": (0.0, 0.0, -90.0),
    }

    # A value given in the call wins over the library's.
    await call_tool_text(
        server,
        "pcb_set_footprint_model",
        {"reference": "U6", "from_library": True, "offset_mm": [0, 0, 1]},
    )
    assert _transforms(board.read_text(encoding="utf-8"))[("U6", 0)]["offset"] == (0.0, 0.0, 1.0)

    before = board.read_text(encoding="utf-8")
    missing = await call_tool_text(
        server, "pcb_set_footprint_model", {"reference": "U6", "from_library": True, "index": 1}
    )
    assert "has 1 model(s), none at index 1" in missing
    board.write_text(before.replace("easy:TO-252", "easy:Gone"), encoding="utf-8")
    gone = await call_tool_text(
        server, "pcb_set_footprint_model", {"reference": "U6", "from_library": True}
    )
    assert "easy:Gone was not found" in gone


@pytest.mark.anyio
async def test_set_model_tool_sets_the_placement_on_the_open_board(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from google.protobuf.any_pb2 import Any as AnyProto
    from kipy.board_types import FootprintInstance
    from kipy.proto.board import board_types_pb2

    from kicad_mcp.server import build_server
    from kicad_mcp.tools import pcb_models
    from tests.conftest import call_tool_text

    proto = board_types_pb2.FootprintInstance()
    proto.reference_field.text.text.text = "U6"
    model = board_types_pb2.Footprint3DModel(filename="a.wrl", opacity=1.0)
    model.offset.x_nm, model.offset.y_nm = 4.0, -2.2
    model.rotation.z_nm = -90.0
    model.scale.x_nm = model.scale.y_nm = model.scale.z_nm = 1.0
    packed = AnyProto()
    packed.Pack(model)
    proto.definition.items.append(packed)
    footprints = [FootprintInstance(proto)]
    sent: list[Any] = []

    class Board:
        document = _document(sample_project)

        def get_footprints(self) -> list[FootprintInstance]:
            return footprints

    board = Board()
    refused: list[str] = []
    board.client = SimpleNamespace(  # type: ignore[attr-defined]
        send=lambda c, r: _update_answerer(footprints, sent, tuple(refused))(c, r)
    )

    @contextmanager
    def transaction():  # noqa: ANN202
        yield board

    monkeypatch.setattr(pcb_models, "get_board", lambda: board)
    monkeypatch.setattr(pcb_models, "board_transaction", transaction)
    monkeypatch.setattr(
        "kicad_mcp.ipc.open_documents.open_documents", lambda kind, **_: [board.document]
    )
    server = build_server("full")

    result = await call_tool_text(
        server,
        "pcb_set_footprint_model",
        {"reference": "U6", "offset_mm": [0, 0, 0.5], "scale": [2, 2, 2]},
    )
    assert "U6 on demo.kicad_pcb (open in KiCad): model 0: offset (0, 0, 0.5) mm" in result
    got = board_types_pb2.Footprint3DModel()
    sent[0].proto.definition.items[0].Unpack(got)
    assert (got.offset.x_nm, got.offset.y_nm, got.offset.z_nm) == (0.0, 0.0, 0.5)
    assert (got.scale.x_nm, got.scale.z_nm) == (2.0, 2.0)
    assert (got.filename, got.rotation.z_nm) == ("a.wrl", -90.0)  # kept

    refused.append("U6")
    no = await call_tool_text(
        server, "pcb_set_footprint_model", {"reference": "U6", "offset_mm": [1, 1, 1]}
    )
    assert no.startswith("3D model not changed: KiCad refused the update")
    assert "ISC_NONEXISTENT" in no


def test_placement_inside_a_file_name_is_never_read_or_rewritten() -> None:
    board = """(kicad_pcb
\t(version 20250114)
\t(footprint "L:A"
\t\t(property "Reference" "A1" (at 0 0 0))
\t\t(model "a (offset (xyz 1 2 3)).step" (offset (xyz 4 5 6)) (rotate (xyz 0 0 0)))
\t)
\t(footprint "L:B"
\t\t(property "Reference" "B1" (at 0 0 0))
\t\t(model "b.step" (offset (xyz 9 9 9)))
\t)
)
"""
    assert _transforms(board)[("A1", 0)]["offset"] == (4.0, 5.0, 6.0)
    new_text = model_paths.rewrite_board_models(
        board, {(0, 0): "c (offset (xyz 0 0 0)).step"}, transforms={(0, 0): {"offset": (7, 8, 9)}}
    )
    models = model_paths.board_models(new_text)
    assert models[0].path == "c (offset (xyz 0 0 0)).step"
    assert _transforms(new_text)[("A1", 0)]["offset"] == (7.0, 8.0, 9.0)
    assert _transforms(new_text)[("B1", 0)]["offset"] == (9.0, 9.0, 9.0)
    library = '(footprint "A"\n\t(model "x (offset (xyz 1 1 1)).wrl" (offset (xyz 2 2 2)))\n)\n'
    assert model_paths.footprint_models(library) == [
        ("x (offset (xyz 1 1 1)).wrl", {"offset": (2.0, 2.0, 2.0)})
    ]


@pytest.mark.parametrize(
    ("entry", "complaint"),
    [
        ('(model "a.step" (offset (xyz 4 5 6)) (offset (xyz 3 3 3)))', "more than one \\(offset"),
        ('(model "a.step" (offset (xyz 4 five 6)))', "could not be read"),
    ],
)
def test_a_model_entry_that_cannot_be_read_safely_is_not_rewritten(
    entry: str, complaint: str
) -> None:
    board = _REAL_ENTRY.replace(
        _REAL_ENTRY[_REAL_ENTRY.index("(model") : _REAL_ENTRY.index("\t)\n)")], entry + "\n"
    )
    with pytest.raises(ValueError, match=complaint):
        model_paths.rewrite_board_models(board, {}, transforms={(0, 0): {"offset": (7, 8, 9)}})


def test_placement_lists_with_spaces_are_read_and_rewritten_in_place() -> None:
    board = _REAL_ENTRY.replace(
        "(offset\n\t\t\t\t(xyz 4 -2.2 0)\n\t\t\t)", "( offset ( xyz 4 5 6 ) )"
    )
    assert _transforms(board)[("U6", 0)]["offset"] == (4.0, 5.0, 6.0)
    new_text = model_paths.rewrite_board_models(
        board, {}, transforms={(0, 0): {"offset": (7, 8, 9)}}
    )
    assert _transforms(new_text)[("U6", 0)]["offset"] == (7.0, 8.0, 9.0)
    assert new_text.count("offset") == 1
