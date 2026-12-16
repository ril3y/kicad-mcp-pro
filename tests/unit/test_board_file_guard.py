"""Board-file writers must not write a board KiCad may have open (Codex review 4)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.conftest import call_tool_text


def _listing(monkeypatch: pytest.MonkeyPatch, state: str, project: Path) -> None:
    """What KiCad says about its open boards: the configured one, no answer, or none."""
    documents: list[Any] | None = {
        "open": [
            SimpleNamespace(
                project=SimpleNamespace(path=f"{project}/", name="demo"),
                board_filename="demo.kicad_pcb",
            )
        ],
        "no_answer": None,
        "closed": [],
        "locked": [],
    }[state]
    monkeypatch.setattr("kicad_mcp.ipc.open_documents.open_documents", lambda kind, **_: documents)
    if state == "locked":
        (project / "~demo.kicad_pcb.lck").write_text("{}", encoding="utf-8")


_STACKUP = [
    {"name": "F_Cu", "type": "signal", "thickness_mm": 0.035, "material": "Copper"},
    {"name": "core", "type": "core", "thickness_mm": 1.5, "material": "FR4", "epsilon_r": 4.5},
    {"name": "B_Cu", "type": "signal", "thickness_mm": 0.035, "material": "Copper"},
]


def _stackup_spies(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record profile writes and any reload or revert of the board in KiCad."""
    from kicad_mcp.tools import pcb, pcb_read_tools

    calls: list[str] = []
    monkeypatch.setattr(
        pcb_read_tools, "_write_stackup_state", lambda layers: calls.append("state") or "state"
    )
    monkeypatch.setattr(pcb, "_reload_board_after_file_sync", lambda: calls.append("revert"))
    monkeypatch.setattr(pcb, "get_board", lambda: calls.append("get_board"))
    return calls


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["open", "no_answer", "locked", "closed"])
async def test_set_stackup_writes_nothing_while_the_board_may_be_open(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Codex: pcb_set_stackup wrote the profile and board, then reverted the editor."""
    from kicad_mcp.server import build_server

    _listing(monkeypatch, state, sample_project)
    calls = _stackup_spies(monkeypatch)
    before = (sample_project / "demo.kicad_pcb").read_text(encoding="utf-8")

    text = await call_tool_text(build_server("pcb"), "pcb_set_stackup", {"layers": _STACKUP})

    after = (sample_project / "demo.kicad_pcb").read_text(encoding="utf-8")
    if state == "closed":
        # Board, then profile; never a reload: KiCad did not have the board open.
        assert calls == ["state"] and after != before
    else:
        assert calls == [] and after == before
        assert "may be open in KiCad" in text


@pytest.mark.anyio
async def test_set_stackup_keeps_the_profile_when_the_second_check_refuses(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: closed at the first check, unknown at the writer's: the profile was saved
    for a stackup the board never got."""
    from kicad_mcp.server import build_server
    from kicad_mcp.tools import pcb

    answers = iter([False, True])
    monkeypatch.setattr(pcb, "_board_file_may_be_open", lambda: next(answers))
    calls = _stackup_spies(monkeypatch)
    before = (sample_project / "demo.kicad_pcb").read_text(encoding="utf-8")

    text = await call_tool_text(build_server("pcb"), "pcb_set_stackup", {"layers": _STACKUP})

    assert calls == []
    assert (sample_project / "demo.kicad_pcb").read_text(encoding="utf-8") == before
    assert "may be open in KiCad" in text


def test_the_lock_of_an_inferred_board_path_is_honoured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: with only a project configured, the lock of <name>.kicad_pcb was skipped
    and the board was created before the check."""
    from kicad_mcp.tools import pcb

    monkeypatch.setattr(
        pcb,
        "get_config",
        lambda: SimpleNamespace(pcb_file=None, project_file=tmp_path / "example.kicad_pro"),
    )
    monkeypatch.setattr("kicad_mcp.ipc.open_documents.open_documents", lambda kind, **_: [])
    (tmp_path / "~example.kicad_pcb.lck").write_text("{}", encoding="utf-8")

    with pytest.raises(pcb.BoardFileOpenError):
        pcb._transactional_board_write(lambda text: text)
    assert not (tmp_path / "example.kicad_pcb").exists()


def test_creating_the_default_board_never_truncates_one_that_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from kicad_mcp.tools import pcb

    board = tmp_path / "example.kicad_pcb"
    monkeypatch.setattr(
        pcb, "get_config", lambda: SimpleNamespace(pcb_file=board, project_file=None)
    )
    assert pcb._get_pcb_file_for_sync() == board and "kicad_pcb" in board.read_text()
    board.write_text("(kicad_pcb (version 1) (mine))", encoding="utf-8")
    pcb._get_pcb_file_for_sync()
    assert board.read_text(encoding="utf-8") == "(kicad_pcb (version 1) (mine))"


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["open", "no_answer", "locked"])
async def test_tools_without_their_own_check_are_stopped_at_the_writer(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Codex: pcb_add_barcode and others wrote the board with no check at all."""
    from kicad_mcp.server import build_server

    _listing(monkeypatch, state, sample_project)
    before = (sample_project / "demo.kicad_pcb").read_text(encoding="utf-8")

    text = await call_tool_text(
        build_server("full"), "pcb_add_barcode", {"content": "SN1", "x_mm": 1, "y_mm": 1}
    )

    assert (sample_project / "demo.kicad_pcb").read_text(encoding="utf-8") == before
    assert "may be open in KiCad" in text


def test_the_writer_lets_a_caller_with_the_users_consent_through(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """allow_open_board=True callers reload the board in KiCad themselves afterwards."""
    from kicad_mcp.tools import pcb

    _listing(monkeypatch, "open", sample_project)
    with pytest.raises(pcb.BoardFileOpenError):
        pcb._transactional_board_write(lambda text: text)
    pcb._transactional_board_write(lambda text: text, allow_open_board=True)


@pytest.mark.parametrize("configured", [True, False])
def test_each_listing_asks_the_kicad_its_own_client_talks_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: bool
) -> None:
    """Codex: with KICAD_API_SOCKET and a configured socket both set, the board listing
    asked another KiCad than the board client."""
    from kipy import KiCad

    from kicad_mcp.config import reset_config
    from kicad_mcp.ipc import open_documents
    from kicad_mcp.ipc._master_client import default_socket_path
    from kicad_mcp.kicad.session import KiCadSession

    monkeypatch.setenv("KICAD_API_SOCKET", "ipc:///mock/env.sock")
    if configured:
        monkeypatch.setenv("KICAD_MCP_KICAD_SOCKET_PATH", str(tmp_path / "configured.sock"))
    else:
        monkeypatch.delenv("KICAD_MCP_KICAD_SOCKET_PATH", raising=False)
    reset_config()
    try:
        board_client = KiCad(**KiCadSession(client_factory=KiCad).build_kwargs())
        assert open_documents._socket_for("board") == board_client._client._socket_path
        assert open_documents._socket_for("schematic") == default_socket_path()
    finally:
        monkeypatch.delenv("KICAD_MCP_KICAD_SOCKET_PATH", raising=False)
        reset_config()


@pytest.mark.anyio
async def test_a_failed_profile_save_never_leaves_the_old_profile_in_charge(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: with the save failing, impedance kept using the old 0.8 mm core."""
    from kicad_mcp.server import build_server
    from kicad_mcp.tools import pcb, pcb_read_tools

    _listing(monkeypatch, "closed", sample_project)
    server = build_server("pcb")
    old = [dict(layer) for layer in _STACKUP]
    old[1]["thickness_mm"] = 0.8
    await call_tool_text(server, "pcb_set_stackup", {"layers": old})
    profile = pcb._stackup_state_path()
    assert '"thickness_mm": 0.8' in profile.read_text(encoding="utf-8")

    def failing_save(layers: object) -> Path:
        raise PermissionError("read-only folder")

    monkeypatch.setattr(pcb_read_tools, "_write_stackup_state", failing_save)
    text = await call_tool_text(server, "pcb_set_stackup", {"layers": _STACKUP})

    assert "not saved (read-only folder); the old profile was removed" in text
    assert not profile.exists()
    impedance = await call_tool_text(
        server, "pcb_get_impedance_for_trace", {"width_mm": 0.2, "layer_name": "F_Cu"}
    )
    assert "0.8000" not in impedance
    assert "1.5000" in impedance
