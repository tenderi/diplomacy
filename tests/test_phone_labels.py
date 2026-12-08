"""The phone variant of the board map (``?variant=phone``): its labels must stay apart at
390 CSS px, the variant must reach the renderer and the cache key, and the default render
must not change."""
from __future__ import annotations

import copy
import itertools
import xml.etree.ElementTree as ET
from io import BytesIO
from pathlib import Path

import cairosvg
import numpy as np
import pytest
from PIL import Image

from rendering import board
from rendering.board import _LABEL_LAYER, MapVariant, label_layer_svg, render_board_png
from rendering.cache import _map_cache
from rendering.phone_labels import MAP_WIDTH, PHONE_WIDTH

pytestmark = pytest.mark.map

SVG = str(Path(__file__).parent.parent / "maps" / "standard.svg")
SCALE = PHONE_WIDTH / MAP_WIDTH
#: Two labels closer than this many CSS px "touch".
MIN_GAP_CSS_PX = 1.0

Box = tuple[float, float, float, float]


@pytest.fixture(autouse=True)
def _cold_cache():
    _map_cache.clear()
    board._label_cache.clear()
    yield
    _map_cache.clear()
    board._label_cache.clear()


def _label_boxes(variant: MapVariant) -> dict[str, Box]:
    """Each label's ink box (halo included), in SVG units, rasterized one label at a time."""
    root = ET.fromstring(label_layer_svg(SVG, variant))
    layer = next(c for c in root if c.attrib.get("id") == _LABEL_LAYER)
    names = [t.text for t in layer if t.text and t.get("fill") != "white"]
    boxes: dict[str, Box] = {}
    for name in names:
        single = copy.deepcopy(root)
        group = next(c for c in single if c.attrib.get("id") == _LABEL_LAYER)
        for t in list(group):
            if t.text != name:
                group.remove(t)
        png = cairosvg.svg2png(bytestring=ET.tostring(single), output_width=MAP_WIDTH, output_height=1360)
        alpha = np.array(Image.open(BytesIO(png)).convert("RGBA"))[:, :, 3] > 20
        ys, xs = np.where(alpha)
        boxes[str(name)] = (float(xs.min()), float(ys.min()), float(xs.max() + 1), float(ys.max() + 1))
    return boxes


def _touching(boxes: dict[str, Box]) -> list[tuple[str, str]]:
    pad = MIN_GAP_CSS_PX / SCALE / 2
    out = []
    for (a, ba), (b, bb) in itertools.combinations(boxes.items(), 2):
        overlap_x = ba[0] - pad < bb[2] + pad and bb[0] - pad < ba[2] + pad
        overlap_y = ba[1] - pad < bb[3] + pad and bb[1] - pad < ba[3] + pad
        if overlap_x and overlap_y:
            out.append((a, b))
    return out


def test_phone_labels_do_not_touch_at_390px() -> None:
    boxes = _label_boxes("phone")
    assert len(boxes) == 76
    assert _touching(boxes) == []


def test_phone_labels_are_larger_than_the_default() -> None:
    def mean_height(variant: MapVariant) -> float:
        boxes = _label_boxes(variant)
        return sum(b[3] - b[1] for b in boxes.values()) / len(boxes) * SCALE

    # The default is ~4 CSS px tall at 390px; the variant must be clearly bigger.
    assert mean_height("default") < 5
    assert mean_height("phone") > 7


def test_the_touching_check_can_fail() -> None:
    boxes = {"AAA": (0.0, 0.0, 50.0, 20.0), "BBB": (52.0, 0.0, 100.0, 20.0)}
    assert _touching(boxes) == [("AAA", "BBB")]


def test_variant_changes_pixels_and_cache_key() -> None:
    default = render_board_png(SVG, {})
    phone = render_board_png(SVG, {}, variant="phone")
    assert default != phone
    # Both are cached under separate keys: asking again returns each its own bytes.
    assert render_board_png(SVG, {}) == default
    assert render_board_png(SVG, {}, variant="phone") == phone


def test_default_variant_keeps_its_cache_key() -> None:
    explicit = _map_cache._generate_cache_key(SVG, {}, None, extra={"retreat_options": None})
    render_board_png(SVG, {})
    assert _map_cache.get(explicit) is not None


def test_default_label_layer_is_untouched() -> None:
    assert label_layer_svg(SVG) == label_layer_svg(SVG, "default")
    assert b"italic" in label_layer_svg(SVG)
    assert b"italic" not in label_layer_svg(SVG, "phone")
