"""
Unit tests for maps API routes.

Tests map image generation endpoints.
"""
import time

import pytest
from fastapi.testclient import TestClient

from tests.bot_client import BotTestClient
from unittest.mock import patch, MagicMock

from server._api_module import app
from tests.conftest import _get_db_url
from tests.table_helpers import fill_with_dummies

BOT_SECRET = "test_bot_secret_for_tests"
_BOT = {"X-Bot-Secret": BOT_SECRET}  # generate_map* and snapshot need an authenticated caller


@pytest.fixture
def client():
    """Create test client."""
    return BotTestClient(app)


def _register_and_login(client, prefix="maps"):
    """Register a user and return Bearer auth headers."""
    email = f"{prefix}_{int(time.time() * 1000)}@example.com"
    reg = client.post("/auth/register", json={"email": email, "password": "testpass123"})
    assert reg.status_code == 200, f"Registration failed: {reg.text}"
    return {"Authorization": f"Bearer {reg.json()['access_token']}"}


def _create_game(client, headers):
    """Create a game with auth and return game_id."""
    resp = client.post("/games/create", json={"map_name": "standard", "initial_phase": "Movement"}, headers=headers)
    assert resp.status_code == 200, f"Game creation failed: {resp.text}"
    return resp.json()["game_id"]


_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_NONTRIVIAL_PNG_BYTES = 5000  # a bare/near-empty board renders far smaller than this


def _assert_rendered(resp, suffix: str) -> None:
    """The route wrote a real, non-trivial PNG where it says it did, with no
    render warnings (a warning means the primary render failed and the route
    handed back a blank fallback board -- see ``_render_and_save``)."""
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["status"] == "ok"
    assert data["phase_code"] == "S1901M"
    assert "render_warnings" not in data, data.get("render_warnings")
    assert suffix in data["map_path"]
    with open(data["map_path"], "rb") as f:
        png = f.read()
    assert png[:8] == _PNG_MAGIC
    assert len(png) > _NONTRIVIAL_PNG_BYTES


@pytest.mark.unit
class TestGenerateMap:
    """Test generate map endpoint."""
    
    def test_generate_map_game_not_found(self, client):
        """Test generating map for non-existent game."""
        resp = client.post("/games/nonexistent/generate_map", headers=_BOT)
        assert resp.status_code == 404

    @pytest.mark.map
    @pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
    def test_generate_map_success(self, client):
        headers = _register_and_login(client, "genmap")
        game_id = _create_game(client, headers)
        _assert_rendered(client.post(f"/games/{game_id}/generate_map", headers=_BOT), f"game_{game_id}_S1901M")


@pytest.mark.unit
class TestGenerateOrdersMap:
    """Test generate orders map endpoint."""
    
    def test_generate_orders_map_game_not_found(self, client):
        """Test generating orders map for non-existent game."""
        resp = client.post("/games/nonexistent/generate_map/orders", headers=_BOT)
        assert resp.status_code == 404

    @pytest.mark.map
    @pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
    def test_generate_orders_map_success_with_pending_orders(self, client):
        client.post("/users/persistent_register", json={"bot_secret": BOT_SECRET, "telegram_id": "genmap_orders"})
        headers = _register_and_login(client, "genmap_orders")
        game_id = _create_game(client, headers)
        join = client.post(f"/games/{int(game_id)}/join", json={"telegram_id": "genmap_orders", "bot_secret": BOT_SECRET, "game_id": int(game_id), "power": "FRANCE"})
        assert join.status_code == 200, join.text
        fill_with_dummies(game_id)
        submit = client.post("/games/set_orders", json={
            "game_id": game_id, "power": "FRANCE", "orders": ["A PAR - BUR", "F BRE - MAO"],
            "telegram_id": "genmap_orders", "bot_secret": BOT_SECRET,
        })
        assert submit.status_code == 200, submit.text
        assert all(r["success"] for r in submit.json()["results"])
        _assert_rendered(client.post(f"/games/{game_id}/generate_map/orders", headers=_BOT), "_orders_")


