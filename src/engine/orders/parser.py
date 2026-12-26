"""One grammar for parsing and formatting Diplomacy orders.

``parse_order`` turns a free-form order string (as a human or a DAIDE-ish bot
would type it) into one of the frozen ``Order`` dataclasses from
``engine.types``. ``format_order`` is the inverse: it renders an ``Order``
back into a canonical string.

Design notes:

- There is exactly **one** tokenizer and **one** dispatch table here — no split
  by token length, no separate "short form" / "long form" code paths. Every
  order type funnels through the same tokenize → (optional power prefix) →
  dispatch-on-verb pipeline.
- Province names are resolved through ``MapData.aliases`` (lower-cased
  lookup) with a fallback to an already-canonical uppercase code. There is no
  separate alias table in this module. Full names are aliases too; a
  multi-word one (``North Sea``) is joined into its one-token alias
  (``northsea``) before tokenizing, from ``MapData.name_phrases``.
- Coasts are recognised in both ``PROV/XX`` and ``PROV(XX)`` spellings; a
  parenthesised coast may follow a space and may be spelt out (``Spain (sc)``,
  ``St. Petersburg (north coast)``), which ``_join_coast_words`` rewrites to
  ``/XX`` before tokenizing. A coast the map's alias lines name otherwise resolves to its coast
  (``MapData.coast_aliases``: ``BULGARIA/NC`` is ``BUL/EC``). An
  army ignores a coast the province has (DATC 6.B.12: ``A GAS - SPA/NC``) but
  is refused one it lacks (``A RUM - SER/SC``, ``A SPA/XX H``). A fleet coast
  the province does not have (``SPA/XX``, ``SPA/EC``, ``BRE/NC``) is an
  ``OrderParseError``. A fleet order naming a
  split-coast province with no
  coast parses; ``orders/validation.py`` infers the coast when only one is
  reachable and refuses the order as ambiguous when two are.
- ``Order`` dataclasses (other than ``Build``) record the unit kind the text
  names only as ``written_kind``, which validation checks against the board
  and equality ignores; the real kind is looked up from ``GameState``.
  Consequently ``format_order`` cannot always recover the original "A"/"F"
  token for a non-split-coast province that can host either kind (e.g. a
  fleet holding at Brest prints as ``A BRE H``, not ``F BRE H``). This is
  round-trip safe because the parsed ``Order`` values compare equal either
  way; only the *human-facing* kind letter is lossy, and that loss is
  inherent to the ``Order`` model, not this module.
"""

from __future__ import annotations

import difflib
import functools
import re
from typing import Optional

from engine.map_loader import MapData
from engine.types import (
    Build,
    Convoy,
    Disband,
    Hold,
    Location,
    Move,
    Order,
    Retreat,
    SupportHold,
    SupportMove,
    UnitKind,
    Waive,
)

__all__ = ["OrderParseError", "parse_order", "format_order"]


class OrderParseError(ValueError):
    """Raised when an order string does not conform to the grammar."""


_COAST_RE = re.compile(r"^([A-Z]+)(?:/([A-Z]{2})|\(([A-Z]{2})\))$")

# Coast words are grammar, not province aliases: the map's coast lines name
# coasts in words only in their display names, which add no alias.
_COAST_WORDS = {"north": "NC", "south": "SC", "east": "EC", "west": "WC"}

# A parenthesised coast right after a name, optionally after spaces: ``(sc)``,
# ``( SC )``, ``(south coast)``, ``(south-coast)``. Any two letters count as a
# coast code, so ``Spain (xx)`` is refused as a coast of SPA, as ``SPA(XX)`` is.
_SPACED_COAST_RE = re.compile(
    r"(?<=[a-z0-9])\s*\(\s*(?:([a-z]{2})|(north|south|east|west)[\s-]*coast)\s*\)(?![a-z0-9])",
    re.IGNORECASE,
)

