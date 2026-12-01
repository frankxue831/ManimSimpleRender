from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scene_production import editorial, review_workbench
from scene_production.review_workbench import (
    load_case,
    load_from_run,
    load_review_case,
    main as workbench_main,
    write_case_file,
)
from scene_production.review_workbench_http import FileAsset


def _digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def _make_run(
    run_dir,
    *,
    scene_name="DemoScene",
    video_bytes=b"silent-mp4-bytes",
    probe=None,
    include_probe=True,
    operation=None,
    cleanup_state="complete",
    segments=None,
    frames=None,
):
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    source = run_dir / "source.py"
    source.write_text(f"class {scene_name}: pass\n", encoding="utf-8")
    timeline = run_dir / "timeline.json"
    tl_data = {
        "version": 1,
        "segments": segments
        or [
            {"label": "intro", "start": 0, "end": 5},
            {"label": "closing", "start": 5, "end": 10},
        ],
    }
    _write_json(timeline, tl_data)
    video = run_dir / "video.mp4"
    video.write_bytes(video_bytes)
    receipt = {
        "status": "success",
        "run_dir": str(run_dir),
        "render_cleanup_state": cleanup_state,
        "source": str(source),
        "source_sha256": _digest(source),
        "timeline_sha256": _digest(timeline),
        "video": str(video),
        "video_sha256": _digest(video),
        "command": ["python", "-m", "manim", str(source), scene_name, "-ql"],
    }
    if operation is not None:
        receipt["operation"] = operation
    if include_probe:
        receipt["probe"] = (
            probe
            if probe is not None
            else {"streams": [{"index": 0, "codec_type": "video", "width": 1280, "height": 720}]}
        )
    if frames is not None:
        frame_rows = []
        frame_dir = run_dir / "frames"
        frame_dir.mkdir(exist_ok=True)
        for idx, (t, content) in enumerate(frames):
            img = frame_dir / f"{idx:03d}.png"
            img.write_bytes(content)
            frame_rows.append({"path": str(img), "time": t, "segment": 0, "sha256": _digest(img)})
        receipt["frames"] = frame_rows
    receipt_path = _write_json(run_dir / "result.json", receipt)
    return run_dir, receipt_path, video


def _make_frame_evidence(
    folder,
    *,
    video_path,
    receipt_path,
    operation="run_frame_evidence",
    include_sheet=True,
):
    folder = Path(folder)
    (folder / "native").mkdir(parents=True, exist_ok=True)
    (folder / "sheets").mkdir(parents=True, exist_ok=True)
    frame_file = folder / "native/frame-000.png"
    frame_file.write_bytes(b"\x89PNG-frame-0")
    frame_sha = _digest(frame_file)
    frames_doc = {
        "schema_version": 1,
        "operation": operation,
        "frames": [
            {
                "frame_index": 45,
                "grid_time_seconds_approximate": 1.5,
                "native": {"relative_path": "native/frame-000.png", "sha256": frame_sha},
            }
        ],
        "sheets": [],
    }
    artifacts = [
        {"relative_path": "native/frame-000.png", "sha256": frame_sha},
    ]
    if include_sheet:
        sheet_file = folder / "sheets/sheet-001.png"
        sheet_file.write_bytes(b"\x89PNG-sheet-1")
        sheet_sha = _digest(sheet_file)
        frames_doc["sheets"].append({"relative_path": "sheets/sheet-001.png", "sha256": sheet_sha})
        artifacts.append({"relative_path": "sheets/sheet-001.png", "sha256": sheet_sha})
    frames_path = _write_json(folder / "frames.json", frames_doc)
    artifacts.insert(0, {"relative_path": "frames.json", "sha256": _digest(frames_path)})
    manifest = {
        "schema_version": 1,
        "operation": operation,
        "status": "success",
        "inputs": {
            "video": {"path": str(video_path), "sha256": _digest(video_path)},
            "receipt": {"path": str(receipt_path), "sha256": _digest(receipt_path)},
        },
        "artifacts": artifacts,
    }
    return _write_json(folder / "manifest.json", manifest)


