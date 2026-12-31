"""EU-M2 (history): a game's past turns live in ``game_turn_history``, and only there.

Processing a turn, a restore that rewinds the turns and an import write its rows in
the same transaction as the board. Two JSON columns, ``games.order_history`` and
``games.resolution_history``, held the history before: one migration fills the table from
them, a later one drops them, and their downgrades bring them back filled from the table.
"""
from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Optional

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from persistence.database import GameModel, GameTurnHistoryModel, MapSnapshotModel
from server._api_module import app
from server.api.shared import ADMIN_TOKEN, game_service
from server.response_cache import clear_response_cache
from tests.bot_client import BotTestClient
from tests.conftest import _get_db_url

import persistence.game_repo as game_repo

ADMIN = {"X-Admin-Token": ADMIN_TOKEN}

pytestmark = [pytest.mark.database, pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")]


def _session() -> Any:
    return game_service._repo._session_factory()


def _rows(game_id: str) -> dict[int, tuple[Optional[str], Any, Any]]:
    with _session() as session:
        row = session.query(GameModel).filter_by(game_id=game_id).one()
        return {
            h.turn_number: (h.phase_code, h.orders, h.resolution)
            for h in session.query(GameTurnHistoryModel).filter_by(game_id=row.id)
        }


def _contents(game_id: str) -> dict[int, tuple[Any, Any]]:
    """Each row's ``(orders, resolution)``, without its phase."""
    return {turn: (orders, resolution) for turn, (_p, orders, resolution) in _rows(game_id).items()}


def _json_columns(game_id: str) -> tuple[Any, Any]:
    """The game's ``order_history`` and ``resolution_history`` columns, on a schema
    downgraded to one that has them."""
    with _session() as session:
        row = session.execute(
            text("SELECT order_history, resolution_history FROM games WHERE game_id = :g"), {"g": game_id}
        ).one()
        return row.order_history, row.resolution_history


def _set_json_columns(game_id: str, order_history: Any, resolution_history: Any) -> None:
    with _session() as session:
        session.execute(
            text("UPDATE games SET order_history = CAST(:o AS json), resolution_history = CAST(:r AS json)"
                 " WHERE game_id = :g"),
            {"o": json.dumps(order_history), "r": json.dumps(resolution_history), "g": game_id},
        )
        session.commit()


def _phases(game_id: str) -> dict[int, str]:
    with _session() as session:
        row = session.query(GameModel).filter_by(game_id=game_id).one()
        return dict(
            session.query(MapSnapshotModel.turn_number, MapSnapshotModel.phase_code).filter_by(game_id=row.id).all()
        )


def _played_game() -> str:
    """S1901M with orders, F1901M with none (a resolution but no orders), W1901A
    (France's build), S1902M with orders: four processed turns."""
    game_id = game_service.create_game(map_name="standard")
    game_service.submit_orders(game_id, "FRANCE", ["A PAR - BUR", "A MAR - SPA", "F BRE - MAO"])
    game_service.submit_orders(game_id, "GERMANY", ["A MUN - RUH"])
    game_service.process_turn(game_id)
    game_service.process_turn(game_id)
    game_service.submit_orders(game_id, "FRANCE", ["BUILD A PAR"])
    game_service.process_turn(game_id)
    game_service.submit_orders(game_id, "FRANCE", ["A BUR - BEL"])
    game_service.process_turn(game_id)
    return game_id


PLAYED_ORDERS = {
    0: {"FRANCE": ["A PAR - BUR", "A MAR - SPA", "F BRE - MAO"], "GERMANY": ["A MUN - RUH"]},
    1: None,  # F1901M: nobody ordered
    2: {"FRANCE": ["BUILD A PAR"]},
    3: {"FRANCE": ["A BUR - BEL"]},
}


def _restore_to(game_id: str, turn: int) -> None:
    with _session() as session:
        row = session.query(GameModel).filter_by(game_id=game_id).one()
        snap = session.query(MapSnapshotModel).filter_by(game_id=row.id, turn_number=turn).one()
        state_json, phase_code = snap.state_json, snap.phase_code
    game_service.restore_snapshot(game_id, state_json, phase_code, turn=turn)


def test_each_processed_turn_writes_its_orders_and_its_resolution_as_one_row() -> None:
    game_id = game_service.create_game(map_name="standard")
    turns = [(["A PAR - BUR", "A MAR - SPA"], "S1901M"), ([], "F1901M"), (["BUILD A MAR"], "W1901A")]
    for turn, (orders, phase) in enumerate(turns):
        if orders:
            game_service.submit_orders(game_id, "FRANCE", orders)
        game_service.process_turn(game_id)
        last = game_service.last_resolution(game_id)
        assert last["phase"] == phase
        # The row of the turn just processed; the earlier ones are still there.
        assert _rows(game_id)[turn] == (phase, {"FRANCE": orders} if orders else None, last)
        assert sorted(_rows(game_id)) == list(range(turn + 1))


def test_a_turn_nobody_ordered_in_has_a_row_without_orders() -> None:
    game_id = _played_game()
    assert {t: o for t, (_p, o, _r) in _rows(game_id).items()} == PLAYED_ORDERS
    phases = {t: p for t, (p, _o, _r) in _rows(game_id).items()}
    assert phases == {0: "S1901M", 1: "F1901M", 2: "W1901A", 3: "S1902M"}
    assert phases == {t: p for t, p in _phases(game_id).items() if t in phases}
    assert {t: r["phase"] for t, (_p, _o, r) in _rows(game_id).items()} == phases


def _reads(game_id: str) -> dict[str, Any]:
    """Every answer that carries the game's history, over the API."""
    clear_response_cache()
    client = BotTestClient(app)
    paths = ["orders/history", "resolutions", "last_resolution", "export"]
    paths += [f"history/{turn}" for turn in _phases(game_id)]
    answers = {path: client.get(f"/games/{game_id}/{path}", headers=ADMIN) for path in paths}
    assert {path: r.status_code for path, r in answers.items()} == dict.fromkeys(paths, 200)
    # Without what names the game or the moment, so two games can be compared.
    doc = {path: r.json() for path, r in answers.items()}
    doc["export"]["snapshots"].sort(key=lambda s: s["turn"])  # exported in no particular order

    def strip(value: Any) -> Any:
        if isinstance(value, dict):
            volatile = {"exported_at", "created_at", "id", "snapshot_id", "game_id"}
            return {k: strip(v) for k, v in value.items() if k not in volatile}
        return [strip(v) for v in value] if isinstance(value, list) else value

    return dict(strip(doc))


def test_an_exported_and_imported_game_reads_the_same() -> None:
    client = BotTestClient(app)
    game_id = _played_game()
    assert _reads(game_id)["orders/history"]["order_history"] == {
        str(t): o for t, o in PLAYED_ORDERS.items() if o is not None
    }
    doc = client.get(f"/games/{game_id}/export", headers=ADMIN).json()
    answer = client.post("/games/import", json=doc, headers=ADMIN)
    assert answer.status_code == 200, answer.text
    imported = str(answer.json()["game_id"])
    assert _rows(imported) == _rows(game_id)
    assert _reads(imported) == _reads(game_id)


def test_a_restore_deletes_the_rows_from_its_turn_on() -> None:
    game_id = _played_game()
    rows = _rows(game_id)
    _restore_to(game_id, 2)
    assert _rows(game_id) == {0: rows[0], 1: rows[1]}
    assert game_service.last_resolution(game_id) == rows[1][2]
    assert list(game_service.resolution_history(game_id)) == ["0", "1"]
    game_service.process_turn(game_id)  # the replayed turn is turn 2 again
    assert sorted(_rows(game_id)) == [0, 1, 2]

    _restore_to(game_id, 0)
    assert (_rows(game_id), game_service.last_resolution(game_id)) == ({}, None)
    assert game_service.order_history(game_id) == {}


def test_the_row_is_written_in_the_board_s_transaction(monkeypatch: pytest.MonkeyPatch) -> None:
    """A turn whose write fails after its row was written leaves neither."""
    game_id = _played_game()
    rows, board = _rows(game_id), game_service.state_json(game_id)
    write = game_repo.upsert_turn_history

    def write_then_fail(*args: Any, **kwargs: Any) -> None:
        write(*args, **kwargs)
        raise RuntimeError("after the row")

    monkeypatch.setattr(game_repo, "upsert_turn_history", write_then_fail)
    with pytest.raises(RuntimeError, match="after the row"):
        game_service.process_turn(game_id)
    assert (_rows(game_id), game_service.state_json(game_id)) == (rows, board)


def test_a_stale_save_writes_no_row() -> None:
    game_id = _played_game()
    rows = _rows(game_id)
    with pytest.raises(game_repo.StaleGameError):
        game_service._repo.save_state(
            game_id,
            game_service.state_json(game_id) or {},
            phase_code="W1902A",
            status="active",
            expected_phase_code="S1902M",  # already processed
            order_history_entry={"FRANCE": ["A PAR H"]},
            resolution_history_entry={"results": []},
        )
    assert _rows(game_id) == rows


def test_an_import_rebuilds_the_rows_from_the_imported_histories() -> None:
    source = _played_game()
    game_id = game_service.create_game(map_name="standard")
    game_service.submit_orders(game_id, "ITALY", ["A VEN H"])
    game_service.process_turn(game_id)  # a row the import must replace
    game_service.import_histories(
        game_id,
        order_history=game_service.order_history(source),
        resolution_history=game_service.resolution_history(source),
        current_turn=4,
    )
    assert sorted(_contents(source)) == [0, 1, 2, 3]
    assert _contents(game_id) == _contents(source)
    # The phase comes from this game's own snapshots, which only turns 0 and 1 have
    # so far; a later turn's row learns its phase when that turn's snapshot is written.
    assert {t: p for t, (p, _o, _r) in _rows(game_id).items()} == {0: "S1901M", 1: "F1901M", 2: None, 3: None}


def test_an_import_of_one_history_keeps_the_other() -> None:
    game_id = _played_game()
    played = _contents(game_id)
    game_service.import_histories(game_id, order_history={"1": {"ITALY": ["A VEN H"]}})
    assert _contents(game_id) == {t: ({"ITALY": ["A VEN H"]} if t == 1 else None, played[t][1]) for t in played}
    game_service.import_histories(game_id, resolution_history={"0": {"results": []}})
    assert _contents(game_id) == {0: (None, {"results": []}), 1: ({"ITALY": ["A VEN H"]}, None)}


def test_an_imported_game_s_rows_get_the_phases_of_its_imported_snapshots() -> None:
    """``POST /games/import`` writes the histories before the exported snapshots:
    each row learns its phase when its turn's snapshot is written."""
    source = _played_game()
    client = BotTestClient(app)
    doc = client.get(f"/games/{source}/export", headers=ADMIN).json()
    imported = client.post("/games/import", json=doc, headers=ADMIN)
    assert imported.status_code == 200, imported.text
    assert _rows(imported.json()["game_id"]) == _rows(source)
    assert {t: p for t, (p, _o, _r) in _rows(source).items()} == {0: "S1901M", 1: "F1901M", 2: "W1901A", 3: "S1902M"}


ODD_KEYS_ORDERS = {"1": {"FRANCE": ["A PAR H"]}, "01": {"FRANCE": ["A PAR - BUR"]}, "99999999999": {}, "x": {}}
ODD_KEYS_RESOLUTIONS = {"1": {"results": []}, "001": {"results": [1]}, "1e3": {"results": []}}


def test_only_canonical_turn_numbers_that_fit_an_integer_become_rows() -> None:
    """``01`` would collide with ``1``, and ``99999999999`` overflows the column."""
    game_id = game_service.create_game(map_name="standard")
    game_service.import_histories(game_id, order_history=ODD_KEYS_ORDERS, resolution_history=ODD_KEYS_RESOLUTIONS)
    assert _rows(game_id) == {1: (None, {"FRANCE": ["A PAR H"]}, {"results": []})}


def _columns() -> set[str]:
    """Which of the two old columns ``games`` has."""
    with _session() as session:
        found = session.execute(text(
            "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public'"
            " AND table_name = 'games' AND column_name IN ('order_history', 'resolution_history')"
        ))
        return set(found.scalars())


@pytest.fixture
def alembic_cfg(monkeypatch: pytest.MonkeyPatch) -> Iterator[Config]:
    """The real migrations, on the test database; back at head afterwards."""
    root = Path(__file__).resolve().parent.parent
    monkeypatch.chdir(root)
    cfg = Config(str(root / "alembic.ini"))
    command.upgrade(cfg, "head")
    try:
        yield cfg
    finally:
        command.upgrade(cfg, "head")


BOTH = {"order_history", "resolution_history"}
# What an older game's columns could hold when they are dropped: turns that differ from
# the game's rows, one it has not reached, and what no reader could parse.
FROZEN_ORDERS = {"0": {"ITALY": ["A VEN - TYR"]}, "1": {"ITALY": []}, "9": {"TURKEY": ["F ANK - BLA"]}, "junk": [1]}
FROZEN_RESOLUTIONS = {"0": {"results": ["junk"], "phase": "X"}, "1": {"results": []}, "9": "junk", "junk": None}


def test_dropping_the_columns_keeps_every_turn_and_its_downgrade_fills_them(alembic_cfg: Config) -> None:
    """A rollback past the drop runs its downgrade first (``docs/DEPLOYMENT.md``), to a
    revision whose first releases still read the columns."""
    game_id, rewound = _played_game(), _played_game()
    _restore_to(rewound, 0)
    orders, resolutions = game_service.order_history(game_id), game_service.resolution_history(game_id)
    assert (sorted(orders), sorted(resolutions)) == (["0", "2", "3"], ["0", "1", "2", "3"])
    rows = _rows(game_id)
    assert _columns() == set()

    command.downgrade(alembic_cfg, "b2d3e4f5a6b7")
    assert _columns() == BOTH
    assert _json_columns(game_id) == (orders, resolutions)
    assert _json_columns(rewound) == (None, None)
    assert _rows(game_id) == rows

    _set_json_columns(game_id, FROZEN_ORDERS, FROZEN_RESOLUTIONS)
    command.upgrade(alembic_cfg, "head")
    assert _columns() == set()
    assert _rows(game_id) == rows
    assert _rows(rewound) == {}


def test_a_rollback_past_the_table_keeps_the_turns_in_the_columns(alembic_cfg: Config) -> None:
    """With the table gone the columns are the only record of the turns, and the
    upgrade fills the table from them, keeping the same keys as an import."""
    game_id, rewound = _played_game(), _played_game()
    _restore_to(rewound, 0)
    odd = game_service.create_game(map_name="standard")
    orders, resolutions = game_service.order_history(game_id), game_service.resolution_history(game_id)
    rows = _rows(game_id)

    command.downgrade(alembic_cfg, "a1c2d3e4f5a6")
    with _session() as session:
        assert session.execute(text("SELECT to_regclass('game_turn_history')")).scalar() is None
    assert _json_columns(game_id) == (orders, resolutions)
    assert _json_columns(rewound) == (None, None)

    _set_json_columns(odd, ODD_KEYS_ORDERS, ODD_KEYS_RESOLUTIONS)
    command.upgrade(alembic_cfg, "head")
    assert _rows(game_id) == rows
    assert _rows(rewound) == {}
    assert _rows(odd) == {1: (None, {"FRANCE": ["A PAR H"]}, {"results": []})}
