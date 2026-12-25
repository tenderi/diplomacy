"""Track EE: what a player leaves behind leaves with their seat.

Quitting a seat (or an admin marking it inactive, or the creator making it a
dummy) used to leave the power's wait flag, draw vote and deadline-proposal
part in place: the vacant seat, the dummy and the next occupant inherited them.
A dummy's flag stalled auto-processing for good (nobody could lower it), and a
draw voted by a player who had left could end the game with their power among
the sharers. Pending orders are different and stay: a vacated seat's orders
stand for the turn (architecture.md).
"""
import time
from unittest.mock import patch

import pytest

from server._api_module import app
from server.api.shared import ADMIN_TOKEN, db_service, game_service
from tests.bot_client import BotTestClient
from tests.conftest import _get_db_url

BOT_SECRET = "test_bot_secret_for_tests"
_BOT = {"X-Bot-Secret": BOT_SECRET}
POWERS = ["AUSTRIA", "ENGLAND", "FRANCE", "GERMANY", "ITALY", "RUSSIA", "TURKEY"]
HOLDS = {
    "AUSTRIA": ["A VIE H", "A BUD H", "F TRI H"],
    "ENGLAND": ["F LON H", "F EDI H", "A LVP H"],
    "FRANCE": ["A PAR H", "A MAR H", "F BRE H"],
    "GERMANY": ["A BER H", "A MUN H", "F KIE H"],
    "ITALY": ["A ROM H", "A VEN H", "F NAP H"],
    "RUSSIA": ["A MOS H", "A WAR H", "F SEV H", "F STP/SC H"],
    "TURKEY": ["A CON H", "A SMY H", "F ANK H"],
}

