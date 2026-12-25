"""EU-M3: who may read a game.

An open game is public. A *restricted* game -- linked to a Telegram group, or
with a join password -- answers every read route only to the bot secret and to
its members (a seat holder or the creator); anyone else gets the same 404 as a
game that does not exist. One dependency (``require_game_reader``) does it, so
the matrix below runs every game read route against every kind of caller and
game, and a route added without it fails ``test_every_game_read_route_is_covered``.
"""
import itertools
import time
from typing import Any, Dict, List, Tuple

import pytest
from fastapi.testclient import TestClient

from server._api_module import app
from server.api.shared import BOT_SECRET
from server.response_cache import invalidate_cache
from tests.conftest import _get_db_url
from tests.table_helpers import fill_with_dummies

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured"),
]

_counter = itertools.count()
BOT = {"X-Bot-Secret": BOT_SECRET}
PASSWORD = "secret-pw"
NOT_FOUND = (404, "Game not found")

# Every GET route under /games/{game_id}, with what a reader the route admits
# gets back: (path, status for the member, status for the bot, status for
# anyone else on an open game). The power-bound order read answers 403 to
# everyone but ENGLAND's own player -- the visibility check comes first.
READ_ROUTES: List[Tuple[str, int, int, int]] = [
    ("/games/{gid}/state", 200, 200, 200),
    ("/games/{gid}/players", 200, 200, 200),
    ("/games/{gid}/messages", 200, 200, 200),
    ("/games/{gid}/orders", 200, 200, 200),
    ("/games/{gid}/orders/history", 200, 200, 200),
    ("/games/{gid}/orders/ENGLAND", 200, 403, 403),
    ("/games/{gid}/last_resolution", 200, 200, 200),
    ("/games/{gid}/orders_status", 200, 200, 200),
    ("/games/{gid}/draw_vote_status", 200, 200, 200),
    ("/games/{gid}/deadline", 200, 200, 200),
    ("/games/{gid}/history/0", 200, 200, 200),
    ("/games/{gid}/resolutions", 200, 200, 200),
    ("/games/{gid}/snapshots", 200, 200, 200),
    ("/games/{gid}/legal_orders/ENGLAND", 200, 200, 200),
    ("/games/{gid}/map", 200, 200, 200),
    ("/games/{gid}/map/orders", 200, 403, 403),
    ("/games/{gid}/map/resolution", 200, 200, 200),
    ("/games/{gid}/map/history/0", 200, 200, 200),
    ("/games/{gid}/map/turn/0/orders", 200, 200, 200),
]
# Game GET routes guarded by something stricter than visibility (players or the
# bot only, or the admin token), so they are not in the matrix.
STRICTER = {
    "/games/{game_id}/channel",
    "/games/{game_id}/channel/group",
    "/games/{game_id}/channel/timeline",
    "/games/{game_id}/export",
}


def _user(client: TestClient) -> Dict[str, str]:
    email = f"eum3_{int(time.time() * 1000)}_{next(_counter)}@example.com"
    reg = client.post("/auth/register", json={"email": email, "password": "testpass123"})
    assert reg.status_code == 200, reg.text
    return {"Authorization": f"Bearer {reg.json()['access_token']}"}


def _game(client: TestClient, creator: Dict[str, str], member: Dict[str, str], kind: str) -> str:
    """A running game: the creator plays FRANCE, the member ENGLAND."""
    body: Dict[str, Any] = {"map_name": "standard", "initial_phase": "Movement"}
    if kind == "password":
        body["join_password"] = PASSWORD
    created = client.post("/games/create", json=body, headers=creator)
    assert created.status_code == 200, created.text
    gid = str(created.json()["game_id"])
    for headers, power in ((creator, "FRANCE"), (member, "ENGLAND")):
        join = client.post(f"/games/{gid}/join", json={"power": power, "join_password": PASSWORD}, headers=headers)
        assert join.status_code == 200, join.text
    if kind == "group":
        group = str(-1000000000000 - int(gid))
        link = client.post(f"/games/{gid}/channel/link", json={"channel_id": group}, headers=BOT)
        assert link.status_code == 200, link.text
    fill_with_dummies(gid)
    # One processed turn, so turn 0 has orders, a resolution and a snapshot.
    orders = client.post("/games/set_orders", json={"game_id": gid, "power": "FRANCE", "orders": ["A PAR - BUR"]}, headers=creator)
    assert orders.status_code == 200, orders.text
    processed = client.post(f"/games/{gid}/process_turn", headers=creator)
    assert processed.status_code == 200, processed.text
    return gid


@pytest.fixture(scope="module")
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture(scope="module")
def world(client: TestClient) -> Dict[str, Any]:
    creator, member, outsider = _user(client), _user(client), _user(client)
    games = {kind: _game(client, creator, member, kind) for kind in ("open", "password", "group")}
    return {"games": games, "member": member, "outsider": outsider, "anonymous": {}, "bot": BOT}


def test_every_game_read_route_is_covered() -> None:
    covered = {path.replace("{gid}", "{game_id}") for path, *_ in READ_ROUTES}
    covered = {p.replace("/0", "/{turn}").replace("/ENGLAND", "/{power}") for p in covered}
    game_reads = {
        path for path, methods in app.openapi()["paths"].items()
        if "get" in methods and path.startswith("/games/{game_id}")
    }
    assert game_reads - STRICTER == covered


