"""Unit tests for ``kicad_mcp.tools.routing_rules`` helpers.

These helpers got more reuse with ``pcb_apply_manufacturer_profile`` (PR #25)
than they used to have, and a few edge branches were left unexercised. Tests
here lock the defensive behavior so future refactors don't silently swallow
errors that the manufacturer-profile tool depends on for clear messages.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_mcp.config import get_config, reset_config
from kicad_mcp.tools.routing_rules import (
    _is_balanced,
    _load_rules_content,
    _rules_file_path,
    _upsert_rule,
    _write_rule,
)


def _point_config_at(project_dir: Path, project_file: Path | None = None) -> None:
    """Helper: mutate the config singleton so routing_rules helpers see this
    project_dir / project_file pair. Avoids the longer kicad_set_project tool
    dance for unit-level tests."""
    reset_config()
    cfg = get_config()
    cfg.project_dir = project_dir
    cfg.project_file = project_file


# --- _rules_file_path --------------------------------------------------------


def test_rules_file_path_without_project_raises() -> None:
    """No project_dir configured -> clean ValueError telling the caller to set one."""
    reset_config()
    with pytest.raises(ValueError, match="No project directory is configured"):
        _rules_file_path()


def test_rules_file_path_falls_back_when_no_existing_dru(tmp_path: Path) -> None:
    """If no .kicad_dru exists yet and no .kicad_pro is set, fall back to a
    canonical 'design_rules.kicad_dru' filename."""
    _point_config_at(tmp_path)
    result = _rules_file_path()
    assert result == tmp_path / "design_rules.kicad_dru"


def test_rules_file_path_uses_project_file_stem_when_no_dru(tmp_path: Path) -> None:
    """If a .kicad_pro is set but no .kicad_dru exists yet, derive the .kicad_dru
    filename from the project file stem so both files share a name."""
    pro = tmp_path / "myboard.kicad_pro"
    pro.write_text("{}", encoding="utf-8")
    _point_config_at(tmp_path, project_file=pro)
    result = _rules_file_path()
    assert result == tmp_path / "myboard.kicad_dru"


# --- _is_balanced ------------------------------------------------------------


def test_is_balanced_returns_false_on_excess_close_paren() -> None:
    """Closing without matching open must short-circuit to False."""
    assert _is_balanced('(rule "x"))') is False


def test_is_balanced_accepts_escaped_quote_inside_string() -> None:
    """A backslash-escaped quote inside a string token must not flip the
    in-string state. Lock the escape-handling branch."""
    # The inner \" stays inside the string; the closing " ends it; balanced.
    assert _is_balanced('(rule "has \\" quote") (constraint)') is True


def test_is_balanced_accepts_escaped_backslash_inside_string() -> None:
    """A backslash before something that is NOT a quote still consumes one
    char of state — covers the bare backslash branch in the escape machine."""
    assert _is_balanced('(rule "\\path\\to\\file")') is True


# --- _load_rules_content -----------------------------------------------------


def test_load_rules_content_returns_default_for_missing_file(tmp_path: Path) -> None:
    """Missing .kicad_dru is normal (first-time project) — return the empty
    (version 1) stub instead of raising."""
    assert _load_rules_content(tmp_path / "absent.kicad_dru") == "(version 1)\n"


def test_load_rules_content_returns_default_for_whitespace_only_file(tmp_path: Path) -> None:
    """A whitespace-only file is treated as empty and gets the stub."""
    path = tmp_path / "blank.kicad_dru"
    path.write_text("   \n\t\n", encoding="utf-8")
    assert _load_rules_content(path) == "(version 1)\n"


def test_load_rules_content_refuses_unbalanced_file(tmp_path: Path) -> None:
    """An unbalanced .kicad_dru is presumed mid-write / corrupt — refuse so we
    don't compound the damage by writing more rules on top."""
    path = tmp_path / "broken.kicad_dru"
    path.write_text("(rules", encoding="utf-8")  # never closed
    with pytest.raises(ValueError, match="unbalanced parentheses"):
        _load_rules_content(path)


