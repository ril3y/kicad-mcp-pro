"""Copper layers are told apart by name, and Edge_Cuts is not one of them."""

from __future__ import annotations

import pytest
from kipy.proto.board.board_types_pb2 import BoardLayer

from kicad_mcp.utils.layers import is_copper_layer


@pytest.mark.parametrize(
    ("layer", "copper"),
    [
        (BoardLayer.BL_F_Cu, True),
        (BoardLayer.BL_In1_Cu, True),
        (BoardLayer.BL_In30_Cu, True),
        (BoardLayer.BL_B_Cu, True),
        (BoardLayer.BL_Edge_Cuts, False),
        (BoardLayer.BL_F_SilkS, False),
        (BoardLayer.BL_B_Mask, False),
        (9999, False),
    ],
)
def test_is_copper_layer(layer: int, copper: bool) -> None:
    assert is_copper_layer(layer) is copper
