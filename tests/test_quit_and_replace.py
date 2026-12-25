"""Track P: quitting actually vacates the seat, and the seat can be filled again.

Until v2.7.75 both ``/quit`` and ``/replace`` assigned ``player.user_id`` on the
detached row ``get_player_by_game_id_and_power`` returns and then called the
no-op ``DatabaseService.commit()`` -- so ``is_active`` changed and ``user_id``
silently did not. A quitter still held the power (orders, draw votes and
concession all authorized), ``/replace`` refused with "already assigned"
(wrapped in a 500), and the quitter's own re-join said "already_joined".
"""
import time
from unittest.mock import patch

import pytest

from tests.table_helpers import fill_with_dummies
from fastapi.testclient import TestClient

from tests.bot_client import BotTestClient

from server._api_module import app
from server.api.shared import ADMIN_TOKEN
from server.api.shared import db_service, game_service
from tests.conftest import _get_db_url

BOT_SECRET = "test_bot_secret_for_tests"

pytestmark = [pytest.mark.unit, pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")]


@pytest.fixture
def client():
    return BotTestClient(app)


def _register_and_login(client, prefix):
    email = f"{prefix}_{int(time.time() * 1000000)}@example.com"
    reg = client.post("/auth/register", json={"email": email, "password": "testpass123"})
    assert reg.status_code == 200, reg.text
    return {"Authorization": f"Bearer {reg.json()['access_token']}"}


_tg_seq = 0


def _telegram_user(client, name):
    # Numeric, like a real Telegram id: ``notify_players`` skips non-numeric ids.
    global _tg_seq
    _tg_seq += 1
    tg = str(int(time.time() * 1000) % 10**9 * 10 + _tg_seq % 10)
    r = client.post("/users/persistent_register", json={"bot_secret": BOT_SECRET, "telegram_id": tg})
    assert r.status_code == 200, r.text
    return tg


def _game_with_france(client):
    """A game where telegram user ``a`` holds FRANCE. Returns ``(game_id, a)``."""
    headers = _register_and_login(client, "qr")
    game_id = client.post("/games/create", json={"map_name": "standard"}, headers=headers).json()["game_id"]
    a = _telegram_user(client, "quitter")
    r = client.post(f"/games/{game_id}/join", json={"telegram_id": a, "bot_secret": BOT_SECRET, "power": "FRANCE"})
    assert r.status_code == 200 and r.json()["status"] == "ok", r.text
    return game_id, a


def _seat(client, game_id, power):
    return next(p for p in client.get(f"/games/{game_id}/players").json() if p["power"] == power)


def _as(tg, **extra):
    return {"telegram_id": tg, "bot_secret": BOT_SECRET, **extra}


_BOT = {"X-Bot-Secret": BOT_SECRET}


class TestQuit:
    BOT = _BOT

    def test_quit_clears_user_id_and_marks_inactive(self, client):
        game_id, a = _game_with_france(client)
        r = client.post(f"/games/{game_id}/quit", json=_as(a))
        assert r.status_code == 200, r.text
        seat = _seat(client, game_id, "FRANCE")
        assert seat["user_id"] is None
        assert seat["is_active"] is False
        # The DAL agrees (no cache in between).
        row = db_service.get_player_by_game_id_and_power(game_id=int(game_id), power="FRANCE")
        assert row.user_id is None and row.is_active is False

    def test_quitter_can_no_longer_act_for_the_power(self, client):
        game_id, a = _game_with_france(client)
        assert client.post(f"/games/{game_id}/quit", json=_as(a)).status_code == 200
        assert client.post("/games/set_orders", json=_as(a, game_id=game_id, power="FRANCE", orders=["A PAR H"])).status_code == 403
        assert client.post(f"/games/{game_id}/draw_vote", json=_as(a, power="FRANCE", vote=True)).status_code == 403
        assert client.post(f"/games/{game_id}/concede", json=_as(a, power="FRANCE")).status_code == 403
        assert client.post(f"/games/{game_id}/quit", json=_as(a, power="FRANCE")).status_code == 403
        assert client.get(f"/users/{a}/games", headers=self.BOT).json()["games"] == []

    def test_pending_orders_survive_a_quit_for_the_replacement(self, client):
        game_id, a = _game_with_france(client)
        fill_with_dummies(game_id)
        r = client.post("/games/set_orders", json=_as(a, game_id=game_id, power="FRANCE", orders=["A PAR - BUR"]))
        assert r.status_code == 200
        client.post(f"/games/{game_id}/quit", json=_as(a))
        b = _telegram_user(client, "inheritor")
        assert client.post(f"/games/{game_id}/replace", json=_as(b, power="FRANCE")).status_code == 200
        inherited = client.get(f"/games/{game_id}/orders/FRANCE", params={"telegram_id": b}, headers={"X-Bot-Secret": BOT_SECRET})
        assert inherited.json()["orders"] == ["A PAR - BUR"]


class TestFillingAVacatedSeat:
    BOT = _BOT

    def test_replace_notice_writes_the_power_upper_cased(self, client):
        game_id, a = _game_with_france(client)
        fill_with_dummies(game_id)
        client.post(f"/games/{game_id}/quit", json=_as(a))
        b = _telegram_user(client, "replacer2")
        with patch("server.api.routes.games.notify_players") as notify:
            assert client.post(f"/games/{game_id}/replace", json=_as(b, power="FRANCE")).status_code == 200
        text = notify.call_args[0][1]
        assert text.endswith(f"has taken over FRANCE in game {game_id}.")

    def test_replace_assigns_the_new_user(self, client):
        game_id, a = _game_with_france(client)
        fill_with_dummies(game_id)
        client.post(f"/games/{game_id}/quit", json=_as(a))
        b = _telegram_user(client, "replacer")
        r = client.post(f"/games/{game_id}/replace", json=_as(b, power="FRANCE"))
        assert r.status_code == 200, r.text
        seat = _seat(client, game_id, "FRANCE")
        assert seat["user_id"] is not None and seat["is_active"] is True
        # The replacement holds the power; the quitter does not.
        assert client.post("/games/set_orders", json=_as(b, game_id=game_id, power="FRANCE", orders=["A PAR H"])).status_code == 200
        assert client.post("/games/set_orders", json=_as(a, game_id=game_id, power="FRANCE", orders=["A PAR H"])).status_code == 403
        assert client.get(f"/users/{b}/games", headers=self.BOT).json()["games"][0]["power"] == "FRANCE"

    def test_join_takes_over_a_vacant_seat(self, client):
        """The web client lists a vacated seat as "Open" and offers it in the
        join dropdown; that must not come back as 409 "Power already taken"."""
        game_id, a = _game_with_france(client)
        client.post(f"/games/{game_id}/quit", json=_as(a))
        b = _telegram_user(client, "joiner")
        r = client.post(f"/games/{game_id}/join", json=_as(b, power="FRANCE"))
        assert r.status_code == 200 and r.json()["status"] == "ok", r.text
        assert _seat(client, game_id, "FRANCE")["user_id"] is not None
        # And only one FRANCE row exists -- the seat was reused, not duplicated.
        assert [p["power"] for p in client.get(f"/games/{game_id}/players").json()].count("FRANCE") == 1

    def test_two_joins_for_one_vacant_seat_give_it_to_one(self, client):
        """Join checked "vacant", then wrote the seat unconditionally: a second
        player whose check ran before the first one's write took the seat from
        them, and both were told they had joined."""
        game_id, a = _game_with_france(client)
        client.post(f"/games/{game_id}/quit", json=_as(a))
        vacant = db_service.get_player_by_game_id_and_power(game_id=game_id, power="FRANCE")
        b, c = _telegram_user(client, "first"), _telegram_user(client, "second")
        assert client.post(f"/games/{game_id}/join", json=_as(b, power="FRANCE")).status_code == 200
        with patch.object(db_service, "get_player_by_game_id_and_power", return_value=vacant):
            r = client.post(f"/games/{game_id}/join", json=_as(c, power="FRANCE"))
        assert r.status_code == 409 and r.json()["detail"] == "Power already taken"
        assert _seat(client, game_id, "FRANCE")["user_id"] == int(db_service.get_user_by_telegram_id(b).id)

    def test_two_joins_for_one_new_seat_give_the_loser_a_409(self, client):
        """Both saw no FRANCE row; the second insert hits ``uq_game_power`` and
        was answered with a raw 500."""
        game_id, _a = _game_with_france(client)
        c = _telegram_user(client, "racer")
        with patch.object(db_service, "get_player_by_game_id_and_power", return_value=None):
            r = client.post(f"/games/{game_id}/join", json=_as(c, power="FRANCE"))
        assert r.status_code == 409 and r.json()["detail"] == "Power already taken"

    def test_quitter_can_come_back(self, client):
        game_id, a = _game_with_france(client)
        fill_with_dummies(game_id)
        client.post(f"/games/{game_id}/quit", json=_as(a))
        r = client.post(f"/games/{game_id}/join", json=_as(a, power="FRANCE"))
        assert r.status_code == 200 and r.json()["status"] == "ok", r.text
        assert client.post("/games/set_orders", json=_as(a, game_id=game_id, power="FRANCE", orders=["A PAR H"])).status_code == 200

    def test_replace_of_a_held_seat_is_400_not_500(self, client):
        game_id, _a = _game_with_france(client)
        b = _telegram_user(client, "intruder")
        r = client.post(f"/games/{game_id}/replace", json=_as(b, power="FRANCE"))
        assert r.status_code == 400, r.text
        assert "already assigned" in r.json()["detail"]

    def test_join_of_a_held_seat_is_still_409(self, client):
        game_id, _a = _game_with_france(client)
        b = _telegram_user(client, "latecomer")
        r = client.post(f"/games/{game_id}/join", json=_as(b, power="FRANCE"))
        assert r.status_code == 409

    def test_replace_needs_a_real_vacated_seat_and_a_newcomer(self, client):
        game_id, a = _game_with_france(client)
        b = _telegram_user(client, "newcomer")
        # GERMANY was never taken: there is no seat row to take over.
        assert client.post(f"/games/{game_id}/replace", json=_as(b, power="GERMANY")).status_code == 404
        client.post(f"/games/{game_id}/quit", json=_as(a))
        assert client.post(f"/games/{game_id}/join", json=_as(b, power="ENGLAND")).status_code == 200
        r = client.post(f"/games/{game_id}/replace", json=_as(b, power="FRANCE"))
        assert (r.status_code, r.json()["detail"]) == (400, "User is already in the game")

    def test_an_admin_marks_a_seat_inactive_once(self, client):
        game_id, _a = _game_with_france(client)
        path = f"/games/{game_id}/players/FRANCE/mark_inactive"
        assert client.post(path, headers={"X-Admin-Token": ADMIN_TOKEN}).json()["status"] == "ok"
        assert client.post(path, headers={"X-Admin-Token": ADMIN_TOKEN}).json() == {"status": "already_inactive"}
        assert client.post(f"/games/{game_id}/players/ITALY/mark_inactive", headers={"X-Admin-Token": ADMIN_TOKEN}).status_code == 404


class TestJoinAndQuitRefusals:
    def test_join_names_an_unknown_power(self, client):
        game_id, _a = _game_with_france(client)
        b = _telegram_user(client, "atlantean")
        r = client.post(f"/games/{game_id}/join", json=_as(b, power="ATLANTIS"))
        assert (r.status_code, r.json()["detail"]) == (400, "Invalid power name: ATLANTIS")

    def test_quitting_a_game_you_are_not_in(self, client):
        game_id, _a = _game_with_france(client)
        b = _telegram_user(client, "stranger")
        assert client.post(f"/games/{game_id}/quit", json=_as(b)).json()["detail"] == "Player not found in game"
        assert client.post(f"/games/{game_id}/quit", json=_as(b, power="ITALY")).json()["detail"] == "Power not found in game"


class TestProcessTurnRequireAll:
    def test_refuses_naming_who_has_not_ordered(self, client):
        # A full table (BA6): FRANCE and GERMANY seated, the rest dummies, which
        # are never waited on.
        game_id, a = _game_with_france(client)
        b = _telegram_user(client, "germany")
        assert client.post(f"/games/{game_id}/join", json=_as(b, power="GERMANY")).status_code == 200
        for power in ("AUSTRIA", "ENGLAND", "ITALY", "RUSSIA", "TURKEY"):
            game_service.set_dummy(str(game_id), power, True)
        client.post("/games/set_orders", json=_as(a, game_id=game_id, power="FRANCE", orders=["A PAR H", "A MAR H", "F BRE H"]))
        r = client.post(f"/games/{game_id}/process_turn?require_all=true", headers=_BOT)
        assert r.status_code == 400
        assert r.json()["detail"] == "Not all powers have submitted orders: missing ['GERMANY']"

    def test_runs_once_every_non_dummy_power_has_ordered(self, client):
        others = ["AUSTRIA", "ENGLAND", "GERMANY", "ITALY", "RUSSIA", "TURKEY"]
        a = _telegram_user(client, "soloist")
        game_id = client.post("/games/create", json=_as(a, map_name="standard", dummy_powers=others), headers=_BOT).json()["game_id"]
        assert client.post(f"/games/{game_id}/join", json=_as(a, power="FRANCE")).status_code == 200
        path = f"/games/{game_id}/process_turn?require_all=true"
        assert client.post(path, headers=_BOT).status_code == 400
        client.post("/games/set_orders", json=_as(a, game_id=game_id, power="FRANCE", orders=["A PAR H", "A MAR H", "F BRE H"]))
        assert client.post(path, headers=_BOT).status_code == 200


class TestVacantSeatBlocksDraw:
    """BL3: a quit seat's draw vote is still required; players are told so."""

    def _table(self, client):
        game_id, a = _game_with_france(client)
        b = _telegram_user(client, "germany")
        r = client.post(f"/games/{game_id}/join", json=_as(b, power="GERMANY"))
        assert r.status_code == 200, r.text
        fill_with_dummies(game_id)
        return game_id, a, b

    def test_quit_announcement_names_the_seat_and_how_to_fill_it(self, client):
        game_id, a, b = self._table(client)
        with patch("server.api.routes.games.notify_players") as notify:
            assert client.post(f"/games/{game_id}/quit", json=_as(b)).status_code == 200
        text = notify.call_args[0][1]
        assert text == (
            f"GERMANY has left game {game_id}. Vacant: GERMANY. Someone can take the seat with "
            f"/replace {game_id} GERMANY, or the game's creator can make it a dummy with "
            f"/dummy {game_id} GERMANY. Until then its draw vote is still needed."
        )

    def test_quit_after_conceding_says_only_who_left(self, client):
        game_id, a, b = self._table(client)
        assert client.post(f"/games/{game_id}/concede", json=_as(b, power="GERMANY")).status_code == 200
        with patch("server.api.routes.games.notify_players") as notify:
            assert client.post(f"/games/{game_id}/quit", json=_as(b)).status_code == 200
        assert notify.call_args[0][1] == f"GERMANY (eliminated) has left game {game_id}."
        assert client.get(f"/games/{game_id}/draw_vote_status").json()["missing"] == ["FRANCE"]

    def test_marking_an_eliminated_seat_inactive_does_not_offer_it(self, client):
        game_id, a, b = self._table(client)
        assert client.post(f"/games/{game_id}/concede", json=_as(b, power="GERMANY")).status_code == 200
        with patch("server.api.routes.games.notify_players") as notify:
            r = client.post(f"/games/{game_id}/players/GERMANY/mark_inactive", headers={"X-Admin-Token": ADMIN_TOKEN})
        assert r.status_code == 200, r.text
        assert notify.call_args[0][1] == "GERMANY (eliminated) has been marked inactive by admin."

    def test_wait_flag_notifies_only_on_a_change(self, client):
        game_id, a, b = self._table(client)
        body = _as(a, power="FRANCE", waiting=True)
        with patch("server.api.routes.games.notify_players") as notify:
            for _ in range(2):
                assert client.post(f"/games/{game_id}/wait", json=body).status_code == 200
        assert [c[0][1] for c in notify.call_args_list] == [
            f"FRANCE asks game {game_id} to wait before the turn is processed."
        ]
        with patch("server.api.routes.games.notify_players") as notify:
            for _ in range(2):
                assert client.post(f"/games/{game_id}/wait", json={**body, "waiting": False}).status_code == 200
        assert [c[0][1] for c in notify.call_args_list] == [f"FRANCE is ready in game {game_id}."]

    def test_draw_vote_names_the_vacant_power_still_needed(self, client):
        game_id, a, b = self._table(client)
        assert client.post(f"/games/{game_id}/quit", json=_as(b)).status_code == 200
        with patch("server.api.shared.notify_players") as notify:
            r = client.post(f"/games/{game_id}/draw_vote", json=_as(a, power="FRANCE", vote=True))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["vacant"] == ["GERMANY"]
        assert body["quorum_reached"] is False
        text = notify.call_args[0][1]
        assert text.endswith(
            f"Use /draw {game_id} to agree. Vacant: GERMANY. Someone can take the seat "
            f"with /replace {game_id} GERMANY, or the game's creator can make it a dummy with "
            f"/dummy {game_id} GERMANY."
        )
        status = client.get(f"/games/{game_id}/draw_vote_status").json()
        assert status["vacant"] == ["GERMANY"]
        assert status["missing"] == ["GERMANY"]

    def test_a_filled_seat_is_not_vacant(self, client):
        game_id, a, b = self._table(client)
        assert client.get(f"/games/{game_id}/draw_vote_status").json()["vacant"] == []