@pytest.mark.unit
class TestGenerateResolutionMap:
    """Test generate resolution map endpoint."""
    
    def test_generate_resolution_map_game_not_found(self, client):
        """Test generating resolution map for non-existent game."""
        resp = client.post("/games/nonexistent/generate_map/resolution", headers=_BOT)
        assert resp.status_code == 404

    @pytest.mark.map
    @pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
    def test_generate_resolution_map_success_before_and_after_a_turn(self, client):
        headers = _register_and_login(client, "genmap_res")
        game_id = _create_game(client, headers)
        # No turn processed yet: falls back to a plain board, still a real PNG.
        _assert_rendered(client.post(f"/games/{game_id}/generate_map/resolution", headers=_BOT), "_resolution_")
        fill_with_dummies(game_id)
        processed = client.post(f"/games/{game_id}/process_turn", headers={"X-Bot-Secret": BOT_SECRET})
        assert processed.status_code == 200, processed.text
        resp = client.post(f"/games/{game_id}/generate_map/resolution", headers=_BOT)
        assert resp.status_code == 200, resp.text
        assert resp.json()["phase_code"] == "F1901M"
        assert "render_warnings" not in resp.json()
    


@pytest.mark.unit
class TestGetMapPreviewPng:
    """Test GET /maps/{map_name}/preview.png -- the unit-less sample board used by
    the bot's "View Sample Map" button."""

    def test_preview_standard_returns_real_png(self, client):
        resp = client.get("/maps/standard/preview.png")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/png"
        assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"

    def test_preview_unknown_map_name_is_404(self, client):
        resp = client.get("/maps/not-a-real-map/preview.png")
        assert resp.status_code == 404

    def test_preview_second_request_hits_renderer_byte_cache(self, client):
        """The route calls ``Map.render_board_png`` on every request, but that
        function's own ``MapCache`` (keyed by svg_path/units/phase_info, which are
        fixed here) should short-circuit the actual SVG->PNG conversion on repeat
        calls for the same map name -- no second caching layer needed in the route."""
        from rendering import map as map_module

        # Warm the cache first, outside the patch, so this test doesn't depend on
        # whether an earlier test already populated it.
        warm = client.get("/maps/standard/preview.png")
        assert warm.status_code == 200

        with patch.object(map_module, "cairosvg") as mock_cairosvg:
            resp = client.get("/maps/standard/preview.png")

        assert resp.status_code == 200
        assert resp.content == warm.content
        mock_cairosvg.svg2png.assert_not_called()


@pytest.mark.unit
class TestGetGameOrdersMapPng:
    """Test GET /games/{game_id}/map/orders -- streams the orders-overlay PNG
    as bytes (E1c), unlike the pre-existing POST .../generate_map/orders which
    only returns a server-filesystem path unreachable from a browser."""

    def test_orders_map_game_not_found(self, client):
        resp = client.get("/games/nonexistent/map/orders")
        assert resp.status_code == 404

    @pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
    def test_orders_map_is_refused_to_anyone_not_seated(self, client):
        """Pending orders are secret until the turn is processed: no caller
        (403), and a signed-in user who holds no power here (403)."""
        headers = _register_and_login(client, "ordersmap_out")
        game_id = _create_game(client, headers)
        assert client.get(f"/games/{game_id}/map/orders").status_code == 403
        resp = client.get(f"/games/{game_id}/map/orders", headers=headers)
        assert resp.status_code == 403, resp.text

    @pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
    def test_orders_map_returns_real_png_with_no_orders_submitted(self, client):
        """Renders a plain board for a seated player who has no orders in yet."""
        headers = _register_and_login(client, "ordersmap")
        game_id = _create_game(client, headers)
        join = client.post(f"/games/{game_id}/join", json={"power": "FRANCE"}, headers=headers)
        assert join.status_code == 200, join.text
        resp = client.get(f"/games/{game_id}/map/orders", headers=headers)
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == "image/png"
        assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"

    @pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
    def test_orders_map_draws_only_the_callers_own_orders(self, client):
        """France and Germany both have orders in; France's map shows France's
        arrows and none of Germany's."""
        france = _register_and_login(client, "ordersmap_fr")
        germany = _register_and_login(client, "ordersmap_de")
        game_id = _create_game(client, france)
        orders = ((france, "FRANCE", "A PAR - BUR"), (germany, "GERMANY", "A MUN - RUH"))
        for headers, power, _ in orders:
            join = client.post(f"/games/{game_id}/join", json={"power": power}, headers=headers)
            assert join.status_code == 200, join.text
        fill_with_dummies(game_id)
        for headers, power, order in orders:
            ordered = client.post(
                "/games/set_orders", json={"game_id": game_id, "power": power, "orders": [order]}, headers=headers
            )
            assert ordered.status_code == 200, ordered.text

        with patch("server.api.routes.maps.Map.render_board_png_orders", return_value=b"png") as render:
            resp = client.get(f"/games/{game_id}/map/orders", headers=france)
        assert resp.status_code == 200, resp.text
        order_viz = render.call_args[0][2]
        assert set(order_viz) == {"FRANCE"}, order_viz

        resp = client.get(f"/games/{game_id}/map/orders", headers=france)
        assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.unit
