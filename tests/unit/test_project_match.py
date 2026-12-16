"""Live edits are refused unless KiCad has the configured project's document open."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_mcp.ipc import runtime_gate, sch_gate
from kicad_mcp.ipc.project_match import other_project_open


def _configure(monkeypatch: pytest.MonkeyPatch, folder: Path | None, stem: str = "wanted") -> None:
    monkeypatch.setattr(
        "kicad_mcp.config.get_config",
        lambda: SimpleNamespace(
            project_dir=folder,
            project_file=None if folder is None else folder / f"{stem}.kicad_pro",
            pcb_file=None if folder is None else folder / f"{stem}.kicad_pcb",
        ),
    )


def _doc(path: object, name: str = "wanted", board: str = "") -> SimpleNamespace:
    return SimpleNamespace(project=SimpleNamespace(path=path, name=name), board_filename=board)


def test_the_configured_project_is_allowed_even_through_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "board"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    _configure(monkeypatch, real)
    doc = _doc(f"{tmp_path / 'link'}/", board="wanted.kicad_pcb")
    assert other_project_open(doc, editor="PCB editor") is None


def test_without_a_configured_project_anything_is_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(monkeypatch, None)
    assert other_project_open(_doc(str(tmp_path), name="x"), editor="PCB editor") is None
    assert other_project_open(_doc(""), editor="PCB editor") is None


def test_a_test_double_without_a_path_string_is_left_to_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(monkeypatch, tmp_path)
    assert other_project_open(_doc(object()), editor="PCB editor") is None
    assert other_project_open(None, editor="PCB editor") is None


@pytest.mark.parametrize(
    ("doc_args", "names"),
    [
        # KiCad did not say which project it is: it cannot be told apart from another.
        ({"path": ""}, ["did not say which project"]),
        # Another folder.
        ({"path": "OTHER"}, ["golfcart", "server is set to the project in"]),
        # Same folder, another project in it.
        ({"name": "other"}, ["project 'other' open", "project 'wanted'"]),
        # Same folder and project name, but another board file (Codex's case).
        ({"board": "other.kicad_pcb"}, ["other.kicad_pcb open", "wanted.kicad_pcb"]),
    ],
)
def test_another_document_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, doc_args: dict[str, str], names: list[str]
) -> None:
    configured = tmp_path / "configured"
    configured.mkdir()
    (tmp_path / "golfcart").mkdir()
    _configure(monkeypatch, configured)
    path = doc_args.get("path", f"{configured}/")
    if path == "OTHER":
        path = f"{tmp_path / 'golfcart'}/"
    doc = _doc(path, name=doc_args.get("name", "wanted"), board=doc_args.get("board", ""))

    refusal = other_project_open(doc, editor="PCB editor")

    assert refusal is not None and "Nothing was changed" in refusal
    for name in names:
        assert name in refusal


def test_schematic_routes_refuse_another_project_as_a_target_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp._master_proto.mp.common.types.base_types_pb2 import (
        DocumentSpecifier,
        DocumentType,
    )

    configured = tmp_path / "configured"
    configured.mkdir()
    _configure(monkeypatch, configured)
    doc = DocumentSpecifier()
    doc.type = DocumentType.DOCTYPE_SCHEMATIC
    doc.project.path = f"{tmp_path / 'golfcart'}/"
    doc.project.name = "golfcart"
    sent: list[object] = []

    class Client:
        def send(self, command: object, response_cls: type) -> object:
            sent.append(command)
            raise RuntimeError("unreachable")

    refused = "but the server is set to the project in"
    # A target error, so tools stop instead of editing the file.
    with pytest.raises(sch_gate.SchematicTargetError, match=refused):
        runtime_gate._target_document(Client(), [doc])
    with pytest.raises(sch_gate.SchematicTargetError, match=refused):
        sch_gate._root_document(Client(), [doc])
    assert sent == []


def test_get_board_refuses_another_board_in_the_same_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp import connection

    _configure(monkeypatch, tmp_path)
    board = SimpleNamespace(document=_doc(f"{tmp_path}/", board="other.kicad_pcb"))
    monkeypatch.setattr(connection, "_open_board", lambda: board)
    with pytest.raises(connection.KiCadConnectionError, match="other.kicad_pcb open"):
        connection.get_board()

    board.document.board_filename = "wanted.kicad_pcb"
    assert connection.get_board() is board
