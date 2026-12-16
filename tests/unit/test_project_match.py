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
        ({"path": "OTHER"}, ["golfcart/wanted.kicad_pcb open", "but the server is set to"]),
        # The configured board file, but opened as another project.
        ({"name": "other"}, ["as project 'other'", "project 'wanted'"]),
        # No board file named.
        ({"board": ""}, ["did not say which board file"]),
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
    board = doc_args.get("board", "wanted.kicad_pcb")
    doc = _doc(path, name=doc_args.get("name", "wanted"), board=board)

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

    refused = "golfcart.kicad_sch open, but the server is set to"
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


def _kicad_lists(monkeypatch: pytest.MonkeyPatch, documents: list[object] | None) -> None:
    """KiCad lists ``documents`` as its open boards (None: it could not be asked)."""
    monkeypatch.setattr("kicad_mcp.ipc.open_documents.open_documents", lambda kind, **_: documents)


@pytest.mark.parametrize(
    ("project", "name", "board", "blocked"),
    [
        ("same", "wanted", "wanted.kicad_pcb", True),  # it is the configured board
        ("same", "other", "wanted.kicad_pcb", True),  # same file, other project name
        ("same", "", "wanted.kicad_pcb", True),  # no project name
        ("none", "", "", True),  # reports no project at all
        ("same", "wanted", "", True),  # no board file name
        ("unknown", "", "", True),  # KiCad could not be asked
        ("same", "wanted", "spare.kicad_pcb", False),  # another board in the folder
        ("elsewhere", "wanted", "wanted.kicad_pcb", False),  # another project folder
        ("closed", "", "", False),  # KiCad lists no board, or is not running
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
    if project == "unknown":
        _kicad_lists(monkeypatch, None)
    elif project == "closed":
        _kicad_lists(monkeypatch, [])
    else:
        path = {"same": f"{folder}/", "elsewhere": f"{tmp_path / 'elsewhere'}/", "none": ""}
        _kicad_lists(monkeypatch, [_doc(path[project], name=name, board=board)])

    refusal = pcb._guard_file_based_board_edit("test", False)

    assert (refusal is not None) is blocked


def test_file_edits_of_a_board_locked_by_another_kicad_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb

    _configure(monkeypatch, tmp_path)
    monkeypatch.setattr(
        pcb, "get_config", lambda: SimpleNamespace(pcb_file=tmp_path / "wanted.kicad_pcb")
    )
    _kicad_lists(monkeypatch, [])
    assert pcb._guard_file_based_board_edit("test", False) is None
    (tmp_path / "~wanted.kicad_pcb.lck").write_text("{}", encoding="utf-8")
    assert pcb._guard_file_based_board_edit("test", False) is not None


def _configure_files(
    monkeypatch: pytest.MonkeyPatch, project: Path, *, pcb: Path | None, sch: Path | None
) -> None:
    monkeypatch.setattr(
        "kicad_mcp.config.get_config",
        lambda: SimpleNamespace(
            project_dir=project.parent, project_file=project, pcb_file=pcb, sch_file=sch
        ),
    )


def test_a_board_is_matched_by_its_full_path_not_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: /P/archive/wanted.kicad_pcb configured, /P/wanted.kicad_pcb open."""
    from kicad_mcp.ipc.project_match import document_relation

    archive = tmp_path / "archive"
    archive.mkdir()
    (tmp_path / "link").symlink_to(archive)
    _configure_files(
        monkeypatch,
        tmp_path / "wanted.kicad_pro",
        pcb=archive / "wanted.kicad_pcb",
        sch=None,
    )

    def relation(folder: Path) -> str:
        doc = _doc(f"{folder}/", name="wanted", board="wanted.kicad_pcb")
        return document_relation(doc, editor="PCB editor")[0]

    assert relation(tmp_path) == "different"  # the root copy is another file
    assert relation(archive) == "same"
    assert relation(tmp_path / "link") == "same"  # the same folder through a symlink


def test_a_schematic_that_is_not_the_projects_root_cannot_be_matched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: /P/archive/wanted.kicad_sch configured with /P/wanted.kicad_pro; it may be
    a sheet of the open root, so neither document is taken for it."""
    from kicad_mcp.ipc.project_match import document_relation

    archive = tmp_path / "archive"
    archive.mkdir()
    _configure_files(
        monkeypatch,
        tmp_path / "wanted.kicad_pro",
        pcb=None,
        sch=archive / "wanted.kicad_sch",
    )
    for folder in (tmp_path, archive):
        doc = _doc(f"{folder}/", name="wanted")
        assert document_relation(doc, editor="schematic editor")[0] == "unknown"


class _FakeSocket:
    """A pynng Req0 stand-in: ``dial``, ``send`` and ``recv`` behave as ``mode`` says."""

    mode = "listing"
    documents: tuple[str, ...] = ()

    def __init__(self, **_kwargs: object) -> None:
        pass

    def dial(self, address: str, block: bool = False) -> None:
        import pynng

        assert block is True  # a background dial would never fail
        if self.mode == "refused":
            raise pynng.exceptions.ConnectionRefused("Connection refused", 6)

    def send(self, data: bytes) -> None:
        pass

    def recv(self) -> bytes:
        import pynng

        from kicad_mcp._master_proto.mp.common.commands.editor_commands_pb2 import (
            GetOpenDocumentsResponse,
        )
        from kicad_mcp._master_proto.mp.common.envelope_pb2 import ApiResponse, ApiStatusCode

        if self.mode == "timeout":
            raise pynng.exceptions.Timeout("Timed out", 5)
        reply = ApiResponse()
        if self.mode in ("busy", "unhandled"):
            reply.status.status = (
                ApiStatusCode.AS_BUSY if self.mode == "busy" else ApiStatusCode.AS_UNHANDLED
            )
            return reply.SerializeToString()
        if self.mode == "garbage":
            return b"\xff\xff\xff"
        reply.status.status = ApiStatusCode.AS_OK
        response = GetOpenDocumentsResponse()
        for name in self.documents:
            response.documents.add().board_filename = name
        reply.message.Pack(response)
        return reply.SerializeToString()

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    ("mode", "documents", "expected"),
    [
        ("refused", (), []),  # nothing listens: KiCad is not running
        ("listing", (), []),  # KiCad answers that no board is open
        ("listing", ("wanted.kicad_pcb",), ["wanted.kicad_pcb"]),
        ("timeout", (), None),  # connected, then no answer in time
        ("busy", (), None),
        ("unhandled", (), None),  # an error answer, e.g. an older KiCad
        ("garbage", (), None),  # an unreadable reply
    ],
)
def test_open_documents_only_says_none_when_kicad_says_so(
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    documents: tuple[str, ...],
    expected: list[str] | None,
) -> None:
    """Codex: a timeout or an error answer must not read as "no board open"."""
    import pynng

    from kicad_mcp.ipc.open_documents import open_documents

    monkeypatch.setattr(_FakeSocket, "mode", mode)
    monkeypatch.setattr(_FakeSocket, "documents", documents)
    monkeypatch.setattr(pynng, "Req0", _FakeSocket)

    found = open_documents("board")

    assert (None if found is None else [d.board_filename for d in found]) == expected


def test_open_documents_is_never_none_for_a_kicad_that_is_not_running() -> None:
    """Through the real pynng: the test guard refuses the dial, as a closed KiCad does."""
    from kicad_mcp.ipc.open_documents import open_documents

    assert open_documents("board") == []
    assert open_documents("schematic") == []