class TestGetGameResolutionMapPng:
    """Test GET /games/{game_id}/map/resolution -- streams the
    resolution-overlay PNG as bytes (E1c)."""

    def test_resolution_map_game_not_found(self, client):
        resp = client.get("/games/nonexistent/map/resolution")
        assert resp.status_code == 404

    @pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
    def test_resolution_map_falls_back_to_plain_board_before_any_turn(self, client):
        """No turn processed yet -> no last_resolution -> plain board, not 500."""
        headers = _register_and_login(client, "resmap")
        game_id = _create_game(client, headers)
        resp = client.get(f"/games/{game_id}/map/resolution")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/png"
        assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"

    def test_resolution_map_marks_a_standoff_after_an_ordinary_turn(self, client):
        """PAR and MUN bounce in BUR. No one is dislodged, so there is no retreat phase
        and the engine's ``contested`` set is already empty; the marker must still be drawn."""
        from server.api.shared import game_service
        from rendering.overlays import render_board_png_resolution

        game_id = _create_game(client, _register_and_login(client, "standoff"))
        game_service.submit_orders(game_id, "FRANCE", ["A PAR - BUR"])
        game_service.submit_orders(game_id, "GERMANY", ["A MUN - BUR"])
        fill_with_dummies(game_id)
        assert client.post(f"/games/{game_id}/process_turn", headers=_BOT).status_code == 200
        with patch("server.api.routes.maps.Map.render_board_png_resolution", side_effect=render_board_png_resolution) as render:
            resp = client.get(f"/games/{game_id}/map/resolution")
        assert resp.status_code == 200 and resp.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert render.call_args.args[3]["conflicts"] == [{"province": "BUR", "result": "standoff"}]

    @pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
    def test_resolution_map_is_drawn_on_the_board_the_orders_were_given_on(self, client):
        """It used to draw the arrows over the board the turn produced, where the army
        that moved PAR->BUR stands in BUR and wore the markers of whatever happened there."""
        from server.api.shared import game_service
        from rendering.overlays import render_board_png_resolution

        game_id = _create_game(client, _register_and_login(client, "resboard"))
        game_service.submit_orders(game_id, "FRANCE", ["A PAR - BUR"])
        fill_with_dummies(game_id)
        assert client.post(f"/games/{game_id}/process_turn", headers=_BOT).status_code == 200
        with patch("server.api.routes.maps.Map.render_board_png_resolution", side_effect=render_board_png_resolution) as render:
            assert client.get(f"/games/{game_id}/map/resolution").status_code == 200
        units = render.call_args.args[1]
        assert "A PAR" in units["FRANCE"] and "A BUR" not in units["FRANCE"]
        assert render.call_args.kwargs["phase_info"]["phase_code"] == "S1901M"


    @pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
    def test_resolution_map_after_process_turn(self, client):
        """After a turn is processed, renders the resolution-arrow overlay."""
        headers = _register_and_login(client, "resmap2")
        game_id = _create_game(client, headers)
        # process_turn now requires bot-secret/admin-token/membership (E1d) --
        # the game creator hasn't joined as a power, so use the bot-secret path.
        fill_with_dummies(game_id)
        process_resp = client.post(
            f"/games/{game_id}/process_turn", headers={"X-Bot-Secret": BOT_SECRET}
        )
        assert process_resp.status_code == 200, process_resp.text

        resp = client.get(f"/games/{game_id}/map/resolution")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/png"
        assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"


