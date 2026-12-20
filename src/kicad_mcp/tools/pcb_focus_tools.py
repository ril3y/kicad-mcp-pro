"""pcb_render_focus: a close picture of parts, a net or an area of the board.

The picture is drawn from the board as KiCad has it in memory. The board's file text
is fetched from KiCad (nothing is saved; see ``board_snapshot``), written to a private
folder with the saved project settings, and plotted with ``kicad-cli``. Without an
open board, only an explicit area of the saved file can be drawn, because the parts
and nets are located through KiCad.
"""

from __future__ import annotations

import math
import re
import shutil
import tempfile
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

import structlog
from kipy.proto.common.types import KiCadObjectType
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.types import Image

from ..connection import KiCadConnectionError, get_board, open_board_relation
from ..errors import KiCadMcpError
from ..utils.units import nm_to_mm
from . import datasheet as _datasheet
from . import export_support
from .board_snapshot import snapshot
from .metadata import requires_dependency

Box = tuple[float, float, float, float]  # x1, y1, x2, y2 in board millimetres
Point = tuple[float, float]
# centre x, centre y, radius, start angle, sweep (radians), width
Arc = tuple[float, float, float, float, float, float]

_MM_PER_POINT = 25.4 / 72
MAX_PIXELS = 2000
_AUTO_PIXELS = 1600
_MIN_PIXELS = 8
_ARC_ERROR_PIXELS = 0.25
_BACKGROUNDS = {"dark": "#001023", "light": "#FFFFFF"}
_HIGHLIGHT = (255, 64, 255)
_MAX_AREA_MM = 2000.0
_DEFAULT_LAYERS = "F.Cu,F.SilkS,F.Mask,Edge.Cuts"
_ATTEMPTS = 2
_logger = structlog.get_logger(__name__)


def _mm(value: Any) -> float:  # noqa: ANN401 - kipy nm integer
    return float(nm_to_mm(int(value)))


def _box(box: Any) -> Box:  # noqa: ANN401 - kipy Box2
    x, y = _mm(box.pos.x), _mm(box.pos.y)
    return (x, y, x + _mm(box.size.x), y + _mm(box.size.y))


def _union(boxes: Iterable[Box]) -> Box | None:
    boxes = list(boxes)
    if not boxes:
        return None
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def parse_area(text: str) -> Box:
    """``"x1,y1,x2,y2"`` in millimetres, as a normalised box."""
    try:
        x1, y1, x2, y2 = (float(part) for part in text.split(","))
    except ValueError as exc:
        raise ValueError("area must be 'x1,y1,x2,y2' in board millimetres.") from exc
    values = (x1, y1, x2, y2)
    if not all(math.isfinite(v) and abs(v) <= 100_000 for v in values):
        raise ValueError("area values must be finite millimetres within +/-100000.")
    box = (min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2))
    if box[2] - box[0] <= 0 or box[3] - box[1] <= 0:
        raise ValueError("area must have a width and a height.")
    return box


def _measure(board: Any, items: Sequence[Any]) -> list[Box | None]:  # noqa: ANN401
    """Bounding box of each item, None where KiCad gives none even when asked alone."""
    if not items:
        return []
    try:
        answer = list(board.get_item_bounding_box(list(items)))
    except Exception:  # noqa: BLE001 - ask item by item instead
        answer = []
    if len(answer) != len(items):
        answer = [None] * len(items)
    boxes: list[Box | None] = []
    for item, box in zip(items, answer, strict=True):
        if box is None:
            try:
                box = board.get_item_bounding_box(item)
            except Exception:  # noqa: BLE001
                box = None
        boxes.append(None if box is None else _box(box))
    return boxes


def _reference(footprint: Any) -> str:  # noqa: ANN401
    return str(footprint.reference_field.text.value)


_NET_TYPES = [
    KiCadObjectType.KOT_PCB_TRACE,
    KiCadObjectType.KOT_PCB_ARC,
    KiCadObjectType.KOT_PCB_VIA,
    KiCadObjectType.KOT_PCB_PAD,
]


