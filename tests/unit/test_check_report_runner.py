"""run_drc / run_erc must report a failed kicad-cli run, never an earlier report."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kicad_mcp.tools import validation_reports


@pytest.fixture
def report_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    board = tmp_path / "demo.kicad_pcb"
    board.write_text("(kicad_pcb)", encoding="utf-8")
    monkeypatch.setattr(validation_reports, "_get_pcb_file", lambda: board)
    monkeypatch.setattr(validation_reports, "_ensure_output_dir", lambda: tmp_path)
    return tmp_path / "drc_report.json"


def _old_report(path: Path) -> None:
    path.write_text(json.dumps({"violations": [{"type": "old"}]}), encoding="utf-8")


def test_a_run_that_writes_nothing_is_an_error_not_the_old_report(
    report_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_report(report_path)
    calls: list[list[str]] = []

    def fake(variants: list[list[str]]) -> tuple[int, str, str]:
        calls.append(variants[0])
        return (1, "", "first form failed" if len(calls) == 1 else "unknown option --input")

    monkeypatch.setattr(validation_reports, "_run_cli_variants", fake)
    _, report, error = validation_reports._run_drc_report("drc_report.json")
    assert report is None
    assert error is not None and "first form failed" in error
    assert "unknown option" not in error  # the fallback form's complaint is noise
    assert len(calls) == 2


def test_a_run_with_rules_kicad_cannot_read_is_an_error(
    report_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake(variants: list[list[str]]) -> tuple[int, str, str]:
        _old_report(report_path)  # even if kicad-cli wrote a report
        return (1, "DRC incomplete: could not compile custom design rules.", "")

    monkeypatch.setattr(validation_reports, "_run_cli_variants", fake)
    _, report, error = validation_reports._run_drc_report("drc_report.json")
    assert report is None
    assert error is not None and "could not compile" in error and ".kicad_dru" in error
    assert not report_path.exists()


def test_violations_exit_code_still_gives_the_new_report(
    report_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_report(report_path)
    calls: list[list[str]] = []

    def fake(variants: list[list[str]]) -> tuple[int, str, str]:
        calls.append(variants[0])
        report_path.write_text(json.dumps({"violations": []}), encoding="utf-8")
        return (5, "Found 0 violations", "")

    monkeypatch.setattr(validation_reports, "_run_cli_variants", fake)
    _, report, error = validation_reports._run_drc_report("drc_report.json")
    assert error is None and report == {"violations": []}
    assert len(calls) == 1  # no fallback once this run wrote its report