_HOLD_WORDS = ("H", "HOLD", "HOLDS")
_SUPPORT_WORDS = ("S", "SUPPORT", "SUPPORTS")
_CONVOY_WORDS = ("C", "CONVOY", "CONVOYS")
_RETREAT_WORDS = ("R", "RETREAT")
_DISBAND_WORDS = ("D", "DISBAND")
_BUILD_WORDS = ("B", "BUILD")


@functools.lru_cache(maxsize=8)
def _phrase_pattern(phrases: tuple[tuple[str, ...], ...]) -> Optional[re.Pattern[str]]:
    """One regex matching any multi-word full name, its words separated by
    spaces, hyphens, dots or apostrophes (``Mid-Atlantic Ocean``, ``St.
    Petersburg``). ``phrases`` come longest first, so alternation prefers them."""
    if not phrases:
        return None
    alternatives = "|".join(
        r"[\s.'-]+".join(re.escape(word) for word in words) for words in phrases
    )
    return re.compile(rf"(?<![a-z0-9])(?:{alternatives})(?![a-z0-9])", re.IGNORECASE)


def _join_province_names(text: str, map: MapData) -> str:
    """Write each multi-word full name as its one-token alias: ``F LON - North
    Sea`` becomes ``F LON - northsea`` (``MapData.name_phrases``; ES10).

    Only a whole name is joined, never part of one, and no word of a name is an
    order keyword (``tests/engine/test_province_full_names.py``), so joining
    cannot swallow a token the grammar needs.
    """
    pattern = _phrase_pattern(map.name_phrases)
    if pattern is None:
        return text
    return pattern.sub(lambda m: re.sub(r"[\s.'-]+", "", m.group(0)), text)


def _join_coast_words(text: str) -> str:
    """Write each parenthesised coast as ``/XX`` on the name before it:
    ``Spain (south coast)`` and ``Spain (sc)`` become ``Spain/SC``.

    ``PROV(XX)`` already parsed; this adds the spaced and spelt-out forms. The
    rewritten token takes the same ``_split_coast_token`` path, so every coast
    rule (army coasts, ``MapData.coast_aliases``, unknown coasts) applies as is.
    """

    def to_slash(match: re.Match[str]) -> str:
        code = match.group(1) or _COAST_WORDS[match.group(2).lower()]
        return f"/{code.upper()}"

    return _SPACED_COAST_RE.sub(to_slash, text)


def _tokenize(text: str) -> list[str]:
    """Split order text into uppercase tokens, treating ``-`` as its own token."""
    spaced = text.replace("-", " - ")
    return [tok.upper() for tok in spaced.split()]


def _strip_power_prefix(tokens: list[str], power: str, map: MapData) -> list[str]:
    """Drop an optional leading power-name token, e.g. ``FRANCE: A PAR - BUR``.

    Raises if the named power does not match ``power`` (the authoritative
    kwarg for the returned order).
    """
    if not tokens:
        return tokens
    first = tokens[0].rstrip(":")
    if first in map.home_centers:
        if first != power:
            raise OrderParseError(
                f"order is prefixed for {first} but power={power!r} was requested"
            )
        rest = tokens[1:]
        if rest and rest[0] == ":":
            rest = rest[1:]
        return rest
    return tokens


def _normalize_province(name: str, map: MapData) -> str:
    """Resolve a province token to its canonical code.

    A token that is *already* a canonical code wins outright, ahead of the
    alias table: at least one entry in the bundled standard map (Tyrolia)
    lists an alias-table "canonical" spelling that differs from the code
    actually used in the adjacency graph (``TRL`` vs. the real node ``TYR``).
    Preferring an exact, already-valid code sidesteps that kind of mismatch
    without special-casing it.
    """
    upper = name.upper()
    if upper in map.provinces:
        return upper
    canonical = map.aliases.get(name.lower())
    if canonical is not None:
        return canonical
    raise OrderParseError(f"unknown province: {name!r}{_suggestion(name, map)}")


