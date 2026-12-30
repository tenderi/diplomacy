"""Driver-authored mechanics tests exercising the resolver's hard paths:
circular movement, head-to-head, beleaguered garrison, convoy + disruption.

These pin the cycle-detection / backup-rule and convoy-path machinery before the
full DATC sections are authored.
"""

from __future__ import annotations

import pytest

from engine.types import ResultCode
from tests.datc.harness import Harness

pytestmark = pytest.mark.datc


def test_three_army_circular_movement_succeeds():
    # A cycle of three land moves with no external attacker all succeed.
    h = Harness()
    h.units("RUSSIA", "A MOS", "A UKR", "A WAR")
    h.orders("RUSSIA", "A MOS - UKR", "A UKR - WAR", "A WAR - MOS")
    h.adjudicate()
    h.assert_success("A MOS")
    h.assert_success("A UKR")
    h.assert_success("A WAR")
    assert h.unit_powers_at("UKR") == "RUSSIA"
    assert h.unit_powers_at("WAR") == "RUSSIA"
    assert h.unit_powers_at("MOS") == "RUSSIA"


def test_head_to_head_both_bounce():
    # Two equal-strength units swapping provinces both bounce (no swap).
    h = Harness()
    h.units("FRANCE", "A PAR")
    h.units("GERMANY", "A BUR")
    h.orders("FRANCE", "A PAR - BUR")
    h.orders("GERMANY", "A BUR - PAR")
    h.adjudicate()
    h.assert_bounce("A PAR")
    h.assert_bounce("A BUR")
    h.assert_not_dislodged("A PAR")
    h.assert_not_dislodged("A BUR")


def test_head_to_head_supported_side_wins():
    # Supported side of a head-to-head dislodges the other.
    h = Harness()
    h.units("FRANCE", "A PAR", "A GAS")
    h.units("GERMANY", "A BUR")
    h.orders("FRANCE", "A PAR - BUR", "A GAS S A PAR - BUR")
    h.orders("GERMANY", "A BUR - PAR")
    h.adjudicate()
    h.assert_success("A PAR")
    h.assert_dislodged("A BUR")


def test_beleaguered_garrison_holds():
    # Two equally-supported attackers on Holland stand each other off; the
    # defender survives (classic beleaguered garrison).
    h = Harness()
    h.units("ENGLAND", "F NTH", "F HEL")  # attack + support from the sea
    h.units("GERMANY", "A RUH", "A KIE")  # attack + support from the land
    h.units("FRANCE", "A HOL")            # the garrison
    h.orders("ENGLAND", "F NTH - HOL", "F HEL S F NTH - HOL")
    h.orders("GERMANY", "A RUH - HOL", "A KIE S A RUH - HOL")
    h.orders("FRANCE", "A HOL H")
    h.adjudicate()
    h.assert_bounce("F NTH")
    h.assert_bounce("A RUH")
    h.assert_not_dislodged("A HOL")


def test_simple_convoy_succeeds():
    h = Harness()
    h.units("ENGLAND", "A LON", "F NTH")
    h.orders("ENGLAND", "A LON - NWY", "F NTH C A LON - NWY")
    h.adjudicate()
    h.assert_success("A LON")
    assert h.unit_powers_at("NWY") == "ENGLAND"


def test_convoy_disrupted_by_dislodging_the_fleet():
    # The convoying fleet is dislodged, so the army's convoy fails (NO_CONVOY).
    h = Harness()
    h.units("ENGLAND", "A LON", "F NTH")
    h.units("GERMANY", "F SKA", "F DEN")
    h.orders("ENGLAND", "A LON - NWY", "F NTH C A LON - NWY")
    h.orders("GERMANY", "F SKA - NTH", "F DEN S F SKA - NTH")
    h.adjudicate()
    h.assert_dislodged("F NTH")
    from engine.types import ResultCode
    h.assert_result("A LON", ResultCode.NO_CONVOY)
    h.assert_empty("NWY")


