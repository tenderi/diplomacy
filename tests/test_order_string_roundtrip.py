"""Every order string the server generates parses back to the same order.

``server.legal_orders`` builds the strings the web client and the bot's order
menus offer, and a player's tap posts one of them back verbatim, so a string
the parser refuses (or reads as another order) is a menu entry that cannot be
ordered. ``simple_ai`` orders reach the board through ``format_order`` too. A
reviewer of v5.42.0 fuzzed this ad hoc over 207,607 strings; this pins it:
seeded self-play games through movement, retreat and adjustment phases, plus a
hypothesis property over the seed.
"""

from __future__ import annotations

import random

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from engine.game import Game
from engine.orders.parser import format_order, parse_order
from engine.orders.validation import validate
from engine.simple_ai import generate_orders
from engine.types import GameStatus, Order, PhaseType
from server.game_service import kind_by_province_of
from server.legal_orders import legal_orders_for_power, powers_with_orders_to_give

pytestmark = pytest.mark.unit

_MAP = Game.new_standard().map


def _check_phase(game: Game) -> tuple[int, dict[str, dict[str, list[str]]]]:
    """Round-trip every legal string of every power in ``game``'s phase.

    Returns how many strings were checked and each power's ``orders_by_unit``.
    """
    state = game.state
    kbp = kind_by_province_of(state)
    checked = 0
    menus: dict[str, dict[str, list[str]]] = {}
    for power in sorted(powers_with_orders_to_give(_MAP, state)):
        legal = legal_orders_for_power(_MAP, state, power)
        menus[power] = legal["orders_by_unit"]
        for text in legal["orders"]:
            order = parse_order(text, power=power, map=_MAP)
            assert format_order(order, kbp) == text, (state.phase_name, power, text)
            assert validate(order, state, _MAP).ok, (state.phase_name, power, text)
            checked += 1
    return checked, menus


def _ai_orders(game: Game, rng: random.Random) -> list[Order]:
    """The demo opponents' orders for every power, each round-tripped through text."""
    state = game.state
    kbp = kind_by_province_of(state)
    orders: list[Order] = []
    for power in sorted(powers_with_orders_to_give(_MAP, state)):
        for order in generate_orders(_MAP, state, power, rng):
            text = format_order(order, kbp)
            assert parse_order(text, power=power, map=_MAP) == order, (state.phase_name, text)
            orders.append(order)
    return orders


def _menu_orders(
    menus: dict[str, dict[str, list[str]]], rng: random.Random
) -> list[Order]:
    """One random menu entry per unit, as a player tapping the menus would order.

    simple_ai alone hardly ever dislodges a unit; random supports do, so this
    is what drives the games into retreat phases.
    """
    return [
        parse_order(rng.choice(by_unit[key]), power=power, map=_MAP)
        for power, by_unit in sorted(menus.items())
        for key in sorted(by_unit)
    ]


def _play(seed: int, phases: int) -> dict[PhaseType, int]:
    """Play ``phases`` phases (random menu moves, simple_ai retreats and
    adjustments); count the strings checked per phase type."""
    rng = random.Random(seed)
    game = Game.new_standard()
    counts = {t: 0 for t in PhaseType}
    for _ in range(phases):
        if game.state.status is GameStatus.COMPLETED:
            break
        checked, menus = _check_phase(game)
        counts[game.state.phase_type] += checked
        ai = _ai_orders(game, rng)
        if game.state.phase_type is PhaseType.MOVEMENT:
            _, game = game.adjudicate(_menu_orders(menus, rng))
        else:
            _, game = game.adjudicate(ai)
    return counts


def test_legal_and_ai_orders_round_trip_through_every_phase_type():
    # Seeds picked to reach both a retreat and an adjustment phase within the
    # phase budget; the counts below fail loudly if a change stops that.
    totals = {t: 0 for t in PhaseType}
    for seed in (2, 4, 5):
        for phase_type, n in _play(seed, phases=24).items():
            totals[phase_type] += n
    assert totals[PhaseType.MOVEMENT] > 10_000
    assert totals[PhaseType.RETREAT] > 0
    assert totals[PhaseType.ADJUSTMENT] > 0


@settings(max_examples=5, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(seed=st.integers(min_value=0, max_value=2**32 - 1))
def test_round_trip_property_over_random_games(seed):
    counts = _play(seed, phases=6)
    assert counts[PhaseType.MOVEMENT] > 0
