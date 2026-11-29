"""Headless unit tests for scene_production.scene_kit helpers (no Manim required)."""

import importlib
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scene_production.scene_kit import (
    DEFAULT_PALETTE,
    choose_edge_endpoints,
    compute_fit_scale,
    scene_font,
    select_font,
)

scene_font_mod = importlib.import_module("scene_production.scene_kit.scene_font")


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

    def test_scene_font_uses_set_family_and_verifies_loaded_family(self):
        calls = {"set_family": [], "set_size": [], "freed": 0, "unreffed": 0}
        loaded_family_map = {
            b"Times New Roman": b"Times New Roman",
            b"FakeFallbackFont": b"DejaVu Sans",
        }
        next_handle = [100]
        handle_families = {}

        def _alloc(family=None):
            next_handle[0] += 1
            h = next_handle[0]
            if family is not None:
                handle_families[h] = family
            return h

        class _FakeFn:
            def __init__(self, impl):
                self._impl = impl
                self.restype = None
                self.argtypes = None

            def __call__(self, *args):
                return self._impl(*args)

        fake_pango = SimpleNamespace(
            pango_font_map_create_context=_FakeFn(lambda _fm: _alloc()),
            pango_font_description_new=_FakeFn(lambda: _alloc(b"")),
            pango_font_description_set_family=_FakeFn(
                lambda desc, fam: (
                    calls["set_family"].append(fam),
                    handle_families.__setitem__(desc, fam),
                )
            ),
            pango_font_description_set_size=_FakeFn(
                lambda _desc, size: calls["set_size"].append(size)
            ),
            pango_font_description_get_family=_FakeFn(lambda desc: handle_families.get(desc, b"")),
            pango_font_description_free=_FakeFn(
                lambda _desc: calls.__setitem__("freed", calls["freed"] + 1)
            ),
            pango_context_load_font=_FakeFn(
                lambda _ctx, desc: _alloc(loaded_family_map.get(handle_families.get(desc), b""))
            ),
            pango_font_describe=_FakeFn(lambda font: _alloc(handle_families.get(font, b""))),
            pango_font_has_char=_FakeFn(lambda _font, _code: 1),
        )
        fake_cairo = SimpleNamespace(pango_cairo_font_map_get_default=_FakeFn(lambda: _alloc()))
        fake_gobject = SimpleNamespace(
            g_object_unref=_FakeFn(
                lambda _obj: calls.__setitem__("unreffed", calls["unreffed"] + 1)
            )
        )
        fake_manimpango = SimpleNamespace(
            list_fonts=lambda: ["FakeFallbackFont", "Times New Roman"],
            cmanimpango=None,
            __file__=None,
        )

        def _fake_library(name, required_symbols=(), *, manimpango_mod=None):
            return {
                "pango-1.0": fake_pango,
                "pangocairo-1.0": fake_cairo,
                "gobject-2.0": fake_gobject,
            }[name]

        with (
            patch.dict(sys.modules, {"manimpango": fake_manimpango}),
            patch.object(scene_font_mod, "_library", side_effect=_fake_library),
        ):
            with patch.dict(os.environ, {"SCENE_FONT": "Times New Roman"}, clear=False):
                chosen = scene_font("Hello")
            self.assertEqual(chosen, "Times New Roman")
            self.assertIn(b"Times New Roman", calls["set_family"])
            self.assertIn(24 * 1024, calls["set_size"])

            # A font that silently falls back to DejaVu Sans must be rejected
            with patch.dict(os.environ, {"SCENE_FONT": "FakeFallbackFont"}, clear=False):
                with self.assertRaisesRegex(ValueError, "missing glyphs"):
                    scene_font("Hello")

            # Auto-selection skips FakeFallbackFont (fallback mismatch) and picks Times New Roman
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SCENE_FONT", None)
                self.assertEqual(scene_font("Hello"), "Times New Roman")

    def test_library_resolves_manimpango_first_and_handles_missing_pkg_config(self):
        with tempfile.TemporaryDirectory() as td:
            fake_so = Path(td) / "cmanimpango.so"
            fake_so.write_bytes(b"stub")
            fake_mod = SimpleNamespace(
                __file__=str(Path(td) / "__init__.py"),
                cmanimpango=SimpleNamespace(__file__=str(fake_so)),
            )
            fake_cdll_obj = SimpleNamespace(pango_context_load_font=object())
            with (
                patch.object(
                    scene_font_mod.ctypes, "CDLL", return_value=fake_cdll_obj
                ) as mock_cdll,
                patch.object(scene_font_mod.ctypes.util, "find_library") as mock_find,
                patch.object(scene_font_mod.subprocess, "check_output") as mock_pkg,
            ):
                lib = scene_font_mod._library(
                    "pango-1.0", ("pango_context_load_font",), manimpango_mod=fake_mod
                )
            self.assertIs(lib, fake_cdll_obj)
            mock_cdll.assert_called_once_with(str(fake_so))
            mock_find.assert_not_called()
            mock_pkg.assert_not_called()

        # When neither manimpango nor find_library nor pkg-config succeeds, raise clear RuntimeError
        empty_mod = SimpleNamespace(__file__=None, cmanimpango=None)
        with (
            patch.object(scene_font_mod.ctypes.util, "find_library", return_value=None),
            patch.object(
                scene_font_mod.subprocess,
                "check_output",
                side_effect=FileNotFoundError("pkg-config"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "Could not locate Pango runtime library"):
                scene_font_mod._library(
                    "pango-1.0", ("pango_context_load_font",), manimpango_mod=empty_mod
                )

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

    def test_choose_edge_endpoints_uses_signed_axis_clearance_for_diagonal_wide_cards(self):
        # Default-size wide cards (3.1 x 0.9) at (0, 0) and (2.0, 1.9):
        # Horizontal edges overlap (b.left=0.45 < a.right=1.55), while vertical clearance is +1.0.
        card_a = _box_anchors(0.0, 0.0, width=3.1, height=0.9)
        card_b = _box_anchors(2.0, 1.9, width=3.1, height=0.9)
        kind, start, end = choose_edge_endpoints(card_a, card_b)
        self.assertEqual(kind, "straight")
        self.assertEqual(start, card_a["top"])
        self.assertEqual(end, card_b["bottom"])

        # Tall narrow cards (0.8 x 3.0) at (0, 0) and (1.5, 1.8):
        # Vertical edges overlap, while horizontal clearance is +0.7.
        tall_a = _box_anchors(0.0, 0.0, width=0.8, height=3.0)
        tall_b = _box_anchors(1.5, 1.8, width=0.8, height=3.0)
        kind, start, end = choose_edge_endpoints(tall_a, tall_b)
        self.assertEqual(kind, "straight")
        self.assertEqual(start, tall_a["right"])
        self.assertEqual(end, tall_b["left"])

        # Overlapping wide cards with negative clearance on both axes fall back to curved
        overlap_b = _box_anchors(0.5, 0.2, width=3.1, height=0.9)
        kind, _, _ = choose_edge_endpoints(card_a, overlap_b)
        self.assertEqual(kind, "curved")


if __name__ == "__main__":
    unittest.main()
