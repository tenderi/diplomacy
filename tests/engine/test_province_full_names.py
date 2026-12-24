"""Full province names parse as orders (ES10).

The buttons and DMs show full names (`MapData.display_names`, the left-hand side
of `maps/standard.map`'s `=` lines), so players type them: `A BER - silesia`,
`A MUN - Burgundy`, `F LON - north sea` were all `unknown province`, while the
right-hand abbreviations (`burg`, `baltic`) parsed. The loader now registers each
bare line's name as an alias (spaces removed: `northsea`), and the parser joins a
multi-word name written with spaces into that alias before tokenizing.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from engine.map_loader import load_map, load_standard_map
from engine.orders.parser import OrderParseError, format_order, parse_order

pytestmark = pytest.mark.unit

_MAP_PATH = Path(__file__).resolve().parents[2] / "maps" / "standard.map"
_KEYWORDS = {
    "A", "F", "H", "HOLD", "HOLDS", "S", "SUPPORT", "SUPPORTS", "C", "CONVOY",
    "CONVOYS", "R", "RETREAT", "D", "DISBAND", "B", "BUILD", "VIA", "WAIVE",
}


@pytest.fixture(scope="module")
def m():
    return load_standard_map()


def _right_hand_spellings() -> dict[str, set[str]]:
    """Every `=` line's right-hand spelling, read straight from the file."""
    spellings: dict[str, set[str]] = {}
    for line in _MAP_PATH.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            lhs, _, rhs = line.partition("=")
            for spelling in rhs.split():
                spellings.setdefault(spelling.lower(), set()).add(lhs.strip())
    return spellings


@pytest.mark.parametrize(
    ("text", "power", "expected"),
    [
        ("A BER - silesia", "GERMANY", "A BER - SIL"),
        ("A MUN - Burgundy", "GERMANY", "A MUN - BUR"),
        ("A BER - prussia", "GERMANY", "A BER - PRU"),
        ("F LON - north sea", "ENGLAND", "A LON - NTH"),
        ("F LON - NorthSea", "ENGLAND", "A LON - NTH"),
        ("F BRE - Mid-Atlantic Ocean", "FRANCE", "A BRE - MAO"),
        ("F BRE - mid atlantic ocean", "FRANCE", "A BRE - MAO"),
        ("F MAR - Gulf of Lyon", "FRANCE", "A MAR - LYO"),
        ("F BAR - St Petersburg/NC", "RUSSIA", "A BAR - STP/NC"),
        ("F BAR - St. Petersburg(nc)", "RUSSIA", "A BAR - STP/NC"),
        ("F North Sea S F English Channel - Belgium", "ENGLAND", "A NTH S A ENG - BEL"),
        ("A Gascony - Spain", "FRANCE", "A GAS - SPA"),
        ("A Berlin - Kiel", "GERMANY", "A BER - KIE"),
        ("BUILD F St Petersburg/SC", "RUSSIA", "BUILD F STP/SC"),
    ],
)
def test_full_names_parse(m, text, power, expected):
    assert format_order(parse_order(text, power=power, map=m)) == expected


def test_every_display_name_parses_as_its_province(m):
    for code, name in m.display_names.items():
        assert format_order(parse_order(f"A {name} H", power="FRANCE", map=m)) == f"A {code} H"


def test_no_full_name_alias_resolves_to_a_different_province(m):
    """A full name must not take over a spelling that already names another province."""
    rhs = _right_hand_spellings()
    for code, name in m.display_names.items():
        joined = re.sub(r"[^a-z0-9]", "", name.lower())
        assert m.aliases[joined] == code
        for owner in rhs.get(joined, set()):
            assert m.aliases[joined] == m.aliases[next(iter(_spellings_of(owner)))], (
                f"{name!r} -> {joined!r} is also a spelling on {owner!r}'s line"
            )


def _spellings_of(lhs: str) -> list[str]:
    for line in _MAP_PATH.read_text(encoding="utf-8").splitlines():
        left, sep, rhs = line.partition("=")
        if sep and left.strip() == lhs:
            return [s.lower() for s in rhs.split()]
    raise AssertionError(lhs)


def test_the_loader_refuses_a_colliding_full_name(tmp_path):
    text = _MAP_PATH.read_text(encoding="utf-8")
    # "Silesia" would join to `bur`'s spelling `silesia` on Burgundy's line.
    colliding = text.replace("Burgundy                    = bur burg burgandy",
                             "Burgundy                    = bur burg burgandy silesia")
    assert colliding != text
    path = tmp_path / "colliding.map"
    path.write_text(colliding, encoding="utf-8")
    with pytest.raises(ValueError) as exc:
        load_map(path)
    assert str(exc.value) == "full name 'Silesia' (SIL) collides with alias 'silesia' of BUR"


def test_no_alias_is_a_power_name(m):
    """`_strip_power_prefix` drops a leading power name; a province spelled like
    one would be eaten as a prefix."""
    for power in m.home_centers:
        assert power.lower() not in m.aliases


def test_no_full_name_is_a_nationality(m):
    """`ENGLISH` is an older ENG spelling (not stripped as a prefix); no full name
    adds another adjective."""
    adjectives = {a.lower() for a in re.findall(r"\(([A-Z]+)\)", _MAP_PATH.read_text())}
    assert adjectives >= {"austrian", "english", "french", "german", "italian",
                          "russian", "turkish"}
    for name in m.display_names.values():
        assert re.sub(r"[^a-z0-9]", "", name.lower()) not in adjectives


def test_no_word_of_a_multi_word_name_is_an_order_keyword(m):
    """Joining a name can then never swallow a token the grammar needs."""
    assert m.name_phrases
    for words in m.name_phrases:
        for word in words:
            assert word.upper() not in _KEYWORDS, words


def test_no_two_words_of_a_name_are_a_move_between_provinces(m):
    """`Mid-Atlantic` is joined, not read as `MID - ATLANTIC`: that is only safe
    while no adjacent pair of a name's words names two different provinces."""
    for words in m.name_phrases:
        for a, b in zip(words, words[1:]):
            pa, pb = m.aliases.get(a), m.aliases.get(b)
            assert pa is None or pb is None or pa == pb, (words, a, b)


def test_coast_qualified_names_add_no_alias(m):
    for spelling in m.aliases:
        assert "coast" not in spelling
    assert "bulgaria" in m.aliases and m.aliases["bulgaria"] == "BUL"


def test_part_of_a_name_is_not_joined(m):
    with pytest.raises(OrderParseError) as exc:
        parse_order("F LON - north", power="ENGLAND", map=m)
    assert str(exc.value) == "unknown province: 'NORTH'"


def test_unknown_province_suggests_a_close_spelling(m):
    with pytest.raises(OrderParseError) as exc:
        parse_order("A BER - silesiaa", power="GERMANY", map=m)
    assert str(exc.value) == "unknown province: 'SILESIAA' (did you mean SIL, Silesia?)"
