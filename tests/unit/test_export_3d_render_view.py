"""export_3d_render passes view options to kicad-cli pcb render."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.conftest import call_tool_text


@pytest.fixture
def calls(sample_project: Path, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    from kicad_mcp.tools import export

    seen: list[list[str]] = []

    def run(variants: list[list[str]]) -> tuple[int, str, str]:
        seen.append(variants[0])
        return 0, "", ""

    monkeypatch.setattr(export, "_run_cli_variants", run)
    monkeypatch.setattr(
        export, "get_cli_capabilities", lambda _cli: SimpleNamespace(supports_render=True)
    )
    return seen


@pytest.mark.anyio
async def test_view_options_reach_kicad_cli(calls: list[list[str]]) -> None:
    from kicad_mcp.server import build_server

    server = build_server("full")
    answer = await call_tool_text(
        server,
        "export_3d_render",
        {
            "output_file": "angled.png",
            "rotate": [-50, 0, 30],
            "perspective": True,
            "pan": [1, 0, 0],
            "width": 1200,
            "height": 800,
            "quality": "high",
            "floor": True,
            "background": "opaque",
        },
    )
    assert "Rendered board image exported to" in answer
    args = calls[0]
    pairs = {args[i]: args[i + 1] for i in range(len(args) - 1) if args[i].startswith("--")}
    assert pairs["--rotate"] == "-50,0,30" and pairs["--pan"] == "1,0,0"
    assert pairs["--width"] == "1200" and pairs["--height"] == "800"
    assert pairs["--quality"] == "high" and pairs["--background"] == "opaque"
    assert pairs["--side"] == "top" and pairs["--zoom"] == "1"
    assert "--perspective" in args and "--floor" in args and "--pivot" not in args


@pytest.mark.anyio
async def test_plain_render_keeps_the_old_arguments(calls: list[list[str]]) -> None:
    from kicad_mcp.server import build_server

    await call_tool_text(build_server("full"), "export_3d_render", {"side": "bottom"})
    args = calls[0]
    assert "--rotate" not in args and "--perspective" not in args and "--background" not in args
    assert args[args.index("--side") + 1] == "bottom"


@pytest.mark.anyio
async def test_bad_view_options_are_refused(calls: list[list[str]]) -> None:
    from kicad_mcp.server import build_server

    server = build_server("full")
    two = await call_tool_text(server, "export_3d_render", {"rotate": [10, 20]})
    assert two.startswith("Invalid render options") or "Invalid render options" in two
    big = await call_tool_text(server, "export_3d_render", {"width": 100000})
    assert "Invalid render options: width" in big
    nan = await call_tool_text(server, "export_3d_render", {"pan": [float("nan"), 0, 0]})
    assert "finite" in nan
    assert calls == []