def _net_items(board: Any, name: str) -> list[Any]:  # noqa: ANN401
    nets = [net for net in board.get_nets() if net.name == name]
    if not nets:
        raise ValueError(f"No net named {name!r} on the board.")
    return list(board.get_items_by_net(nets, types=_NET_TYPES))


def _kind(item: Any) -> str:  # noqa: ANN401
    return type(item).__name__


def _arc(item: Any) -> Arc | None:  # noqa: ANN401 - kipy ArcTrack
    """The circle and sweep of an arc track, None when its points lie on a line."""
    sx, sy = _mm(item.start.x), _mm(item.start.y)
    mx, my = _mm(item.mid.x), _mm(item.mid.y)
    ex, ey = _mm(item.end.x), _mm(item.end.y)
    d = 2 * (sx * (my - ey) + mx * (ey - sy) + ex * (sy - my))
    if abs(d) < 1e-12:
        return None
    s2, m2, e2 = sx**2 + sy**2, mx**2 + my**2, ex**2 + ey**2
    ux = (s2 * (my - ey) + m2 * (ey - sy) + e2 * (sy - my)) / d
    uy = (s2 * (ex - mx) + m2 * (sx - ex) + e2 * (mx - sx)) / d
    a0 = math.atan2(sy - uy, sx - ux)
    a1 = math.atan2(my - uy, mx - ux)
    a2 = math.atan2(ey - uy, ex - ux)
    turn = 2 * math.pi
    sweep = (a2 - a0) % turn
    if (a1 - a0) % turn > sweep:  # the mid point lies the other way round
        sweep -= turn
    return (ux, uy, math.hypot(sx - ux, sy - uy), a0, sweep, _mm(item.width))


def arc_points(arc: Arc, max_error_mm: float) -> list[Point]:
    """Points along ``arc`` whose chords stay within ``max_error_mm`` of the circle."""
    cx, cy, radius, a0, sweep, _width = arc
    if radius <= max_error_mm:
        steps = 1
    else:
        step = 2 * math.acos(1 - max_error_mm / radius)
        steps = max(2, min(20_000, math.ceil(abs(sweep) / step)))
    return [
        (
            cx + radius * math.cos(a0 + sweep * i / steps),
            cy + radius * math.sin(a0 + sweep * i / steps),
        )
        for i in range(steps + 1)
    ]


class _Overlay:
    """Highlight shapes in board millimetres: lines, arcs, circles and pad boxes."""

    def __init__(self, board: Any, items: Sequence[Any]) -> None:  # noqa: ANN401
        self.lines: list[tuple[Point, Point, float]] = []
        self.arcs: list[Arc] = []
        self.circles: list[tuple[float, float, float]] = []
        pads = []
        for item in items:
            kind = _kind(item)
            if kind == "Track":
                start = (_mm(item.start.x), _mm(item.start.y))
                end = (_mm(item.end.x), _mm(item.end.y))
                self.lines.append((start, end, _mm(item.width)))
            elif kind == "ArcTrack":
                arc = _arc(item)
                if arc is None:
                    start = (_mm(item.start.x), _mm(item.start.y))
                    end = (_mm(item.end.x), _mm(item.end.y))
                    self.lines.append((start, end, _mm(item.width)))
                else:
                    self.arcs.append(arc)
            elif kind == "Via":
                stack = item.padstack.proto
                size = _mm(stack.copper_layers[0].size.x_nm) if stack.copper_layers else 0.0
                self.circles.append((_mm(item.position.x), _mm(item.position.y), size / 2))
            else:
                pads.append(item)
        measured = _measure(board, pads)
        self.boxes = [box for box in measured if box is not None]
        self.unmeasured = len(measured) - len(self.boxes)

    def key(self) -> tuple[Any, ...]:
        return (self.lines, self.arcs, self.circles, self.boxes, self.unmeasured)

    def __bool__(self) -> bool:
        return bool(self.lines or self.arcs or self.circles or self.boxes)