def _fleet_dislodged_from_bothnia() -> Harness:
    h = Harness()
    h.units("RUSSIA", "F BOT")
    h.units("GERMANY", "F BAL", "F SWE")
    h.orders("GERMANY", "F BAL - BOT", "F SWE S F BAL - BOT")
    h.adjudicate()
    h.assert_dislodged("F BOT")
    assert h.retreat_options_at("BOT") == {"FIN", "LVN", "STP"}
    return h


def test_a_fleet_retreats_onto_the_coast_it_can_reach():
    h = _fleet_dislodged_from_bothnia()
    h.retreats("RUSSIA", "F BOT R STP/SC")
    h.adjudicate_retreats()
    h.assert_retreat_ok("F BOT")
    assert h.retreat_state.unit_at("STP").location.coast == "SC"


def test_a_fleet_retreat_naming_the_unreachable_coast_disbands():
    h = _fleet_dislodged_from_bothnia()
    h.retreats("RUSSIA", "F BOT R STP/NC")
    h.adjudicate_retreats()
    h.assert_disbanded("F BOT")
    assert h.final_at("STP") is None


def test_a_fleet_retreat_naming_no_coast_takes_the_only_reachable_one():
    # BOT touches only STP/SC, so ``R STP`` is unambiguous, as ``F BOT - STP`` is.
    h = _fleet_dislodged_from_bothnia()
    h.retreats("RUSSIA", "F BOT R STP")
    h.adjudicate_retreats()
    h.assert_retreat_ok("F BOT")
    assert h.retreat_state.unit_at("STP").location.coast == "SC"


@pytest.mark.parametrize("reverse", [False, True])
def test_a_support_against_ones_own_moving_unit_still_defends_head_to_head(reverse):
    """Found by the determinism property: the result used to depend on submission order.

    French A SYR and Austrian A ARM swap head-to-head. Russia supports SYR -> ARM; France
    itself supports ARM -> SYR. By DATC strengths: SYR -> ARM attacks with 2 against ARM's
    defend strength of 2 (the French support counts for defence) and bounces; ARM -> SYR
    then attacks a French unit that stays, the French support does not count against it,
    and 1 vs 1 bounces too. Nobody is dislodged. The engine used to call the French
    support void whenever SYR stayed -- and whether SYR stays hinges on that support.
    For strength it is now always given; the VOID code is reporting only.
    """
    h = Harness()
    h.units("FRANCE", "A SYR", "A SMY")
    h.units("AUSTRIA", "A ARM")
    h.units("RUSSIA", "A SEV")
    orders = [("FRANCE", "A SYR - ARM"), ("FRANCE", "A SMY S A ARM - SYR"),
              ("AUSTRIA", "A ARM - SYR"), ("RUSSIA", "A SEV S A SYR - ARM")]
    for power, order in reversed(orders) if reverse else orders:
        h.orders(power, order)
    h.adjudicate()
    h.assert_bounce("A SYR")
    h.assert_bounce("A ARM")
    h.assert_not_dislodged("A SYR")
    h.assert_not_dislodged("A ARM")
    # Reported OK, not VOID: without it SYR -> ARM (2) beats ARM's defend strength (1),
    # so it served other means than dislodging its own unit (FA1).
    h.assert_result("A SMY", ResultCode.OK)


def test_a_support_against_ones_own_unit_that_stops_no_one_is_void():
    """6.E.12 with Russia's support for Galicia taken away.

    Austria's A SER supports Italy's attack on Austria's own A BUD, which moves out but
    bounces and stays. Galicia now attacks Budapest with strength 1 only, so Vienna's
    prevent strength of 1 alone already stops it: Serbia's support served no other means
    and is reported VOID (in 6.E.12 it is what stops a strength-2 Galicia, and stays OK).
    """
    h = Harness()
    h.units("AUSTRIA", "A BUD", "A SER")
    h.units("ITALY", "A VIE")
    h.units("RUSSIA", "A GAL", "A RUM")
    h.orders("AUSTRIA", "A BUD - RUM", "A SER S A VIE - BUD")
    h.orders("ITALY", "A VIE - BUD")
    h.orders("RUSSIA", "A GAL - BUD", "A RUM H")
    h.adjudicate()
    h.assert_bounce("A BUD")
    h.assert_result("A SER", ResultCode.VOID)
    h.assert_bounce("A VIE")
    h.assert_bounce("A GAL")
    h.assert_not_dislodged("A BUD")


