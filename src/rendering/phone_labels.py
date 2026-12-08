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
#: (halo included) that came within one CSS px at PHONE_WIDTH.
NUDGES: dict[str, tuple[float, float]] = {
    "ADR": (0.0, -12.1), "ALB": (15.6, -1.2), "APU": (-17.0, 4.9), "BAL": (0.0, 1.3),
    "BEL": (19.7, 6.9), "BER": (0.0, -9.3), "BRE": (0.0, -13.6), "BUL": (1.4, 13.8),
    "BUR": (0.0, 25.8), "CLY": (-12.8, 0.0), "EDI": (12.8, -6.3), "ENG": (-9.8, 0.7),
    "GAS": (0.0, 13.5), "GRE": (0.0, 17.4), "HOL": (-4.5, -18.9), "KIE": (7.5, 9.3),
    "LON": (-3.1, -16.1), "MAR": (0.0, 23.7), "MUN": (0.0, -10.6), "NAP": (9.8, 0.0),
    "NTH": (0.0, 6.3), "NWY": (-17.8, 0.0), "PAR": (0.0, 5.0), "PIC": (-9.9, 5.5),
    "PIE": (0.0, 24.6), "ROM": (0.0, 2.8), "RUH": (0.0, -7.5), "SER": (0.0, -22.8),
    "SKA": (0.0, -1.3), "SWE": (17.8, 0.0), "SWI": (0.0, -17.8), "TRI": (10.8, 0.0),
    "TUS": (0.0, -2.8), "TYR": (0.0, 14.8), "TYS": (-9.8, 0.0), "VEN": (-10.8, 33.7),
    "WAL": (0.0, -44.9), "YOR": (0.0, -24.7),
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
