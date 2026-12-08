"""The phone variant of the province labels (``?variant=phone`` on the map routes).

The board PNG is 1835px wide; the web game page shows it at ~390 CSS px (0.21x), where the
default 1.4em italic serif labels are ~4px tall and the ones in the crowded west touch.
The variant restyles ``BriefLabelLayer``: larger upright bold sans-serif, a white halo
(a second, stroked copy of each label drawn underneath) so it reads over any tint, and a
nudge for the labels that would otherwise collide. ``tests/test_phone_labels.py``
rasterizes every label and fails if two of them come within a CSS pixel of each other at
390px. Only the variant uses any of this: the default render is byte-identical.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET

#: The width the variant is tuned for (CSS px) and the PNG's own width.
PHONE_WIDTH = 390
MAP_WIDTH = 1835
FONT_SIZE = 44
HALO_WIDTH = 3
FONT_FAMILY = "sans-serif"

#: Per-province (dx, dy) in SVG units, found by pushing apart every pair of label boxes
#: (halo included) that came within one CSS px at PHONE_WIDTH, then searched (a coordinate
#: descent over a +-56 unit grid, restarted from random offsets) so that no label covers a
#: supply-centre dot and a label whose province held its centre stays on that province.
NUDGES: dict[str, tuple[float, float]] = {
    "ADR": (-4.0, -18.0), "ALB": (0.0, 36.0), "APU": (0.0, -4.0), "BAL": (2.0, 0.0),
    "BEL": (10.0, 34.0), "BER": (26.0, -8.0), "BUL": (54.0, 0.0), "EDI": (26.0, 0.0),
    "ENG": (-10.0, 2.0), "GRE": (28.0, 0.0), "HOL": (0.0, -10.0), "KIE": (14.0, 12.0),
    "LON": (34.0, -40.0), "MAR": (0.0, 6.0), "MUN": (-18.0, 0.0), "NTH": (0.0, 14.0),
    "NWY": (-8.0, 0.0), "PAR": (52.0, -22.0), "PIC": (-20.0, 14.0), "PIE": (0.0, 8.0),
    "POR": (0.0, 24.0), "ROM": (0.0, 12.0), "RUH": (32.0, -2.0), "RUM": (-20.0, 0.0),
    "SER": (-10.0, 0.0), "SIL": (0.0, 4.0), "SKA": (0.0, -8.0), "SMY": (8.0, 0.0),
    "SWE": (28.0, 0.0), "SWI": (-8.0, -2.0), "TRI": (22.0, 12.0), "TUS": (0.0, -12.0),
    "TYR": (28.0, 0.0), "TYS": (-20.0, 0.0), "VEN": (-18.0, 56.0), "VIE": (8.0, 14.0),
    "WAL": (-16.0, 0.0), "WAR": (0.0, 12.0), "YOR": (0.0, -34.0),
}

_SVG = "{http://www.w3.org/2000/svg}"
_PER_LABEL = ("font-size", "font-style", "font-family", "stroke", "stroke-width", "fill", "text-anchor")


def restyle_label_layer(layer: ET.Element) -> None:
    """Rewrite ``layer`` (the ``BriefLabelLayer`` group) in place for the phone."""
    layer.attrib.update({
        "font-size": str(FONT_SIZE), "font-style": "normal", "font-weight": "bold",
        "font-family": FONT_FAMILY, "text-anchor": "middle",
        "stroke": "none", "stroke-width": "0", "fill": "black",
    })
    texts = [child for child in layer if child.tag == f"{_SVG}text"]
    halos = []
    for text in texts:
        for attr in _PER_LABEL:
            text.attrib.pop(attr, None)
        dx, dy = NUDGES.get(text.text or "", (0.0, 0.0))
        text.set("x", f"{float(text.get('x', '0')) + dx:.1f}")
        text.set("y", f"{float(text.get('y', '0')) + dy:.1f}")
        halo = ET.Element(text.tag, dict(text.attrib))
        halo.text = text.text
        halo.set("fill", "white")
        halo.set("stroke", "white")
        halo.set("stroke-width", str(HALO_WIDTH))
        halo.set("stroke-linejoin", "round")
        halos.append(halo)
    # Every halo goes beneath every glyph, so a neighbour's halo never cuts a letter.
    layer[:0] = halos
