"""Media directories and final artifacts for desktop batches."""

import os
import re
import secrets
import tempfile
from pathlib import Path


def _occupied(folder):
    try:
        with os.scandir(folder) as entries:
            return next(entries, None) is not None
    except FileNotFoundError:
        return False


def reserve_batch_directory(folder):
    """Claim the standard layout once; use a new sibling batch on every rerender."""
    root = Path(folder)
    root.mkdir(parents=True, exist_ok=True)
    if not _occupied(root):
        # Two simultaneous first renders can both observe an empty root. Only
        # one may claim its conventional Manim video directory.
        try:
            (root / "videos").mkdir()
        except FileExistsError:
            pass
        else:
            return str(root)
    return tempfile.mkdtemp(prefix="render-", dir=root)


def copied_batch_directory(folder):
    """Give each Copy action its own destination without creating files on copy."""
    while True:
        candidate = os.path.join(folder, f"copy-{secrets.token_hex(16)}")
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            return candidate


def _scene_named_files(directory, scene_name, extension):
    for path in directory.iterdir():
        if path.suffix.lower() != extension:
            continue
        base, _, version = path.stem.rpartition("_ManimCE_v")
        if path.stem == scene_name or (base == scene_name and re.match(r"\d+\.\d+", version)):
            yield path


def scene_artifacts(batch_dir, job):
    """Find nonempty final media for a scene in a freshly reserved batch.

    Look only in Manim's standard output layout. A changed layout or ambiguous
    output is reported without assigning a potentially unrelated file.
    """
    root = Path(batch_dir)
    module = Path(job.file_path).stem
    name = job.scene_class
    movies = root / "videos" / module
    images = root / "images" / module
    paths = []
    if movies.is_dir():
        for quality in movies.iterdir():
            if quality.is_dir() and quality.name not in {"sections", "partial_movie_files"}:
                for ext in (".mp4", ".mov", ".webm"):
                    paths.append(quality / (name + ext))
                paths.extend(_scene_named_files(quality, name, ".gif"))
    if images.is_dir():
        paths.extend(_scene_named_files(images, name, ".png"))
    return [path for path in paths if path.is_file() and path.stat().st_size]
