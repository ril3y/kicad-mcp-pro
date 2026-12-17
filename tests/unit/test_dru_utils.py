from __future__ import annotations

import pytest

from kicad_mcp.utils.dru import (
    delete_rule,
    dump_dru,
    find_rule,
    iter_rule_nodes,
    parse_dru,
    rule_name,
    upsert_rule,
)


def test_parse_dru_handles_empty_content_and_invalid_root() -> None:
    assert parse_dru("") == ["rules"]
    with pytest.raises(ValueError, match="top level"):
        parse_dru("(not_rules)")


def test_parse_dru_rejects_unterminated_and_unbalanced_content() -> None:
    with pytest.raises(ValueError, match="Unterminated string"):
        parse_dru('(rules (rule "broken))')
    with pytest.raises(ValueError, match="Unbalanced parentheses"):
        parse_dru("(rules (rule broken)")


def test_dump_and_mutate_dru_rules_round_trip() -> None:
    root = parse_dru("(rules)")
    rule = [
        "rule",
        "Length Match",
        ["condition", "A.NetName == 'USB_D+'"],
        ["constraint", "length", ["min", "10mm"], ["max", "12mm"]],
        ["severity", "warning"],
    ]

    upsert_rule(root, rule)
    serialized = dump_dru(root)
    reparsed = parse_dru(serialized)
    reparsed_rule = find_rule(reparsed, "Length Match")

    assert reparsed_rule is not None
    assert rule_name(reparsed_rule) == "Length Match"
    assert len(iter_rule_nodes(reparsed)) == 1
    assert delete_rule(reparsed, "Length Match") is True
    assert delete_rule(reparsed, "Length Match") is False


def test_rule_name_requires_named_rule_node() -> None:
    with pytest.raises(ValueError, match="quoted name"):
        rule_name(["rule"])


def test_kicad_form_is_read_and_written() -> None:
    from kicad_mcp.utils.dru import dump_dru

    content = "(version 1)\n# note\n(rule a (constraint clearance (min 0.2mm)))\n"
    root = parse_dru(content)
    assert [rule_name(rule) for rule in iter_rule_nodes(root)] == ["a"]
    assert dump_dru(root).startswith("(version 1)\n(rule a")


def test_the_legacy_wrapper_is_rewritten_and_surrounding_comments_kept() -> None:
    from kicad_mcp.utils.dru import set_rule_text

    legacy = "# mine\n(rules\n  (rule old (constraint clearance (min 1.0mm))))\n# tail\n"
    updated = set_rule_text(legacy, "new", "(rule new (constraint hole_size (min 0.3mm)))")
    assert updated.startswith("# mine\n(version 1)\n(rule old")
    assert "(rules" not in updated
    assert "# tail" in updated and updated.rstrip().endswith("(min 0.3mm)))")


def test_text_edits_replace_only_the_named_rule() -> None:
    from kicad_mcp.utils.dru import remove_rule_text, set_rule_text

    content = (
        '(version 1)\n# keep\n(rule "a b" (condition "A.NetName == \'(x)\'") '
        "(constraint clearance (min 0.2mm)))\n(rule c (constraint track_width (min 0.1mm)))\n"
    )
    replaced = set_rule_text(content, "a b", '(rule "a b" (constraint clearance (min 0.3mm)))')
    assert "# keep" in replaced and "(rule c" in replaced and "0.2mm" not in replaced
    removed, found = remove_rule_text(content, "a b")
    assert found and '"a b"' not in removed and "(rule c" in removed and "# keep" in removed
    assert remove_rule_text(content, "zzz") == (content, False)


def test_a_file_without_a_version_gets_one() -> None:
    from kicad_mcp.utils.dru import set_rule_text

    updated = set_rule_text("(rule a (constraint clearance (min 0.2mm)))\n", "b", "(rule b)")
    assert updated.startswith("(version 1)\n(rule a")


@pytest.mark.parametrize(
    ("constraint", "value", "expected"),
    [
        ("clearance", 0.3, "0.3mm"),
        ("clearance", "0.3", "0.3mm"),
        ("clearance", "8mil", "8mil"),
        ("via_count", 4, "4"),
        ("hole_aspect_ratio", "10", "10"),
        ("track_angle", 45, "45"),
    ],
)
def test_bare_numbers_get_the_unit_kicad_needs(
    constraint: str, value: float | str, expected: str
) -> None:
    """KiCad refuses the whole file for a value without units ("Missing units")."""
    from kicad_mcp.tools.drc_rules import _coerce_constraint_value

    assert _coerce_constraint_value(value, constraint) == expected
