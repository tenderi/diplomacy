"""EU-M2 (history): a game's past turns live in ``game_turn_history``, and only there.

Processing a turn, a restore that rewinds the turns and an import write its rows in
the same transaction as the board. The JSON columns that held the history before,
``games.order_history`` / ``games.resolution_history``, are neither read nor written
(step 3a), whatever an older game still has in them. The migration that made the table
fills it from those columns, and its downgrade fills them back from it.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import ModuleType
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


def _migration() -> ModuleType:
    path = Path(__file__).resolve().parent.parent / "alembic/versions/b2d3e4f5a6b7_game_turn_history.py"
    spec = importlib.util.spec_from_file_location("turn_history_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
    """The game's ``order_history`` and ``resolution_history`` columns as stored."""
    with _session() as session:
        row = session.query(GameModel).filter_by(game_id=game_id).one()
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


# In an older game's columns: turns that are not what the game has in them now (0 and
# 1), one it has not reached, and what no reader could parse. Any use of them shows.
FROZEN_ORDERS = {"0": {"ITALY": ["A VEN - TYR"]}, "1": {"ITALY": []}, "9": {"TURKEY": ["F ANK - BLA"]}, "junk": [1]}
FROZEN_RESOLUTIONS = {"0": {"results": ["junk"], "phase": "X"}, "1": {"results": []}, "9": "junk", "junk": None}


def _played_game(frozen: bool = False) -> str:
    """S1901M with orders, F1901M with none (a resolution but no orders), W1901A
    (France's build), S1902M with orders: four processed turns. ``frozen`` puts
    ``FROZEN_ORDERS`` and ``FROZEN_RESOLUTIONS`` in the JSON columns first."""
    game_id = game_service.create_game(map_name="standard")
    if frozen:
        _set_json_columns(game_id, FROZEN_ORDERS, FROZEN_RESOLUTIONS)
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


@pytest.mark.parametrize("frozen", [False, True], ids=["a new game", "an older game with frozen columns"])
def test_a_processed_turn_leaves_the_json_columns_untouched(frozen: bool) -> None:
    game_id = _played_game(frozen)
    assert _json_columns(game_id) == ((FROZEN_ORDERS, FROZEN_RESOLUTIONS) if frozen else (None, None))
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


def test_an_older_game_s_frozen_columns_change_nothing_it_does() -> None:
    """The same game played with the columns null and with old entries in them:
    every read, a restore, the replayed turn and an export imported again agree."""
    client = BotTestClient(app)
    games = {False: _played_game(False), True: _played_game(True)}
    assert _reads(games[True]) == _reads(games[False])
    assert _reads(games[True])["orders/history"]["order_history"] == {
        str(t): o for t, o in PLAYED_ORDERS.items() if o is not None
    }

    imported = {}
    for frozen, game_id in games.items():
        doc = client.get(f"/games/{game_id}/export", headers=ADMIN).json()
        answer = client.post("/games/import", json=doc, headers=ADMIN)
        assert answer.status_code == 200, answer.text
        imported[frozen] = str(answer.json()["game_id"])
        assert _rows(imported[frozen]) == _rows(game_id)
        assert _json_columns(imported[frozen]) == (None, None)
        assert _reads(imported[frozen]) == _reads(game_id)

    for game_id in games.values():
        _restore_to(game_id, 2)
        assert sorted(_rows(game_id)) == [0, 1]
        assert game_service.last_resolution(game_id) == game_service.resolution_history(game_id)["1"]
        assert list(game_service.resolution_history(game_id)) == ["0", "1"]
    assert _reads(games[True]) == _reads(games[False])
    for game_id in games.values():
        game_service.process_turn(game_id)
        assert sorted(_rows(game_id)) == [0, 1, 2]
    assert _reads(games[True]) == _reads(games[False])

    # A restore to the opening board: nothing is left, not the frozen turn 0 either.
    for game_id in games.values():
        _restore_to(game_id, 0)
        assert (_rows(game_id), game_service.last_resolution(game_id)) == ({}, None)
        assert game_service.order_history(game_id) == {}
    assert _json_columns(games[True]) == (FROZEN_ORDERS, FROZEN_RESOLUTIONS)
    assert _json_columns(games[False]) == (None, None)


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
    assert _json_columns(game_id) == (None, None)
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


def _backfill(game_id: str) -> None:
    """Delete ``game_id``'s rows and rebuild them from its JSON columns with the
    migration's backfill."""
    with _session() as session:
        row_id = session.query(GameModel.id).filter_by(game_id=game_id).scalar()
        # Only this game's rows: every other game already has its own.
        session.execute(text("DELETE FROM game_turn_history WHERE game_id = :g"), {"g": row_id})
        session.execute(text(_migration().BACKFILL_SQL + " AND g.id = :g"), {"g": row_id})
        session.commit()


def test_the_backfill_keeps_the_same_keys_as_the_import() -> None:
    game_id = game_service.create_game(map_name="standard")
    game_service.import_histories(game_id, order_history=ODD_KEYS_ORDERS, resolution_history=ODD_KEYS_RESOLUTIONS)
    written = _rows(game_id)
    assert sorted(written) == [1]
    _set_json_columns(game_id, ODD_KEYS_ORDERS, ODD_KEYS_RESOLUTIONS)
    _backfill(game_id)
    assert _rows(game_id) == written


def test_the_migration_s_downgrade_writes_the_columns_back_and_its_upgrade_the_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollback past the migration runs its downgrade first (``docs/DEPLOYMENT.md``),
    and the code it goes back to reads the columns: with the table gone, they are the
    only record of the turns. Runs the migration itself, not its SQL."""
    game_id, rewound = _played_game(frozen=True), _played_game(frozen=True)
    _restore_to(rewound, 0)
    orders, resolutions = game_service.order_history(game_id), game_service.resolution_history(game_id)
    assert (sorted(orders), sorted(resolutions)) == (["0", "2", "3"], ["0", "1", "2", "3"])
    rows = _rows(game_id)

    root = Path(__file__).resolve().parent.parent
    monkeypatch.chdir(root)
    cfg = Config(str(root / "alembic.ini"))
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "a1c2d3e4f5a6")
    try:
        with _session() as session:
            assert session.execute(text("SELECT to_regclass('game_turn_history')")).scalar() is None
        assert _json_columns(game_id) == (orders, resolutions)
        assert _json_columns(rewound) == (None, None)
    finally:
        command.upgrade(cfg, "head")
    assert _rows(game_id) == rows
    assert _rows(rewound) == {}