def _suggestion(name: str, map: MapData) -> str:
    """`` (did you mean SIL, Silesia?)`` for a near miss of a known spelling, else ''."""
    close = difflib.get_close_matches(name.lower(), map.aliases, n=1, cutoff=0.8)
    if not close:
        return ""
    code = map.aliases[close[0]]
    shown = map.display_names.get(code)
    return f" (did you mean {code}, {shown}?)" if shown else f" (did you mean {code}?)"


def _split_coast_token(token: str) -> tuple[str, str | None]:
    match = _COAST_RE.match(token)
    if not match:
        return token, None
    name = match.group(1)
    coast = match.group(2) or match.group(3)
    return name, coast


def _refuse_army_build_coast(token: str, kind: UnitKind) -> None:
    """An army build names no coast; ``BUILD A STP/NC`` was stored as ``BUILD A STP``."""
    if kind is UnitKind.ARMY and _split_coast_token(token)[1] is not None:
        raise OrderParseError("an army build may not specify a coast")


def _require_build_coast(loc: Location, kind: UnitKind, map: MapData) -> None:
    """A fleet build on a split-coast province must name a coast (no source unit
    exists to infer it from, so an unspecified coast is irrecoverably ambiguous —
    DATC 6.B.14)."""
    if (
        kind is UnitKind.FLEET
        and loc.coast is None
        and map.is_split_coast(loc.province)
    ):
        raise OrderParseError(
            f"building a fleet at split-coast province {loc.province} must name a coast"
        )


def _refuse_unknown_coast(province: str, coast: str, map: MapData) -> None:
    """Refuse ``coast`` unless it is one of split-coast ``province``'s coasts."""
    if map.is_split_coast(province):
        if coast in map.coasts_of(province):
            return
        named = " or ".join(f"{province}/{c}" for c in map.coasts_of(province))
        raise OrderParseError(f"{coast} is not a coast of {province} ({named})")
    raise OrderParseError(f"{coast} is not a coast of {province} ({province} has no coasts)")


def _parse_location(token: str, map: MapData, *, fleet: bool) -> Location:
    """Parse one province[/coast] token into a canonical ``Location``.

    ``fleet`` says whether the location names a fleet's own unit or a fleet
    destination/target (so coast rules apply) versus an army's (which may
    never carry a coast).
    """
    name, coast = _split_coast_token(token)
    # A province+coast spelling the map's alias lines list resolves to the
    # location it names: ``BULGARIA/NC`` and ``BUL(NC)`` are BUL/EC
    # (``maps/standard.map``'s Bulgaria line). The written name is tried
    # first (``bulgaria/nc``), then its canonical code (so
    # ``BULG/NC`` is ``BUL/NC`` is BUL/EC).
    aliased = map.coast_aliases.get(f"{name}/{coast}".lower()) if coast else None
    if aliased is not None:
        canonical, coast = aliased.province, aliased.coast
    else:
        canonical = _normalize_province(name, map)
        if coast is not None:
            aliased = map.coast_aliases.get(f"{canonical}/{coast}".lower())
            if aliased is not None:
                coast = aliased.coast
    if coast is not None:
        if not fleet:
            # An army ignores a coast the province has (DATC 6.B.12: ``A GAS -
            # SPA/NC`` moves to SPA), but one it lacks is a typo, refused as
            # for a fleet: ``A RUM - SER/SC``, ``A SPA/XX H``.
            _refuse_unknown_coast(canonical, coast, map)
            coast = None
        else:
            # ``SPA/XX``, ``SPA/EC`` or ``BRE/NC`` names no coast the province
            # has: a typo, refused here rather than handed to ``Location``
            # (which raises a bare ValueError on anything but NC/SC/EC/WC).
            _refuse_unknown_coast(canonical, coast, map)
        # Otherwise keep the coast as written. Whether it is reachable is decided
        # by validation (one legality path).
    return Location(canonical, coast)


