"""EF2: three faults in the turn and reminder texts of a deadline.

(a) "had not ordered: their units held" named only powers with units on the board
    *after* the turn, and said "held" of a unit that was dislodged.
(b) The 10-minute reminder went out while a seat was empty, a table the turn
    cannot process at.
(c) The group post ran "Next deadline" onto its last news line; the DMs put it on
    its own.
"""
from __future__ import annotations

import datetime

import pytest
from fastapi.testclient import TestClient

from engine.serialization import state_to_dict
from engine.types import GameState, Location, PhaseType, Season, Unit, UnitKind
from server._api_module import app
from server.api import shared as api_shared
from tests.reliability_helpers import OutboxProbe
from tests.test_draw_concede_notifications import GROUP, _seeded_game

pytestmark = [pytest.mark.integration, pytest.mark.database]

DEADLINE = "Monday 18:00 UTC"


def _army(power: str, province: str) -> Unit:
    return Unit(UnitKind.ARMY, power, Location(province))


def _dislodging_spring(game_id: str, extra: tuple[Unit, ...] = ()) -> None:
    """Spring 1901, FRANCE and AUSTRIA to move; GERMANY and ITALY order nothing.
    FRANCE dislodges GERMANY's A MUN (A BER holds); AUSTRIA dislodges ITALY's only
    unit, A TYR, which has retreats."""
    units = {
        _army("FRANCE", "BUR"), _army("FRANCE", "RUH"),
        _army("GERMANY", "MUN"), _army("GERMANY", "BER"),
        _army("ITALY", "TYR"),
        _army("AUSTRIA", "VIE"), _army("AUSTRIA", "BOH"),
        *extra,
    }
    state = GameState(
        1901, Season.SPRING, PhaseType.MOVEMENT, units=frozenset(units),
        ownership={"PAR": "FRANCE", "BER": "GERMANY", "ROM": "ITALY", "VIE": "AUSTRIA"},
    )
    api_shared.game_service.restore_snapshot(game_id, state_to_dict(state), phase_code="S1901M")
    api_shared.game_service.submit_orders(game_id, "FRANCE", ["A BUR - MUN", "A RUH S A BUR - MUN"])
    api_shared.game_service.submit_orders(game_id, "AUSTRIA", ["A VIE - TYR", "A BOH S A VIE - TYR"])


def _process(game_id: str, row_id: int, deadline: str | None) -> OutboxProbe:
    api_shared.db_service.link_game_to_channel(game_id, GROUP, any_displacer=True)
    with OutboxProbe() as probe:
        api_shared.game_service.process_turn(game_id)
        turn = int(api_shared.game_service.meta(game_id)["current_turn"]) - 1
        api_shared.notify_turn_processed(
            game_id, row_id, trigger="deadline", processed_turn=turn,
            processed_phase="S1901M", next_deadline_text=deadline,
        )
    return probe


def _group(probe: OutboxProbe) -> str:
    texts = [r["message"] for r in probe.rows() if r["kind"] == "channel_text"]
    assert len(texts) == 1
    return texts[0]


def test_a_power_whose_unit_was_dislodged_is_told_apart_and_none_is_left_out() -> None:
    client = TestClient(app)
    game_id, _users = _seeded_game(client)
    row_id = int(api_shared.db_service.get_game_by_game_id(game_id).id)
    _dislodging_spring(game_id)

    group = _group(_process(game_id, row_id, None))

    assert (
        "\nGERMANY had not ordered: A MUN was dislodged, its other unit held."
        "\nITALY had not ordered: A TYR was dislodged." in group
    ), group
    assert "their units held" not in group


def test_powers_that_held_and_powers_that_lost_a_unit_share_the_post() -> None:
    client = TestClient(app)
    game_id, _users = _seeded_game(client)
    row_id = int(api_shared.db_service.get_game_by_game_id(game_id).id)
    # ENGLAND has a unit nobody touches and gives no orders either.
    _dislodging_spring(game_id, extra=(_army("ENGLAND", "LVP"),))

    group = _group(_process(game_id, row_id, None))

    assert (
        "\nENGLAND had not ordered: its units held."
        "\nGERMANY had not ordered: A MUN was dislodged, its other unit held."
        "\nITALY had not ordered: A TYR was dislodged." in group
    ), group


def test_the_group_post_puts_the_next_deadline_on_its_own_line() -> None:
    client = TestClient(app)
    game_id, _users = _seeded_game(client)
    row_id = int(api_shared.db_service.get_game_by_game_id(game_id).id)
    _dislodging_spring(game_id)

    group = _group(_process(game_id, row_id, DEADLINE))

    assert group.endswith("\nITALY had not ordered: A TYR was dislodged.\nNext deadline: Monday 18:00 UTC."), group


def test_a_one_line_group_post_keeps_the_next_deadline_on_it() -> None:
    assert api_shared._close_with_due("The turn has been processed.", " Next deadline: X.") == (
        "The turn has been processed. Next deadline: X."
    )
    assert api_shared._close_with_due("One.\nTwo.", " Next deadline: X.") == "One.\nTwo.\nNext deadline: X."
    assert api_shared._close_with_due("One.\nTwo.", "\n\nNo deadline is set.") == "One.\nTwo.\n\nNo deadline is set."


def test_no_reminder_goes_out_while_a_seat_is_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    client = TestClient(app)
    game_id, _users = _seeded_game(client)
    row_id = int(api_shared.db_service.get_game_by_game_id(game_id).id)
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    deadline = now + datetime.timedelta(minutes=8)
    api_shared.db_service.update_game_deadline(row_id, deadline)
    monkeypatch.setattr(api_shared, "unseated_powers", lambda gid, rid: ["TURKEY"] if rid == row_id else [])
    sent: list[str] = []
    monkeypatch.setattr(api_shared, "_send_deadline_reminder", lambda gid, rid, left: sent.append(gid))

    api_shared.check_and_send_reminders(now)
    assert game_id not in sent
    assert api_shared.db_service.get_game_by_id(row_id).reminded_deadline is None  # the claim is not spent

    # The seat fills inside the window: the reminder goes out then.
    monkeypatch.setattr(api_shared, "unseated_powers", lambda gid, rid: [])
    api_shared.check_and_send_reminders(now + datetime.timedelta(minutes=1))
    assert sent.count(game_id) == 1
