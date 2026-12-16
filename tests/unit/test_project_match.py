"""Live edits are refused when KiCad has a different project open than the configured one."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_mcp.ipc import runtime_gate, sch_gate
from kicad_mcp.ipc.project_match import other_project_open


def _configure(monkeypatch: pytest.MonkeyPatch, project_dir: Path | None) -> None:
    monkeypatch.setattr(
        "kicad_mcp.config.get_config", lambda: SimpleNamespace(project_dir=project_dir)
    )


def test_same_project_is_allowed_even_through_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "board"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    _configure(monkeypatch, real)
    assert other_project_open(f"{tmp_path / 'link'}/", editor="PCB editor") is None


def test_nothing_to_compare_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch, tmp_path)
    assert other_project_open("", editor="PCB editor") is None  # KiCad reported no project
    assert other_project_open(object(), editor="PCB editor") is None  # a test double
    _configure(monkeypatch, None)
    assert other_project_open(str(tmp_path), editor="PCB editor") is None  # none configured


def test_another_project_is_refused_with_both_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured, other = tmp_path / "configured", tmp_path / "golfcart"
    configured.mkdir()
    other.mkdir()
    _configure(monkeypatch, configured)
    refusal = other_project_open(f"{other}/", editor="schematic editor")
    assert refusal is not None
    assert str(other) in refusal and str(configured) in refusal
    assert "kicad_set_project()" in refusal


def test_schematic_routes_refuse_another_open_project(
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

    sent: list[object] = []

    class Client:
        def send(self, command: object, response_cls: type) -> object:
            sent.append(command)
            raise RuntimeError("unreachable")

    refused = "but the server is set to the project in"
    with pytest.raises(sch_gate.SchematicIPCRequiredError, match=refused):
        runtime_gate._target_document(Client(), [doc])
    with pytest.raises(sch_gate.SchematicIPCRequiredError, match=refused):
        sch_gate._root_document(Client(), [doc])
    assert sent == []


def test_get_board_refuses_a_board_from_another_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp import connection

    configured = tmp_path / "configured"
    configured.mkdir()
    _configure(monkeypatch, configured)
    board = SimpleNamespace(
        document=SimpleNamespace(project=SimpleNamespace(path=f"{tmp_path / 'golfcart'}/"))
    )
    monkeypatch.setattr(connection, "_open_board", lambda: board)
    with pytest.raises(connection.KiCadConnectionError, match="golfcart"):
        connection.get_board()

    board.document.project.path = f"{configured}/"
    assert connection.get_board() is board