class Stage1DraftWorkbenchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.reviews = self.root / "reviews"
        self.reviews.mkdir()

    def test_from_run_serves_segments_and_records_zero_or_multi_findings(self):
        _, receipt, video = _make_run(
            self.root / "run-draft",
            scene_name="FirstDraftScene",
            frames=[(1.5, b"png-1"), (7.5, b"png-2")],
        )
        case = load_from_run(receipt, self.reviews)
        self.assertEqual(case.payload["stage"], "draft")
        self.assertEqual(case.payload["target_role"], "baseline")
        self.assertEqual(case.payload["title"], "FirstDraftScene")
        self.assertTrue(case.payload["silence_verified"])
        self.assertIsNone(case.payload["silence_notice"])
        self.assertEqual(len(case.payload["videos"]["baseline"]["segments"]), 2)
        self.assertEqual(len(case.payload["videos"]["baseline"]["stills"]), 2)
        self.assertIsInstance(case.assets["/media/baseline.mp4"], FileAsset)

        # 0 findings -> approved
        first = case.save(
            {
                "reviewer": "Alice",
                "scope": "Full 10s silent playback",
                "decision": "approved",
                "sha256": _digest(video),
                "findings": [],
            }
        )
        self.assertEqual(first["review"], "review-0001.json")
        self.assertEqual(first["findings_count"], 0)
        comp1 = editorial.compare(self.reviews / first["review"], video)
        self.assertTrue(comp1["assessment_current"])
        self.assertEqual(comp1["decision"], "approved")
        self.assertEqual(comp1["findings"], [])

        # >= 2 timestamped findings -> changes_requested
        second = case.save(
            {
                "reviewer": "Alice",
                "scope": "Full 10s silent playback with detail pass",
                "decision": "changes_requested",
                "sha256": _digest(video),
                "findings": [
                    {
                        "id": "F1",
                        "time_seconds": 1.5,
                        "section": "intro",
                        "observed": "Title clips right margin.",
                        "acceptance_question": "Is right margin >= 24px?",
                    },
                    {
                        "id": "F2",
                        "time_seconds": 7.5,
                        "section": "closing",
                        "observed": "Arrow overlaps badge.",
                        "acceptance_question": "Does the arrow stop short of the badge?",
                    },
                ],
            }
        )
        self.assertEqual(second["review"], "review-0002.json")
        self.assertEqual(second["findings_count"], 2)
        self.assertEqual(case.payload["reviews"]["latest_saved"]["review"], "review-0002.json")
        comp2 = editorial.compare(self.reviews / second["review"], video)
        self.assertEqual([f["id"] for f in comp2["findings"]], ["F1", "F2"])

        # Reloading deterministically picks review-0002.json as latest_saved
        reloaded = load_from_run(receipt, self.reviews)
        self.assertEqual(reloaded.payload["reviews"]["latest_saved"]["review"], "review-0002.json")
        self.assertEqual(reloaded.payload["reviews"]["latest_saved"]["findings_count"], 2)

    def test_save_bounds_optional_times_by_recorded_duration_or_timeline(self):
        _, receipt, video = _make_run(self.root / "draft")
        for measured_duration, end in ((None, 10), (9.98, 9.98)):
            with self.subTest(measured_duration=measured_duration):
                if measured_duration is not None:
                    data = json.loads(receipt.read_text())
                    data["video_duration_seconds"] = measured_duration
                    _write_json(receipt, data)
                case = load_from_run(receipt, self.reviews)
                finding = {"id": "F1", "observed": "Overlap", "acceptance_question": "Clear?"}
                submission = {
                    "reviewer": "Reviewer",
                    "scope": "Closing",
                    "decision": "changes_requested",
                    "sha256": _digest(video),
                    "findings": [finding],
                }
                finding["time_seconds"] = end + 0.01
                with self.assertRaisesRegex(ValueError, "duration"):
                    case.save(submission)
                finding["time_seconds"] = end
                saved = case.save(submission)
                self.assertEqual(saved["findings_count"], 1)
                del finding["time_seconds"]
                saved = case.save(submission)
                actual = editorial.compare(self.reviews / saved["review"], video)["findings"]
                self.assertEqual(actual, [finding])

    def test_from_run_rejects_invalid_receipts_and_audio_streams(self):
        _, reinspect, _ = _make_run(self.root / "r-reinspect", operation="reinspect")
        with self.assertRaisesRegex(ValueError, "original render receipt"):
            load_from_run(reinspect, self.reviews)

        _, unknown_cleanup, _ = _make_run(self.root / "r-cleanup", cleanup_state="unknown")
        with self.assertRaisesRegex(ValueError, "cleanup state"):
            load_from_run(unknown_cleanup, self.reviews)

        _, no_probe, _ = _make_run(self.root / "r-noprobe", include_probe=False)
        with self.assertRaisesRegex(ValueError, "missing probe metadata"):
            load_from_run(no_probe, self.reviews)

        _, empty_streams, _ = _make_run(self.root / "r-empty", probe={"streams": []})
        with self.assertRaisesRegex(ValueError, "non-empty streams"):
            load_from_run(empty_streams, self.reviews)

        _, with_audio, _ = _make_run(
            self.root / "r-audio",
            probe={"streams": [{"codec_type": "video"}, {"codec_type": "audio"}]},
        )
        with self.assertRaisesRegex(ValueError, "silent Scene videos only"):
            load_from_run(with_audio, self.reviews)

    def test_from_run_frame_evidence_and_previous_review_write_case_roundtrip(self):
        _, receipt1, video1 = _make_run(self.root / "run-1", video_bytes=b"draft-v1")
        prior_review = self.root / "prior-draft-review.json"
        editorial.record_review(
            video1,
            {
                "reviewer": "Reviewer 1",
                "scope": "Draft 1",
                "decision": "changes_requested",
                "findings": [
                    {
                        "id": "F1",
                        "time_seconds": 1.5,
                        "observed": "Overlap",
                        "acceptance_question": "Clear?",
                    }
                ],
                "evidence": [],
            },
            prior_review,
        )
        _, receipt2, video2 = _make_run(self.root / "run-2", video_bytes=b"draft-v2")
        fe_manifest = _make_frame_evidence(
            self.root / "evidence-2", video_path=video2, receipt_path=receipt2
        )
        case = load_from_run(
            receipt2,
            self.reviews,
            frame_evidence=fe_manifest,
            previous_review=prior_review,
        )
        self.assertEqual(len(case.payload["videos"]["baseline"]["stills"]), 1)
        self.assertEqual(len(case.payload["videos"]["baseline"]["sheets"]), 1)
        self.assertEqual([f["id"] for f in case.payload["findings"]], ["F1"])

        # Round-trip through --write-case (O_EXCL) and load_review_case
        case_file = self.root / "review-case.json"
        write_case_file(case_file, case.case_document)
        with self.assertRaises(FileExistsError):
            write_case_file(case_file, case.case_document)

        reloaded = load_review_case(case_file, self.reviews)
        self.assertEqual(reloaded.payload["stage"], "draft")
        self.assertEqual([f["id"] for f in reloaded.payload["findings"]], ["F1"])
        # Multiple saves in draft mode with previous_review stay anchored to prior_review
        s1 = reloaded.save(
            {
                "reviewer": "Reviewer 2",
                "scope": "Draft 2 pass 1",
                "decision": "needs_review",
                "sha256": _digest(video2),
                "addressed": ["F1"],
                "findings": [],
            }
        )
        s2 = reloaded.save(
            {
                "reviewer": "Reviewer 2",
                "scope": "Draft 2 pass 2",
                "decision": "approved",
                "sha256": _digest(video2),
                "addressed": ["F1"],
                "findings": [],
            }
        )
        for saved in (s1, s2):
            comp = editorial.compare(self.reviews / saved["review"], video2)
            self.assertEqual(comp["previous"]["review"]["sha256"], _digest(prior_review))
            self.assertEqual(comp["previous"]["addressed_findings"], ["F1"])

        # Reject caption_frame_samples manifest as frame_evidence
        bad_fe = _make_frame_evidence(
            self.root / "bad-evidence",
            video_path=video2,
            receipt_path=receipt2,
            operation="caption_frame_samples",
        )
        with self.assertRaisesRegex(ValueError, "run_frame_evidence"):
            load_from_run(receipt2, self.reviews, frame_evidence=bad_fe)