pytestmark = [pytest.mark.unit, pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")]

_seq = 0


@pytest.fixture
def client():
    return BotTestClient(app)


def _tg(client):
    global _seq
    _seq += 1
    tg = str(int(time.time() * 1000) % 10**9 * 100 + _seq % 100)
    r = client.post("/users/persistent_register", json={"bot_secret": BOT_SECRET, "telegram_id": tg})
    assert r.status_code == 200, r.text
    return tg


def _as(tg, **extra):
    return {"telegram_id": tg, "bot_secret": BOT_SECRET, **extra}


def _full_table(client, **create):
    """Seven telegram players, FRANCE the creator. Returns ``(game_id, {power: tg})``."""
    seats = {p: _tg(client) for p in POWERS}
    r = client.post("/games/create", json=_as(seats["FRANCE"], map_name="standard", power="FRANCE", **create), headers=_BOT)
    assert r.status_code == 200, r.text
    game_id = r.json()["game_id"]
    for power, tg in seats.items():
        if power != "FRANCE":
            r = client.post(f"/games/{game_id}/join", json=_as(tg, power=power))
            assert r.status_code == 200 and r.json()["status"] == "ok", r.text
    return str(game_id), seats


def _hold(client, game_id, seats, powers):
    for power in powers:
        r = client.post("/games/set_orders", json=_as(seats[power], game_id=game_id, power=power, orders=HOLDS[power]))
        assert r.status_code == 200, r.text


class TestWaitFlag:
    def test_a_quit_then_dummy_seat_does_not_stall_auto_processing(self, client):
        game_id, seats = _full_table(client, auto_process=True)
        creator, england = seats["FRANCE"], seats["ENGLAND"]
        assert client.post(f"/games/{game_id}/wait", json=_as(england, power="ENGLAND", waiting=True)).status_code == 200
        assert client.post(f"/games/{game_id}/quit", json=_as(england)).status_code == 200
        assert client.get(f"/games/{game_id}/orders_status").json()["waiting"] == []
        r = client.post(f"/games/{game_id}/dummies", json=_as(creator, power="ENGLAND", dummy=True))
        assert r.status_code == 200, r.text
        _hold(client, game_id, seats, [p for p in POWERS if p != "ENGLAND"])
        assert client.get(f"/games/{game_id}/state").json()["phase"] == "F1901M"

    def test_a_dummy_flag_stored_before_the_fix_holds_nothing_up(self, client):
        # A flag left on a dummy's seat (data from before the fix): ignored by
        # the readiness check and by the locked re-check that writes the turn.
        game_id, seats = _full_table(client, auto_process=True)
        assert client.post(f"/games/{game_id}/quit", json=_as(seats["ENGLAND"])).status_code == 200
        game_service.set_dummy(game_id, "ENGLAND", True)
        game_service._repo.modify_wait_flags(game_id, lambda flags: flags | {"ENGLAND"})
        assert client.get(f"/games/{game_id}/orders_status").json()["waiting"] == []
        _hold(client, game_id, seats, [p for p in POWERS if p != "ENGLAND"])
        assert client.get(f"/games/{game_id}/state").json()["phase"] == "F1901M"

    def test_an_admin_marking_a_seat_inactive_lowers_its_flag(self, client):
        game_id, seats = _full_table(client)
        assert client.post(f"/games/{game_id}/wait", json=_as(seats["ENGLAND"], power="ENGLAND", waiting=True)).status_code == 200
        r = client.post(f"/games/{game_id}/players/ENGLAND/mark_inactive", headers={"X-Admin-Token": ADMIN_TOKEN})
        assert r.status_code == 200, r.text
        assert client.get(f"/games/{game_id}/orders_status").json()["waiting"] == []


class TestReplacementInheritsNothing:
    def _quit_with_everything(self, client):
        game_id, seats = _full_table(client)
        england = seats["ENGLAND"]
        assert client.post(f"/games/{game_id}/draw_vote", json=_as(england, power="ENGLAND", vote=True)).status_code == 200
        assert client.post(f"/games/{game_id}/wait", json=_as(england, power="ENGLAND", waiting=True)).status_code == 200
        r = client.post(f"/games/{game_id}/deadline/propose", json=_as(england, power="ENGLAND", hours=10))
        assert r.status_code == 200 and r.json()["status"] == "pending", r.text
        _hold(client, game_id, seats, ["ENGLAND"])
        return game_id, seats

    def test_the_new_occupant_starts_clean(self, client):
        game_id, seats = self._quit_with_everything(client)
        assert client.post(f"/games/{game_id}/quit", json=_as(seats["ENGLAND"])).status_code == 200
        newcomer = _tg(client)
        r = client.post(f"/games/{game_id}/replace", json=_as(newcomer, power="ENGLAND"))
        assert r.status_code == 200, r.text
        assert client.get(f"/games/{game_id}/draw_vote_status").json()["votes"] == []
        assert client.get(f"/games/{game_id}/orders_status").json()["waiting"] == []
        assert client.get(f"/games/{game_id}/deadline").json()["pending_proposal"] is None
        r = client.post(f"/games/{game_id}/deadline/withdraw", json=_as(newcomer, power="ENGLAND"))
        assert r.status_code == 400
        assert r.json()["detail"] == f"No deadline proposal is pending in game {game_id}"
        # The orders sent before quitting stand (architecture.md).
        r = client.get(f"/games/{game_id}/orders/ENGLAND", params={"telegram_id": newcomer}, headers=_BOT)
        assert r.status_code == 200, r.text
        assert sorted(r.json()["orders"]) == sorted(HOLDS["ENGLAND"])

    def test_the_withdrawn_proposal_is_announced(self, client):
        game_id, seats = self._quit_with_everything(client)
        with patch("server.api.routes.games.notify_players") as notify:
            assert client.post(f"/games/{game_id}/quit", json=_as(seats["ENGLAND"])).status_code == 200
        texts = [c[0][1] for c in notify.call_args_list]
        assert texts[1:] == [
            f"ENGLAND's proposal to change the deadline of game {game_id} was withdrawn because "
            f"its player left the game; nothing changed."
        ]

    def test_a_quitter_drops_only_its_vote_on_anothers_proposal(self, client):
        game_id, seats = _full_table(client)
        r = client.post(f"/games/{game_id}/deadline/propose", json=_as(seats["FRANCE"], power="FRANCE", hours=10))
        assert r.status_code == 200, r.text
        r = client.post(f"/games/{game_id}/deadline/vote", json=_as(seats["ENGLAND"], power="ENGLAND", vote=True))
        assert r.json()["yes_votes"] == ["ENGLAND", "FRANCE"]
        assert client.post(f"/games/{game_id}/quit", json=_as(seats["ENGLAND"])).status_code == 200
        proposal = client.get(f"/games/{game_id}/deadline").json()["pending_proposal"]
        assert proposal["proposed_by"] == "FRANCE"
        assert proposal["yes_votes"] == ["FRANCE"]

    def test_a_draw_voted_before_quitting_does_not_end_the_game(self, client):
        game_id, seats = _full_table(client)
        england = seats["ENGLAND"]
        assert client.post(f"/games/{game_id}/draw_vote", json=_as(england, power="ENGLAND", vote=True)).status_code == 200
        assert client.post(f"/games/{game_id}/quit", json=_as(england)).status_code == 200
        for power in POWERS:
            if power != "ENGLAND":
                r = client.post(f"/games/{game_id}/draw_vote", json=_as(seats[power], power=power, vote=True))
                assert r.status_code == 200, r.text
        status = client.get(f"/games/{game_id}/draw_vote_status").json()
        assert status["game_status"] == "ACTIVE"
        assert status["missing"] == ["ENGLAND"]
        assert status["vacant"] == ["ENGLAND"]


class TestConcededPowerOrders:
    def test_set_orders_for_a_conceded_power_is_a_409(self, client):
        game_id, seats = _full_table(client)
        russia = seats["RUSSIA"]
        assert client.post(f"/games/{game_id}/concede", json=_as(russia, power="RUSSIA")).status_code == 200
        r = client.post("/games/set_orders", json=_as(russia, game_id=game_id, power="RUSSIA", orders=["A MOS H"]))
        assert r.status_code == 409
        assert r.json()["detail"] == f"RUSSIA has been eliminated from game {game_id}; it can no longer submit orders."
        assert db_service.get_game_by_game_id(game_id) is not None