def parse_order(text: str, *, power: str, map: MapData) -> Order:
    """Parse one order string for ``power`` against ``map``'s topology.

    Raises ``OrderParseError`` on any grammar violation, unknown province, or
    parse-level coast ambiguity.
    """
    if not text or not text.strip():
        raise OrderParseError("empty order text")

    tokens = _tokenize(_join_coast_words(_join_province_names(text.strip(), map)))
    tokens = _strip_power_prefix(tokens, power, map)

    if not tokens:
        raise OrderParseError("empty order text")

    if tokens == ["WAIVE"]:
        return Waive(power)

    # -- "D A PAR" (disband, verb-first) ------------------------------------
    if tokens[0] in _DISBAND_WORDS:
        if len(tokens) != 3 or tokens[1] not in ("A", "F"):
            raise OrderParseError("expected 'D A/F PROVINCE'")
        kind = UnitKind.ARMY if tokens[1] == "A" else UnitKind.FLEET
        loc = _parse_location(tokens[2], map, fleet=kind is UnitKind.FLEET)
        return Disband(power, unit=loc, written_kind=kind)

    # -- "BUILD A PAR" (build, verb-first) ----------------------------------
    if tokens[0] in _BUILD_WORDS:
        rest = tokens[1:]
        if len(rest) != 2 or rest[0] not in ("A", "F"):
            raise OrderParseError("expected 'BUILD A/F PROVINCE'")
        kind = UnitKind.ARMY if rest[0] == "A" else UnitKind.FLEET
        _refuse_army_build_coast(rest[1], kind)
        loc = _parse_location(rest[1], map, fleet=kind is UnitKind.FLEET)
        _require_build_coast(loc, kind, map)
        return Build(power, location=loc, kind=kind)

    # -- everything else starts with a unit: "A PAR ..." / "F BRE ..." -----
    if not tokens or tokens[0] not in ("A", "F"):
        got = tokens[0] if tokens else ""
        raise OrderParseError(f"expected unit kind 'A' or 'F', got {got!r}")
    if len(tokens) < 2:
        raise OrderParseError("missing unit location")

    kind = UnitKind.ARMY if tokens[0] == "A" else UnitKind.FLEET
    unit_loc = _parse_location(tokens[1], map, fleet=kind is UnitKind.FLEET)
    rest = tokens[2:]

    if not rest:
        raise OrderParseError(f"missing order verb after unit at {unit_loc}")

    verb = rest[0]

    if verb in _HOLD_WORDS:
        if len(rest) != 1:
            raise OrderParseError(f"malformed hold order: {text!r}")
        return Hold(power, unit=unit_loc, written_kind=kind)

    if verb in _DISBAND_WORDS:
        if len(rest) != 1:
            raise OrderParseError(f"malformed disband order: {text!r}")
        return Disband(power, unit=unit_loc, written_kind=kind)

    if verb in _BUILD_WORDS:
        if len(rest) != 1:
            raise OrderParseError(f"malformed build order: {text!r}")
        _refuse_army_build_coast(tokens[1], kind)
        _require_build_coast(unit_loc, kind, map)
        return Build(power, location=unit_loc, kind=kind)

    if verb in _RETREAT_WORDS:
        dest_rest = rest[1:]
        if len(dest_rest) != 1:
            raise OrderParseError(f"malformed retreat order: {text!r}")
        dest = _parse_location(dest_rest[0], map, fleet=kind is UnitKind.FLEET)
        return Retreat(power, unit=unit_loc, dest=dest, written_kind=kind)

    if verb == "-":
        dest_rest = rest[1:]
        if not dest_rest:
            raise OrderParseError(f"move order missing destination: {text!r}")
        dest = _parse_location(dest_rest[0], map, fleet=kind is UnitKind.FLEET)
        tail = dest_rest[1:]
        via = False
        if tail:
            if tail[0] != "VIA":
                raise OrderParseError(f"unexpected trailing tokens: {tail!r}")
            via = True
            tail2 = tail[1:]
            if tail2 and tail2 != ["CONVOY"]:
                raise OrderParseError(f"unexpected trailing tokens: {tail2!r}")
        return Move(power, unit=unit_loc, dest=dest, via_convoy=via, written_kind=kind)

    if verb in _SUPPORT_WORDS:
        sub = rest[1:]
        if len(sub) < 2 or sub[0] not in ("A", "F"):
            raise OrderParseError(f"malformed support order: {text!r}")
        sub_kind = UnitKind.ARMY if sub[0] == "A" else UnitKind.FLEET
        origin = _parse_location(sub[1], map, fleet=sub_kind is UnitKind.FLEET)
        sub_rest = sub[2:]
        if not sub_rest or (len(sub_rest) == 1 and sub_rest[0] in _HOLD_WORDS):
            # ``A WAR S A MOS`` and ``A WAR S A MOS H`` are the same order.
            return SupportHold(power, unit=unit_loc, target=origin, written_kind=kind)
        if sub_rest[0] == "-" and len(sub_rest) == 2:
            dest = _parse_location(sub_rest[1], map, fleet=sub_kind is UnitKind.FLEET)
            return SupportMove(power, unit=unit_loc, origin=origin, dest=dest, written_kind=kind)
        raise OrderParseError(f"malformed support order: {text!r}")

    if verb in _CONVOY_WORDS:
        sub = rest[1:]
        if len(sub) < 2 or sub[0] != "A":
            raise OrderParseError(f"malformed convoy order (must carry an army): {text!r}")
        origin = _parse_location(sub[1], map, fleet=False)
        sub_rest = sub[2:]
        if len(sub_rest) != 2 or sub_rest[0] != "-":
            raise OrderParseError(f"malformed convoy order: {text!r}")
        dest = _parse_location(sub_rest[1], map, fleet=False)
        return Convoy(power, unit=unit_loc, origin=origin, dest=dest, written_kind=kind)

    raise OrderParseError(f"unrecognized order verb: {verb!r}")