def _plot(pcb_file: Path, layers: str, background: str, folder: Path) -> Path:
    pdf_path = folder / "focus.pdf"
    # Scale 1, not mirrored, no drill origin: the page then shows the board at its own
    # coordinates (board millimetres from the page's top left corner).
    code, stdout, stderr = export_support._run_cli_variants(
        [
            ["pcb", "export", "pdf", "--mode-single", "--scale", "1", "--layers", layers,
             "--bg-color", _BACKGROUNDS[background], "--output", str(pdf_path),
             str(pcb_file)],
        ]
    )  # fmt: skip
    if code != 0 or not pdf_path.is_file():
        raise ValueError(f"Board PDF export failed: {stderr or stdout or 'unknown error'}")
    return pdf_path


def _rasterise(  # noqa: C901
    pdf: Path, area: Box, pixels_per_mm: float, overlay: _Overlay | None
) -> tuple[bytes, float, Box]:
    """PNG of ``area`` of the plotted page, with the overlay drawn on top.

    Returns the picture, its scale and the area drawn (``area`` cut to the sheet).
    """
    import io

    from PIL import Image as PILImage
    from PIL import ImageDraw

    document = _datasheet._open(pdf)
    try:
        page = document[0]
        try:
            width_pt, height_pt = page.get_size()
            page_w, page_h = width_pt * _MM_PER_POINT, height_pt * _MM_PER_POINT
            x1, y1 = max(0.0, area[0]), max(0.0, area[1])
            x2, y2 = min(page_w, area[2]), min(page_h, area[3])
            if not (x1 < x2 and y1 < y2):
                raise ValueError(
                    f"The area lies outside the {page_w:.0f} x {page_h:.0f} mm drawing sheet."
                )
            longest = max(x2 - x1, y2 - y1)
            if pixels_per_mm <= 0:
                pixels_per_mm = _AUTO_PIXELS / longest
            pixels_per_mm = min(pixels_per_mm, MAX_PIXELS / longest)
            if min(x2 - x1, y2 - y1) * pixels_per_mm < _MIN_PIXELS:
                raise ValueError(
                    f"The picture would be under {_MIN_PIXELS} pixels on a side; give a "
                    "larger area or a larger pixels_per_mm."
                )
            scale = pixels_per_mm * _MM_PER_POINT  # pixels per PDF point
            crop = (
                x1 / _MM_PER_POINT,
                height_pt - y2 / _MM_PER_POINT,
                width_pt - x2 / _MM_PER_POINT,
                y1 / _MM_PER_POINT,
            )
            image = page.render(scale=scale, crop=crop).to_pil().convert("RGB")
        finally:
            page.close()
    finally:
        document.close()

    if overlay:
        layer = PILImage.new("RGBA", image.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(layer)
        colour = (*_HIGHLIGHT, 150)

        def px(point: Point) -> Point:
            return ((point[0] - x1) * pixels_per_mm, (point[1] - y1) * pixels_per_mm)

        def stroke(width_mm: float) -> int:
            return max(2, round(width_mm * pixels_per_mm))

        for start, end, width in overlay.lines:
            draw.line([px(start), px(end)], fill=colour, width=stroke(width))
        tolerance = _ARC_ERROR_PIXELS / pixels_per_mm
        for arc in overlay.arcs:
            points = [px(p) for p in arc_points(arc, tolerance)]
            draw.line(points, fill=colour, width=stroke(arc[5]), joint="curve")
        for cx, cy, r in overlay.circles:
            (ax, ay), rr = px((cx, cy)), max(2.0, r * pixels_per_mm)
            draw.ellipse((ax - rr, ay - rr, ax + rr, ay + rr), fill=colour)
        for bx1, by1, bx2, by2 in overlay.boxes:
            draw.rectangle((*px((bx1, by1)), *px((bx2, by2))), outline=(*_HIGHLIGHT, 230), width=3)
        image = PILImage.alpha_composite(image.convert("RGBA"), layer).convert("RGB")

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue(), pixels_per_mm, (x1, y1, x2, y2)


def _write_new(label: str, data: bytes) -> Path:
    """Write ``data`` to a new file in the output folder, never over another picture."""
    folder = export_support._ensure_output_dir() / "focus"
    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.+-]+", "_", label).strip("_.")[:60] or "area"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for count in range(1, 1000):
        path = folder / (f"{safe}-{stamp}.png" if count == 1 else f"{safe}-{stamp}-{count}.png")
        try:
            with path.open("xb") as handle:
                handle.write(data)
        except FileExistsError:
            continue
        return path
    raise RuntimeError(f"Could not find a free file name for the picture in {folder}")


