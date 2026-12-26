"""Coasts written the way players type them (v5.51.0).

`SPA/SC` and `Spain(sc)` parsed, but a space before the parenthesis or a coast
spelt out did not: `Spain (south coast)`, `St. Petersburg (nc)` and
`F Mid-Atlantic Ocean - Spain (sc)` were parse errors. The parser now rewrites a
parenthesised coast, optionally after spaces and in words (`north`/`south`/
`east`/`west` `coast`), to `/XX` on the name before it, then parses as before.

The regression check runs a broad corpus (every province, alias and coast
spelling in every order position, plus every string literal of the engine and
DATC tests) through the parser with and without that rewrite: an order that
parsed without it parses to the identical value with it.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

import engine.orders.parser as parser_module
from engine.map_loader import MapData, load_standard_map
from engine.orders.parser import OrderParseError, format_order, parse_order

pytestmark = pytest.mark.unit

_TESTS = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def m() -> MapData:
    return load_standard_map()


@pytest.mark.parametrize(
    ("text", "power", "expected"),
    [
        # a space before the parenthesis
        ("F MAO - Spain (sc)", "FRANCE", "A MAO - SPA/SC"),
        ("F MAO - SPA (SC)", "FRANCE", "A MAO - SPA/SC"),
        ("F MAO - spa ( sc )", "FRANCE", "A MAO - SPA/SC"),
        ("F BAR - St. Petersburg (nc)", "RUSSIA", "A BAR - STP/NC"),
        ("F Mid-Atlantic Ocean - Spain (sc)", "FRANCE", "A MAO - SPA/SC"),
        # the coast in words, any case
        ("F MAO - Spain (south coast)", "FRANCE", "A MAO - SPA/SC"),
        ("F MAO - Spain(North Coast)", "FRANCE", "A MAO - SPA/NC"),
        ("F MAO - SPAIN (NORTH COAST)", "FRANCE", "A MAO - SPA/NC"),
        ("F MAO - Spain (south-coast)", "FRANCE", "A MAO - SPA/SC"),
        ("F CON - Bulgaria (east coast)", "TURKEY", "A CON - BUL/EC"),
        ("F BAR - St Petersburg (north coast)", "RUSSIA", "A BAR - STP/NC"),
        # some boards call BUL/EC the north coast (maps/standard.map)
        ("F CON - Bulgaria (north coast)", "TURKEY", "A CON - BUL/EC"),
        # every position a location appears in
        ("F St. Petersburg (south coast) H", "RUSSIA", "F STP/SC H"),
        ("F Spain (nc) - Mid-Atlantic Ocean", "FRANCE", "F SPA/NC - MAO"),
        ("F GOL S F Spain (sc) - WES", "FRANCE", "A LYO S F SPA/SC - WES"),
        ("F GOL S F MAO - Spain (south coast)", "FRANCE", "A LYO S A MAO - SPA/SC"),
        ("F WES S F Spain (sc)", "FRANCE", "A WES S F SPA/SC"),
        ("F Spain (sc) R WES", "FRANCE", "F SPA/SC R WES"),
        ("D F Spain (south coast)", "FRANCE", "D F SPA/SC"),
        ("BUILD F St. Petersburg (north coast)", "RUSSIA", "BUILD F STP/NC"),
        ("F St Petersburg (sc) B", "RUSSIA", "BUILD F STP/SC"),
        ("FRANCE: F MAO - Spain (nc)", "FRANCE", "A MAO - SPA/NC"),
        # an army ignores a coast its province has (DATC 6.B.12)
        ("A GAS - Spain (north coast)", "FRANCE", "A GAS - SPA"),
        ("A GAS - Spain (nc) VIA", "FRANCE", "A GAS - SPA VIA"),
        ("F MAO C A Gascony - Spain (nc)", "FRANCE", "A MAO C A GAS - SPA"),
    ],
)
def test_spaced_and_spelt_coasts_parse(m: MapData, text: str, power: str, expected: str) -> None:
    assert format_order(parse_order(text, power=power, map=m)) == expected


@pytest.mark.parametrize(
    ("text", "power", "message"),
    [
        ("F MAO - Spain (wc)", "FRANCE", "WC is not a coast of SPA (SPA/NC or SPA/SC)"),
        ("F MAO - Spain (west coast)", "FRANCE", "WC is not a coast of SPA (SPA/NC or SPA/SC)"),
        ("F MAO - Spain (ec)", "FRANCE", "EC is not a coast of SPA (SPA/NC or SPA/SC)"),
        ("F MAO - Spain (xx)", "FRANCE", "XX is not a coast of SPA (SPA/NC or SPA/SC)"),
        ("F MAO - Brest (north coast)", "FRANCE", "NC is not a coast of BRE (BRE has no coasts)"),
        ("A RUM - Serbia (sc)", "TURKEY", "SC is not a coast of SER (SER has no coasts)"),
        ("F CON - Bulgaria (west coast)", "TURKEY", "WC is not a coast of BUL (BUL/EC or BUL/SC)"),
        ("BUILD A St Petersburg (nc)", "RUSSIA", "an army build may not specify a coast"),
    ],
)
def test_bad_coasts_are_still_refused(m: MapData, text: str, power: str, message: str) -> None:
    with pytest.raises(OrderParseError) as excinfo:
        parse_order(text, power=power, map=m)
    assert str(excinfo.value) == message


@pytest.mark.parametrize(
    "text",
    [
        "F MAO - Spain south coast",  # no parentheses: not a coast
        "F MAO - Spain (southern coast)",
        "F MAO - Spain (s)",
        "F MAO - Spain (sc",
        "F MAO - (sc)",
    ],
)
def test_other_coast_like_text_is_not_a_coast(m: MapData, text: str) -> None:
    with pytest.raises(OrderParseError):
        parse_order(text, power="FRANCE", map=m)


# ---------------------------------------------------------------------------
# Regression: nothing that parsed before parses differently now
# ---------------------------------------------------------------------------

_TEMPLATES = (
    "A {x} H", "F {x} H", "F {x} HOLD", "A {x} - PAR", "F {x} - MAO", "A PAR - {x}",
    "F MAO - {x}", "A PAR - {x} VIA", "A PAR-{x}", "F MAO S F {x}", "F MAO S A {x} H",
    "F MAO S A {x} - BUR", "F MAO S F BRE - {x}", "F MAO C A {x} - BRE",
    "F MAO C A BRE - {x}", "F {x} R MAO", "A {x} R BUR", "D F {x}", "D A {x}",
    "BUILD F {x}", "BUILD A {x}", "F {x} B", "A {x} D", "FRANCE: F {x} H",
)


def _spellings(m: MapData) -> list[str]:
    """Every way the map lets a location be written, plus near misses."""
    names: set[str] = set(m.provinces) | set(m.aliases) | set(m.display_names.values())
    names |= {" ".join(words) for words in m.name_phrases}
    out: set[str] = set()
    for name in names:
        out |= {name, name.lower()}  # tokens are upper-cased; the name joins are not
        for coast in ("NC", "SC", "EC", "WC", "XX"):
            out |= {f"{name}/{coast}", f"{name}({coast.lower()})"}
    for spelling in m.coast_aliases:
        name, coast = spelling.split("/")
        out |= {spelling, f"{name}({coast})", spelling.upper()}
    return sorted(out)


def _test_literals() -> list[str]:
    """Every short string literal in the engine and DATC tests that has a space."""
    found: set[str] = set()
    for directory in ("engine", "datc"):
        for path in sorted((_TESTS / directory).glob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and " " in node.value
                    and len(node.value) < 80
                ):
                    found.add(node.value)
    return sorted(found)


def corpus(m: MapData) -> list[str]:
    return [t.format(x=s) for s in _spellings(m) for t in _TEMPLATES] + _test_literals()


def outcome(text: str, m: MapData) -> str:
    """The parse result in full (``repr`` keeps ``written_kind``) or the error."""
    try:
        return repr(parse_order(text, power="FRANCE", map=m))
    except OrderParseError as exc:
        return f"error: {exc}"


def test_the_corpus_parses_identically_without_the_coast_rewrite(
    m: MapData, monkeypatch: pytest.MonkeyPatch
) -> None:
    texts = corpus(m)
    new = [outcome(t, m) for t in texts]
    monkeypatch.setattr(parser_module, "_join_coast_words", lambda text: text)
    old = [outcome(t, m) for t in texts]

    parsed_before = [i for i, o in enumerate(old) if not o.startswith("error: ")]
    assert len(texts) > 100000
    assert len(parsed_before) > 12000
    assert [texts[i] for i in parsed_before if new[i] != old[i]] == []
    # What parses now and did not before has a spaced or spelt-out coast. (A text
    # that fails either way may word its error differently: ``n+afr(ec)`` is now
    # "unknown province: 'N+AFR/EC'".)
    newly_parsed = [
        t for t, a, b in zip(texts, old, new)
        if a.startswith("error: ") and not b.startswith("error: ")
    ]
    assert len(newly_parsed) > 20
    assert [t for t in newly_parsed if not re.search(r"\s\(|coast\)", t, re.IGNORECASE)] == []