def test_a_support_against_ones_own_unit_for_a_failed_convoy_is_void():
    """A supported move with prevent strength 0 stops no one, not even a 0-strength attacker.

    England's A BEL fails to move. F NTH supports France's convoyed A LON - BEL, but
    Germany dislodges the convoying fleet, so that move has prevent strength 0. England's
    own A HOL - BEL attacks its own unit with strength 0, and 0 == 0 would let the support
    count as decisive. It decided nothing and is reported VOID.
    """
    h = Harness()
    h.units("ENGLAND", "A BEL", "F NTH", "A HOL")
    h.units("FRANCE", "A LON", "F ENG")
    h.units("GERMANY", "A RUH", "F IRI", "F MAO")
    h.orders("ENGLAND", "A BEL - RUH", "F NTH S A LON - BEL", "A HOL - BEL")
    h.orders("FRANCE", "A LON - BEL VIA", "F ENG C A LON - BEL")
    h.orders("GERMANY", "A RUH H", "F IRI - ENG", "F MAO S F IRI - ENG")
    h.adjudicate()
    h.assert_bounce("A BEL")
    h.assert_bounce("A HOL")
    h.assert_result("F NTH", ResultCode.VOID)


def test_a_standoff_in_a_province_its_unit_left_blocks_retreats():
    """A province vacated by its own unit and then stood off in is closed to retreats.

    Germany's A BUR moves out to MUN; France's two armies bounce in BUR. The rulebook
    forbids a retreat "to a space which was left vacant due to a standoff on the move",
    whether or not that space had a unit in it when the turn began. England dislodges
    A BEL, which may not retreat to BUR.
    """
    h = Harness()
    h.units("GERMANY", "A BUR", "A BEL")
    h.units("FRANCE", "A PAR", "A MAR")
    h.units("ENGLAND", "A HOL", "F NTH")
    h.orders("GERMANY", "A BUR - MUN", "A BEL H")
    h.orders("FRANCE", "A PAR - BUR", "A MAR - BUR")
    h.orders("ENGLAND", "A HOL - BEL", "F NTH S A HOL - BEL")
    h.adjudicate()
    h.assert_success("A BUR")
    h.assert_dislodged("A BEL")
    assert h.new_state is not None
    assert h.new_state.contested == frozenset({"BUR"})
    assert h.retreat_options_at("BEL") == {"PIC", "RUH"}


def test_moves_with_no_convoy_make_no_standoff():
    """Two armies whose moves fail as NO_CONVOY never reached the province.

    A YOR - NWY and A EDI - NWY are legal (F NTH could convoy) but nothing convoys
    them. Neither had prevent strength in NWY, so there was no standoff there, and
    the Russian army Germany dislodges from SWE may retreat to NWY.
    """
    h = Harness()
    h.units("ENGLAND", "A YOR", "A EDI", "F NTH")
    h.units("RUSSIA", "A SWE")
    h.units("GERMANY", "A DEN", "F BAL")
    h.orders("ENGLAND", "A YOR - NWY", "A EDI - NWY", "F NTH H")
    h.orders("RUSSIA", "A SWE H")
    h.orders("GERMANY", "A DEN - SWE", "F BAL S A DEN - SWE")
    h.adjudicate()
    h.assert_result("A YOR", ResultCode.NO_CONVOY)
    h.assert_result("A EDI", ResultCode.NO_CONVOY)
    h.assert_dislodged("A SWE")
    assert h.new_state is not None
    assert h.new_state.contested == frozenset()
    assert h.retreat_options_at("SWE") == {"NWY", "FIN"}


