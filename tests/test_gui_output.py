"""Desktop output isolation and artifact identification without Qt or Manim."""

import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.render.gui_output import reserve_batch_directory, scene_artifacts
from app.render.jobs import RenderJob


class GuiOutputTests(unittest.TestCase):
    def test_simultaneous_batches_reserve_disjoint_media_directories(self):
        with tempfile.TemporaryDirectory() as root:
            with ThreadPoolExecutor(max_workers=8) as workers:
                paths = list(workers.map(reserve_batch_directory, [root] * 12))
            self.assertEqual(len(set(paths)), 12)
            self.assertIn(root, paths)
            self.assertTrue(all(Path(p).is_dir() for p in paths))

    def test_static_image_is_matched_to_its_scene_and_partial_movies_are_excluded(self):
        with tempfile.TemporaryDirectory() as root:
            job = RenderJob("lesson.py", "Title")
            images = Path(root) / "images" / "lesson"
            images.mkdir(parents=True)
            image = images / "Title_ManimCE_v0.22.1.png"
            image.write_bytes(b"still")
            (images / "TitleExtra_ManimCE_v0.22.1.png").write_bytes(b"other")
            partial = Path(root) / "videos" / "lesson" / "480p15" / "partial_movie_files"
            partial.mkdir(parents=True)
            (partial / "Title.mp4").write_bytes(b"segment")
            self.assertEqual(scene_artifacts(root, job), [image])

    def test_gif_can_have_an_exact_or_versioned_name(self):
        with tempfile.TemporaryDirectory() as root:
            job = RenderJob("lesson.py", "Title")
            quality = Path(root, "videos", "lesson", "480p15")
            quality.mkdir(parents=True)
            for other in ("TitleExtra_ManimCE_v0.22.1.gif", "Title_ManimCE_vOther.gif"):
                (quality / other).write_bytes(b"other scene")
            for name in ("Title.gif", "Title_ManimCE_v0.22.1.gif"):
                with self.subTest(name=name):
                    artifact = quality / name
                    artifact.write_bytes(b"gif")
                    self.assertEqual(scene_artifacts(root, job), [artifact])
                    artifact.unlink()
