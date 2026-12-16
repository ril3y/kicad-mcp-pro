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


@pytest.mark.anyio
@pytest.mark.parametrize("state", ["open", "no_answer", "locked", "closed"])
async def test_set_stackup_writes_nothing_while_the_board_may_be_open(
    sample_project: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Codex: pcb_set_stackup wrote the profile and board, then reverted the editor."""
    from kicad_mcp.server import build_server
    from kicad_mcp.tools import pcb, pcb_read_tools

    _listing(monkeypatch, state, sample_project)
    calls: list[str] = []
    monkeypatch.setattr(
        pcb_read_tools, "_write_stackup_state", lambda layers: calls.append("state") or "state"
    )
    monkeypatch.setattr(
        pcb_read_tools, "_reload_board_after_file_sync", lambda: calls.append("revert") or "ok"
    )
    before = (sample_project / "demo.kicad_pcb").read_text(encoding="utf-8")

    text = await call_tool_text(build_server("pcb"), "pcb_set_stackup", {"layers": _STACKUP})

    after = (sample_project / "demo.kicad_pcb").read_text(encoding="utf-8")
    if state == "closed":
        assert calls == ["state", "revert"] and after != before
    else:
        assert calls == [] and after == before
        assert "may be open in KiCad" in text
    assert pcb.BoardFileOpenError  # exported for callers that want to catch it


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