def _fmt(box: Box) -> str:
    return ",".join(f"{v:.3f}" for v in box)


def register(mcp: FastMCP) -> None:
    """Register the focus render tool."""

    @mcp.tool(structured_output=False)
    @requires_dependency("datasheets")
    def pcb_render_focus(  # noqa: C901, PLR0912, PLR0913, PLR0915
        references: list[str] | None = None,
        net: str = "",
        area: str = "",
        margin_mm: float = 2.0,
        layers: str = _DEFAULT_LAYERS,
        pixels_per_mm: float = 0.0,
        background: str = "dark",
        highlight_net: str = "",
        saved_file: bool = False,
    ) -> list[Any]:
        """Return a close picture of some parts, a net or an area, from the board in memory.

        Unsaved edits are shown, and nothing is saved: KiCad hands over the board's
        file text, which is drawn in a private folder with the project settings as
        last saved. With no board open in KiCad (or another project's board), only
        ``area`` works, and the saved file is drawn.

        Give exactly one of ``references``, ``net`` or ``area``.

        Args:
            references: Footprint references, e.g. ["U18"] or ["R72", "R73"]; the
                picture covers all of them.
            net: A net name; the picture covers its tracks, vias and pads.
            area: "x1,y1,x2,y2" in board millimetres.
            margin_mm: Space added around the parts or net (0-50 mm). Not added to
                ``area``.
            layers: Comma separated layer names, drawn in the editor's colours.
            pixels_per_mm: Picture scale; 0 fits the longer side to 1600 pixels.
                Limited to 2000 pixels on the longer side.
            background: "dark" or "light".
            highlight_net: A net to draw over the picture in bright magenta
                (tracks, vias and pad outlines), on whichever layer it runs.
            saved_file: Draw ``area`` of the saved board file instead of the board in
                memory, without asking KiCad.

        Returns the PNG path, the area drawn and where the board came from, then the
        picture itself.
        """
        references = [ref.strip() for ref in references or [] if ref.strip()]
        net = net.strip()
        highlight_net = highlight_net.strip()
        if sum([bool(references), bool(net), bool(area.strip())]) != 1:
            raise ValueError("Give exactly one of references, net or area.")
        if background not in _BACKGROUNDS:
            raise ValueError("background must be 'dark' or 'light'.")
        if not (math.isfinite(margin_mm) and 0 <= margin_mm <= 50):
            raise ValueError("margin_mm must be between 0 and 50.")
        if not (math.isfinite(pixels_per_mm) and 0 <= pixels_per_mm <= 1000):
            raise ValueError("pixels_per_mm must be between 0 (automatic) and 1000.")
        layer_list = [part.strip() for part in layers.split(",") if part.strip()]
        if not layer_list:
            raise ValueError("layers must name at least one layer.")
        layers = ",".join(layer_list)
        needs_board = bool(references or net or highlight_net)
        if saved_file and needs_board:
            raise ValueError(
                "saved_file draws an area only; parts, nets and highlights are found "
                "through the board open in KiCad."
            )

        board: Any = None
        reason = "saved_file was asked for"
        if not saved_file:
            try:
                board = get_board()
            except (KiCadConnectionError, KiCadMcpError) as exc:
                reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                try:
                    relation = open_board_relation()
                except Exception:  # noqa: BLE001
                    relation = "unknown"
                if relation not in ("closed", "different"):
                    raise ValueError(
                        f"KiCad did not hand over its board ({reason}), and it may have "
                        "this board open with unsaved edits. Try again, or pass "
                        "saved_file=True with an area to draw the saved file."
                    ) from exc
                if needs_board:
                    raise ValueError(
                        "Finding parts or nets needs this project's board open in KiCad "
                        f"({reason}). Give an area to draw the saved file instead."
                    ) from exc

        def locate() -> Box:
            if references:
                found = [fp for fp in board.get_footprints() if _reference(fp) in references]
                missing = sorted(set(references) - {_reference(fp) for fp in found})
                if missing:
                    raise ValueError(f"Not on the board: {', '.join(missing)}")
                boxes = _measure(board, found)
                unsized = sorted(
                    _reference(fp) for fp, box in zip(found, boxes, strict=True) if box is None
                )
                if unsized:
                    raise ValueError(f"KiCad gave no size for {', '.join(unsized)}.")
            elif net:
                items = _net_items(board, net)
                boxes = _measure(board, items)
                lost = sum(box is None for box in boxes)
                if lost:
                    raise ValueError(
                        f"KiCad gave no size for {lost} of the {len(items)} items of net {net}."
                    )
            else:
                return parse_area(area)
            box = _union(b for b in boxes if b is not None)
            if box is None:
                raise ValueError(f"Net {net} has no tracks, vias or pads.")
            m = margin_mm
            return (box[0] - m, box[1] - m, box[2] + m, box[3] + m)

        def highlight() -> _Overlay | None:
            return _Overlay(board, _net_items(board, highlight_net)) if highlight_net else None

        notes: list[str] = []
        folder = Path(tempfile.mkdtemp(prefix="kicad-mcp-focus-"))
        try:
            overlay: _Overlay | None = None
            if board is not None:
                # The area and highlight must be those of the copy that is drawn: read
                # them before and after taking the copy, and take it again on a change.
                steady = False
                for attempt in range(_ATTEMPTS):
                    target, overlay = locate(), highlight()
                    pcb_file = snapshot(board, folder / f"copy{attempt}")[0]
                    again = highlight()
                    steady = locate() == target and (
                        overlay is None or (again is not None and again.key() == overlay.key())
                    )
                    if steady:
                        break
                if not steady:
                    notes.append(
                        "The board kept changing while the picture was made; the picture, "
                        "its area and its highlight may not match the board as it is now."
                    )
                if overlay is not None and not overlay and not overlay.unmeasured:
                    notes.append(f"Net {highlight_net} has no tracks, vias or pads.")
                if overlay is not None and overlay.unmeasured:
                    notes.append(
                        f"{overlay.unmeasured} pad(s) of net {highlight_net} could not be "
                        "measured and are not outlined."
                    )
                source = "the board open in KiCad, unsaved edits included (nothing was saved)"
            else:
                target = parse_area(area)
                pcb_file = export_support._get_pcb_file()
                source = f"the saved file {pcb_file.name}; unsaved edits are not shown ({reason})"

            if max(target[2] - target[0], target[3] - target[1]) > _MAX_AREA_MM:
                raise ValueError("The area is larger than 2000 mm on a side.")
            pdf = _plot(pcb_file, layers, background, folder)
            png, used_scale, drawn = _rasterise(pdf, target, pixels_per_mm, overlay)
            if drawn != target:
                notes.append(f"The area was cut to the drawing sheet; asked for {_fmt(target)}.")
        finally:
            shutil.rmtree(folder, ignore_errors=True)
            if folder.exists():
                _logger.warning("focus_copy_not_removed", folder=str(folder))
        if folder.exists():
            notes.append(f"The temporary copy at {folder} could not be removed.")

        out = _write_new("_".join(references) or net or "area", png)
        lines = [
            f"Picture: {out}",
            f"Area drawn (x1,y1,x2,y2 mm): {_fmt(drawn)}",
            f"Scale: {used_scale:.1f} pixels per mm; layers {layers}",
            f"Drawn from {source}.",
        ]
        if overlay:
            lines.append(
                f"Highlighted net {highlight_net}: {len(overlay.lines) + len(overlay.arcs)} "
                f"tracks, {len(overlay.circles)} vias, {len(overlay.boxes)} pads."
            )
        lines.extend(notes)
        return ["\n".join(lines), Image(data=png, format="png")]