# --- _upsert_rule ------------------------------------------------------------


def test_upsert_rule_inserts_into_empty_rules() -> None:
    """Inserting into the empty stub produces a balanced result with the new
    rule body before the closing root paren."""
    body = '(rule "Net class Foo"\n  (condition "true")\n  (constraint clearance (min 0.20mm))\n)'
    updated = _upsert_rule("(rules)\n", "Net class Foo", body)
    assert "Net class Foo" in updated
    assert _is_balanced(updated)


def test_upsert_rule_replaces_existing_rule() -> None:
    """Idempotent re-upsert: the second call with a different body replaces
    the first, doesn't duplicate."""
    body_v1 = (
        '(rule "Net class Foo"\n  (condition "true")\n  (constraint clearance (min 0.20mm))\n)'
    )
    body_v2 = (
        '(rule "Net class Foo"\n  (condition "true")\n  (constraint clearance (min 0.30mm))\n)'
    )
    intermediate = _upsert_rule("(rules)\n", "Net class Foo", body_v1)
    final = _upsert_rule(intermediate, "Net class Foo", body_v2)
    assert final.count('(rule "Net class Foo"') == 1
    assert "0.30mm" in final
    assert "0.20mm" not in final


def test_upsert_rule_keeps_comments_and_adds_the_version() -> None:
    """A file of comments only gets KiCad's (version 1) and the rule; the comment stays."""
    body = '(rule "Net class Foo"\n  (constraint clearance (min 0.20mm))\n)'
    updated = _upsert_rule("# just a comment, no parens", "Net class Foo", body)
    assert updated.startswith("(version 1)\n# just a comment, no parens\n")
    assert updated.rstrip().endswith(body)


def test_upsert_rule_refuses_what_kicad_would_not_read() -> None:
    body = '(rule "x" (constraint clearance (min 0.2mm)))'
    with pytest.raises(ValueError, match="top level"):
        _upsert_rule("not a rules file", "x", body)


# --- _write_rule (end-to-end on real path resolution) ------------------------


def test_write_rule_creates_file_when_missing(tmp_path: Path) -> None:
    """First-time write on a fresh project dir creates the file with the rule.

    Also exercises the full _rules_file_path -> _load_rules_content ->
    _upsert_rule -> path.write_text chain in one go.
    """
    _point_config_at(tmp_path)
    body = '(rule "Net class Bar"\n  (condition "true")\n  (constraint clearance (min 0.25mm))\n)'
    path = _write_rule("Net class Bar", body)
    assert path.exists()
    content = path.read_text(encoding="utf-8")
    assert "Net class Bar" in content
    assert _is_balanced(content)


# --- which rules file (Codex High 3) -----------------------------------------


def test_the_rules_file_is_the_active_boards_not_the_first_in_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """KiCad reads <board name>.kicad_dru; a.kicad_dru belongs to another board."""
    from kicad_mcp.config import reset_config
    from kicad_mcp.tools.routing_rules import _rules_file_path, _write_rule

    for name in ("a.kicad_pcb", "z.kicad_pcb", "proj.kicad_pro"):
        (tmp_path / name).write_text("", encoding="utf-8")
    (tmp_path / "a.kicad_dru").write_text("(version 1)\n# board a\n", encoding="utf-8")
    monkeypatch.setenv("KICAD_MCP_PROJECT_DIR", str(tmp_path))
    monkeypatch.setenv("KICAD_MCP_PCB_FILE", str(tmp_path / "z.kicad_pcb"))
    reset_config()
    try:
        assert _rules_file_path() == tmp_path / "z.kicad_dru"
        _write_rule("x", '(rule "x" (constraint clearance (min 0.2mm)))')
        assert (tmp_path / "a.kicad_dru").read_text(encoding="utf-8") == "(version 1)\n# board a\n"
        assert '(rule "x"' in (tmp_path / "z.kicad_dru").read_text(encoding="utf-8")
    finally:
        monkeypatch.undo()
        reset_config()
