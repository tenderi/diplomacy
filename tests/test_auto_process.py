"""W10: process a turn as soon as all orders are in, unless someone asked to wait.

Opt-in per game (``auto_process``). "All orders in" is ``orders_status`` with
nothing missing -- which already leaves out powers with nothing to order this
phase and civil-disorder dummies (W9). A wait flag ("I'm still negotiating")
holds auto-processing for the current phase only; it never stops a deadline.
Every trigger -- manual, deadline, auto -- finishes a turn through
``api.shared.finish_processed_turn``.
"""
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from tests.bot_client import BotTestClient

from server._api_module import app
from server.api import shared as api_shared
from server.api.shared import db_service, game_service
from tests.conftest import _get_db_url
from tests.reliability_helpers import OutboxProbe
from tests.test_quit_and_replace import BOT_SECRET, _as, _register_and_login, _telegram_user

pytestmark = [pytest.mark.unit, pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")]

BOT = {"X-Bot-Secret": BOT_SECRET}
# Five dummies leave a two-player table: ENGLAND and FRANCE.
DUMMIES = ["AUSTRIA", "GERMANY", "ITALY", "RUSSIA", "TURKEY"]
# A power is done only when every unit has an order (a hold must be explicit).
ENG_HOLD = ["F LON H", "F EDI H", "A LVP H"]
FRA_HOLD = ["A PAR H", "A MAR H", "F BRE H"]


@pytest.fixture
def client() -> TestClient:
    return BotTestClient(app)


def _table(client: TestClient, auto: bool) -> tuple[str, str, str]:
    """A game where ``e`` holds ENGLAND and ``f`` holds FRANCE; the rest are dummies."""
    resp = client.post(
        "/games/create",
        json={"map_name": "standard", "dummy_powers": DUMMIES, "auto_process": auto},
        headers=_register_and_login(client, "auto"),
    )
    game_id = str(resp.json()["game_id"])
    e, f = _telegram_user(client, "eng"), _telegram_user(client, "fra")
    assert client.post(f"/games/{game_id}/join", json=_as(e, power="ENGLAND")).status_code == 200
    assert client.post(f"/games/{game_id}/join", json=_as(f, power="FRANCE")).status_code == 200
    return game_id, e, f


def _order(client: TestClient, game_id: str, tg: str, power: str, orders: list[str]) -> dict:
    resp = client.post("/games/set_orders", json=_as(tg, game_id=game_id, power=power, orders=orders))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _phase(client: TestClient, game_id: str) -> str:
    return client.get(f"/games/{game_id}/state").json()["phase"]


def test_off_by_default_all_orders_in_changes_nothing(client: TestClient) -> None:
    game_id, e, f = _table(client, auto=False)
    _order(client, game_id, e, "ENGLAND", ENG_HOLD)
    assert _order(client, game_id, f, "FRANCE", FRA_HOLD)["auto_processed"] == 0
    assert _phase(client, game_id) == "S1901M"


def test_the_last_order_processes_the_turn(client: TestClient) -> None:
    game_id, e, f = _table(client, auto=True)
    assert _order(client, game_id, e, "ENGLAND", ["F LON - NTH", "F EDI H", "A LVP H"])["auto_processed"] == 0
    assert _phase(client, game_id) == "S1901M"
    with OutboxProbe() as probe:
        assert _order(client, game_id, f, "FRANCE", ["A PAR - BUR", "A MAR H", "F BRE H"])["auto_processed"] == 1
    state = client.get(f"/games/{game_id}/state").json()
    assert state["phase"] == "F1901M"
    assert any(u["location"] == "NTH" for u in state["units_by_power"]["ENGLAND"])
    # The same finish as every other trigger: both players told, a snapshot taken.
    assert {e, f} <= probe.recipients()
    assert sorted(s.turn_number for s in db_service.get_game_snapshots_by_game_id(int(game_id))) == [0, 1]


def test_a_wait_flag_holds_it_and_lowering_it_processes(client: TestClient) -> None:
    game_id, e, f = _table(client, auto=True)
    raised = client.post(f"/games/{game_id}/wait", json=_as(e, power="ENGLAND"))
    assert raised.status_code == 200 and raised.json()["waiting"] == ["ENGLAND"]
    _order(client, game_id, e, "ENGLAND", ENG_HOLD)
    assert _order(client, game_id, f, "FRANCE", FRA_HOLD)["auto_processed"] == 0
    status = client.get(f"/games/{game_id}/orders_status").json()
    assert status["missing"] == [] and status["waiting"] == ["ENGLAND"] and status["auto_process"] is True

    lowered = client.post(f"/games/{game_id}/wait", json=_as(e, power="ENGLAND", waiting=False))
    assert lowered.json()["auto_processed"] == 1
    assert _phase(client, game_id) == "F1901M"
    # The phase is gone, and so is every flag raised during it.
    assert client.get(f"/games/{game_id}/orders_status").json()["waiting"] == []


def test_a_flag_raised_after_the_readiness_check_still_holds_the_turn(client: TestClient) -> None:
    """DH4 (#407): a flag that lands between ``maybe_auto_process``'s readiness
    check and the turn's write is seen on the locked row. Nothing is written --
    the orders and the deadline stand -- and nobody is told of a turn."""
    game_id, e, f = _table(client, auto=True)
    deadline = (datetime.now(timezone.utc) + timedelta(hours=1)).replace(microsecond=0)
    db_service.update_game_deadline(int(game_id), deadline)
    _order(client, game_id, e, "ENGLAND", ENG_HOLD)
    real = game_service.process_turn
    raised: list[int] = []

    def process_turn(gid: str, **kwargs: Any) -> Any:
        if not raised:  # ENGLAND's /wait lands after the readiness check, before the write
            resp = client.post(f"/games/{game_id}/wait", json=_as(e, power="ENGLAND"))
            raised.append(resp.status_code)
            assert resp.json()["waiting"] == ["ENGLAND"]
        return real(gid, **kwargs)

    with OutboxProbe() as probe, patch.object(game_service, "process_turn", process_turn):
        result = _order(client, game_id, f, "FRANCE", FRA_HOLD)
    assert raised == [200]  # the player was told the table would wait
    assert result["auto_processed"] == 0
    assert _phase(client, game_id) == "S1901M"
    status = client.get(f"/games/{game_id}/orders_status").json()
    assert status["missing"] == [] and status["waiting"] == ["ENGLAND"]
    assert game_service.pending_orders_view(game_id) == {"ENGLAND": ENG_HOLD, "FRANCE": FRA_HOLD}
    row = db_service.get_game_by_game_id(game_id)
    assert row is not None and row.deadline == deadline.replace(tzinfo=None)
    # The only notice is the wait flag's own, to the other player: no turn.
    assert [m.split(" asks ")[0] for m in probe.messages()] == ["ENGLAND"]


def test_a_wait_flag_never_stops_a_deadline(client: TestClient) -> None:
    game_id, e, _f = _table(client, auto=True)
    client.post(f"/games/{game_id}/wait", json=_as(e, power="ENGLAND"))
    db_service.update_game_deadline(int(game_id), datetime.now(timezone.utc) - timedelta(minutes=1))
    api_shared.process_due_deadlines(datetime.now(timezone.utc))
    assert _phase(client, game_id) == "F1901M"


def test_switching_it_on_processes_a_turn_that_is_already_complete(client: TestClient) -> None:
    game_id, e, f = _table(client, auto=False)
    _order(client, game_id, e, "ENGLAND", ENG_HOLD)
    _order(client, game_id, f, "FRANCE", FRA_HOLD)
    resp = client.post(f"/games/{game_id}/auto_process", json=_as(f, enabled=True))
    assert resp.status_code == 200 and resp.json()["auto_processed"] == 1
    assert _phase(client, game_id) == "F1901M"


def test_only_players_toggle_it_and_only_your_own_flag(client: TestClient) -> None:
    game_id, e, _f = _table(client, auto=False)
    outsider = _telegram_user(client, "outsider")
    assert client.post(f"/games/{game_id}/auto_process", json=_as(outsider, enabled=True)).status_code == 403
    assert client.post(f"/games/{game_id}/wait", json=_as(e, power="FRANCE")).status_code == 403


def test_a_second_trigger_after_the_turn_is_a_no_op(client: TestClient) -> None:
    game_id, e, f = _table(client, auto=True)
    _order(client, game_id, e, "ENGLAND", ENG_HOLD)
    _order(client, game_id, f, "FRANCE", FRA_HOLD)
    # The turn ran; nobody has ordered for F1901M yet, so a stray re-check must not run it again.
    assert api_shared.maybe_auto_process(game_id) == 0
    assert _phase(client, game_id) == "F1901M"


class TestSharedFinish:
    def test_a_deadline_that_fails_to_process_tells_nobody_it_did(self, client: TestClient, monkeypatch) -> None:
        """Before the shared finish, the scheduler notified "turn processed" even when
        process_turn had raised."""
        game_id, _e, _f = _table(client, auto=False)
        db_service.update_game_deadline(int(game_id), datetime.now(timezone.utc) - timedelta(minutes=1))

        def boom(_game_id: str) -> None:
            raise RuntimeError("adjudicator exploded")

        monkeypatch.setattr(game_service, "process_turn", boom)
        with OutboxProbe() as probe:
            api_shared.process_due_deadlines(datetime.now(timezone.utc))
        assert not probe.messages()
        assert db_service.get_game_by_game_id(game_id).deadline is None  # spent, not retried forever

    def test_every_trigger_reports_a_game_ending_turn_as_the_end(self, client: TestClient, monkeypatch) -> None:
        """The deadline path never passed ``game_ended``; now it comes from the board."""
        from tests.test_api_game_over import _drawn_game

        game_id, _tg = _drawn_game(client)
        seen: dict = {}
        monkeypatch.setattr(api_shared, "notify_turn_processed", lambda *a, **kw: seen.update(kw))
        api_shared.finish_processed_turn(game_id, int(game_id), prev_phase_code="S1901M", trigger="deadline")
        assert seen["game_ended"] is True and seen["trigger"] == "deadline"


def test_in_the_winter_it_waits_for_every_build_owed(client: TestClient) -> None:
    """Adjustments: a power is done when it has given as many builds (or waives) as it
    is owed -- the bot sends them one at a time, and the first must not end winter."""
    game_id, _e, f = _table(client, auto=True)
    board = game_service.state_json(game_id)
    french_units = [{"kind": "A", "power": "FRANCE", "location": "BUR"}, {"kind": "A", "power": "FRANCE", "location": "SPA"},
                    {"kind": "F", "power": "FRANCE", "location": "MAO"}]
    board.update(
        season="WINTER", phase_type="ADJUSTMENT",
        units=[u for u in board["units"] if u["power"] != "FRANCE"] + french_units,
        ownership={**board["ownership"], "SPA": "FRANCE", "POR": "FRANCE"},  # 5 centres, 3 units
    )
    game_service.restore_snapshot(game_id, board, "W1901A")

    first = client.post("/games/set_orders", json=_as(f, game_id=game_id, power="FRANCE", orders=["BUILD A PAR"], merge=True)).json()
    assert first["auto_processed"] == 0
    assert client.get(f"/games/{game_id}/orders_status").json()["incomplete"] == ["FRANCE"]
    last = client.post("/games/set_orders", json=_as(f, game_id=game_id, power="FRANCE", orders=["WAIVE"], merge=True)).json()
    assert last["auto_processed"] == 1
    assert _phase(client, game_id) == "S1902M"
    assert {u["location"] for u in game_service.view(game_id)["units_by_power"]["FRANCE"]} == {"BUR", "SPA", "MAO", "PAR"}


def test_builds_owed_stop_at_the_sites_there_are_to_build_on(client: TestClient) -> None:
    """Five centres and three units owe two builds -- but with PAR and MAR occupied,
    BRE is the only free home centre, so one build is everything France can do.
    Counting the raw delta left it "incomplete" after that build, and auto-process
    waited on a second build that could not exist."""
    game_id, _e, f = _table(client, auto=True)
    board = game_service.state_json(game_id)
    french_units = [{"kind": "A", "power": "FRANCE", "location": "PAR"}, {"kind": "A", "power": "FRANCE", "location": "MAR"},
                    {"kind": "A", "power": "FRANCE", "location": "BUR"}]
    board.update(
        season="WINTER", phase_type="ADJUSTMENT",
        units=[u for u in board["units"] if u["power"] != "FRANCE"] + french_units,
        ownership={**board["ownership"], "SPA": "FRANCE", "POR": "FRANCE"},
    )
    game_service.restore_snapshot(game_id, board, "W1901A")
    legal = client.get(f"/games/{game_id}/legal_orders/FRANCE").json()
    assert legal["adjustment"] == {"delta": 2, "action": "build", "slots": 1, "centers": 5, "units": 3}

    resp = client.post("/games/set_orders", json=_as(f, game_id=game_id, power="FRANCE", orders=["BUILD F BRE"], merge=True)).json()
    assert resp["auto_processed"] == 1
    assert _phase(client, game_id) == "S1902M"
    assert {u["location"] for u in game_service.view(game_id)["units_by_power"]["FRANCE"]} == {"PAR", "MAR", "BUR", "BRE"}


def test_a_deadline_into_a_phase_only_dummies_act_in_runs_that_phase_too(client: TestClient) -> None:
    """The Fall deadline leaves a winter in which only a dummy (GERMANY, one centre
    up) adjusts. Nobody has anything to submit, so no order would ever trigger
    auto-process -- and the deadline that just ran is spent. Before the fix the
    game sat in W1901A for good."""
    game_id, _e, _f = _table(client, auto=True)
    board = game_service.state_json(game_id)
    board.update(season="FALL", ownership={**board["ownership"], "DEN": "GERMANY"})
    game_service.restore_snapshot(game_id, board, "F1901M")
    db_service.update_game_deadline(int(game_id), datetime.now(timezone.utc) - timedelta(minutes=1))
    api_shared.process_due_deadlines(datetime.now(timezone.utc))
    assert _phase(client, game_id) == "S1902M"


def test_the_last_power_awaited_conceding_processes_the_turn(client: TestClient) -> None:
    """ENGLAND has ordered; FRANCE leaves instead of ordering. Nobody is left to
    wait on, and nothing else would ever trigger the turn."""
    game_id, e, f = _table(client, auto=True)
    _order(client, game_id, e, "ENGLAND", ENG_HOLD)
    resp = client.post(f"/games/{game_id}/concede", json=_as(f, power="FRANCE"))
    assert resp.status_code == 200 and resp.json()["auto_processed"] == 1
    assert _phase(client, game_id) == "F1901M"


def test_a_conceded_power_cannot_raise_a_wait_flag(client: TestClient) -> None:
    """DO1: FRANCE has left; its flag would hold the turn for good, so it is refused
    (409) and the turn runs on ENGLAND's orders alone. Lowering one is still fine."""
    game_id, e, f = _table(client, auto=True)
    assert client.post(f"/games/{game_id}/concede", json=_as(f, power="FRANCE")).status_code == 200
    raised = client.post(f"/games/{game_id}/wait", json=_as(f, power="FRANCE"))
    assert raised.status_code == 409
    assert raised.json()["detail"] == f"FRANCE has been eliminated from game {game_id}; it cannot ask the table to wait"
    lowered = client.post(f"/games/{game_id}/wait", json=_as(f, power="FRANCE", waiting=False))
    assert lowered.status_code == 200 and lowered.json()["waiting"] == []
    assert _order(client, game_id, e, "ENGLAND", ENG_HOLD)["auto_processed"] == 1
    assert _phase(client, game_id) == "F1901M"


def test_conceding_lowers_the_powers_wait_flag(client: TestClient) -> None:
    """DO1: a flag FRANCE raised before conceding goes with it."""
    game_id, e, f = _table(client, auto=True)
    assert client.post(f"/games/{game_id}/wait", json=_as(f, power="FRANCE")).status_code == 200
    assert client.post(f"/games/{game_id}/concede", json=_as(f, power="FRANCE")).status_code == 200
    assert game_service._repo.get_meta(game_id)["wait_flags"] == []
    assert _order(client, game_id, e, "ENGLAND", ENG_HOLD)["auto_processed"] == 1
    assert _phase(client, game_id) == "F1901M"


def test_a_stored_flag_of_a_power_out_of_the_game_holds_nothing(client: TestClient) -> None:
    """DO1: a flag still stored for a power that has left (a game stalled before
    this was fixed, or a flag landing beside the concession) is not waited on:
    not by the readiness check, not by the locked write, not in what players see."""
    game_id, e, f = _table(client, auto=True)
    assert client.post(f"/games/{game_id}/concede", json=_as(f, power="FRANCE")).status_code == 200
    assert game_service._repo.modify_wait_flags(game_id, lambda flags: flags | {"FRANCE"}) == ["FRANCE"]
    assert client.get(f"/games/{game_id}/orders_status").json()["waiting"] == []
    assert client.get(f"/games/{game_id}/state").json()["wait_flags"] == []
    assert _order(client, game_id, e, "ENGLAND", ENG_HOLD)["auto_processed"] == 1
    assert _phase(client, game_id) == "F1901M"


def test_one_human_and_six_dummies_waits_only_for_every_unit_ordered(client: TestClient) -> None:
    """DG2: with six dummies the lone human's orders are all the turn waits for -- but
    every unit's, holds included. A partial set is "submitted" and ``incomplete``, so
    the turn stays; ordering the last unit processes it on that request."""
    resp = client.post(
        "/games/create",
        json={
            "map_name": "standard",
            "dummy_powers": ["ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA", "TURKEY"],
            "auto_process": True,
        },
        headers=_register_and_login(client, "dg2"),
    )
    game_id = str(resp.json()["game_id"])
    a = _telegram_user(client, "aus")
    assert client.post(f"/games/{game_id}/join", json=_as(a, power="AUSTRIA")).status_code == 200
    assert _order(client, game_id, a, "AUSTRIA", ["A VIE - GAL", "A BUD - SER"])["auto_processed"] == 0
    status = client.get(f"/games/{game_id}/orders_status").json()
    assert (status["submitted"], status["missing"], status["incomplete"]) == (["AUSTRIA"], [], ["AUSTRIA"])
    assert _phase(client, game_id) == "S1901M"
    assert _order(client, game_id, a, "AUSTRIA", ["A VIE - GAL", "A BUD - SER", "F TRI H"])["auto_processed"] == 1
    assert _phase(client, game_id) == "F1901M"


def test_orders_status_says_what_each_power_owes_in_the_winter(client: TestClient) -> None:
    """EL4: the adjustment status names the builds (capped at free home centres) and
    disbands each power owes; movement leaves it empty."""
    game_id, _e, _f = _table(client, auto=False)
    assert client.get(f"/games/{game_id}/orders_status").json()["owed"] == {}
    board = game_service.state_json(game_id)
    french_units = [{"kind": "A", "power": "FRANCE", "location": "PAR"}, {"kind": "A", "power": "FRANCE", "location": "MAR"},
                    {"kind": "A", "power": "FRANCE", "location": "BUR"}]
    board.update(
        season="WINTER", phase_type="ADJUSTMENT",
        units=[u for u in board["units"] if u["power"] != "FRANCE"] + french_units,
        ownership={**board["ownership"], "SPA": "FRANCE", "POR": "FRANCE", "LVP": "FRANCE"},
    )
    game_service.restore_snapshot(game_id, board, "W1901A")
    status = client.get(f"/games/{game_id}/orders_status").json()
    # France: 6 centres, 3 units, delta 3 but only BRE is free -> 1 build.
    assert status["owed"]["FRANCE"] == {"build": 1}
    assert status["owed"]["ENGLAND"] == {"disband": 1}  # lost LVP: 2 centres, 3 units
    assert set(status["owed"]) == set(status["active_powers"])