def test_moves_whose_ordered_convoys_were_disrupted_make_no_standoff():
    """The same with both convoys ordered and both fleets dislodged: the armies
    fail as NO_CONVOY, never reach NWY, and SWE's army may still retreat there."""
    h = Harness()
    h.units("ENGLAND", "A YOR", "A EDI", "F NTH", "F NWG")
    h.units("FRANCE", "F HEL", "F SKA", "F BAR", "F NAO")
    h.units("RUSSIA", "A SWE")
    h.units("GERMANY", "A DEN", "F BAL")
    h.orders(
        "ENGLAND",
        "A YOR - NWY",
        "F NTH C A YOR - NWY",
        "A EDI - NWY",
        "F NWG C A EDI - NWY",
    )
    h.orders(
        "FRANCE", "F HEL - NTH", "F SKA S F HEL - NTH", "F BAR - NWG", "F NAO S F BAR - NWG"
    )
    h.orders("RUSSIA", "A SWE H")
    h.orders("GERMANY", "A DEN - SWE", "F BAL S A DEN - SWE")
    h.adjudicate()
    h.assert_dislodged("F NTH")
    h.assert_dislodged("F NWG")
    h.assert_result("A YOR", ResultCode.NO_CONVOY)
    h.assert_result("A EDI", ResultCode.NO_CONVOY)
    h.assert_dislodged("A SWE")
    assert h.new_state is not None
    assert h.new_state.contested == frozenset()
    assert h.retreat_options_at("SWE") == {"NWY", "FIN"}


def test_convoyed_army_dislodged_from_its_destination_still_stands_a_third_unit_off():
    # DATC 4.A.7 choice (b), kept by the maintainer's ruling on #404: only a head-to-head
    # zeroes prevent strength, and a convoyed move is never in one.
    h = Harness()
    h.units("FRANCE", "A SPA", "F LYO")
    h.units("GERMANY", "F MAR", "F WES", "A BUR")
    h.orders("FRANCE", "A SPA - MAR VIA", "F LYO C A SPA - MAR")
    h.orders("GERMANY", "F MAR - SPA/SC", "F WES S F MAR - SPA/SC", "A BUR - MAR")
    h.adjudicate()
    h.assert_success("F MAR")
    h.assert_dislodged("A SPA")
    h.assert_bounce("A BUR")
    assert h.unit_powers_at("MAR") is None
    assert h.new_state is not None and h.new_state.contested == frozenset({"MAR"})


def test_adjacent_move_with_a_partial_own_convoy_chain_fails_no_convoy():
    # DATC 4.A.3 choice d, kept by the maintainer's ruling on #405: an own-power convoy
    # order on a possible route shows intent even when the ordered chain is incomplete.
    h = Harness()
    h.units("FRANCE", "A NAP", "F ION", "F TYS")
    h.orders("FRANCE", "A NAP - ROM", "F ION C A NAP - ROM", "F TYS H")
    h.adjudicate()
    h.assert_result("A NAP", ResultCode.NO_CONVOY)
    h.assert_result("F ION", ResultCode.NO_CONVOY)
    assert h.unit_powers_at("NAP") == "FRANCE"
    assert h.unit_powers_at("ROM") is None


def _h2h_own_unit_board(*french_extra: str) -> Harness:
    """Germany's A BEL - RUH meets France's A RUH - BEL head-to-head; France supports
    the German move into its own A RUH with whichever orders ``french_extra`` adds."""
    h = Harness()
    h.units("GERMANY", "A BEL")
    h.units("FRANCE", "A RUH", "F PIC", "A BUR", "A KIE")
    h.orders("GERMANY", "A BEL - RUH")
    h.orders("FRANCE", "A RUH - BEL", *french_extra)
    return h


