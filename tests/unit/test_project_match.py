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


def test_a_document_that_does_not_name_its_project_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: a missing or non-string identity is no evidence that it is the right one."""
    _configure(monkeypatch, tmp_path)
    for document in (None, _doc(object()), _doc(""), _doc("   ")):
        reason = other_project_open(document, editor="PCB editor")
        assert reason and "did not say which project" in reason


def test_an_empty_or_other_project_name_in_the_folder_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(monkeypatch, tmp_path)
    for name in ("", "other"):
        doc = _doc(f"{tmp_path}/", name=name, board="wanted.kicad_pcb")
        assert other_project_open(doc, editor="PCB editor")


def test_a_board_document_that_does_not_name_its_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure(monkeypatch, tmp_path)
    reason = other_project_open(_doc(f"{tmp_path}/", board=""), editor="PCB editor")
    assert reason and "did not say which board file" in reason


def _configure_schematic(
    monkeypatch: pytest.MonkeyPatch, folder: Path, sch: str, project: str | None
) -> None:
    monkeypatch.setattr(
        "kicad_mcp.config.get_config",
        lambda: SimpleNamespace(
            project_dir=folder,
            project_file=None if project is None else folder / f"{project}.kicad_pro",
            sch_file=folder / f"{sch}.kicad_sch",
            pcb_file=None,
        ),
    )


def test_a_standalone_schematic_must_match_by_its_own_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: with no .kicad_pro, another schematic in the same folder was let through."""
    _configure_schematic(monkeypatch, tmp_path, "wanted", project=None)
    assert other_project_open(_doc(f"{tmp_path}/", name="other"), editor="schematic editor")
    assert (
        other_project_open(_doc(f"{tmp_path}/", name="wanted"), editor="schematic editor") is None
    )


def test_a_schematic_from_another_project_than_the_configured_one_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: schematic B configured next to project A cannot be matched to either."""
    _configure_schematic(monkeypatch, tmp_path, "b", project="a")
    for name in ("a", "b"):
        reason = other_project_open(_doc(f"{tmp_path}/", name=name), editor="schematic editor")
        assert reason and "cannot be matched" in reason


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


def _open_board_reporting(monkeypatch: pytest.MonkeyPatch, document: object) -> None:
    """KiCad's PCB editor has a board open that reports ``document``."""
    monkeypatch.setattr(
        "kicad_mcp.connection._open_board", lambda: SimpleNamespace(document=document)
    )


@pytest.mark.parametrize(
    ("project", "name", "board", "blocked"),
    [
        ("same", "wanted", "wanted.kicad_pcb", True),  # it is the configured board
        ("same", "other", "wanted.kicad_pcb", True),  # same file, other project name
        ("same", "", "wanted.kicad_pcb", True),  # no project name
        ("none", "", "", True),  # reports no project at all
        ("same", "wanted", "", True),  # no board file name
        ("same", "wanted", "spare.kicad_pcb", False),  # another board in the folder
        ("elsewhere", "wanted", "wanted.kicad_pcb", False),  # another project folder
    ],
)
def test_file_edits_of_the_board_need_proof_that_kicad_does_not_have_it_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    project: str,
    name: str,
    board: str,
    blocked: bool,
) -> None:
    """Codex: a refusal to edit live is no proof the configured board is closed."""
    from kicad_mcp.tools import pcb

    folder = tmp_path / "wanted"
    folder.mkdir()
    (tmp_path / "elsewhere").mkdir()
    _configure(monkeypatch, folder)
    monkeypatch.setattr(
        pcb, "get_config", lambda: SimpleNamespace(pcb_file=folder / "wanted.kicad_pcb")
    )
    path = {"same": f"{folder}/", "elsewhere": f"{tmp_path / 'elsewhere'}/", "none": ""}[project]
    _open_board_reporting(monkeypatch, _doc(path, name=name, board=board))

    refusal = pcb._guard_file_based_board_edit("test", False)

    assert (refusal is not None) is blocked


def test_file_edits_of_a_board_locked_by_another_kicad_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.connection import KiCadConnectionError
    from kicad_mcp.tools import pcb

    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(
        pcb, "get_config", lambda: SimpleNamespace(pcb_file=tmp_path / "wanted.kicad_pcb")
    )

    def closed() -> object:
        raise KiCadConnectionError("Failed to connect to KiCad")

    monkeypatch.setattr("kicad_mcp.connection._open_board", closed)
    assert pcb._guard_file_based_board_edit("test", False) is None
    (tmp_path / "~wanted.kicad_pcb.lck").write_text("{}", encoding="utf-8")
    assert pcb._guard_file_based_board_edit("test", False) is not None


def test_a_busy_kicad_is_not_taken_for_a_closed_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.connection import KiCadConnectionError, open_board_relation

    _configure(monkeypatch, tmp_path)

    def busy() -> object:
        raise KiCadConnectionError("KiCad is busy and cannot answer right now")

    monkeypatch.setattr("kicad_mcp.connection._open_board", busy)
    assert open_board_relation() == "unknown"


@pytest.mark.parametrize(
    ("error", "closed"),
    [
        ("not_running", True),
        ("dial_failed", True),
        ("no_pcb", True),
        ("timeout", False),
        ("busy", False),
        ("other", False),
    ],
)
def test_only_proof_of_no_open_board_counts_as_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: str, closed: bool
) -> None:
    from kicad_mcp import connection
    from kicad_mcp.errors import KiCadConnectionTimeoutError, KiCadNotRunningError

    def raised() -> BaseException:
        if error == "not_running":
            cause = KiCadNotRunningError("Could not connect to KiCad IPC API. Make sure ...")
            return connection._connection_error(cause)
        if error == "timeout":
            return KiCadConnectionTimeoutError("Could not connect before the configured timeout.")
        return connection.KiCadConnectionError(
            {
                "dial_failed": "Failed to connect to KiCad: no such socket",
                "no_pcb": "KiCad IPC is reachable, but no PCB is open in the active KiCad session.",
                "busy": "KiCad is busy and cannot answer right now",
                "other": "KiCad returned error: AS_UNHANDLED",
            }[error]
        )

    def open_board() -> object:
        raise raised()

    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(connection, "_open_board", open_board)
    assert (connection.open_board_relation() == "closed") is closed
