"""EU-M2 (history): ``game_turn_history`` rows mirror the JSON history columns.

Every write of ``games.order_history`` / ``games.resolution_history`` also writes
the turn's row in the same transaction (processing a turn, a restore that rewinds
the turns, an import), and the migration's backfill builds the same rows from the
JSON columns alone (step 1). Every read comes from the rows (step 2), so the rows
must equal the columns, and the reads must not need the columns at all.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any, Optional

import pytest
from sqlalchemy import text

from persistence.database import GameModel, GameTurnHistoryModel, MapSnapshotModel
from server._api_module import app
from server.api.shared import ADMIN_TOKEN, game_service
from server.response_cache import clear_response_cache
from tests.bot_client import BotTestClient
from tests.conftest import _get_db_url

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


def _from_json(game_id: str) -> dict[int, tuple[Any, Any]]:
    """What the JSON columns say each turn's row must hold."""
    orders, resolutions = _json_columns(game_id)
    return {int(k): (orders.get(k), resolutions.get(k)) for k in set(orders) | set(resolutions)}


def _json_columns(game_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The game's ``order_history`` and ``resolution_history`` columns as stored."""
    with _session() as session:
        row = session.query(GameModel).filter_by(game_id=game_id).one()
        return dict(row.order_history or {}), dict(row.resolution_history or {})


def _blank_json_columns(game_id: str) -> None:
    with _session() as session:
        row = session.query(GameModel).filter_by(game_id=game_id).one()
        row.order_history = None
        row.resolution_history = None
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


def test_each_processed_turn_writes_the_row_its_json_entries_hold() -> None:
    game_id = _played_game()
    expected = _from_json(game_id)
    assert sorted(expected) == [0, 1, 2, 3]
    assert expected[1][0] is None  # F1901M: nobody ordered, so no order_history key
    assert {t: (o, r) for t, (_p, o, r) in _rows(game_id).items()} == expected
    phases = {t: p for t, (p, _o, _r) in _rows(game_id).items()}
    assert phases == {0: "S1901M", 1: "F1901M", 2: "W1901A", 3: "S1902M"}
    assert phases == {t: p for t, p in _phases(game_id).items() if t in phases}


def test_a_restore_drops_the_rewound_turns_rows() -> None:
    game_id = _played_game()
    with _session() as session:
        row = session.query(GameModel).filter_by(game_id=game_id).one()
        snap = session.query(MapSnapshotModel).filter_by(game_id=row.id, turn_number=2).one()
        state_json, phase_code = snap.state_json, snap.phase_code
    game_service.restore_snapshot(game_id, state_json, phase_code, turn=2)
    assert sorted(_rows(game_id)) == [0, 1]
    assert {t: (o, r) for t, (_p, o, r) in _rows(game_id).items()} == _from_json(game_id)
    # The replayed turn writes its row again.
    game_service.process_turn(game_id)
    assert sorted(_rows(game_id)) == [0, 1, 2]
    assert {t: (o, r) for t, (_p, o, r) in _rows(game_id).items()} == _from_json(game_id)


def test_an_import_rebuilds_the_rows_from_the_imported_columns() -> None:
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
    expected = _from_json(source)
    assert _from_json(game_id) == expected
    assert {t: (o, r) for t, (_p, o, r) in _rows(game_id).items()} == expected
    # The phase comes from this game's own snapshots, which only turns 0 and 1 have
    # so far; a later turn's row learns its phase when that turn's snapshot is written.
    assert {t: p for t, (p, _o, _r) in _rows(game_id).items()} == {0: "S1901M", 1: "F1901M", 2: None, 3: None}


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
    """Delete ``game_id``'s rows and rebuild them with the migration's backfill."""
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
    _backfill(game_id)
    assert _rows(game_id) == written


def test_the_backfill_builds_the_rows_the_dual_write_does() -> None:
    game_id = _played_game()
    written = _rows(game_id)
    _backfill(game_id)
    assert _rows(game_id) == written


def test_the_history_reads_equal_the_json_columns() -> None:
    """Step 2 changes where the history is read from, not what a reader gets."""
    game_id = _played_game()
    orders, resolutions = _json_columns(game_id)
    assert game_service.order_history(game_id) == orders
    assert game_service.resolution_history(game_id) == resolutions
    assert list(game_service.resolution_history(game_id)) == ["0", "1", "2", "3"]


def test_the_api_reads_the_history_from_the_rows_not_the_json_columns() -> None:
    game_id = _played_game()
    client = BotTestClient(app)
    paths = (f"/games/{game_id}/orders/history", f"/games/{game_id}/resolutions", f"/games/{game_id}/export")

    def read(path: str) -> Any:
        body = client.get(path, headers=ADMIN).json()
        body.pop("exported_at", None)  # the export's own clock
        return body

    before = {path: read(path) for path in paths}
    assert before[f"/games/{game_id}/orders/history"]["order_history"]["0"]["FRANCE"] == [
        "A PAR - BUR",
        "A MAR - SPA",
        "F BRE - MAO",
    ]
    _blank_json_columns(game_id)
    clear_response_cache()
    for path, body in before.items():
        assert read(path) == body, path


def test_a_restore_takes_last_resolution_from_the_rows() -> None:
    game_id = _played_game()
    expected = game_service.resolution_history(game_id)["1"]
    _blank_json_columns(game_id)
    with _session() as session:
        row = session.query(GameModel).filter_by(game_id=game_id).one()
        snap = session.query(MapSnapshotModel).filter_by(game_id=row.id, turn_number=2).one()
        state_json, phase_code = snap.state_json, snap.phase_code
    game_service.restore_snapshot(game_id, state_json, phase_code, turn=2)
    assert game_service.last_resolution(game_id) == expected
    assert sorted(game_service.resolution_history(game_id)) == ["0", "1"]