def _kind_letter(loc: Location, kind_by_province: Optional[dict[str, str]] = None) -> str:
    """Display kind for ``loc``: the board unit's actual kind when known via
    ``kind_by_province`` (province code → ``"A"``/``"F"``), else ``F`` if ``loc``
    names a coast, else ``A``.

    Without a board map this is round-trip safe but not truth-preserving for
    non-split-coast provinces that can host either kind (see the module docstring);
    passing ``kind_by_province`` makes it truthful for display.
    """
    if kind_by_province is not None:
        kind = kind_by_province.get(loc.province)
        if kind is not None:
            return kind
    return "F" if loc.coast is not None else "A"


def _unit_str(loc: Location, kind_by_province: Optional[dict[str, str]] = None) -> str:
    return f"{_kind_letter(loc, kind_by_province)} {loc}"


def format_order(
    order: Order, kind_by_province: Optional[dict[str, str]] = None
) -> str:
    """Render ``order`` as a canonical order string (no power prefix).

    ``kind_by_province`` (province code → ``"A"``/``"F"``) makes the unit letters
    truthful for human display; without it the letter is inferred from coast
    presence (round-trip safe, but a fleet at a non-split province prints ``A``).
    """
    def u(loc: Location) -> str:
        return _unit_str(loc, kind_by_province)

    if isinstance(order, Waive):
        return "WAIVE"
    if isinstance(order, Hold):
        return f"{u(order.unit)} H"
    if isinstance(order, Move):
        text = f"{u(order.unit)} - {order.dest}"
        return f"{text} VIA" if order.via_convoy else text
    if isinstance(order, SupportHold):
        return f"{u(order.unit)} S {u(order.target)}"
    if isinstance(order, SupportMove):
        return f"{u(order.unit)} S {u(order.origin)} - {order.dest}"
    if isinstance(order, Convoy):
        return f"{u(order.unit)} C {u(order.origin)} - {order.dest}"
    if isinstance(order, Retreat):
        return f"{u(order.unit)} R {order.dest}"
    if isinstance(order, Disband):
        return f"D {u(order.unit)}"
    if isinstance(order, Build):
        kind_letter = "A" if order.kind is UnitKind.ARMY else "F"
        return f"BUILD {kind_letter} {order.location}"
    raise TypeError(f"unknown order type: {order!r}")