@pytest.mark.parametrize("kind", ["open", "password", "group"])
@pytest.mark.parametrize("who", ["anonymous", "outsider", "member", "bot"])
@pytest.mark.parametrize("route", READ_ROUTES, ids=lambda r: r[0])
def test_read_visibility_matrix(client: TestClient, world: Dict[str, Any], route: Tuple[str, int, int, int], who: str, kind: str) -> None:
    path, member_status, bot_status, public_status = route
    r = client.get(path.format(gid=world["games"][kind]), headers=world[who])
    if kind != "open" and who in ("anonymous", "outsider"):
        assert (r.status_code, r.json().get("detail")) == NOT_FOUND
        return
    expected = {"member": member_status, "bot": bot_status}.get(who, public_status)
    assert r.status_code == expected, r.text


@pytest.mark.parametrize("kind", ["password", "group"])
@pytest.mark.parametrize("who", ["anonymous", "outsider"])
@pytest.mark.parametrize("form", ["0{gid}", "%20{gid}", "+{gid}", "00{gid}"])
@pytest.mark.parametrize("route", READ_ROUTES, ids=lambda r: r[0])
def test_a_non_canonical_id_does_not_get_around_the_check(
    client: TestClient, world: Dict[str, Any], route: Tuple[str, int, int, int], form: str, who: str, kind: str
) -> None:
    """``GameRepo`` falls back to ``int(game_id)``, so ``01``, `` 1`` and ``+1``
    reach game 1: they must be refused exactly as ``1`` is."""
    gid = form.format(gid=world["games"][kind])
    r = client.get(route[0].format(gid=gid), headers=world[who])
    assert (r.status_code, r.json().get("detail")) == NOT_FOUND


@pytest.mark.parametrize("form", ["0{gid}", " {gid}", "+{gid}"])
def test_the_sandbox_refuses_a_non_canonical_id_too(client: TestClient, world: Dict[str, Any], form: str) -> None:
    gid = form.format(gid=world["games"]["password"])
    r = client.post("/sandbox/start", json={"game_id": gid}, headers=world["outsider"])
    assert (r.status_code, r.json().get("detail")) == NOT_FOUND


@pytest.mark.parametrize("kind", ["password", "group"])
def test_a_members_cached_read_never_reaches_a_non_member(client: TestClient, world: Dict[str, Any], kind: str) -> None:
    """``/state`` and ``/players`` are response-cached by game id alone: the
    member's read fills the cache, and the outsider must still be refused."""
    gid = world["games"][kind]
    invalidate_cache(f"games/{gid}")
    for path in (f"/games/{gid}/state", f"/games/{gid}/players"):
        assert client.get(path, headers=world["member"]).status_code == 200
        for who in ("outsider", "anonymous"):
            r = client.get(path, headers=world[who])
            assert (r.status_code, r.json().get("detail")) == NOT_FOUND


def test_a_restricted_game_is_404_exactly_like_a_missing_one(client: TestClient, world: Dict[str, Any]) -> None:
    hidden = client.get(f"/games/{world['games']['password']}/state", headers=world["outsider"])
    missing = client.get("/games/99999999/state", headers=world["outsider"])
    assert (hidden.status_code, hidden.json()) == (missing.status_code, missing.json())


def test_a_player_who_quits_loses_access_and_the_creator_keeps_it(client: TestClient) -> None:
    creator, member = _user(client), _user(client)
    gid = _game(client, creator, member, "password")
    assert client.get(f"/games/{gid}/state", headers=member).status_code == 200
    quit_ = client.post(f"/games/{gid}/quit", json={"power": "ENGLAND"}, headers=member)
    assert quit_.status_code == 200, quit_.text
    r = client.get(f"/games/{gid}/state", headers=member)
    assert (r.status_code, r.json().get("detail")) == NOT_FOUND
    quit_ = client.post(f"/games/{gid}/quit", json={"power": "FRANCE"}, headers=creator)
    assert quit_.status_code == 200, quit_.text
    assert client.get(f"/games/{gid}/state", headers=creator).status_code == 200


def test_an_invalid_token_is_an_outsider(client: TestClient, world: Dict[str, Any]) -> None:
    r = client.get(f"/games/{world['games']['group']}/state", headers={"Authorization": "Bearer nonsense"})
    assert (r.status_code, r.json().get("detail")) == NOT_FOUND


@pytest.mark.parametrize(
    "kind,who,status",
    [("open", "outsider", 200), ("password", "outsider", 404), ("group", "outsider", 404),
     ("password", "member", 200), ("group", "member", 200)],
)
def test_the_sandbox_starts_only_from_a_board_the_caller_may_read(
    client: TestClient, world: Dict[str, Any], kind: str, who: str, status: int
) -> None:
    gid = world["games"][kind]
    r = client.post("/sandbox/start", json={"game_id": gid}, headers=world[who])
    assert r.status_code == status, r.text
    if status == 200:
        assert r.json()["source_game_id"] == gid
    else:
        assert r.json()["detail"] == "Game not found"
