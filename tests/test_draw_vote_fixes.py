"""A draw vote from a power the quorum does not count is refused (409), not
announced and silently left out of the tally."""
from typing import Any

import pytest
from fastapi.testclient import TestClient

from engine.serialization import state_from_dict, state_to_dict
from engine.types import GameState
from server._api_module import app
from server.api.shared import game_service
from server.game_service import PowerNotVotingError
from tests.bot_client import BotTestClient
from tests.conftest import _get_db_url
from tests.test_vote_and_proposal_races import _as, _game

pytestmark = [pytest.mark.unit, pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")]


@pytest.fixture
def client() -> TestClient:
    return BotTestClient(app)


def test_a_power_with_no_units_cannot_vote_on_a_draw(client: TestClient) -> None:
    game_id, seats = _game(client, "FRANCE", "GERMANY")

    def without_france_units(current: dict[str, Any]) -> dict[str, Any]:
        s = state_from_dict(current)
        return state_to_dict(GameState(
            s.year, s.season, s.phase_type,
            units=frozenset(u for u in s.units if u.power != "FRANCE"), ownership=dict(s.ownership),
        ))

    game_service._repo.modify_state_json(game_id, without_france_units, expected_phase_code="S1901M")
    resp = client.post(f"/games/{game_id}/draw_vote", json=_as(seats["FRANCE"], power="FRANCE", vote=True))
    assert resp.status_code == 409
    assert resp.json()["detail"] == (
        "FRANCE has no units on the board; only powers with pieces on the board vote on a draw"
    )
    assert game_service._repo.get_draw_votes(game_id) == {}


def test_a_dummy_power_vote_is_refused(client: TestClient) -> None:
    game_id, _seats = _game(client, "FRANCE", "GERMANY")
    with pytest.raises(PowerNotVotingError) as e:
        game_service.submit_draw_vote(game_id, "ENGLAND", True)
    assert str(e.value) == "ENGLAND is a civil-disorder power; it has nobody to vote on a draw"