class Stage2ComparisonWorkbenchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.reviews = self.root / "reviews"
        self.reviews.mkdir()

    def _build_comparison_case(self, findings, claimed_addressed, *, segments=None):
        _, base_receipt, base_video = _make_run(
            self.root / "baseline",
            scene_name="CompareScene",
            video_bytes=b"baseline-video",
            segments=segments,
            frames=[(2.0, b"b-png-0"), (8.0, b"b-png-1")],
        )
        _, cand_receipt, cand_video = _make_run(
            self.root / "candidate",
            scene_name="CompareScene",
            video_bytes=b"candidate-video",
            segments=segments,
            frames=[(2.0, b"c-png-0"), (8.0, b"c-png-1")],
        )
        base_review = self.root / "review-baseline.json"
        editorial.record_review(
            base_video,
            {
                "reviewer": "Initial",
                "scope": "Baseline full pass",
                "decision": "changes_requested",
                "findings": findings,
                "evidence": [],
            },
            base_review,
        )
        audit = _write_json(
            self.root / "audit.json",
            {
                "status": "unchanged_non_target",
                "targets": ["closing"],
                "sections": [
                    {
                        "id": "intro",
                        "before_frames": [0, 150],
                        "after_frames": [0, 150],
                        "raw_rgba_equal": True,
                        "decoded_equal": True,
                    }
                ],
                "baseline": {
                    "video_sha256": _digest(base_video),
                    "receipt_sha256": _digest(base_receipt),
                },
                "candidate": {
                    "video_sha256": _digest(cand_video),
                    "receipt_sha256": _digest(cand_receipt),
                },
            },
        )
        case_doc = {
            "schema_version": 1,
            "stage": "comparison",
            "title": "CompareScene",
            "target_role": "candidate",
            "media_kind": "silent_scene",
            "baseline": {
                "video": {"path": str(base_video), "sha256": _digest(base_video)},
                "receipt": {"path": str(base_receipt), "sha256": _digest(base_receipt)},
                "frame_evidence": None,
                "review": {"path": str(base_review), "sha256": _digest(base_review)},
            },
            "candidate": {
                "video": {"path": str(cand_video), "sha256": _digest(cand_video)},
                "receipt": {"path": str(cand_receipt), "sha256": _digest(cand_receipt)},
                "frame_evidence": None,
                "review": None,
            },
            "previous_review": None,
            "audit": {"path": str(audit), "sha256": _digest(audit)},
            "claimed_addressed": claimed_addressed,
        }
        case_path = _write_json(self.root / "review-case.json", case_doc)
        return case_path, base_review, cand_video

    def test_finding_in_repeated_segment_maps_to_same_occurrence(self):
        segments = [
            {"label": "demo", "start": 0, "end": 3},
            {"label": "demo", "start": 3, "end": 10},
        ]
        finding = {
            "id": "F1",
            "time_seconds": 4,
            "observed": "Overlap",
            "acceptance_question": "Clear?",
        }
        path, _, _ = self._build_comparison_case([finding], [], segments=segments)
        item = load_case(path, self.reviews).payload["findings"][0]
        self.assertEqual(item["candidate_time_seconds"], 4)
        self.assertEqual(item["position_mapping"], "unchanged")

    def test_multi_finding_partial_resolution_and_multiple_saves_anchor_to_baseline(self):
        findings = [
            {
                "id": "F1",
                "time_seconds": 2.0,
                "section": "intro",
                "observed": "F1 obs",
                "acceptance_question": "F1 ok?",
            },
            {
                "id": "F2",
                "time_seconds": 4.0,
                "section": "intro",
                "observed": "F2 obs",
                "acceptance_question": "F2 ok?",
            },
            {
                "id": "F3",
                "time_seconds": 8.0,
                "section": "closing",
                "observed": "F3 obs",
                "acceptance_question": "F3 ok?",
            },
        ]
        case_path, base_review, cand_video = self._build_comparison_case(findings, ["F1", "F2"])
        case = load_case(case_path, self.reviews)
        self.assertEqual(case.payload["stage"], "comparison")
        self.assertEqual(case.payload["claimed_addressed"], ["F1", "F2"])
        self.assertEqual([f["id"] for f in case.payload["findings"]], ["F1", "F2", "F3"])
        self.assertEqual(case.payload["audit"]["protected_frames"], 150)

        # Approved with remaining F3 must be rejected
        with self.assertRaisesRegex(ValueError, "unresolved findings"):
            case.save(
                {
                    "reviewer": "Reviewer",
                    "scope": "Full comparison",
                    "decision": "approved",
                    "sha256": _digest(cand_video),
                    "addressed": ["F1", "F2"],
                    "findings": [findings[2]],
                }
            )

        # Save #1: keep F3 unresolved + add new finding F4 while recording addresses=["F1", "F2"]
        new_f4 = {
            "id": "F4",
            "time_seconds": 9.1,
            "section": "closing",
            "observed": "New jitter at tail.",
            "acceptance_question": "Is closing stable?",
        }
        save1 = case.save(
            {
                "reviewer": "Reviewer",
                "scope": "First comparison pass",
                "decision": "changes_requested",
                "sha256": _digest(cand_video),
                "addressed": ["F1", "F2"],
                "findings": [findings[2], new_f4],
            }
        )
        self.assertEqual(save1["review"], "review-0001.json")
        comp1 = editorial.compare(self.reviews / save1["review"], cand_video)
        self.assertEqual([f["id"] for f in comp1["findings"]], ["F3", "F4"])
        self.assertEqual(comp1["previous"]["addressed_findings"], ["F1", "F2"])
        self.assertEqual(comp1["previous"]["review"]["sha256"], _digest(base_review))

        # Save #2 in same session: previous MUST remain linked to baseline.review, not save1
        save2 = case.save(
            {
                "reviewer": "Reviewer",
                "scope": "Second comparison pass after re-checking F3/F4",
                "decision": "approved",
                "sha256": _digest(cand_video),
                "addressed": ["F1", "F2", "F3"],
                "findings": [],
            }
        )
        self.assertEqual(save2["review"], "review-0002.json")
        self.assertEqual(case.payload["reviews"]["latest_saved"]["review"], "review-0002.json")
        self.assertEqual(case.payload["reviews"]["latest_saved"]["decision"], "approved")
        comp2 = editorial.compare(self.reviews / save2["review"], cand_video)
        self.assertEqual(comp2["previous"]["review"]["sha256"], _digest(base_review))
        self.assertEqual(comp2["previous"]["addressed_findings"], ["F1", "F2", "F3"])

    def test_comparison_rejects_non_silent_media_kind_and_bad_claimed_ids(self):
        finding = {
            "id": "F1",
            "time_seconds": 2.0,
            "observed": "Obs",
            "acceptance_question": "Ok?",
        }
        case_path, _, _ = self._build_comparison_case([finding], ["F1"])
        doc = json.loads(case_path.read_text(encoding="utf-8"))

        bad_kind = dict(doc, media_kind="narrated_preview")
        bad_kind_path = _write_json(self.root / "bad-kind.json", bad_kind)
        with self.assertRaisesRegex(ValueError, "silent_scene"):
            load_case(bad_kind_path, self.reviews)

        bad_claimed = dict(doc, claimed_addressed=["F99"])
        bad_claimed_path = _write_json(self.root / "bad-claimed.json", bad_claimed)
        with self.assertRaisesRegex(ValueError, "claimed_addressed"):
            load_case(bad_claimed_path, self.reviews)

    def test_replaced_baseline_video_blocks_comparison_save(self):
        finding = {
            "id": "F1",
            "time_seconds": 2.0,
            "section": "intro",
            "observed": "Obs",
            "acceptance_question": "Ok?",
        }
        case_path, _, cand_video = self._build_comparison_case([finding], ["F1"])
        case = load_case(case_path, self.reviews)
        baseline_video = self.root / "baseline" / "video.mp4"
        baseline_video.write_bytes(b"tampered-baseline-video")
        with self.assertRaisesRegex(ValueError, "baseline video changed"):
            case.save(
                {
                    "reviewer": "Reviewer",
                    "scope": "Comparison pass",
                    "decision": "approved",
                    "sha256": _digest(cand_video),
                    "addressed": ["F1"],
                    "findings": [],
                }
            )
        self.assertEqual(list(self.reviews.iterdir()), [])

    def test_comparison_maps_shifted_finding_positions_and_preserves_unlabeled_sections(self):
        _, base_receipt, base_video = _make_run(
            self.root / "shift-base",
            scene_name="ShiftScene",
            video_bytes=b"shift-baseline",
            segments=[
                {"label": "intro", "start": 0, "end": 5},
                {"label": "closing", "start": 5, "end": 10},
            ],
            frames=[(2.0, b"b-2"), (7.0, b"b-7")],
        )
        _, cand_receipt, cand_video = _make_run(
            self.root / "shift-cand",
            scene_name="ShiftScene",
            video_bytes=b"shift-candidate",
            segments=[
                {"label": "intro", "start": 0, "end": 9},
                {"label": "closing", "start": 9, "end": 14},
            ],
            frames=[(2.0, b"c-2"), (7.0, b"c-7"), (11.0, b"c-11")],
        )
        base_review = self.root / "shift-review.json"
        editorial.record_review(
            base_video,
            {
                "reviewer": "Initial",
                "scope": "Full pass",
                "decision": "changes_requested",
                "findings": [
                    {
                        "id": "F1",
                        "time_seconds": 7.0,
                        "section": "closing",
                        "observed": "Closing spacing",
                        "acceptance_question": "Clear?",
                    },
                    {
                        "id": "F2",
                        "time_seconds": 2.0,
                        "observed": "Intro title clip without explicit section",
                        "acceptance_question": "Fits?",
                    },
                ],
                "evidence": [],
            },
            base_review,
        )
        audit = _write_json(
            self.root / "shift-audit.json",
            {
                "status": "unchanged_non_target",
                "targets": ["intro"],
                "sections": [],
                "baseline": {
                    "video_sha256": _digest(base_video),
                    "receipt_sha256": _digest(base_receipt),
                },
                "candidate": {
                    "video_sha256": _digest(cand_video),
                    "receipt_sha256": _digest(cand_receipt),
                },
            },
        )
        case_doc = {
            "schema_version": 1,
            "stage": "comparison",
            "title": "ShiftScene",
            "target_role": "candidate",
            "media_kind": "silent_scene",
            "baseline": {
                "video": {"path": str(base_video), "sha256": _digest(base_video)},
                "receipt": {"path": str(base_receipt), "sha256": _digest(base_receipt)},
                "frame_evidence": None,
                "review": {"path": str(base_review), "sha256": _digest(base_review)},
            },
            "candidate": {
                "video": {"path": str(cand_video), "sha256": _digest(cand_video)},
                "receipt": {"path": str(cand_receipt), "sha256": _digest(cand_receipt)},
                "frame_evidence": None,
                "review": None,
            },
            "previous_review": None,
            "audit": {"path": str(audit), "sha256": _digest(audit)},
            "claimed_addressed": ["F2"],
        }
        case_path = _write_json(self.root / "shift-case.json", case_doc)
        case = load_case(case_path, self.reviews)
        f1, f2 = case.payload["findings"]
        # F1 in closing shifted +4s from 7.0 -> 11.0
        self.assertEqual(f1["time_seconds"], 7.0)
        self.assertEqual(f1["baseline_time_seconds"], 7.0)
        self.assertEqual(f1["candidate_time_seconds"], 11)
        self.assertEqual(f1["position_mapping"], "timeline_shifted")
        # Baseline still matched at 7s (still-001); candidate still at 11s (still-002)
        self.assertEqual(
            case.payload["videos"]["baseline"]["frame_url"], "/media/baseline/still-001.png"
        )
        self.assertEqual(
            case.payload["videos"]["candidate"]["frame_url"], "/media/candidate/still-002.png"
        )
        # F2 lacked section: original section stays unset (not filled from audit target)
        self.assertNotIn("section", f2)
        self.assertEqual(f2["baseline_section"], "intro")
        self.assertEqual(f2["candidate_section"], "intro")
        self.assertEqual(f2["position_mapping"], "target_section_duration_changed")

    def test_claimed_addressed_stays_unresolved_until_explicit_reviewer_action(self):
        html = (
            Path(review_workbench.__file__).resolve().parent / "review_workbench.html"
        ).read_text(encoding="utf-8")
        self.assertIn("resolved: false,", html)
        self.assertNotIn("resolved: claimed", html)

        node_bin = shutil.which("node")
        if not node_bin:
            return
        match = re.search(r"<script>\s*(.*?)\s*</script>", html, re.S)
        self.assertIsNotNone(match)
        script = match.group(1).replace("loadCase();", "")
        harness = f"""
const elements = new Map();
function makeEl(tag, id) {{
  const listeners = {{}};
  const children = [];
  const el = {{
    tagName: tag.toUpperCase(),
    id: id || "",
    className: "",
    textContent: "",
    value: "",
    type: "",
    name: "",
    checked: false,
    hidden: false,
    disabled: false,
    dataset: {{}},
    children,
    classList: {{ add() {{}}, remove() {{}} }},
    setAttribute() {{}},
    removeAttribute() {{}},
    focus() {{}},
    pause() {{}},
    currentTime: 0,
    append(...items) {{
      for (const item of items) {{
        children.push(item);
        if (item && item.id) elements.set(item.id, item);
      }}
    }},
    replaceChildren(...items) {{
      children.length = 0;
      this.append(...items);
    }},
    addEventListener(evt, fn) {{
      (listeners[evt] ||= []).push(fn);
    }},
    dispatch(evt) {{
      for (const fn of (listeners[evt] || [])) fn({{ target: el, preventDefault() {{}} }});
    }},
  }};
  if (id) elements.set(id, el);
  return el;
}}
const decisionRadios = [
  Object.assign(makeEl("input"), {{
    type: "radio", name: "decision", value: "approved", checked: true,
  }}),
  Object.assign(makeEl("input"), {{
    type: "radio", name: "decision", value: "changes_requested", checked: false,
  }}),
];
global.document = {{
  title: "",
  body: makeEl("body"),
  addEventListener() {{}},
  getElementById(id) {{ return elements.get(id) || makeEl("div", id); }},
  createElement(tag) {{ return makeEl(tag); }},
  querySelector(sel) {{
    if (sel === 'input[name="decision"]:checked') {{
      return decisionRadios.find(r => r.checked) || null;
    }}
    return null;
  }},
  querySelectorAll(sel) {{
    if (sel === 'input[name="decision"]') return decisionRadios;
    return [];
  }},
}};
global.window = {{ location: {{ origin: "http://127.0.0.1:8765" }} }};
global.CSS = {{ supports: () => false }};
{script}
reviewCase = {{
  stage: "comparison",
  target_role: "candidate",
  claimed_addressed: ["F1"],
  findings: [{{
    id: "F1",
    observed: "Card touches subtitle",
    acceptance_question: "Is card clear?",
    time_seconds: 7,
    baseline_time_seconds: 7,
    candidate_time_seconds: 11,
    baseline_section: "closing",
    candidate_section: "closing",
    position_mapping: "timeline_shifted",
  }}],
  videos: {{
    baseline: {{ stills: [], segments: [] }},
    candidate: {{ stills: [], segments: [], duration_seconds: 12 }},
  }},
}};
renderPriorFindings();
const initial = collectSubmissionFindings();
const mismatchBefore = decisionMismatchMessage("approved", initial.length);
// Find the "resolved" radio inside the rendered DOM tree and explicitly trigger it
function findRadio(node, val) {{
  if (node.tagName === "INPUT" && node.type === "radio" && node.value === val) return node;
  for (const child of (node.children || [])) {{
    const found = findRadio(child, val);
    if (found) return found;
  }}
  return null;
}}
const list = document.getElementById("prior-findings-list");
const unresolvedRadio = findRadio(list, "unresolved");
const resolvedRadio = findRadio(list, "resolved");
const initialChecked = {{ unresolved: unresolvedRadio.checked, resolved: resolvedRadio.checked }};
resolvedRadio.checked = true;
unresolvedRadio.checked = false;
resolvedRadio.dispatch("change");
const afterResolve = collectSubmissionFindings();
const mismatchAfter = decisionMismatchMessage("approved", afterResolve.length);
openNewFindingEditor(13);
byId("nf-observed").value = "Overlap";
byId("nf-question").value = "Clear?";
byId("nf-add-btn").dispatch("click");
const excessiveTimeAccepted = newFindings.length > 0;
const excessiveTimeError = byId("nf-error").textContent;
// A legacy video can receive its browser duration after the finding was added.
reviewCase.videos.candidate.duration_seconds = null;
byId("candidate-video").duration = NaN;
byId("nf-add-btn").dispatch("click");
const lateFindingTime = newFindings[0]?.time_seconds;
byId("candidate-video").duration = 12;
byId("reviewer").value = "Reviewer";
byId("scope").value = "Closing";
decisionRadios[0].checked = false;
decisionRadios[1].checked = true;
let posted = false;
global.fetch = async () => {{ posted = true; throw new Error("Unexpected POST"); }};
byId("review-form").dispatch("submit");
console.log(JSON.stringify({{
  initialIds: initial.map(f => f.id),
  initialCandTime: initial[0]?.time_seconds,
  initialChecked,
  mismatchBefore,
  afterResolveIds: afterResolve.map(f => f.id),
  mismatchAfter,
  excessiveTimeAccepted, excessiveTimeError, lateFindingTime, posted,
  lateTimeError: byId("save-status").textContent,
}}));
"""
        proc = subprocess.run(
            [node_bin, "-e", harness],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        out = json.loads(proc.stdout)
        self.assertEqual(out["initialIds"], ["F1"])
        self.assertEqual(out["initialCandTime"], 11)
        self.assertEqual(out["initialChecked"], {"unresolved": True, "resolved": False})
        self.assertIn(
            "Approved assessments cannot contain unresolved findings", out["mismatchBefore"]
        )
        self.assertEqual(out["afterResolveIds"], [])
        self.assertEqual(out["mismatchAfter"], "")
        self.assertFalse(out["excessiveTimeAccepted"])
        self.assertIn("duration", out["excessiveTimeError"])
        self.assertEqual(out["lateFindingTime"], 13)
        self.assertFalse(out["posted"])
        self.assertIn("duration", out["lateTimeError"])


class LegacyPilotReviewWorkbenchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.output = self.root / "assessments"
        self.output.mkdir()
        self.finding = {
            "id": "F1",
            "observed": "The subtitle touches the card.",
            "acceptance_question": "Is the card clear?",
            "time_seconds": 27,
        }
        audit = {"status": "unchanged_non_target", "targets": ["closing"], "sections": []}
        for role in ("baseline", "candidate"):
            video = self.root / role / "delivery.mp4"
            video.parent.mkdir()
            video.write_bytes(role.encode())
            sha = _digest(video)
            receipt = video.parent / "result.json"
            _write_json(receipt, {"status": "success", "video_sha256": sha})
            entry = {"path": str(receipt), "sha256": _digest(receipt)}
            _write_json(
                video.parent / "completion.json",
                {"exit": 0, "status": "succeeded", "terminal": {"artifacts": {"receipt": entry}}},
            )
            _write_json(video.parent / "delivery.json", {"video": str(video), "sha256": sha})
            audit[role] = {"video_sha256": sha, "receipt_sha256": entry["sha256"]}
        self.candidate = self.root / "candidate/delivery.mp4"
        self.prior = self.root / "review/editorial-v1.json"
        self.prior.parent.mkdir()
        editorial.record_review(
            self.root / "baseline/delivery.mp4",
            {
                "reviewer": "Initial reviewer",
                "scope": "Closing",
                "decision": "changes_requested",
                "findings": [self.finding],
                "evidence": [],
            },
            self.prior,
        )
        self.audit = self.root / "verification/candidate-layered-audit.json"
        self.audit.parent.mkdir()
        _write_json(self.audit, audit)

    def test_legacy_minimal_archive_opens_with_unverified_silence_notice(self):
        case = load_case(self.root, self.output)
        self.assertFalse(case.payload["silence_verified"])
        self.assertIn("legacy minimal receipt", case.payload["silence_notice"])
        self.assertNotIn("section", case.payload["findings"][0])
        self.assertEqual(case.payload["findings"][0]["baseline_time_seconds"], 27)
        self.assertEqual(case.payload["findings"][0]["position_mapping"], "unmapped_original_time")
        saved = case.save(
            {
                "reviewer": "Second reviewer",
                "scope": "Closing only",
                "decision": "approved",
                "sha256": _digest(self.candidate),
            }
        )
        record = self.output / saved["review"]
        result = editorial.compare(record, self.candidate)
        self.assertTrue(result["assessment_current"])
        self.assertEqual(result["decision"], "approved")
        self.assertEqual(result["previous"]["addressed_findings"], ["F1"])

    def test_legacy_write_case_rejects_minimal_and_roundtrips_full_archive(self):
        # Minimal archive lacks probe/run_dir -> strict export must fail without creating a file
        minimal_case = load_case(self.root, self.output)
        bad_out = self.root / "minimal-case.json"
        with self.assertRaisesRegex(ValueError, "strict review-case"):
            write_case_file(bad_out, minimal_case.export_document, review_dir=self.output)
        self.assertFalse(bad_out.exists())

        # Full legacy archive (separate delivery.mp4 copy + canonical run/result.json with probe)
        full_root = self.root / "full-legacy"
        full_root.mkdir()
        audit = {"status": "unchanged_non_target", "targets": ["closing"], "sections": []}
        for role, content in (("baseline", b"full-base"), ("candidate", b"full-cand")):
            role_dir = full_root / role
            run_dir, receipt, run_video = _make_run(
                role_dir / "run", scene_name="LegacyFull", video_bytes=content
            )
            delivered = role_dir / "delivery.mp4"
            delivered.write_bytes(content)
            sha = _digest(delivered)
            rec_sha = _digest(receipt)
            _write_json(
                role_dir / "completion.json",
                {
                    "exit": 0,
                    "status": "succeeded",
                    "terminal": {
                        "artifacts": {"receipt": {"path": str(receipt), "sha256": rec_sha}}
                    },
                },
            )
            _write_json(role_dir / "delivery.json", {"video": str(delivered), "sha256": sha})
            audit[role] = {"video_sha256": sha, "receipt_sha256": rec_sha}
        prior = full_root / "review/editorial-v1.json"
        prior.parent.mkdir()
        editorial.record_review(
            full_root / "baseline/delivery.mp4",
            {
                "reviewer": "Initial",
                "scope": "Full",
                "decision": "changes_requested",
                "findings": [self.finding],
                "evidence": [],
            },
            prior,
        )
        audit_path = full_root / "verification/candidate-layered-audit.json"
        audit_path.parent.mkdir()
        _write_json(audit_path, audit)

        full_case = load_case(full_root, self.output)
        exported = write_case_file(
            full_root / "review-case.json", full_case.export_document, review_dir=self.output
        )
        reloaded = load_review_case(exported, self.output)
        self.assertEqual(reloaded.payload["stage"], "comparison")
        self.assertTrue(reloaded.payload["silence_verified"])

    def test_legacy_archive_with_audio_probe_is_still_rejected(self):
        cand_receipt = self.root / "candidate/result.json"
        sha = _digest(self.candidate)
        _write_json(
            cand_receipt,
            {
                "status": "success",
                "video_sha256": sha,
                "probe": {"streams": [{"codec_type": "video"}, {"codec_type": "audio"}]},
            },
        )
        rec_sha = _digest(cand_receipt)
        _write_json(
            self.root / "candidate/completion.json",
            {
                "exit": 0,
                "status": "succeeded",
                "terminal": {
                    "artifacts": {"receipt": {"path": str(cand_receipt), "sha256": rec_sha}}
                },
            },
        )
        audit = json.loads(self.audit.read_text(encoding="utf-8"))
        audit["candidate"]["receipt_sha256"] = rec_sha
        _write_json(self.audit, audit)
        with self.assertRaisesRegex(ValueError, "silent Scene videos only"):
            load_case(self.root, self.output)

    def test_replaced_candidate_cannot_receive_a_review_from_the_old_page(self):
        case = load_case(self.root, self.output)
        old_sha = _digest(self.candidate)
        self.candidate.write_bytes(b"replacement")
        self.assertIsInstance(case.assets["/media/candidate.mp4"], FileAsset)
        with self.assertRaisesRegex(ValueError, "video changed"):
            case.save(
                {
                    "reviewer": "Second reviewer",
                    "scope": "Closing only",
                    "decision": "approved",
                    "sha256": old_sha,
                }
            )
        self.assertEqual(list(self.output.iterdir()), [])

    def test_pending_review_does_not_assert_the_old_finding_still_occurs(self):
        case = load_case(self.root, self.output)
        saved = case.save(
            {
                "reviewer": "Second reviewer",
                "scope": "Review still in progress",
                "decision": "needs_review",
                "sha256": _digest(self.candidate),
            }
        )
        comparison = editorial.compare(self.output / saved["review"], self.candidate)
        self.assertEqual(comparison["findings"], [])
        self.assertEqual(comparison["previous"]["addressed_findings"], ["F1"])

    def test_audit_from_another_video_cannot_be_loaded(self):
        audit = json.loads(self.audit.read_text(encoding="utf-8"))
        audit["candidate"]["video_sha256"] = "0" * 64
        _write_json(self.audit, audit)
        with self.assertRaisesRegex(ValueError, "audit.*candidate"):
            load_case(self.root, self.output)


class ReviewWorkbenchCLITests(unittest.TestCase):
    def test_cli_enforces_mutually_exclusive_entry_modes(self):
        for argv in (
            ["--reviews-dir", "/tmp/reviews"],
            ["case.json", "--from-run", "result.json", "--reviews-dir", "/tmp/reviews"],
            ["case.json", "--previous-review", "prior.json", "--reviews-dir", "/tmp/reviews"],
        ):
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    workbench_main(argv)
                self.assertEqual(ctx.exception.code, 2)

    def test_cli_creates_reviews_dir_before_write_case(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            _, receipt, _ = _make_run(root / "run-cli", scene_name="CliScene")
            new_reviews = root / "new-reviews"
            case_out = new_reviews / "review-case.json"
            self.assertFalse(new_reviews.exists())

            class _FakeServer:
                server_port = 12345

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def serve_forever(self):
                    raise KeyboardInterrupt

            out = io.StringIO()
            with (
                patch(
                    "scene_production.review_workbench_http.make_server", return_value=_FakeServer()
                ),
                redirect_stdout(out),
            ):
                code = workbench_main(
                    [
                        "--from-run",
                        str(receipt),
                        "--reviews-dir",
                        str(new_reviews),
                        "--write-case",
                        str(case_out),
                        "--port",
                        "0",
                    ]
                )
            self.assertEqual(code, 0)
            self.assertTrue(case_out.is_file())
            reloaded = load_review_case(case_out, new_reviews)
            self.assertEqual(reloaded.payload["title"], "CliScene")


if __name__ == "__main__":
    unittest.main()
