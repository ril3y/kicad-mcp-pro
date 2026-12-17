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


_COMMENTED = (
    "(version 1)\n"
    '(rule "a"\n'
    "  # keep (\n"
    "  (constraint clearance (min 0.2mm)))\n"
    '(rule "b"\n'
    "  # keep )\n"
    "  (constraint clearance (min 0.3mm)))\n"
)
_RULE_B = _COMMENTED[_COMMENTED.index('(rule "b"') :]


def test_parentheses_in_comments_do_not_join_two_rules() -> None:
    """Codex High 1: replacing rule a also removed rule b, without a word."""
    from kicad_mcp.tools.routing_rules import _upsert_rule
    from kicad_mcp.utils.dru import remove_rule_text

    new_a = '(rule "a" (constraint clearance (min 0.5mm)))'
    replaced = _upsert_rule(_COMMENTED, "a", new_a)
    assert replaced == "(version 1)\n" + new_a + "\n" + _RULE_B
    removed, found = remove_rule_text(_COMMENTED, "a")
    assert found and removed == "(version 1)\n" + _RULE_B
    removed_b, found_b = remove_rule_text(_COMMENTED, "b")
    assert found_b and removed_b == _COMMENTED[: _COMMENTED.index('(rule "b"')]


def test_an_unmatched_parenthesis_or_quote_in_a_comment_is_not_an_error() -> None:
    from kicad_mcp.tools.routing_rules import _is_balanced

    content = (
        '(version 1)\n# note ) and "\n(rule a\n  # ((\n  (constraint clearance (min 0.2mm)))\n'
    )
    assert _is_balanced(content)
    assert [rule_name(rule) for rule in iter_rule_nodes(parse_dru(content))] == ["a"]


def test_a_quoted_parenthesis_is_a_name_not_structure() -> None:
    """KiCad accepts a rule named "("; the parser took the string for a delimiter."""
    from kicad_mcp.utils.dru import set_rule_text

    content = '(version 1)\n(rule "(" (constraint clearance (min 0.2mm)))\n(rule ")")\n'
    assert [rule_name(rule) for rule in iter_rule_nodes(parse_dru(content))] == ["(", ")"]
    updated = set_rule_text(content, "(", '(rule "(" (constraint clearance (min 0.4mm)))')
    assert "0.4mm" in updated and '(rule ")")' in updated and "0.2mm" not in updated


def test_a_board_minimum_goes_ahead_of_the_rules_that_override_it() -> None:
    """Codex High 2: KiCad lets a later rule win, so a minimum added last silenced
    the net-class limit before it."""
    from kicad_mcp.utils.dru import set_rule_text

    floor = '(rule "Board minimum via geometry" (constraint hole_size (min 0.25mm)))'
    drill = '(rule "Net class P via drill" (constraint hole_size (min 0.4mm) (max 0.4mm)))'

    def order(text: str) -> list[str]:
        return [rule_name(rule) for rule in iter_rule_nodes(parse_dru(text))]

    expected = ["Board minimum via geometry", "Net class P via drill"]
    class_first = set_rule_text(set_rule_text("", "Net class P via drill", drill), *_named(floor))
    assert order(set_rule_text(class_first, *_named(floor), first=True)) == expected
    floor_first = set_rule_text("", *_named(floor), first=True)
    assert order(set_rule_text(floor_first, "Net class P via drill", drill)) == expected
    # Applied again, a minimum that sits after the class rule is moved ahead of it.
    assert order(class_first) == expected[::-1]
    again = set_rule_text(class_first, *_named(floor.replace("0.25", "0.3")), first=True)
    assert order(again) == expected and "0.3mm" in again and "0.25mm" not in again
    assert again.startswith('(version 1)\n(rule "Board minimum via geometry"')


def _named(rule_text: str) -> tuple[str, str]:
    return rule_name(iter_rule_nodes(parse_dru(rule_text))[0]), rule_text


_OLD_GENERATED = """(rules
  (rule "Net class Power"
    (condition "A.NetClass == 'Power'")
    (constraint track_width (min 0.5000mm) (opt 0.5000mm) (max 0.5000mm))
    (constraint clearance (min 0.2000mm))
    (constraint via_diameter (min 0.8000mm) (opt 0.8000mm) (max 0.8000mm))
    (constraint via_drill (min 0.4000mm) (opt 0.4000mm) (max 0.4000mm)))
  (rule "Time-domain tune CLK"
    (condition "A.NetName == 'CLK'")
    (constraint length (min 19.0000mm) (opt 20.0000mm) (max 21.0000mm))
    (constraint delay (min 110.000ps) (opt 120.000ps) (max 130.000ps)))
  (rule gap
    (condition "A.Type != 'none'")
    (constraint clearance (min 0.3))
    (constraint via_count (max 4))))
"""


def test_rules_older_versions_wrote_are_repaired_by_an_unrelated_edit() -> None:
    """Codex Medium 5: unwrapping alone left via_drill, delay and bare numbers, which
    KiCad refuses, so the edit reported success and DRC still could not run."""
    from kicad_mcp.utils.dru import set_rule_text

    updated = set_rule_text(
        _OLD_GENERATED, "other", "(rule other (constraint clearance (min 1mm)))"
    )
    rules = {rule_name(rule): rule for rule in iter_rule_nodes(parse_dru(updated))}
    assert list(rules) == [
        "Net class Power",
        "Net class Power via drill",
        "Time-domain tune CLK",
        "gap",
        "other",
    ]
    assert "via_drill" not in updated and "(constraint delay" not in updated
    assert rules["Net class Power via drill"][2:] == [
        ["condition", "A.NetClass == 'Power' && A.Type == 'Via'"],
        ["constraint", "hole_size", ["min", "0.4000mm"], ["opt", "0.4000mm"], ["max", "0.4000mm"]],
    ]
    assert ["constraint", "clearance", ["min", "0.3mm"]] in rules["gap"]
    assert ["constraint", "via_count", ["max", "4"]] in rules["gap"]  # unitless stays bare
    # A second edit changes nothing more.
    assert (
        set_rule_text(updated, "other", "(rule other (constraint clearance (min 1mm)))") == updated
    )


def test_hand_written_constraints_are_left_alone() -> None:
    from kicad_mcp.utils.dru import set_rule_text

    content = "(version 1)\n(rule mine\n  # why\n  (constraint from_a_newer_kicad (min 5)))\n"
    updated = set_rule_text(content, "b", "(rule b)")
    assert updated.startswith(content)


def test_drc_rule_create_refuses_a_constraint_kicad_does_not_have() -> None:
    from kicad_mcp.tools.drc_rules import _build_constraint_node

    with pytest.raises(ValueError, match="KiCad has no 'via_drill' constraint"):
        _build_constraint_node("via_drill", 0.3, None)
    assert _build_constraint_node("hole_size", 0.3, None) == [
        "constraint",
        "hole_size",
        ["min", "0.3mm"],
    ]
