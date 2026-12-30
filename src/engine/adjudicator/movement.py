"""Movement-phase adjudicator — a Kruijswijk fixed-point resolver.

This is the heart of the engine. It computes, for a set of movement-phase orders,
which moves succeed, which supports are cut, which convoys work, and which units
are dislodged — *order-independently* and correctly for the hard interdependent
cases (beleaguered garrison, head-to-head, circular movement, convoy paradoxes).

## The algorithm (Kruijswijk, "The Math of Adjudication")

Three predicates are resolved recursively:

- ``move_succeeds(m)``   — does move ``m`` advance its unit?
- ``support_given(s)``   — is support ``s`` effective (valid and not cut)?
- ``convoy_survives(c)`` — does convoying fleet ``c`` avoid dislodgement?

Each is memoized with a three-valued state (UNRESOLVED / GUESSING / RESOLVED).
When resolving a predicate re-enters an order already in GUESSING state, a
dependency cycle exists. The resolver then tries both truth values for the head
of the cycle; if the outcome is guess-independent it is taken directly, otherwise
the **backup rule** breaks the cycle and the head is resolved again from scratch:

- a cycle holding a convoying fleet and a support is a *convoy paradox* →
  **Szykman rule**: the convoys of the cycle's fleets are disrupted, so the
  armies they carry fail (``NO_CONVOY``) and cut nothing; a paradox met while
  resolving again disrupts its own fleets in turn (second-order paradoxes);
- any other cycle is *circular movement* → every move in it succeeds.

## Strength model

- **hold strength** of a province: 0 if empty or successfully vacated; else
  ``1 + valid uncut supports-to-hold`` (a unit that ordered a move but failed
  holds at strength 1, with no hold supports).
- **attack strength** of a move: 0 if its convoy path fails or it would dislodge
  a friendly unit that stays; else ``1 + supports`` (supports from the defender's
  own power don't count toward dislodging that defender).
- **defend strength** (head-to-head) / **prevent strength** (standoff):
  ``1 + supports`` with the usual exclusions.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from enum import Enum, auto
from typing import Optional

from engine.adjudicator.retreats import compute_retreat_options
from engine.map_loader import MapData
from engine.types import (
    Convoy,
    DislodgedUnit,
    GameState,
    Hold,
    Location,
    Move,
    Order,
    OrderResult,
    ProvinceType,
    Resolution,
    ResultCode,
    SupportHold,
    SupportMove,
    Unit,
    UnitKind,
)


class _S(Enum):
    UNRESOLVED = auto()
    GUESSING = auto()
    RESOLVED = auto()


@dataclass
class _Item:
    """One resolvable order (move / support / convoy) with its resolver state."""

    order: Order
    unit: Unit
    state: _S = _S.UNRESOLVED
    value: bool = False  # current guess / resolved truth
    seq: int = 0  # when its current resolution began (0: never by _resolve)


def adjudicate_movement(
    map: MapData, state: GameState, orders: list[Order]
) -> tuple[Resolution, GameState]:
    """Adjudicate one movement phase.

    Returns the per-order ``Resolution`` and the resulting ``GameState`` (units
    advanced, dislodged units recorded in ``dislodged``, standoff provinces in
    ``contested``).
    """
    return _Resolver(map, state, orders).run()


def convoy_route_possible(
    map: MapData,
    state: GameState,
    src: str,
    dst: str,
    *,
    through: Optional[str] = None,
    without: Optional[str] = None,
) -> bool:
    """Could the fleets on ``state`` convoy an army ``src`` -> ``dst`` (through the
    fleet in ``through``, if given; avoiding the fleet in ``without``, if given),
    whatever the orders? The adjudicator's own possible-route rule, for the order
    menus to offer exactly what it will not void."""
    return _Resolver(map, state, [])._possible_route(src, dst, through=through, without=without)


class _Resolver:
    def __init__(self, map: MapData, state: GameState, orders: list[Order]):
        self.map = map
        self.state = state

        # Map each unit's province to its order; fill implicit holds.
        self.order_by_prov: dict[str, Order] = {}
        self.unit_by_prov: dict[str, Unit] = {u.province: u for u in state.units}

        for o in orders:
            loc = _order_unit_loc(o)
            if loc is None:
                continue
            if loc.province in self.unit_by_prov:
                self.order_by_prov[loc.province] = o

        for prov, unit in self.unit_by_prov.items():
            if prov not in self.order_by_prov:
                self.order_by_prov[prov] = Hold(unit.power, unit.location)

        # Illegal orders (unreachable destination, invalid support/convoy) are
        # void: the unit holds, and the result is reported as VOID.
        self.void: set[str] = set()

        # Fleets in sea provinces, any power, any order: the only possible links
        # of a convoy route (a fleet on a coast never convoys). Whether a convoy
        # route is possible is decided from these, not from the orders.
        self._sea_fleets: dict[str, Location] = {
            u.province: u.location
            for u in state.units
            if u.kind is UnitKind.FLEET and map.province_type(u.province) is ProvinceType.WATER
        }
        self._route_reach_cache: dict[tuple[str, Optional[str]], frozenset[str]] = {}
        self._route_through_cache: dict[tuple[str, str, str, Optional[str]], bool] = {}

        # Build resolvable items keyed by province. A Move/Support/Convoy that is
        # not legal is treated as a hold (kept out of `items`) and marked void.
        self.items: dict[str, _Item] = {}
        for prov, o in self.order_by_prov.items():
            unit = self.unit_by_prov[prov]
            if isinstance(o, Move):
                if self._legal_move(o, unit):
                    self.items[prov] = _Item(o, unit)
                else:
                    self.void.add(prov)
            elif isinstance(o, Convoy):
                # A convoy order whose fleet cannot be on any possible route is
                # illegal (DATC 4.E.1): ignored, so it shows no intent (6.G.7).
                if self._possible_route(o.origin.province, o.dest.province, through=prov):
                    self.items[prov] = _Item(o, unit)
                else:
                    self.void.add(prov)
            elif isinstance(o, (SupportHold, SupportMove)):
                self.items[prov] = _Item(o, unit)

        self._deps: list[str] = []
        self._seq = 0
        # Convoying fleets whose convoy the Szykman rule disrupted: they carry no
        # army, though each still holds (and may be dislodged) like any fleet.
        self._disrupted: set[str] = set()

    # ------------------------------------------------------------------
    # Kruijswijk resolve wrapper
    # ------------------------------------------------------------------

    def _resolve(self, prov: str) -> bool:
        """Kruijswijk's ``Resolve``: the memoized, cycle-aware value of ``prov``.

        Every order read while it is ``GUESSING`` is appended to ``_deps``, so a
        result computed on a guess is never frozen as ``RESOLVED``. An order whose
        computation read guesses is the *head* of a cycle when none of those
        guesses started before it did (``seq``); otherwise the cycle reaches an
        order further up the call stack, and this order hands its first value up
        as a guess of its own. The head tries both guesses: one outcome is taken
        as it is, two go to the backup rule, after which the head is resolved
        again from scratch (Kruijswijk: ``return Resolve(nr)``).
        """
        item = self.items[prov]
        if item.state is _S.RESOLVED:
            return item.value
        if item.state is _S.GUESSING:
            # Every read of a guess is a dependency, even of an order already
            # listed: the caller's result rests on this guess, so it must not be
            # marked RESOLVED when its own computation returns.
            self._deps.append(prov)
            return item.value

        old_len = len(self._deps)
        self._seq += 1
        item.seq = self._seq
        item.value = False
        item.state = _S.GUESSING
        first = self._adjudicate(prov)

        if len(self._deps) == old_len:
            # No guess was read: the result is definitive. (Nothing else can
            # have resolved this order meanwhile: an order that read its guess
            # is listed, so no cycle below it had it as a member.)
            item.value = first
            item.state = _S.RESOLVED
            return first

        if self._reads_outer_guess(old_len, item.seq):
            # Part of a cycle whose head is further up: hand the value up.
            self._deps.append(prov)
            item.value = first
            return first

        # Head of a cycle: forget the members' guess-pass values and try the
        # other guess, so it propagates all the way round the loop.
        self._reset_deps(old_len)
        item.state = _S.GUESSING
        item.value = True
        second = self._adjudicate(prov)

        if self._reads_outer_guess(old_len, item.seq):
            # With this guess the cycle reaches an order further up: that
            # order's head decides, as for a non-head member above.
            self._deps.append(prov)
            item.value = second
            return second

        if first == second:
            # Guess-independent: the members are resolved again on demand.
            self._reset_deps(old_len)
            item.value = first
            item.state = _S.RESOLVED
            return first

        # Two outcomes: a paradox or circular movement. The backup rule fixes
        # part of the cycle, and everything else in it is resolved afresh.
        cycle = list(dict.fromkeys(self._deps[old_len:]))
        self._reset_deps(old_len)
        self._backup_rule(cycle)
        return self._resolve(prov)

    def _reads_outer_guess(self, old_len: int, seq: int) -> bool:
        """Did the computation that started at ``_deps[old_len]`` read a guess
        begun before the order numbered ``seq`` (one further up the stack)?"""
        return any(self.items[p].seq < seq for p in self._deps[old_len:])

    def _reset_deps(self, old_len: int) -> None:
        """Set every order listed from ``old_len`` on back to UNRESOLVED and drop
        them from the dependency list."""
        for p in self._deps[old_len:]:
            self.items[p].state = _S.UNRESOLVED
        del self._deps[old_len:]

    def _backup_rule(self, cycle: list[str]) -> None:
        """Break a cycle that has two outcomes; every member is UNRESOLVED.

        A cycle that holds a convoying fleet and a support is a *convoy paradox*.
        The Szykman rule applies: the convoys of the cycle's fleets are disrupted
        (``_disrupted``), so an army that needs them fails, cuts no support and is
        reported ``NO_CONVOY``; nothing else is decided, and the caller resolves
        the cycle again on that basis. Each step disrupts at least one more fleet,
        and a disrupted fleet is never read again, so this ends.

        Any other cycle is *circular movement*: every move in it succeeds. A cycle
        always holds a move, since supports and convoys read only moves.
        """
        fleets = [
            p for p in cycle
            if isinstance(self.items[p].order, Convoy) and p not in self._disrupted
        ]
        has_support = any(
            isinstance(self.items[p].order, (SupportHold, SupportMove)) for p in cycle
        )
        if fleets and has_support:
            self._disrupted.update(fleets)
            return
        for p in cycle:
            item = self.items[p]
            if isinstance(item.order, Move):
                item.value = True
                item.state = _S.RESOLVED

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def _adjudicate(self, prov: str) -> bool:
        o = self.items[prov].order
        if isinstance(o, Move):
            return self._move_succeeds(o)
        if isinstance(o, (SupportHold, SupportMove)):
            return self._support_given(o)
        if isinstance(o, Convoy):
            return self._convoy_survives(o)
        return False

    # ------------------------------------------------------------------
    # Move resolution
    # ------------------------------------------------------------------

    def _move_succeeds(self, m: Move) -> bool:
        if self._uses_convoy(m) and not self._convoy_path_works(m):
            return False

        dst = m.dest.province
        src = m.unit.province
        attack = self._attack_strength(m)
        if attack <= 0:
            return False

        # Standoff: any other move into dst with prevent strength >= our attack
        # bounces us.
        for other_prov, item in self.items.items():
            if other_prov == src:
                continue
            o = item.order
            if isinstance(o, Move) and o.dest.province == dst:
                if self._prevent_strength(o) >= attack:
                    return False

        occ = self.unit_by_prov.get(dst)
        if occ is None:
            return True

        hh = self._head_to_head_opponent(m)
        if hh is not None:
            # A unit can never dislodge one of its own, even head-to-head.
            if occ.power == m.power:
                return False
            # Head-to-head: beat the opposing move's defend strength.
            if self._defend_strength(hh) >= attack:
                return False
            return True

        # Occupant not in a head-to-head with us: it either vacates or stays.
        if self._vacates(dst):
            return True
        # Occupant stays: must exceed its hold strength and not be our own unit.
        if occ.power == m.power:
            return False
        if self._hold_strength(dst) >= attack:
            return False
        return True

    def _vacates(self, prov: str) -> bool:
        """True if the unit in ``prov`` successfully moves elsewhere (not h2h)."""
        item = self.items.get(prov)
        if item is None or not isinstance(item.order, Move):
            return False
        mv = item.order
        # A unit in a head-to-head battle does not "vacate" for a third party.
        if self._head_to_head_opponent(mv) is not None:
            return self._resolve(prov)
        return self._resolve(prov)

    # ------------------------------------------------------------------
    # Strengths
    # ------------------------------------------------------------------

    def _supports_for_move(self, m: Move) -> list[SupportMove]:
        out: list[SupportMove] = []
        for item in self.items.values():
            o = item.order
            if (
                isinstance(o, SupportMove)
                and o.origin.province == m.unit.province
                and o.dest.province == m.dest.province
                and self._coast_compatible(o.dest.coast, self._move_dest_coast(m))
            ):
                out.append(o)
        return out

    def _move_dest_coast(self, m: Move) -> Optional[str]:
        """The coast the move actually goes to: the written one, or the sole coast
        a fleet can reach when the order names none (6.B.2). A support naming a
        different coast does not match the move (6.B.9)."""
        unit = self.unit_by_prov.get(m.unit.province)
        if unit is None:
            return m.dest.coast
        return _move_dest_location(m, unit, self.map).coast

    @staticmethod
    def _coast_compatible(support_coast: Optional[str], move_coast: Optional[str]) -> bool:
        """A support whose named dest coast contradicts the move's is void."""
        if support_coast is None or move_coast is None:
            return True
        return support_coast == move_coast

    def _support_has_target(self, s: Order) -> bool:
        """True if the support refers to a real order/unit (else it is void)."""
        if isinstance(s, SupportMove):
            for item in self.items.values():
                m = item.order
                if (
                    isinstance(m, Move)
                    and m.unit.province == s.origin.province
                    and m.dest.province == s.dest.province
                    and self._coast_compatible(s.dest.coast, self._move_dest_coast(m))
                ):
                    return True
            return False
        if isinstance(s, SupportHold):
            occ = self.unit_by_prov.get(s.target.province)
            return occ is not None
        return True

    def _supports_for_hold(self, prov: str) -> list[SupportHold]:
        out: list[SupportHold] = []
        for item in self.items.values():
            o = item.order
            if isinstance(o, SupportHold) and o.target.province == prov:
                out.append(o)
        return out

    def _attack_strength(self, m: Move) -> int:
        if self._uses_convoy(m) and not self._convoy_path_works(m):
            return 0
        dst = m.dest.province
        occ = self.unit_by_prov.get(dst)
        # Does an occupant remain in dst that this move must dislodge?
        remains = occ is not None and not self._vacates(dst)
        if remains and occ is not None and occ.power == m.power:
            return 0
        strength = 1
        for s in self._supports_for_move(m):
            if remains and occ is not None and s.power == occ.power:
                continue  # can't support dislodging a unit of its own power
            if self._resolve(s.unit.province):
                strength += 1
        return strength

    def _hold_strength(self, prov: str) -> int:
        occ = self.unit_by_prov.get(prov)
        if occ is None:
            return 0
        item = self.items.get(prov)
        if item is not None and isinstance(item.order, Move):
            # Ordered to move: strength 0 if it left, else 1 (no hold supports).
            return 0 if self._resolve(prov) else 1
        strength = 1
        for s in self._supports_for_hold(prov):
            if self._resolve(s.unit.province):
                strength += 1
        return strength

    def _defend_strength(self, m: Move) -> int:
        strength = 1
        for s in self._supports_for_move(m):
            if self._resolve(s.unit.province):
                strength += 1
        return strength

    def _prevent_strength(self, m: Move) -> int:
        if self._uses_convoy(m) and not self._convoy_path_works(m):
            return 0
        # A move that loses its head-to-head cannot prevent others.
        hh = self._head_to_head_opponent(m)
        if hh is not None and self._resolve(hh.unit.province):
            # opponent moved into our source — we are dislodged and prevent nothing
            if self._resolve(m.unit.province) is False:
                return 0
        strength = 1
        for s in self._supports_for_move(m):
            if self._resolve(s.unit.province):
                strength += 1
        return strength

    # ------------------------------------------------------------------
    # Support resolution
    # ------------------------------------------------------------------

    def _support_is_void(self, s: Order, *, count_own_unit_rule: bool = True) -> bool:
        """A support is void (never given, reported VOID) if it is geometrically
        illegal, refers to no real order, would help dislodge a *holding* unit of
        the supporter's own power (6.D.10/12/13 — but a support of an attack on an
        own unit that is itself ordered to move is reported OK when it served other
        means: it was decisive against another attacker on that province, 6.E.12),
        supports a convoyed move that no possible route could carry without the
        supporting fleet (6.D.31), or is a hold-support of a unit that is ordered
        to move (6.D.7/8/25).

        The own-unit rule decides the reported code only; ``_support_given`` passes
        ``count_own_unit_rule=False``. Whether the own unit stays depends on this very
        support (it can decide the head-to-head that unit is in), so using the rule for
        strength made the outcome depend on submission order. For strength, DATC only
        excludes such a support from the attack on the own unit (``_attack_strength``).
        """
        assert isinstance(s, (SupportHold, SupportMove))
        if not self._support_valid(s) or not self._support_has_target(s):
            return True
        if isinstance(s, SupportMove) and count_own_unit_rule:
            occ = self.unit_by_prov.get(s.dest.province)
            if (
                occ is not None
                and occ.power == s.power
                and not self._vacates(s.dest.province)
            ):
                # The own unit at the destination stays, so this support would
                # help dislodge it: void (6.D.10/11/12/13, 6.E.2/3/6/7/8/10) --
                # UNLESS that unit is itself ordered to move out and the support
                # served other means (6.E.12): it was given and was what stopped
                # another attacker on the same destination. A unit that actually
                # vacates (circular movement, 6.C.2) is not being dislodged at all.
                dst_item = self.items.get(s.dest.province)
                occ_moving = dst_item is not None and isinstance(dst_item.order, Move)
                if not (occ_moving and self._support_decisive_elsewhere(s)):
                    return True
        if isinstance(s, SupportMove):
            # A fleet cannot convoy and support at once: a support of a convoyed
            # move is impossible when every possible route runs through the
            # supporting fleet itself (DATC 6.D.31).
            tgt_item = self.items.get(s.origin.province)
            if (
                tgt_item is not None
                and isinstance(tgt_item.order, Move)
                and self._uses_convoy(tgt_item.order)
                and not self._possible_route(
                    s.origin.province, s.dest.province, without=s.unit.province
                )
            ):
                return True
        if isinstance(s, SupportHold):
            # A unit ordered a *legal* move cannot receive hold support (6.D.7/8/25);
            # an illegal/ignored move leaves the unit holding, so support is fine
            # (6.D.28/29).
            tgt_item = self.items.get(s.target.province)
            if tgt_item is not None and isinstance(tgt_item.order, Move):
                return True
        return False

    def _support_decisive_elsewhere(self, s: SupportMove) -> bool:
        """True if ``s`` was given and the supports of its power for the supported
        move, the ones aimed at that power's own unit, stopped another move:

        - prevent strength (6.E.12): another move into the destination has an attack
          strength that the supported move's prevent strength bounces, but would beat
          it without those supports;
        - defend strength (a head-to-head): the own unit's move back into the
          supported unit's province bounces only because those supports raise the
          supported move's defend strength.

        In both, no third move into that province may bounce the stopped move anyway.

        The supports count as a group: two of them that only together stop the move
        both served other means. A move that bounces with or without them does not
        count (6.E.8, 6.E.10). Reporting only (it reads resolved results).
        """
        if not self._resolve(s.unit.province):
            return False
        supported = self.items.get(s.origin.province)
        if supported is None or not isinstance(supported.order, Move):
            return False
        m = supported.order
        # Strength the supports of the own unit's power add to ``m``.
        own = sum(
            1
            for sp in self._supports_for_move(m)
            if sp.power == s.power and self._resolve(sp.unit.province)
        )
        prevent = self._prevent_strength(m)
        if prevent > 0:  # a failed convoy prevents nothing, so the support stops no one
            for prov, item in self.items.items():
                o = item.order
                if not (
                    isinstance(o, Move)
                    and o.dest.province == s.dest.province
                    and prov != s.origin.province
                ):
                    continue
                attack = self._attack_strength(o)
                if prevent - own < attack <= prevent and self._beats_other_moves(
                    o, attack, s.origin.province
                ):
                    return True
        hh = self._head_to_head_opponent(m)
        if hh is None:
            return False
        attack = self._attack_strength(hh)
        defend = self._defend_strength(m)
        return defend - own < attack <= defend and self._beats_other_moves(
            hh, attack, m.unit.province
        )

    def _beats_other_moves(self, o: Move, attack: int, besides: str) -> bool:
        """True if ``attack`` beats the prevent strength of every move into ``o``'s
        destination other than ``o`` and the move from ``besides``. Without the
        supports that stopped it, ``o`` must still win that standoff, or it bounces
        either way (``_support_decisive_elsewhere``)."""
        return all(
            self._prevent_strength(item.order) < attack
            for prov, item in self.items.items()
            if isinstance(item.order, Move)
            and item.order.dest.province == o.dest.province
            and prov not in (besides, o.unit.province)
        )

    def _support_given(self, s: Order) -> bool:
        assert isinstance(s, (SupportHold, SupportMove))
        supp_prov = s.unit.province
        if self._support_is_void(s, count_own_unit_rule=False):
            return False

        exempt = s.dest.province if isinstance(s, SupportMove) else None
        supported_unit_prov = (
            s.origin.province if isinstance(s, SupportMove) else s.target.province
        )

        for prov, item in self.items.items():
            o = item.order
            if not isinstance(o, Move):
                continue
            if o.dest.province != supp_prov:
                continue
            if prov == supported_unit_prov:
                continue  # the supported unit doesn't cut its own support
            if o.power == s.power:
                continue  # a unit cannot cut the support of its own country (6.D.20)
            if self._uses_convoy(o) and not self._convoy_path_works(o):
                continue  # a disrupted convoy attack doesn't cut
            if prov == exempt:
                # Attack from the province supported against cuts only by dislodging.
                if self._resolve(prov):
                    return False
                continue
            return False  # cut
        return True

    def _support_valid(self, s: Order) -> bool:
        assert isinstance(s, (SupportHold, SupportMove))
        supporter = self.unit_by_prov.get(s.unit.province)
        if supporter is None:
            return False
        target_prov = (
            s.dest.province if isinstance(s, SupportMove) else s.target.province
        )
        # The supporter must be able to move into the supported province.
        if supporter.kind is UnitKind.ARMY:
            return target_prov in self.map.army_moves(s.unit.province)
        # Fleet: reach is from the coast the fleet actually stands on (the board
        # unit's), not the order's location, which may omit the coast.
        return any(
            dest.province == target_prov
            for dest in self.map.fleet_moves(supporter.location)
        )

    # ------------------------------------------------------------------
    # Convoys
    # ------------------------------------------------------------------

    def _convoy_survives(self, c: Convoy) -> bool:
        """The Convoy item's predicate: its fleet is not dislodged. Other code
        reads it only through ``_resolve`` (``_convoy_path_works`` does), so the
        convoying fleet takes part in dependency cycles like any other order."""
        return not self._is_dislodged(c.unit.province)

    def _convoyed_move(self, c: Convoy) -> Optional[Move]:
        """The army move this convoy carries: the legal Move from its origin to its
        destination that actually goes by convoy (``_uses_convoy``). ``None`` when
        there is no such move, or when the army walks there instead (a foreign
        convoy without VIA, adjudication.md §6): the convoy then carried nothing.
        Reporting only; adjudication reads ``_uses_convoy`` on the move itself."""
        item = self.items.get(c.origin.province)
        if item is None:
            return None
        m = item.order
        if (
            isinstance(m, Move)
            and m.dest.province == c.dest.province
            and self._uses_convoy(m)
        ):
            return m
        return None

    def _legal_move(self, m: Move, unit: Unit) -> bool:
        """Is ``m`` a legal move for ``unit`` (reachable destination)?"""
        dst = m.dest.province
        if dst == m.unit.province:
            return False
        if unit.kind is UnitKind.FLEET:
            if self.map.province_type(dst) is ProvinceType.LAND:
                return False
            reachable = {
                d.coast for d in self.map.fleet_moves(unit.location) if d.province == dst
            }
            if not reachable:
                return False
            if m.dest.coast is not None:
                return m.dest.coast in reachable
            # No coast named: legal only if unambiguous.
            return reachable == {None} or len(reachable) == 1
        # Army:
        if self.map.province_type(dst) is ProvinceType.WATER:
            return False
        if self._uses_convoy(m):
            # Convoyed army move: endpoints must both be coastal land, and — when
            # the destination is not adjacent — the board must allow a convoy: a
            # possible route of sea fleets, whatever they are ordered (DATC 4.E.1).
            # Without one the order is illegal/ignored (6.D.32, 6.F.1); with one it
            # is a real move even if no fleet convoys it, so the unit can receive
            # no hold support (6.D.8).
            if not (
                self.map.province_type(dst) is ProvinceType.COAST
                and self.map.province_type(m.unit.province) is ProvinceType.COAST
            ):
                return False
            adjacent = dst in self.map.army_moves(m.unit.province)
            return adjacent or self._possible_route(m.unit.province, dst)
        return dst in self.map.army_moves(m.unit.province)

    def _uses_convoy(self, m: Move) -> bool:
        u = self.unit_by_prov.get(m.unit.province)
        if u is None or u.kind is UnitKind.FLEET:
            return False
        if m.dest.province not in self.map.army_moves(m.unit.province):
            return True  # non-adjacent army move must be convoyed
        # Adjacent move. An explicit VIA is honoured only when a convoy is
        # actually on offer; with no convoy ordered the army goes by land
        # (DATC 6.G.8). Without VIA, the army's own power's convoy order is
        # intent enough (DATC 4.A.3 choice d); 6.G.7's impossible convoy is
        # already VOID, so it lends none.
        if m.via_convoy:
            # Explicit VIA: the mover consented, so any power's convoy chain
            # carries it (DATC 6.G.10/6.G.14).
            return self._has_convoy_order(m, same_power_only=False)
        # No VIA: only the army's OWN convoy counts — a foreign fleet cannot
        # "kidnap" the army (DATC 6.G.2/6.G.4/6.G.7).
        return self._has_convoy_order(m, same_power_only=True)

    def _has_convoy_order(self, m: Move, *, same_power_only: bool) -> bool:
        for item in self.items.values():
            o = item.order
            if not isinstance(o, Convoy):
                continue
            if same_power_only and o.power != m.power:
                continue
            # A Convoy in `items` is on a possible route, so its fleet is at sea.
            if o.origin.province == m.unit.province and o.dest.province == m.dest.province:
                return True
        return False

    def _convoy_path_works(self, m: Move) -> bool:
        """BFS from src to dst over surviving convoying fleets for this move."""
        src, dst = m.unit.province, m.dest.province
        fleets: dict[str, Location] = {}
        for item in self.items.values():
            o = item.order
            if isinstance(o, Convoy) and o.origin.province == src and o.dest.province == dst:
                if o.unit.province in self._disrupted:
                    continue  # Szykman: a paradox disrupted this convoy
                if self._resolve(o.unit.province):
                    fleets[o.unit.province] = o.unit
        if not fleets:
            return False

        # Convoying fleets adjacent to the source coast start the BFS.
        seen: set[str] = set()
        queue: deque[str] = deque()
        for fp, floc in fleets.items():
            if self._fleet_touches(floc, src):
                queue.append(fp)
                seen.add(fp)
        while queue:
            here = queue.popleft()
            hloc = fleets[here]
            if self._fleet_touches(hloc, dst):
                return True
            for nxt_p, nxt_loc in fleets.items():
                if nxt_p in seen:
                    continue
                if self.map.is_adjacent(hloc, nxt_loc, UnitKind.FLEET):
                    seen.add(nxt_p)
                    queue.append(nxt_p)
        return False

    def _route_reach(self, end: str, without: Optional[str] = None) -> frozenset[str]:
        """Sea fleets a chain of sea fleets can reach from a fleet touching ``end``.

        BFS over ``_sea_fleets`` (any power, any order), started at every sea
        fleet adjacent to province ``end``, skipping the fleet in ``without``.
        Depends only on the board, not on the orders, so it is memoized.
        """
        key = (end, without)
        cached = self._route_reach_cache.get(key)
        if cached is not None:
            return cached
        fleets = {p: loc for p, loc in self._sea_fleets.items() if p != without}
        seen = {p for p, loc in fleets.items() if self._fleet_touches(loc, end)}
        queue: deque[str] = deque(sorted(seen))
        while queue:
            here = fleets[queue.popleft()]
            for nxt_p, nxt_loc in fleets.items():
                if nxt_p not in seen and self.map.is_adjacent(here, nxt_loc, UnitKind.FLEET):
                    seen.add(nxt_p)
                    queue.append(nxt_p)
        reach = frozenset(seen)
        self._route_reach_cache[key] = reach
        return reach

    def _possible_route(
        self,
        src: str,
        dst: str,
        *,
        through: Optional[str] = None,
        without: Optional[str] = None,
    ) -> bool:
        """Could the board convoy an army from ``src`` to ``dst``, whatever the orders?

        A possible route is a chain of fleets in sea provinces (any power, any
        order), no fleet visited twice, that starts at a fleet touching ``src``
        and ends at one touching ``dst``. With ``through``, the chain must pass
        the fleet in that province; with ``without``, it must avoid the fleet in
        that province.

        Without ``through``, a chain from each end meets exactly where a route
        exists (a walk between two fleets shortens to a simple path). With it,
        reaching the fleet from both ends is not enough -- the two halves may
        share a fleet (NTH - SKA - NTH) -- so ``_simple_route_through`` searches
        for halves that share none.
        """
        from_src = self._route_reach(src, without)
        from_dst = self._route_reach(dst, without)
        if through is None:
            return not from_src.isdisjoint(from_dst)
        if through not in from_src or through not in from_dst:
            return False
        return self._simple_route_through(src, dst, through, without)

    def _simple_route_through(
        self, src: str, dst: str, through: str, without: Optional[str]
    ) -> bool:
        """Is there a fleet chain ``src`` -> ``through`` -> ``dst`` visiting no fleet twice?

        Depth-first over the simple paths from ``through`` back to a fleet
        touching ``src`` (stopping at the first such fleet: a longer path only
        blocks more), and for each, a breadth-first search from ``through`` to a
        fleet touching ``dst`` that avoids that path. Fleets lie in sea
        provinces, so no chain can pass through ``src`` or ``dst`` themselves.
        Neighbours are visited in sorted order, so the search is deterministic;
        the sea has at most 19 fleets, so it is small.
        """
        key = (src, dst, through, without)
        cached = self._route_through_cache.get(key)
        if cached is not None:
            return cached
        fleets = {p: loc for p, loc in self._sea_fleets.items() if p != without}
        links = {
            p: sorted(
                q for q, qloc in fleets.items()
                if q != p and self.map.is_adjacent(loc, qloc, UnitKind.FLEET)
            )
            for p, loc in fleets.items()
        }
        touches_src = {p for p, loc in fleets.items() if self._fleet_touches(loc, src)}
        touches_dst = {p for p, loc in fleets.items() if self._fleet_touches(loc, dst)}

        def onward(blocked: set[str]) -> bool:
            seen = {through}
            queue: deque[str] = deque([through])
            while queue:
                here = queue.popleft()
                if here in touches_dst:
                    return True
                for nxt in links[here]:
                    if nxt not in seen and nxt not in blocked:
                        seen.add(nxt)
                        queue.append(nxt)
            return False

        def back(here: str, path: set[str]) -> bool:
            if here in touches_src:
                return onward(path - {through})
            for nxt in links[here]:
                if nxt not in path:
                    path.add(nxt)
                    found = back(nxt, path)
                    path.discard(nxt)
                    if found:
                        return True
            return False

        result = back(through, {through})
        self._route_through_cache[key] = result
        return result

    def _fleet_touches(self, floc: Location, province: str) -> bool:
        """True if a fleet at ``floc`` is adjacent to ``province`` (any coast)."""
        return any(d.province == province for d in self.map.fleet_moves(floc))

    # ------------------------------------------------------------------
    # Dislodgement
    # ------------------------------------------------------------------

    def _is_dislodged(self, prov: str) -> bool:
        """True if some move into ``prov`` succeeds and the unit did not vacate."""
        occ = self.unit_by_prov.get(prov)
        if occ is None:
            return False
        if self._vacates(prov):
            return False
        for other_prov, item in self.items.items():
            o = item.order
            if not isinstance(o, Move) or o.dest.province != prov:
                continue
            if self._resolve(other_prov):
                return True
        return False

    def _head_to_head_opponent(self, m: Move) -> Optional[Move]:
        """The opposing move if ``m`` is in a direct (non-convoyed) head-to-head."""
        if self._uses_convoy(m):
            return None
        dst_item = self.items.get(m.dest.province)
        if dst_item is None or not isinstance(dst_item.order, Move):
            return None
        opp = dst_item.order
        if opp.dest.province != m.unit.province:
            return None
        if self._uses_convoy(opp):
            return None
        return opp

    # ------------------------------------------------------------------
    # Assemble results
    # ------------------------------------------------------------------

    def run(self) -> tuple[Resolution, GameState]:
        # Resolve every resolvable order.
        for prov in list(self.items):
            self._deps.clear()
            self._resolve(prov)

        results: list[OrderResult] = []
        surviving: dict[str, Unit] = {}
        dislodged_units: list[Unit] = []
        contested: set[str] = set()

        # Which provinces are being successfully moved into.
        incoming: dict[str, list[str]] = {}
        for prov, item in self.items.items():
            o = item.order
            if isinstance(o, Move):
                target = o.dest.province
                if item.value:
                    incoming.setdefault(target, []).append(prov)

        # Place surviving units.
        for prov, unit in self.unit_by_prov.items():
            item = self.items.get(prov)
            if item is not None and isinstance(item.order, Move) and item.value:
                new_loc = _move_dest_location(item.order, unit, self.map)
                surviving[item.order.dest.province] = Unit(unit.kind, unit.power, new_loc)
            else:
                if self._is_dislodged(prov):
                    dislodged_units.append(unit)
                else:
                    surviving[prov] = unit

        # Standoff provinces: two or more moves into a province all failed, and it is
        # empty after resolution -- including one whose own unit moved out this turn.
        # Only a move with prevent strength contested the province: a convoyed army
        # whose convoy failed never reached it, so it stood nothing off.
        move_targets: dict[str, list[str]] = {}
        for prov, item in self.items.items():
            o = item.order
            if isinstance(o, Move) and self._prevent_strength(o) > 0:
                move_targets.setdefault(o.dest.province, []).append(prov)
        for target, srcs in move_targets.items():
            if len(srcs) >= 2 and not any(self.items[s].value for s in srcs):
                if target not in surviving:
                    contested.add(target)

        # Precompute each dislodged unit's attacker-origin and legal retreat set
        # against POST-resolution occupancy (retreats.py is authoritative).
        occupied = frozenset(surviving)
        dislodged_info: dict[str, DislodgedUnit] = {}
        for unit in dislodged_units:
            attacker_origin = self._attacker_origin(unit.province)
            retreats = compute_retreat_options(
                self.map, unit, attacker_origin, occupied, contested
            )
            dislodged_info[unit.province] = DislodgedUnit(
                unit=unit, attacker_origin=attacker_origin, retreats=retreats
            )

        # Build per-order results.
        for prov, item in self.items.items():
            o = item.order
            unit = item.unit
            dislodged = self._is_dislodged(prov) and not (
                isinstance(o, Move) and item.value
            )
            if isinstance(o, Move):
                if item.value:
                    code = ResultCode.OK
                elif self._uses_convoy(o) and not self._convoy_path_works(o):
                    code = ResultCode.NO_CONVOY
                else:
                    code = ResultCode.BOUNCE
            elif isinstance(o, (SupportHold, SupportMove)):
                if self._support_is_void(o):
                    code = ResultCode.VOID
                elif item.value:
                    code = ResultCode.OK
                else:
                    code = ResultCode.CUT
            elif isinstance(o, Convoy):
                carried = self._convoyed_move(o)
                if carried is None:
                    # No army move to convoy (6.D.27), or the army walked.
                    code = ResultCode.VOID
                elif not item.value:
                    code = ResultCode.DISLODGED
                elif prov in self._disrupted or self._convoy_path_works(carried):
                    # A fleet whose convoy a paradox disrupted did all it was
                    # ordered to (DATC 6.F.16 to 6.F.18): OK, though no army crossed.
                    code = ResultCode.OK
                else:
                    # Fleet survived but its convoy chain is broken elsewhere
                    # (a sibling fleet was dislodged): report NO_CONVOY. A merely
                    # bounced army over an intact path stays OK.
                    code = ResultCode.NO_CONVOY
            else:
                code = ResultCode.OK
            retreats = (
                dislodged_info[prov].retreats if dislodged and prov in dislodged_info else ()
            )
            results.append(
                OrderResult(order=o, result=code, dislodged=dislodged, retreat_options=retreats)
            )

        # Hold orders and void (illegal) orders: the unit holds; success unless
        # dislodged. A void order is reported VOID even when it survives.
        for prov, unit in self.unit_by_prov.items():
            if prov in self.items:
                continue
            o = self.order_by_prov[prov]
            dislodged = self._is_dislodged(prov)
            retreats = (
                dislodged_info[prov].retreats if dislodged and prov in dislodged_info else ()
            )
            if prov in self.void:
                code = ResultCode.VOID  # illegal order: report VOID even if dislodged
            elif dislodged:
                code = ResultCode.DISLODGED
            else:
                code = ResultCode.OK
            results.append(
                OrderResult(order=o, result=code, dislodged=dislodged, retreat_options=retreats)
            )

        new_state = GameState(
            year=self.state.year,
            season=self.state.season,
            phase_type=self.state.phase_type,
            units=frozenset(surviving.values()),
            ownership=dict(self.state.ownership),
            dislodged=tuple(dislodged_info[p] for p in sorted(dislodged_info)),
            contested=frozenset(contested),
        )
        return Resolution(tuple(results)), new_state

    def _attacker_origin(self, prov: str) -> Optional[str]:
        """Province the successful dislodging attacker of ``prov`` moved from.

        ``None`` when the dislodging attack was convoyed — a convoyed attacker
        crosses no shared border, so its origin does not block the retreat
        (DATC 6.H). At most one attacker can succeed into a province.
        """
        for src, item in self.items.items():
            o = item.order
            if isinstance(o, Move) and o.dest.province == prov and item.value:
                if self._uses_convoy(o):
                    return None
                return src
        return None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _order_unit_loc(o: Order) -> Optional[Location]:
    return getattr(o, "unit", None)


def _move_dest_location(m: Move, unit: Unit, map: MapData) -> Location:
    """Resolve the destination Location a moving unit ends up at (coast-correct)."""
    if unit.kind is UnitKind.ARMY:
        return Location(m.dest.province, None)
    # Fleet: keep an explicit coast, or infer the sole reachable coast when the
    # order left it unspecified (legal only when unambiguous — see _legal_move).
    if m.dest.coast is not None:
        return m.dest
    reachable = {
        d.coast for d in map.fleet_moves(unit.location) if d.province == m.dest.province
    }
    reachable.discard(None)
    if len(reachable) == 1:
        return Location(m.dest.province, next(iter(reachable)))
    return Location(m.dest.province, None)
