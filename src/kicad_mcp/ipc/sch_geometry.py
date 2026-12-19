"""Where a placed symbol's pins are on the sheet, computed as eeschema does.

KiCad keeps a placed symbol's rotation and mirroring as a 2x2 matrix built by
``SCH_SYMBOL::SetOrientation``: start from the identity, rotate, then mirror
about X, then about Y; each step multiplies the old matrix by the step's. A pin's
place on the sheet is ``matrix * pin position + symbol position``
(``SCH_SYMBOL::GetPinPhysicalPosition``). Pin positions from the API are the
library's own, already in sheet orientation (Y down). All values are in nm.
"""

from __future__ import annotations

Matrix = tuple[int, int, int, int]  # x1, y1, x2, y2

_IDENTITY: Matrix = (1, 0, 0, 1)
_CCW: Matrix = (0, 1, -1, 0)
_CW: Matrix = (0, -1, 1, 0)
_MIRROR_X: Matrix = (1, 0, 0, -1)
_MIRROR_Y: Matrix = (-1, 0, 0, 1)


def _then(current: Matrix, step: Matrix) -> Matrix:
    """``SetOrientation``'s update: the old matrix modified by ``step``."""
    x1, y1, x2, y2 = current
    t1, ty1, t2, ty2 = step
    return (
        x1 * t1 + x2 * ty1,
        y1 * t1 + y2 * ty1,
        x1 * t2 + x2 * ty2,
        y1 * t2 + y2 * ty2,
    )


def symbol_matrix(degrees: int, mirror_x: bool, mirror_y: bool) -> Matrix:
    """The matrix for an orientation of 0, 90, 180 or 270 and the two mirrors."""
    steps = {0: [], 90: [_CCW], 180: [_CCW, _CCW], 270: [_CW]}.get(degrees % 360)
    if steps is None:
        raise ValueError(f"{degrees} is not a symbol orientation (0, 90, 180 or 270).")
    matrix = _IDENTITY
    for step in steps:
        matrix = _then(matrix, step)
    if mirror_x:
        matrix = _then(matrix, _MIRROR_X)
    if mirror_y:
        matrix = _then(matrix, _MIRROR_Y)
    return matrix


def pin_on_sheet(
    matrix: Matrix, symbol_at: tuple[int, int], pin_at: tuple[int, int]
) -> tuple[int, int]:
    """Where a pin at ``pin_at`` (library) lands on the sheet."""
    x1, y1, x2, y2 = matrix
    px, py = pin_at
    return (x1 * px + y1 * py + symbol_at[0], x2 * px + y2 * py + symbol_at[1])
