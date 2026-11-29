"""Author-imported runtime helpers for ordinary Manim Scene files.

Parent CLI, supervisor, and workbench modules under scene_production never import
this subpackage so they remain lightweight and Manim/ManimPango-free.
"""

from .scene_font import scene_font, select_font
from .schematic import (
    DEFAULT_PALETTE,
    choose_edge_endpoints,
    compute_fit_scale,
    connect_cards,
    fitted_text,
    schematic_card,
)

__all__ = [
    "DEFAULT_PALETTE",
    "choose_edge_endpoints",
    "compute_fit_scale",
    "connect_cards",
    "fitted_text",
    "scene_font",
    "schematic_card",
    "select_font",
]
