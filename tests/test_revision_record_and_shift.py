"""Tests for write-ahead apply --record, restore --record, and timeline-shift."""

from contextlib import redirect_stderr, redirect_stdout
from fractions import Fraction
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from scene_production import digest, load_timeline, revision
from scene_production.frame_clock import frame_coordinate


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


class RevisionRecordAndShiftTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.project.mkdir()
        self.source = self.project / "scene.py"
        self.source.write_text(
            "class Demo:\n"
            "    def construct(self):\n"
            "        # scene:start intro\n"
            "        a = 1\n"
            "        # scene:end intro\n"
            "        # scene:start middle\n"
            "        b = 2\n"
            "        # scene:end middle\n"
            "        # scene:start tail\n"
            "        c = 3\n"
            "        # scene:end tail\n",
            encoding="utf-8",
        )
        self.timeline = _write_json(
            self.project / "timeline.json",
            {
                "version": 1,
                "segments": [
                    {"label": "intro", "start": 0, "end": 2, "samples": [1]},
                    {"label": "middle", "start": 2, "end": 5, "samples": [3.5]},
                    {"label": "tail", "start": 5, "end": 8, "samples": [6.5]},
                ],
            },
        )
        self.dep = self.project / "helper.py"
        self.dep.write_text("VALUE = 1\n", encoding="utf-8")
        self.manifest = _write_json(
            self.project / "manifest.json",
            {
                "version": 1,
                "source": "scene.py",
                "timeline": "timeline.json",
                "scene": "Demo",
                "dependencies": ["helper.py"],
                "brief": {
                    "audience": "engineers",
                    "goal": "test rollback and shift",
                    "sources": ["local fixture"],
                    "pitfalls": ["manual edits"],
                },
                "segments": [
                    {"id": "intro", "captions": [], "objects": ["a"], "depends_on": []},
                    {"id": "middle", "captions": [], "objects": ["b"], "depends_on": []},
                    {"id": "tail", "captions": [], "objects": ["c"], "depends_on": ["middle"]},
                ],
            },
        )
        run_dir = self.root / "runs/baseline"
        run_dir.mkdir(parents=True)
        (run_dir / "source.py").write_bytes(self.source.read_bytes())
        (run_dir / "timeline.json").write_bytes(self.timeline.read_bytes())
        video = run_dir / "Demo.mp4"
        video.write_bytes(b"fake-video")
        self.receipt = _write_json(
            run_dir / "result.json",
            {
                "status": "success",
                "run_dir": str(run_dir),
                "source": str(self.source),
                "source_sha256": digest(self.source),
                "timeline_sha256": digest(self.timeline),
                "video": str(video),
                "video_sha256": digest(video),
                "command": ["python", "-m", "manim", str(self.source), "Demo", "-ql"],
            },
        )
        self.snapshot = revision.capture(self.manifest, self.receipt, self.root / "versions")
        self.plan = revision.locate(
            self.snapshot, "middle", "Adjust middle timing", acknowledge=["tail"]
        )
        self.edits = {"middle": "        b = 200\n"}

    def test_apply_record_and_restore_rolls_back_without_candidate_receipt(self):
        before_source_sha = digest(self.source)
        before_tl_sha = digest(self.timeline)
        rec_path = self.root / "applied.json"
        applied = revision.apply(self.plan, self.edits, record_path=rec_path)
        self.assertEqual(applied["record"], str(rec_path))
        self.assertTrue(rec_path.is_file())
        if os.name == "posix":
            self.assertEqual(rec_path.stat().st_mode & 0o777, 0o600)
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        self.assertEqual(rec["source"]["before_sha256"], before_source_sha)
        self.assertEqual(rec["source"]["after_sha256"], digest(self.source))
        self.assertEqual(rec["timeline"]["before_sha256"], before_tl_sha)
        self.assertEqual(rec["timeline"]["expected_current_sha256"], before_tl_sha)
        self.assertEqual(rec["targets"], ["middle"])

        restored = revision.restore(self.snapshot, record_path=rec_path)
        self.assertEqual(restored["source_sha256"], before_source_sha)
        self.assertEqual(restored["timeline_sha256"], before_tl_sha)
        self.assertEqual(restored["retained_apply_record"], str(rec_path))
        self.assertEqual(digest(self.source), before_source_sha)

        # Exclusive creation: re-using existing record path fails without altering baseline source
        with self.assertRaises(FileExistsError):
            revision.apply(self.plan, self.edits, record_path=rec_path)
        self.assertEqual(digest(self.source), before_source_sha)

    def test_write_ahead_apply_crash_before_source_replace_stays_restorable(self):
        before_source_sha = digest(self.source)
        rec_path = self.root / "crash-applied.json"
        with patch.object(Path, "replace", side_effect=OSError("simulated power loss")):
            with self.assertRaisesRegex(OSError, "simulated power loss"):
                revision.apply(self.plan, self.edits, record_path=rec_path)
        # Record was written ahead, while source.py still holds before_sha256
        self.assertTrue(rec_path.is_file())
        self.assertEqual(digest(self.source), before_source_sha)
        restored = revision.restore(self.snapshot, record_path=rec_path)
        self.assertEqual(restored["source_sha256"], before_source_sha)

    def test_restore_record_aborts_on_manual_source_or_timeline_edit(self):
        rec_path = self.root / "applied.json"
        revision.apply(self.plan, self.edits, record_path=rec_path)
        after_source_bytes = self.source.read_bytes()
        before_tl_bytes = self.timeline.read_bytes()

        # Manual edit to source.py must abort without touching timeline or source
        self.source.write_bytes(after_source_bytes + b"# manual edit\n")
        manual_source_bytes = self.source.read_bytes()
        with self.assertRaisesRegex(ValueError, "conflict"):
            revision.restore(self.snapshot, record_path=rec_path)
        self.assertEqual(self.source.read_bytes(), manual_source_bytes)
        self.assertEqual(self.timeline.read_bytes(), before_tl_bytes)

        # Restore source to applied state, then manually edit timeline.json
        self.source.write_bytes(after_source_bytes)
        self.timeline.write_bytes(before_tl_bytes + b"\n")
        manual_tl_bytes = self.timeline.read_bytes()
        with self.assertRaisesRegex(ValueError, "conflict"):
            revision.restore(self.snapshot, record_path=rec_path)
        self.assertEqual(self.source.read_bytes(), after_source_bytes)
        self.assertEqual(self.timeline.read_bytes(), manual_tl_bytes)

    def test_timeline_shift_exact_and_negative_and_rollback_with_record(self):
        before_source_sha = digest(self.source)
        before_tl_sha = digest(self.timeline)
        rec_path = self.root / "applied.json"
        revision.apply(self.plan, self.edits, record_path=rec_path)

        # +36 frames at 24 fps = +1.5s exact decimal shift
        shifted = revision.timeline_shift(self.timeline, "middle", 36, 24, record_path=rec_path)
        self.assertTrue(shifted["exact_decimal_boundaries"])
        self.assertEqual(shifted["delta_seconds"], "3/2")
        segs = json.loads(self.timeline.read_text(encoding="utf-8"))["segments"]
        self.assertEqual(segs[0], {"label": "intro", "start": 0, "end": 2, "samples": [1]})
        self.assertEqual(segs[1], {"label": "middle", "start": 2, "end": 6.5, "samples": [3.5]})
        self.assertEqual(segs[2], {"label": "tail", "start": 6.5, "end": 9.5, "samples": [8]})

        # Shift back by -12 frames (-0.5s) -> still tracked in applied.json
        shifted2 = revision.timeline_shift(self.timeline, "middle", -12, 24, record_path=rec_path)
        segs2 = shifted2["segments"]
        self.assertEqual(segs2[1]["end"], 6)
        self.assertEqual(segs2[2]["start"], 6)
        self.assertEqual(segs2[2]["end"], 9)
        self.assertEqual(segs2[2]["samples"], [7.5])

        # restore --record rolls back BOTH source.py and shifted timeline.json
        restored = revision.restore(self.snapshot, record_path=rec_path)
        self.assertEqual(restored["source_sha256"], before_source_sha)
        self.assertEqual(restored["timeline_sha256"], before_tl_sha)
        self.assertEqual(digest(self.source), before_source_sha)
        self.assertEqual(digest(self.timeline), before_tl_sha)

    def test_timeline_shift_write_ahead_crash_and_non_terminating_precision(self):
        rec_path = self.root / "applied.json"
        revision.apply(self.plan, self.edits, record_path=rec_path)

        # Repeated +1 frame shifts at 30 fps stay within 8-ULP frame_coordinate alignment
        s1 = revision.timeline_shift(self.timeline, "middle", 1, 30, record_path=rec_path)
        self.assertFalse(s1["exact_decimal_boundaries"])
        self.assertIn("8-ULP", s1["notice"])
        s2 = revision.timeline_shift(self.timeline, "middle", 1, 30, record_path=rec_path)
        segs = s2["segments"]
        _, end_frame, err, lim = frame_coordinate(segs[1]["end"], Fraction(30))
        self.assertEqual(end_frame, 152)
        self.assertLessEqual(err, lim)
        _, tail_end, err_t, lim_t = frame_coordinate(segs[2]["end"], Fraction(30))
        self.assertEqual(tail_end, 242)
        self.assertLessEqual(err_t, lim_t)

        # Simulate crash AFTER updating applied.json and BEFORE replacing timeline.json
        pre_crash_tl_sha = digest(self.timeline)
        real_replace = Path.replace

        def fail_on_timeline(self_path, target_path):
            if Path(target_path).resolve() == self.timeline:
                raise OSError("simulated timeline crash")
            return real_replace(self_path, target_path)

        with patch.object(Path, "replace", autospec=True, side_effect=fail_on_timeline):
            with self.assertRaisesRegex(OSError, "simulated timeline crash"):
                revision.timeline_shift(self.timeline, "middle", 1, 30, record_path=rec_path)
        self.assertEqual(digest(self.timeline), pre_crash_tl_sha)
        # restore --record still succeeds cleanly because previous_expected_sha256 is accepted
        restored = revision.restore(self.snapshot, record_path=rec_path)
        self.assertEqual(restored["timeline_sha256"], digest(self.timeline))

    def test_timeline_shift_rejects_invalid_inputs_and_sample_overflow(self):
        with self.assertRaisesRegex(ValueError, "nonzero"):
            revision.timeline_shift(self.timeline, "middle", 0, 30)
        with self.assertRaisesRegex(ValueError, "fps"):
            revision.timeline_shift(self.timeline, "middle", 1, 300)
        with self.assertRaisesRegex(ValueError, "unknown target"):
            revision.timeline_shift(self.timeline, "missing", 1, 30)
        # Target middle is [2, 5] with sample 3.5 -> -60 frames at 30 fps gives end=3 <= 3.5
        with self.assertRaisesRegex(ValueError, "sample falls outside"):
            revision.timeline_shift(self.timeline, "middle", -60, 30)
        # -90 frames at 30 fps gives duration 0
        with self.assertRaisesRegex(ValueError, "positive"):
            revision.timeline_shift(self.timeline, "middle", -90, 30)
        # Exceeds 600s limit
        with self.assertRaisesRegex(ValueError, "600s"):
            revision.timeline_shift(self.timeline, "middle", 600 * 30, 30)

    def test_cli_apply_shift_and_restore_record_end_to_end(self):
        plan_file = _write_json(self.root / "plan.json", self.plan)
        edits_file = _write_json(self.root / "edits.json", self.edits)
        rec_file = self.root / "cli-applied.json"

        out = io.StringIO()
        with redirect_stdout(out):
            code = revision.main(
                [
                    "apply",
                    "--plan",
                    str(plan_file),
                    "--edits",
                    str(edits_file),
                    "--record",
                    str(rec_file),
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["record"], str(rec_file))

        out = io.StringIO()
        with redirect_stdout(out):
            code = revision.main(
                [
                    "timeline-shift",
                    "--timeline",
                    str(self.timeline),
                    "--target",
                    "middle",
                    "--delta-frames",
                    "30",
                    "--fps",
                    "30",
                    "--record",
                    str(rec_file),
                ]
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["segments"][1]["end"], 6)

        # --run and --record are mutually exclusive on restore
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                revision.main(
                    [
                        "restore",
                        "--baseline",
                        self.snapshot,
                        "--run",
                        str(self.receipt),
                        "--record",
                        str(rec_file),
                    ]
                )
        self.assertEqual(ctx.exception.code, 2)

        out = io.StringIO()
        with redirect_stdout(out):
            code = revision.main(
                ["restore", "--baseline", self.snapshot, "--record", str(rec_file)]
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["retained_apply_record"], str(rec_file))

    def test_concurrent_timeline_shifts_serialize_and_keep_winning_shift_restorable(self):
        before_source_sha = digest(self.source)
        before_tl_sha = digest(self.timeline)
        rec_path = self.root / "concurrent-applied.json"
        revision.apply(self.plan, self.edits, record_path=rec_path)

        # Case 1: Concurrent valid shift (+30 frames) and invalid shift (-150 frames -> negative
        # duration) race on the same apply record. Serialization ensures the failed shift never
        # corrupts applied.json and the winning shift stays restorable via restore --record.
        barrier = threading.Barrier(2)
        outcomes = {}

        def _run_shift(name, delta):
            barrier.wait()
            try:
                outcomes[name] = (
                    "ok",
                    revision.timeline_shift(
                        self.timeline, "middle", delta, 30, record_path=rec_path
                    ),
                )
            except Exception as exc:
                outcomes[name] = ("err", exc)

        t1 = threading.Thread(target=_run_shift, args=("winner", 30))
        t2 = threading.Thread(target=_run_shift, args=("loser", -150))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        self.assertEqual(outcomes["winner"][0], "ok")
        self.assertEqual(outcomes["loser"][0], "err")
        self.assertIsInstance(outcomes["loser"][1], ValueError)
        winning_tl_sha = digest(self.timeline)
        rec = json.loads(rec_path.read_text(encoding="utf-8"))
        self.assertEqual(rec["timeline"]["expected_current_sha256"], winning_tl_sha)

        # Case 2: Two valid concurrent shifts serialize cleanly without overwriting each other.
        barrier2 = threading.Barrier(2)
        outcomes2 = {}

        def _run_valid(name, delta):
            barrier2.wait()
            outcomes2[name] = revision.timeline_shift(
                self.timeline, "middle", delta, 30, record_path=rec_path
            )

        t3 = threading.Thread(target=_run_valid, args=("a", 30))
        t4 = threading.Thread(target=_run_valid, args=("b", 15))
        t3.start()
        t4.start()
        t3.join(timeout=15)
        t4.join(timeout=15)
        segs = json.loads(self.timeline.read_text(encoding="utf-8"))["segments"]
        # 5.0 + 1.0 (winner) + 1.0 (a) + 0.5 (b) = 7.5
        self.assertEqual(segs[1]["end"], 7.5)

        # Case 3: If an external non-record writer mutates timeline.json between write-ahead
        # record update and timeline replacement, applied.json rolls back cleanly so prior
        # winning shift stays tracked instead of clobbered with the failed shift's hash.
        committed_tl_bytes = self.timeline.read_bytes()
        committed_tl_sha = digest(self.timeline)
        real_replace_json = revision._replace_json
        injected = {"done": False}

        def _race_after_record_update(path, data, *, mode=None):
            res = real_replace_json(path, data, mode=mode)
            if not injected["done"] and Path(path).resolve() == rec_path.resolve():
                injected["done"] = True
                self.timeline.write_bytes(committed_tl_bytes + b"\n")
            return res

        with patch.object(revision, "_replace_json", side_effect=_race_after_record_update):
            with self.assertRaisesRegex(ValueError, "timeline changed before replacement"):
                revision.timeline_shift(self.timeline, "middle", 15, 30, record_path=rec_path)

        rec_after_abort = json.loads(rec_path.read_text(encoding="utf-8"))
        self.assertEqual(rec_after_abort["timeline"]["expected_current_sha256"], committed_tl_sha)
        # Put timeline back to committed_tl_bytes (undoing external noise) -> restore succeeds
        self.timeline.write_bytes(committed_tl_bytes)
        restored = revision.restore(self.snapshot, record_path=rec_path)
        self.assertEqual(restored["source_sha256"], before_source_sha)
        self.assertEqual(restored["timeline_sha256"], before_tl_sha)

    def test_stale_record_from_restored_edit_cannot_shift_active_edit_timeline(self):
        rec_a = self.root / "applied-a.json"
        rec_b = self.root / "applied-b.json"

        # Apply edit A, then restore back to baseline (retaining rec_a)
        revision.apply(self.plan, {"middle": "        b = 111\n"}, record_path=rec_a)
        revision.restore(self.snapshot, record_path=rec_a)

        # Apply edit B (different source body) with rec_b
        revision.apply(self.plan, {"middle": "        b = 222\n"}, record_path=rec_b)
        tl_before = self.timeline.read_bytes()
        rec_a_before = rec_a.read_bytes()
        rec_b_before = rec_b.read_bytes()

        # Stale rec_a must be rejected because current source matches edit B, not edit A
        with self.assertRaisesRegex(ValueError, "stale or inactive"):
            revision.timeline_shift(self.timeline, "middle", 30, 30, record_path=rec_a)
        self.assertEqual(self.timeline.read_bytes(), tl_before)
        self.assertEqual(rec_a.read_bytes(), rec_a_before)
        self.assertEqual(rec_b.read_bytes(), rec_b_before)

        # Active rec_b succeeds and restores cleanly
        shifted = revision.timeline_shift(self.timeline, "middle", 30, 30, record_path=rec_b)
        self.assertEqual(shifted["segments"][1]["end"], 6)
        restored = revision.restore(self.snapshot, record_path=rec_b)
        self.assertEqual(restored["timeline_sha256"], digest(self.timeline))

    def test_timeline_shift_preserves_non_terminating_shared_target_start_boundary(self):
        # 0.04166666666666667 is 1/24 rounded to 17 digits (1 ULP away from float(Fraction(1, 24))).
        shared = 0.04166666666666667
        _write_json(
            self.timeline,
            {
                "version": 1,
                "segments": [
                    {"label": "intro", "start": 0, "end": shared},
                    {"label": "middle", "start": shared, "end": 1},
                    {"label": "tail", "start": 1, "end": 2},
                ],
            },
        )
        shifted = revision.timeline_shift(self.timeline, "middle", 1, 24)
        segs = shifted["segments"]
        self.assertEqual(segs[0]["end"], shared)
        self.assertEqual(segs[1]["start"], shared)
        reloaded = load_timeline(self.timeline.read_bytes())
        self.assertEqual(reloaded["segments"][0]["end"], reloaded["segments"][1]["start"])


if __name__ == "__main__":
    unittest.main()