@pytest.mark.unit
class TestGetGameMapHistoryPng:
    """Test GET /games/{game_id}/map/history/{turn} — renders a persisted snapshot."""

    def test_history_game_not_found(self, client):
        resp = client.get("/games/nonexistent/map/history/0")
        assert resp.status_code == 404

    @pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
    def test_history_no_snapshot_for_turn(self, client):
        """A real game with no snapshot yet at that turn number -> 404."""
        headers = _register_and_login(client, "maphist_missing")
        game_id = _create_game(client, headers)
        resp = client.get(f"/games/{game_id}/map/history/999")
        assert resp.status_code == 404

    @pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
    def test_history_renders_saved_snapshot(self, client):
        """A snapshot taken via POST /snapshot is fetchable as a PNG at its turn."""
        headers = _register_and_login(client, "maphist_ok")
        game_id = _create_game(client, headers)
        snap = client.post(f"/games/{int(game_id)}/snapshot", headers=_BOT)
        assert snap.status_code == 200, snap.text
        turn = snap.json()["turn"]

        resp = client.get(f"/games/{game_id}/map/history/{turn}")
        assert resp.status_code == 200
        assert resp.headers["content-type"] == "image/png"
        assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert resp.headers["X-Phase-Code"] == "S1901M"




@pytest.mark.map
@pytest.mark.skipif(not _get_db_url(), reason="Database URL not configured")
class TestGetGameMapPngLive:
    """``GET /games/{id}/map`` through the real handler (the live map behind the
    web MapViewer and the bot's map buttons; bot tests stub the fetch)."""

    @pytest.fixture(autouse=True)
    def _fresh_cache(self):
        from rendering.map import Map
        Map.clear_map_cache()
        yield
        Map.clear_map_cache()

    def test_unknown_game_is_404(self, client):
        resp = client.get("/games/no-such-game/map")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Game not found"

    def test_movement_phase_returns_real_png(self, client):
        game_id = _create_game(client, _register_and_login(client, "livemap"))
        resp = client.get(f"/games/{game_id}/map")
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == "image/png"
        assert resp.content[:8] == _PNG_MAGIC
        assert len(resp.content) > _NONTRIVIAL_PNG_BYTES

    def test_phone_variant_reaches_the_renderer(self, client):
        game_id = _create_game(client, _register_and_login(client, "phonemap"))
        default = client.get(f"/games/{game_id}/map")
        phone = client.get(f"/games/{game_id}/map?variant=phone")
        assert phone.status_code == 200, phone.text
        assert phone.content[:8] == _PNG_MAGIC
        assert phone.content != default.content
        assert client.get(f"/games/{game_id}/map").content == default.content
        # The resolution route (no turn processed yet: the live board) takes it too.
        res = client.get(f"/games/{game_id}/map/resolution")
        res_phone = client.get(f"/games/{game_id}/map/resolution?variant=phone")
        assert res_phone.content != res.content

    def test_unknown_variant_is_422(self, client):
        game_id = _create_game(client, _register_and_login(client, "badvariant"))
        assert client.get(f"/games/{game_id}/map?variant=huge").status_code == 422

    def test_variant_is_passed_to_the_orders_renderer(self, client):
        headers = _register_and_login(client, "phoneorders")
        game_id = _create_game(client, headers)
        with patch("server.api.routes.maps._own_pending_orders", return_value={}), \
                patch("server.api.routes.maps.Map.render_board_png_orders", return_value=b"png") as render:
            client.get(f"/games/{game_id}/map/orders?variant=phone", headers=headers)
        assert render.call_args.kwargs["variant"] == "phone"

    def test_retreat_phase_returns_png_that_differs_from_movement(self, client):
        from engine.serialization import state_to_dict
        from engine.types import GameState, Location, PhaseType, Season, Unit, UnitKind
        from server.api.shared import game_service

        game_id = _create_game(client, _register_and_login(client, "liveretreat"))
        state = GameState(
            year=1901, season=Season.SPRING, phase_type=PhaseType.MOVEMENT,
            units=frozenset({
                Unit(UnitKind.ARMY, "FRANCE", Location("BUR")),
                Unit(UnitKind.ARMY, "FRANCE", Location("RUH")),
                Unit(UnitKind.ARMY, "GERMANY", Location("MUN")),
                Unit(UnitKind.ARMY, "GERMANY", Location("BER")),
            }),
            ownership={"PAR": "FRANCE", "MUN": "GERMANY", "BER": "GERMANY"},
        )
        game_service.restore_snapshot(game_id, state_to_dict(state), phase_code="S1901M")
        movement = client.get(f"/games/{game_id}/map")
        assert movement.status_code == 200, movement.text

        game_service.submit_orders(game_id, "FRANCE", ["A BUR - MUN", "A RUH S A BUR - MUN"])
        game_service.submit_orders(game_id, "GERMANY", ["A MUN H", "A BER H"])
        assert game_service.process_turn(game_id)["phase"] == "S1901R"

        retreat = client.get(f"/games/{game_id}/map")
        assert retreat.status_code == 200, retreat.text
        assert retreat.headers["content-type"] == "image/png"
        assert retreat.content[:8] == _PNG_MAGIC
        assert len(retreat.content) > _NONTRIVIAL_PNG_BYTES
        assert retreat.content != movement.content


