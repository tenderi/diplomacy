"""Player-facing text fixes: convoyed moves, how a game is won, the auto-process wait."""
from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from server.game_service import GameService
from server.telegram_bot import help_text
from server.telegram_bot import orders as bot_orders

pytestmark = pytest.mark.unit


class _Repo:
    def __init__(self, resolution: dict[str, Any]) -> None:
        self.resolution = resolution

    def get_resolution_history(self, _game_id: str) -> dict[str, Any]:
        return {"3": self.resolution}

    def get_order_history(self, _game_id: str) -> dict[str, Any]:
        return {"3": {}}


def _r(order_str: str, order: dict[str, Any], result: str = "OK") -> dict[str, Any]:
    return {"order": order, "order_str": order_str, "result": result, "dislodged": False, "retreat_options": []}


def test_a_convoyed_move_reads_via_convoy_whether_it_succeeds_or_bounces() -> None:
    results = [
        _r("A WAL - BEL VIA", {"type": "MOVE", "power": "ENGLAND", "unit": "WAL", "dest": "BEL"}),
        _r("A BEL - LON VIA", {"type": "MOVE", "power": "FRANCE", "unit": "BEL", "dest": "LON"}, "BOUNCE"),
    ]
    out = GameService(_Repo({"results": results})).turn_outcomes("1", 3)
    assert out["ENGLAND"] == ["A WAL - BEL VIA CONVOY succeeded."]
    assert out["FRANCE"] == ["A BEL - LON VIA CONVOY bounced."]


def test_rules_text_names_how_a_game_is_won() -> None:
    assert "• Win with 18 supply centres, or by an agreed draw" in help_text.RULES_TEXT
    assert "Eliminate other powers" not in help_text.RULES_TEXT


MOVE = {"phase_type": "MOVEMENT", "units": [{"kind": "F", "location": "NWG"}, {"kind": "A", "location": "PAR"}]}


def _api(auto_process: bool, deadline: object):
    def get(path: str, **_kw: Any) -> dict[str, Any]:
        if "/orders_status" in path:
            return {"auto_process": auto_process}
        if path.endswith("/deadline"):
            return {"deadline": deadline}
        return {"orders": ["A PAR - BUR"]} if "/orders/" in path else MOVE
    return patch.object(bot_orders, "api_get", side_effect=get)


def test_movement_says_auto_processing_waits_when_nothing_else_will_process_it() -> None:
    with _api(True, None):
        assert bot_orders.unordered_note("1", "ENGLAND", "5") == (
            "No order yet (holds): F NWG. Auto-processing waits until every unit has an order, "
            "so send a hold (H) for any that should stay."
        )


def test_movement_note_stays_plain_with_a_deadline_or_without_auto_process() -> None:
    with _api(True, "2026-12-30T12:00:00"):
        assert bot_orders.unordered_note("1", "ENGLAND", "5") == "No order yet (holds): F NWG"
    with _api(False, None):
        assert bot_orders.unordered_note("1", "ENGLAND", "5") == "No order yet (holds): F NWG"