def test_supports_against_own_unit_that_decide_a_head_to_head_are_not_void():
    """FA1: without A BUR's and A KIE's supports, Germany's defend strength drops from 3
    to 1 and France's strength-2 A RUH - BEL takes Belgium. The supports served other
    means (stopping France's own move), so they read OK, as Serbia's does in 6.E.12."""
    h = _h2h_own_unit_board("F PIC S A RUH - BEL", "A BUR S A BEL - RUH", "A KIE S A BEL - RUH")
    h.adjudicate()
    h.assert_bounce("A BEL")
    h.assert_bounce("A RUH")
    h.assert_result("A BUR", ResultCode.OK)
    h.assert_result("A KIE", ResultCode.OK)
    h.assert_success("F PIC")


def test_single_support_against_own_unit_that_decides_a_head_to_head_is_not_void():
    """FA1 with one support: defend 2 against attack 2, and 1 without A BUR."""
    h = _h2h_own_unit_board("F PIC S A RUH - BEL", "A BUR S A BEL - RUH", "A KIE H")
    h.adjudicate()
    h.assert_bounce("A BEL")
    h.assert_bounce("A RUH")
    h.assert_result("A BUR", ResultCode.OK)


def test_supports_against_own_unit_in_a_head_to_head_that_bounces_anyway_are_void():
    """FA1 without F PIC's support: France attacks Belgium with strength 1, which never
    beats Germany's defend strength of 1 even without A BUR and A KIE. Their supports
    stopped nothing and only aimed at France's own A RUH: VOID (as in 6.E.8/6.E.10)."""
    h = _h2h_own_unit_board("F PIC H", "A BUR S A BEL - RUH", "A KIE S A BEL - RUH")
    h.adjudicate()
    h.assert_bounce("A BEL")
    h.assert_bounce("A RUH")
    h.assert_result("A BUR", ResultCode.VOID)
    h.assert_result("A KIE", ResultCode.VOID)


def test_support_against_own_unit_in_a_head_to_head_another_attacker_blocks_is_void():
    """FA1: England's supported A HOL - BEL has prevent strength 2, which bounces France's
    strength-2 A RUH - BEL with or without A BUR's support, so it decided nothing: VOID."""
    h = _h2h_own_unit_board("F PIC S A RUH - BEL", "A BUR S A BEL - RUH", "A KIE H")
    h.units("ENGLAND", "A HOL", "F NTH")
    h.orders("ENGLAND", "A HOL - BEL", "F NTH S A HOL - BEL")
    h.adjudicate()
    h.assert_bounce("A BEL")
    h.assert_bounce("A RUH")
    h.assert_bounce("A HOL")
    h.assert_result("A BUR", ResultCode.VOID)


def test_support_against_own_unit_whose_attacker_a_third_move_bounces_is_void():
    """6.E.12's prevent-strength case with a third attacker: Italy's supported A MAR - BUR,
    Germany's supported A MUN - BUR and England's supported A PIC - BUR all bounce. Without
    France's A GAS support for Italy, Germany and England (2 vs 2) still bounce each other,
    so GAS stopped no one and, aimed at France's own A BUR, is reported VOID."""
    h = Harness()
    h.units("FRANCE", "A BUR", "A GAS")
    h.units("GERMANY", "A MUN", "A RUH", "A BEL")
    h.units("ITALY", "A MAR")
    h.units("ENGLAND", "A PIC", "A PAR")
    h.orders("FRANCE", "A BUR - BEL", "A GAS S A MAR - BUR")
    h.orders("GERMANY", "A MUN - BUR", "A RUH S A MUN - BUR", "A BEL H")
    h.orders("ITALY", "A MAR - BUR")
    h.orders("ENGLAND", "A PIC - BUR", "A PAR S A PIC - BUR")
    h.adjudicate()
    h.assert_bounce("A BUR")
    h.assert_bounce("A MAR")
    h.assert_bounce("A MUN")
    h.assert_bounce("A PIC")
    h.assert_result("A GAS", ResultCode.VOID)
    h.assert_result("A RUH", ResultCode.OK)
    h.assert_result("A PAR", ResultCode.OK)
    h.assert_result("A BEL", ResultCode.OK)
    h.assert_not_dislodged("A BUR")