@pytest.mark.map
def test_province_positions_match_served_png(client):
    """The positions are in the pixel space of the PNG a game's map route serves."""
    import io

    from PIL import Image

    resp = client.get("/maps/standard/province_positions")
    assert resp.status_code == 200
    body = resp.json()
    assert (body["width"], body["height"]) == (1835, 1360)
    assert body["positions"]["PAR"] == [488.5, 845.0]
    assert body["positions"]["STP/NC"] == [1232.0, 235.0]
    assert len(body["positions"]) == 87

    headers = _register_and_login(client, "pos")
    game_id = _create_game(client, headers)
    for variant in ("default", "phone"):
        png = client.get(f"/games/{game_id}/map?variant={variant}", headers=headers)
        assert png.status_code == 200
        img = Image.open(io.BytesIO(png.content))
        assert img.width == body["width"]
        assert img.height >= body["height"]  # the footer is appended below the board
        for x, y in body["positions"].values():
            assert 0 <= x < img.width and 0 <= y < body["height"]


@pytest.mark.map
def test_province_positions_land_on_the_unit_token(client):
    """A known unit is drawn at its province's position in the served image."""
    from rendering.board import render_base
    from rendering.view_adapter import svg_path_for_map_name

    pos = client.get("/maps/standard/province_positions").json()["positions"]
    svg = svg_path_for_map_name("standard")
    plain = render_base(svg, {})
    with_unit = render_base(svg, {"FRANCE": ["A PAR"]})
    x, y = (int(round(v)) for v in pos["PAR"])
    assert plain.getpixel((x, y)) != with_unit.getpixel((x, y))  # Paris is tinted at the position
    assert plain.getpixel((5, 5)) == with_unit.getpixel((5, 5))


def test_province_positions_unknown_map(client):
    resp = client.get("/maps/nowhere/province_positions")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "Unknown map: nowhere"
