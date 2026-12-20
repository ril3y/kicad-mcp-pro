"""pcb_render_focus: a close picture of parts, a net or an area of the board.

The picture is drawn from the board as KiCad has it in memory: the open board is
saved to a private copy (the user's files are not touched) and ``kicad-cli`` plots
that copy. Without an open board, only an explicit area of the saved file can be
drawn, because the parts and nets are located through KiCad.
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

from kipy.proto.common.types import KiCadObjectType
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.types import Image

from ..connection import KiCadConnectionError, get_board
from ..errors import KiCadMcpError
from ..utils.units import nm_to_mm
from . import datasheet as _datasheet
from . import export_support
from .metadata import requires_dependency

Box = tuple[float, float, float, float]  # x1, y1, x2, y2 in board millimetres

_MM_PER_POINT = 25.4 / 72
MAX_PIXELS = 2000
_AUTO_PIXELS = 1600
_BACKGROUNDS = {"dark": "#001023", "light": "#FFFFFF"}
_HIGHLIGHT = (255, 64, 255)
_MAX_AREA_MM = 2000.0
_DEFAULT_LAYERS = "F.Cu,F.SilkS,F.Mask,Edge.Cuts"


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


def _measure(board: Any, items: Sequence[Any]) -> list[Box]:  # noqa: ANN401
    """Bounding boxes of ``items`` that KiCad can measure, in one request where possible."""
    if not items:
        return []
    try:
        answer = list(board.get_item_bounding_box(list(items)))
    except Exception:  # noqa: BLE001 - ask item by item instead
        answer = []
    if len(answer) != len(items):
        answer = []
        for item in items:
            try:
                answer.append(board.get_item_bounding_box(item))
            except Exception:  # noqa: BLE001
                answer.append(None)
    return [_box(box) for box in answer if box is not None]


def _footprints(board: Any, references: Sequence[str]) -> tuple[list[Any], list[str]]:  # noqa: ANN401
    wanted = {ref.strip() for ref in references if ref.strip()}
    found = [fp for fp in board.get_footprints() if str(fp.reference_field.text.value) in wanted]
    have = {str(fp.reference_field.text.value) for fp in found}
    return found, sorted(wanted - have)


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


def _arc_points(item: Any) -> list[tuple[float, float]]:  # noqa: ANN401 - kipy ArcTrack
    """Points along an arc track, from start through mid to end."""
    sx, sy = _mm(item.start.x), _mm(item.start.y)
    mx, my = _mm(item.mid.x), _mm(item.mid.y)
    ex, ey = _mm(item.end.x), _mm(item.end.y)
    d = 2 * (sx * (my - ey) + mx * (ey - sy) + ex * (sy - my))
    if abs(d) < 1e-12:
        return [(sx, sy), (mx, my), (ex, ey)]
    ux = (
        (sx**2 + sy**2) * (my - ey) + (mx**2 + my**2) * (ey - sy) + (ex**2 + ey**2) * (sy - my)
    ) / d
    uy = (
        (sx**2 + sy**2) * (ex - mx) + (mx**2 + my**2) * (sx - ex) + (ex**2 + ey**2) * (mx - sx)
    ) / d
    radius = math.hypot(sx - ux, sy - uy)
    a0 = math.atan2(sy - uy, sx - ux)
    a1 = math.atan2(my - uy, mx - ux)
    a2 = math.atan2(ey - uy, ex - ux)

    def ccw(a: float, b: float) -> float:
        return (b - a) % (2 * math.pi)

    sweep = ccw(a0, a2)
    if ccw(a0, a1) > sweep:  # the mid point lies on the other way round
        sweep -= 2 * math.pi
    steps = max(4, int(abs(sweep) / (math.pi / 32)))
    return [
        (
            ux + radius * math.cos(a0 + sweep * i / steps),
            uy + radius * math.sin(a0 + sweep * i / steps),
        )
        for i in range(steps + 1)
    ]


class _Overlay:
    """Highlight shapes in board millimetres: lines, circles and boxes."""

    def __init__(self) -> None:
        self.lines: list[tuple[list[tuple[float, float]], float]] = []
        self.circles: list[tuple[float, float, float]] = []
        self.boxes: list[Box] = []

    def add(self, board: Any, items: Sequence[Any]) -> None:  # noqa: ANN401
        pads = []
        for item in items:
            kind = _kind(item)
            if kind == "Track":
                points = [
                    (_mm(item.start.x), _mm(item.start.y)),
                    (_mm(item.end.x), _mm(item.end.y)),
                ]
                self.lines.append((points, _mm(item.width)))
            elif kind == "ArcTrack":
                self.lines.append((_arc_points(item), _mm(item.width)))
            elif kind == "Via":
                stack = item.padstack.proto
                size = _mm(stack.copper_layers[0].size.x_nm) if stack.copper_layers else 0.0
                self.circles.append((_mm(item.position.x), _mm(item.position.y), size / 2))
            else:
                pads.append(item)
        self.boxes.extend(_measure(board, pads))

    def __bool__(self) -> bool:
        return bool(self.lines or self.circles or self.boxes)


def _plot(pcb_file: Path, layers: str, background: str, folder: Path) -> Path:
    pdf_path = folder / "focus.pdf"
    code, stdout, stderr = export_support._run_cli_variants(
        [
            ["pcb", "export", "pdf", "--mode-single", "--layers", layers,
             "--bg-color", _BACKGROUNDS[background], "--output", str(pdf_path), str(pcb_file)],
        ]
    )  # fmt: skip
    if code != 0 or not pdf_path.is_file():
        raise ValueError(f"Board PDF export failed: {stderr or stdout or 'unknown error'}")
    return pdf_path


def _rasterise(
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

        def px(x: float, y: float) -> tuple[float, float]:
            return ((x - x1) * pixels_per_mm, (y - y1) * pixels_per_mm)

        for points, width in overlay.lines:
            draw.line(
                [px(*p) for p in points], fill=colour, width=max(2, round(width * pixels_per_mm))
            )
        for cx, cy, r in overlay.circles:
            (ax, ay), rr = px(cx, cy), max(2.0, r * pixels_per_mm)
            draw.ellipse((ax - rr, ay - rr, ax + rr, ay + rr), fill=colour)
        for bx1, by1, bx2, by2 in overlay.boxes:
            draw.rectangle((*px(bx1, by1), *px(bx2, by2)), outline=(*_HIGHLIGHT, 230), width=2)
        image = PILImage.alpha_composite(image.convert("RGBA"), layer).convert("RGB")

    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return buffer.getvalue(), pixels_per_mm, (x1, y1, x2, y2)


def _output_path(label: str) -> Path:
    folder = export_support._ensure_output_dir() / "focus"
    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^A-Za-z0-9_.+-]+", "_", label).strip("_")[:60] or "area"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = folder / f"{safe}-{stamp}.png"
    count = 2
    while path.exists():
        path = folder / f"{safe}-{stamp}-{count}.png"
        count += 1
    return path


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
    ) -> list[Any]:
        """Return a close picture of some parts, a net or an area, from the board in memory.

        Unsaved edits are shown: the open board is saved to a private copy for the
        picture, and the board's own files are not touched. With no board open in
        KiCad, only ``area`` works, and the saved file is drawn.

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

        Returns the PNG path, the area drawn and where the board came from, then the
        picture itself.
        """
        chosen = [bool(references), bool(net.strip()), bool(area.strip())]
        if sum(chosen) != 1:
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

        board: Any = None
        reason = ""
        try:
            board = get_board()
        except (KiCadConnectionError, KiCadMcpError) as exc:
            reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
        live = board is not None
        if not live and (references or net.strip() or highlight_net.strip()):
            raise ValueError(
                "Finding parts or nets needs this project's board open in KiCad "
                f"({reason}). Give an area to draw the saved file instead."
            )

        notes: list[str] = []
        folder = Path(tempfile.mkdtemp(prefix="kicad-mcp-focus-"))
        try:
            overlay: _Overlay | None = None
            if live:

                def locate() -> Box:
                    if references:
                        found, missing = _footprints(board, references)
                        if missing:
                            raise ValueError(f"Not on the board: {', '.join(missing)}")
                        box = _union(_measure(board, found))
                        what = ", ".join(references)
                    elif net.strip():
                        box = _union(_measure(board, _net_items(board, net.strip())))
                        what = f"net {net.strip()}"
                    else:
                        return parse_area(area)
                    if box is None:
                        raise ValueError(f"KiCad gave no size for {what}.")
                    m = margin_mm
                    return (box[0] - m, box[1] - m, box[2] + m, box[3] + m)

                target = locate()
                copy = folder / "board.kicad_pcb"
                board.save_as(str(copy), overwrite=True, include_project=True)
                if not copy.is_file():
                    raise RuntimeError("KiCad did not save a copy of the board.")
                if highlight_net.strip():
                    overlay = _Overlay()
                    overlay.add(board, _net_items(board, highlight_net.strip()))
                    if not overlay:
                        notes.append(f"Net {highlight_net.strip()} has no tracks, vias or pads.")
                if locate() != target:
                    notes.append(
                        "The board changed while the picture was made; it may not match "
                        "the board as it is now."
                    )
                pcb_file = copy
                source = "the board open in KiCad, unsaved edits included"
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

        label = "_".join(references or []) or net.strip() or "area"
        out = _output_path(label)
        out.write_bytes(png)
        lines = [
            f"Picture: {out}",
            f"Area drawn (x1,y1,x2,y2 mm): {_fmt(drawn)}",
            f"Scale: {used_scale:.1f} pixels per mm; layers {layers}",
            f"Drawn from {source}.",
        ]
        if overlay:
            lines.append(
                f"Highlighted net {highlight_net.strip()}: {len(overlay.lines)} tracks, "
                f"{len(overlay.circles)} vias, {len(overlay.boxes)} pads."
            )
        lines.extend(notes)
        return ["\n".join(lines), Image(data=png, format="png")]
