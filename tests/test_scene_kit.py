"""Headless unit tests for scene_production.scene_kit helpers (no Manim required)."""

import unittest

from scene_production.scene_kit import (
    DEFAULT_PALETTE,
    choose_edge_endpoints,
    compute_fit_scale,
    select_font,
)


def _box_anchors(cx, cy, width=3.0, height=1.0):
    hw, hh = width / 2.0, height / 2.0
    return {
        "center": (cx, cy, 0.0),
        "left": (cx - hw, cy, 0.0),
        "right": (cx + hw, cy, 0.0),
        "top": (cx, cy + hh, 0.0),
        "bottom": (cx, cy - hh, 0.0),
    }


class SceneKitTests(unittest.TestCase):
    def test_select_font_prefers_covering_cjk_and_validates_requested(self):
        available = ["Helvetica", "Noto Sans CJK SC", "Arial"]
        chosen = select_font(available, lambda f: f == "Noto Sans CJK SC")
        self.assertEqual(chosen, "Noto Sans CJK SC")
        with self.assertRaisesRegex(ValueError, "not installed"):
            select_font(available, lambda _: True, requested="MissingFont")
        with self.assertRaisesRegex(ValueError, "missing glyphs"):
            select_font(available, lambda f: f != "Arial", requested="Arial")

    def test_compute_fit_scale_never_upscales_and_rejects_nonpositive_bounds(self):
        self.assertEqual(compute_fit_scale(1.0, 0.3, 2.8, 0.58), 1.0)
        self.assertAlmostEqual(compute_fit_scale(5.6, 0.3, 2.8, 0.58), 0.5)
        self.assertAlmostEqual(compute_fit_scale(1.0, 1.16, 2.8, 0.58), 0.5)
        with self.assertRaises(ValueError):
            compute_fit_scale(1.0, 1.0, 0, 1.0)

    def test_choose_edge_endpoints_selects_opposing_edges_and_curved_fallback(self):
        left_box = _box_anchors(-3.0, 0.0)
        right_box = _box_anchors(3.0, 0.0)
        kind, start, end = choose_edge_endpoints(left_box, right_box)
        self.assertEqual(kind, "straight")
        self.assertEqual(start, left_box["right"])
        self.assertEqual(end, right_box["left"])

        bottom_box = _box_anchors(0.0, -2.0)
        top_box = _box_anchors(0.0, 2.0)
        kind, start, end = choose_edge_endpoints(bottom_box, top_box)
        self.assertEqual(kind, "straight")
        self.assertEqual(start, bottom_box["top"])
        self.assertEqual(end, top_box["bottom"])

        # Overlapping / coincident centers fall back to curved routing
        kind, start, end = choose_edge_endpoints(left_box, left_box)
        self.assertEqual(kind, "curved")
        self.assertEqual(start, left_box["right"])
        self.assertEqual(end, left_box["top"])
        self.assertIn("cyan", DEFAULT_PALETTE)


if __name__ == "__main__":
    unittest.main()
