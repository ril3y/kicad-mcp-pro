"""run_drc / run_erc must report a failed kicad-cli run, never an earlier report."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest

from kicad_mcp.tools import validation_reports

Result = tuple[int, str, str]


@pytest.fixture
def report_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    board = tmp_path / "demo.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    monkeypatch.setattr(validation_reports, "_get_pcb_file", lambda: board)
    monkeypatch.setattr(validation_reports, "_ensure_output_dir", lambda: tmp_path)
    return tmp_path / "drc_report.json"


def _old_report(path: Path) -> None:
    path.write_text(json.dumps({"violations": [{"type": "old"}]}), encoding="utf-8")


def _fake_cli(
    monkeypatch: pytest.MonkeyPatch, run: Callable[[int, Path], Result]
) -> list[list[str]]:
    """Stand in for kicad-cli: ``run(attempt number, the --output path)``."""
    calls: list[list[str]] = []

    def fake(variants: list[list[str]]) -> Result:
        calls.append(variants[0])
        return run(len(calls), Path(variants[0][variants[0].index("--output") + 1]))

    monkeypatch.setattr(validation_reports, "_run_cli_variants", fake)
    return calls


def _leftovers(report_path: Path) -> list[str]:
    return sorted(p.name for p in report_path.parent.glob(".drc_report.*"))


def test_a_run_that_writes_nothing_is_an_error_not_the_old_report(
    report_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_report(report_path)
    calls = _fake_cli(
        monkeypatch,
        lambda n, out: (1, "", "first form failed" if n == 1 else "unknown option --input"),
    )
    _, report, error = validation_reports._run_drc_report("drc_report.json")
    assert report is None
    assert error is not None and "first form failed" in error
    assert "unknown option" not in error  # the fallback form's complaint is noise
    assert len(calls) == 2
    assert not report_path.exists()  # it no longer describes the board


def test_a_run_with_rules_kicad_cannot_read_is_an_error(
    report_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(n: int, out: Path) -> Result:
        out.write_text('{"violations": []}', encoding="utf-8")  # even with a report written
        return (5, "DRC incomplete: could not compile custom design rules.", "")

    calls = _fake_cli(monkeypatch, run)
    _, report, error = validation_reports._run_drc_report("drc_report.json")
    assert report is None
    assert error is not None and "could not compile" in error and ".kicad_dru" in error
    assert not report_path.exists() and not _leftovers(report_path)
    assert len(calls) == 1  # the fallback form would fail the same way


def test_violations_exit_code_still_gives_the_new_report(
    report_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_report(report_path)

    def run(n: int, out: Path) -> Result:
        assert out != report_path  # each run writes to a path of its own
        out.write_text(json.dumps({"violations": []}), encoding="utf-8")
        return (5, "Found 0 violations", "")

    calls = _fake_cli(monkeypatch, run)
    path, report, error = validation_reports._run_drc_report("drc_report.json")
    assert error is None and report == {"violations": []}
    assert path == report_path and json.loads(report_path.read_text()) == {"violations": []}
    assert len(calls) == 1 and not _leftovers(report_path)


def test_a_report_from_a_run_that_timed_out_is_not_taken(
    report_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: a clean-looking report written before a timeout was returned as the result."""

    def run(n: int, out: Path) -> Result:
        out.write_text('{"violations": []}', encoding="utf-8")
        return (124, "", "The kicad-cli command timed out.")

    _fake_cli(monkeypatch, run)
    _, report, error = validation_reports._run_drc_report("drc_report.json")
    assert report is None and error is not None and "timed out" in error
    assert not report_path.exists() and not _leftovers(report_path)


@pytest.mark.parametrize("written", ['{"violations": [', "[]"])
def test_a_report_that_is_cut_short_or_not_an_object_is_an_error(
    report_path: Path, monkeypatch: pytest.MonkeyPatch, written: str
) -> None:
    def run(n: int, out: Path) -> Result:
        out.write_text(written, encoding="utf-8")
        return (0, "", "")

    _fake_cli(monkeypatch, run)
    _, report, error = validation_reports._run_drc_report("drc_report.json")
    assert report is None and error is not None and "DRC report" in error
    assert not report_path.exists()


def test_the_fallback_form_is_used_when_the_first_form_fails(
    report_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(n: int, out: Path) -> Result:
        if n == 1:
            return (1, "", "unknown positional argument")
        out.write_text('{"violations": [{"type": "new"}]}', encoding="utf-8")
        return (5, "", "")

    calls = _fake_cli(monkeypatch, run)
    _, report, error = validation_reports._run_drc_report("drc_report.json")
    assert error is None and report == {"violations": [{"type": "new"}]}
    assert "--input" in calls[1]


def test_the_dfm_check_does_not_read_an_earlier_report(
    report_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex: dfm had a runner of its own that still read a stale report."""
    from kicad_mcp.tools import dfm

    stale = report_path.with_name("dfm_profile_check.json")
    _old_report(stale)
    _fake_cli(monkeypatch, lambda n, out: (3, "", "could not load board"))
    _, report, error = dfm._run_drc_report("dfm_profile_check.json")
    assert report is None and error is not None and "could not load board" in error
