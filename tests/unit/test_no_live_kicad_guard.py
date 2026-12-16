"""The test-suite guard keeps every KiCad client away from a running KiCad."""

from __future__ import annotations

import pynng
import pytest


def test_dial_to_the_default_kicad_socket_is_refused() -> None:
    with pynng.Req0() as sock, pytest.raises(pynng.exceptions.ConnectionRefused):
        sock.dial("ipc:///tmp/kicad/api.sock")


def test_schematic_master_client_cannot_reach_a_running_kicad() -> None:
    from kicad_mcp._master_proto.mp.common.commands.base_commands_pb2 import (
        GetVersion,
        GetVersionResponse,
    )
    from kicad_mcp.ipc._master_client import MasterKiCadClient

    with pytest.raises(Exception, match="may not connect to a running KiCad"):
        MasterKiCadClient(socket_path="ipc:///tmp/kicad/api.sock").send(
            GetVersion(), GetVersionResponse
        )


def test_board_client_cannot_reach_a_running_kicad() -> None:
    from kicad_mcp.connection import KiCadConnectionError, get_board

    with pytest.raises(KiCadConnectionError):
        get_board()
