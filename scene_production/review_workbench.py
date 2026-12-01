"""Generalized local review workbench for silent Scene drafts and comparisons."""

import argparse
import copy
import json
import math
import os
from pathlib import Path
import re
import secrets
import threading

from . import digest, editorial, load_timeline
from .evidence_io import Budget, identity, strict_json
from .review_workbench_http import FileAsset

JSON_LIMIT = 4 * 1024 * 1024
TIMELINE_LIMIT = 65536
VIDEO_LIMIT = 4 * 1024 * 1024 * 1024
FRAME_LIMIT = 32 * 1024 * 1024
MAX_EVIDENCE_ITEMS = 100

_SHA_RE = re.compile(r"[0-9a-f]{64}\Z")
_REVIEW_FILE_RE = re.compile(r"review-([0-9]{4,})\.json\Z")
_CASE_KEYS = {
    "schema_version",
    "stage",
    "title",
    "target_role",
    "media_kind",
    "baseline",
    "candidate",
    "previous_review",
    "audit",
    "claimed_addressed",
}
_VERSION_KEYS = {"video", "receipt", "frame_evidence", "review"}
_SAVE_KEYS = {"reviewer", "scope", "decision", "sha256", "addressed", "findings"}


def _valid_sha(value):
    return type(value) is str and _SHA_RE.fullmatch(value) is not None


def _valid_entry_spec(entry, label):
    if (
        not isinstance(entry, dict)
        or set(entry) != {"path", "sha256"}
        or type(entry["path"]) is not str
        or not Path(entry["path"]).is_absolute()
        or not _valid_sha(entry["sha256"])
    ):
        raise ValueError(f"{label} must be an object with absolute path and 64-hex sha256")
    return entry


def _resolve_regular(path, *, root=None, label="artifact"):
    candidate = Path(path)
    if candidate.is_symlink() or not candidate.is_file():
        raise ValueError(f"{label} must be a regular, non-symlink file")
    resolved = candidate.resolve(strict=True)
    if root is not None and not resolved.is_relative_to(root):
        raise ValueError(f"{label} must resolve inside {root}")
    return resolved


def _read_json(path, *, expected=None, root=None, limit=JSON_LIMIT, label="JSON file"):
    resolved = _resolve_regular(path, root=root, label=label)
    entry, raw = identity(resolved, limit, Budget(10), expected=expected, collect=True)
    data = strict_json(raw)
    if not isinstance(data, dict):
        raise ValueError(f"{resolved.name} must contain a JSON object")
    return entry, data


def _verify_silent_probe(receipt_data, *, role, strict_probe):
    if "probe" not in receipt_data:
        if strict_probe:
            raise ValueError(
                f"{role} render receipt is missing probe metadata required to verify silent video"
            )
        return False
    probe = receipt_data["probe"]
    if not isinstance(probe, dict):
        raise ValueError(f"{role} receipt probe must be a JSON object")
    streams = probe.get("streams")
    if not isinstance(streams, list) or not streams:
        raise ValueError(f"{role} receipt probe must contain a non-empty streams list")
    for stream in streams:
        if not isinstance(stream, dict) or type(stream.get("codec_type")) is not str:
            raise ValueError(f"{role} receipt probe contains an invalid stream entry")
    if any(stream["codec_type"] == "audio" for stream in streams):
        raise ValueError(
            f"{role} video contains an audio stream; review_workbench currently supports "
            "silent Scene videos only"
        )
    video_streams = [stream for stream in streams if stream["codec_type"] == "video"]
    if len(video_streams) != 1:
        raise ValueError(f"{role} receipt probe must contain exactly one video stream")
    return True


def _load_segments(run_root, receipt_data):
    timeline_sha = receipt_data.get("timeline_sha256")
    timeline_path = run_root / "timeline.json"
    if timeline_sha is None or (not timeline_path.exists() and not timeline_path.is_symlink()):
        return []
    resolved = _resolve_regular(timeline_path, root=run_root, label="timeline.json")
    _, raw = identity(resolved, TIMELINE_LIMIT, Budget(10), expected=timeline_sha, collect=True)
    timeline = load_timeline(raw)
    return [
        {"label": seg["label"], "start": seg["start"], "end": seg["end"]}
        for seg in timeline["segments"]
    ]


def _relative_inside(folder, relative_path, label):
    if type(relative_path) is not str or not relative_path or Path(relative_path).is_absolute():
        raise ValueError(f"invalid relative path in {label}")
    candidate = folder / relative_path
    if candidate.is_symlink() or not candidate.is_file():
        raise ValueError(f"{label} entry must be a regular, non-symlink file: {relative_path}")
    for parent in candidate.parents:
        if parent == folder:
            break
        if parent.is_symlink():
            raise ValueError(f"{label} contains a symlinked directory: {relative_path}")
    resolved = candidate.resolve(strict=True)
    if not resolved.is_relative_to(folder):
        raise ValueError(f"{label} escapes manifest directory: {relative_path}")
    return resolved


def _load_frame_evidence(spec, video_entry, receipt_entry, role, *, strict_mode, root=None):
    manifest_entry, data = _read_json(
        spec["path"], expected=spec["sha256"], root=root, label=f"{role} frame_evidence"
    )
    if strict_mode:
        if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
            raise ValueError(f"{role} frame_evidence requires schema_version 1")
        if data.get("operation") != "run_frame_evidence":
            raise ValueError(
                f"{role} frame_evidence must be a run_frame_evidence manifest "
                "(caption_frame_samples is not supported here)"
            )
    elif "operation" in data and data["operation"] != "run_frame_evidence":
        raise ValueError(f"{role} frame_evidence has unsupported operation: {data['operation']}")
    inputs = data.get("inputs")
    if (
        data.get("status") != "success"
        or not isinstance(inputs, dict)
        or not isinstance(inputs.get("video"), dict)
        or not isinstance(inputs.get("receipt"), dict)
        or inputs["video"].get("sha256") != video_entry["sha256"]
        or inputs["receipt"].get("sha256") != receipt_entry["sha256"]
    ):
        raise ValueError(f"{role} frame evidence does not identify the retained render")
    raw_artifacts = data.get("artifacts")
    if not isinstance(raw_artifacts, list) or not raw_artifacts:
        raise ValueError(f"{role} frame evidence is missing artifacts inventory")
    folder = Path(manifest_entry["path"]).parent
    artifacts = {}
    for item in raw_artifacts:
        if (
            not isinstance(item, dict)
            or type(item.get("relative_path")) is not str
            or not _valid_sha(item.get("sha256"))
        ):
            raise ValueError(f"{role} frame evidence has invalid artifact entry")
        rel = item["relative_path"]
        if rel in artifacts:
            raise ValueError(f"{role} frame evidence has duplicate artifact: {rel}")
        _relative_inside(folder, rel, f"{role} frame evidence")
        artifacts[rel] = item["sha256"]
    if "frames.json" not in artifacts:
        raise ValueError(f"{role} frame evidence is missing frames.json")
    frames_path = _relative_inside(folder, "frames.json", f"{role} frame evidence")
    frames_entry, frames_data = _read_json(
        frames_path, expected=artifacts["frames.json"], root=folder, label=f"{role} frames.json"
    )
    frame_rows = frames_data.get("frames")
    if not isinstance(frame_rows, list):
        raise ValueError(f"{role} frames.json must contain a frames list")
    stills = []
    sheets = []
    assets = {}
    verified_rels = {"frames.json"}
    for idx, frame in enumerate(frame_rows):
        if not isinstance(frame, dict) or not isinstance(frame.get("native"), dict):
            raise ValueError(f"{role} frames.json has invalid frame entry")
        native = frame["native"]
        rel = native.get("relative_path")
        sha = native.get("sha256")
        if (
            type(rel) is not str
            or not rel.startswith("native/frame-")
            or not rel.endswith(".png")
            or artifacts.get(rel) != sha
        ):
            raise ValueError(f"{role} frame hash differs between its evidence records")
        resolved = _relative_inside(folder, rel, f"{role} frame evidence")
        asset, entry = FileAsset.from_file(
            resolved, "image/png", limit=FRAME_LIMIT, expected_sha256=sha
        )
        url = f"/media/{role}/still-{idx:03d}.png"
        assets[url] = asset
        verified_rels.add(rel)
        stills.append(
            {
                "url": url,
                "path": entry["path"],
                "sha256": entry["sha256"],
                "time_seconds": frame.get("grid_time_seconds_approximate"),
                "frame_index": frame.get("frame_index"),
                "label": Path(rel).name,
                "source": "frame_evidence",
            }
        )
    raw_sheets = frames_data.get("sheets", [])
    if not isinstance(raw_sheets, list):
        raise ValueError(f"{role} frames.json sheets must be a list")
    for idx, sheet in enumerate(raw_sheets):
        if not isinstance(sheet, dict):
            raise ValueError(f"{role} frames.json has invalid sheet entry")
        rel = sheet.get("relative_path")
        sha = sheet.get("sha256")
        if (
            type(rel) is not str
            or not rel.startswith("sheets/sheet-")
            or not rel.endswith(".png")
            or artifacts.get(rel) != sha
        ):
            raise ValueError(f"{role} sheet hash differs between its evidence records")
        resolved = _relative_inside(folder, rel, f"{role} frame evidence")
        asset, entry = FileAsset.from_file(
            resolved, "image/png", limit=FRAME_LIMIT, expected_sha256=sha
        )
        url = f"/media/{role}/sheet-{idx:03d}.png"
        assets[url] = asset
        verified_rels.add(rel)
        sheets.append(
            {
                "url": url,
                "path": entry["path"],
                "sha256": entry["sha256"],
                "label": Path(rel).name,
            }
        )
    for rel, sha in artifacts.items():
        if rel in verified_rels:
            continue
        if (rel.startswith("native/frame-") or rel.startswith("sheets/sheet-")) and rel.endswith(
            ".png"
        ):
            resolved = _relative_inside(folder, rel, f"{role} frame evidence")
            asset, entry = FileAsset.from_file(
                resolved, "image/png", limit=FRAME_LIMIT, expected_sha256=sha
            )
            if rel.startswith("sheets/sheet-"):
                url = f"/media/{role}/sheet-{len(sheets):03d}.png"
                assets[url] = asset
                sheets.append(
                    {
                        "url": url,
                        "path": entry["path"],
                        "sha256": entry["sha256"],
                        "label": Path(rel).name,
                    }
                )
            else:
                url = f"/media/{role}/still-{len(stills):03d}.png"
                assets[url] = asset
                stills.append(
                    {
                        "url": url,
                        "path": entry["path"],
                        "sha256": entry["sha256"],
                        "time_seconds": None,
                        "frame_index": None,
                        "label": Path(rel).name,
                        "source": "frame_evidence",
                    }
                )
    return [manifest_entry, frames_entry], stills, sheets, assets


def _load_run_inspection_stills(run_root, receipt_data, role):
    frames = receipt_data.get("frames")
    if not isinstance(frames, list):
        return [], {}
    stills = []
    assets = {}
    for idx, item in enumerate(frames):
        if not isinstance(item, dict) or type(item.get("path")) is not str:
            raise ValueError(f"{role} receipt frames entry is invalid")
        resolved = _resolve_regular(item["path"], root=run_root, label=f"{role} inspection frame")
        asset, entry = FileAsset.from_file(
            resolved, "image/png", limit=FRAME_LIMIT, expected_sha256=item.get("sha256")
        )
        url = f"/media/{role}/still-{idx:03d}.png"
        assets[url] = asset
        stills.append(
            {
                "url": url,
                "path": entry["path"],
                "sha256": entry["sha256"],
                "time_seconds": item.get("time"),
                "frame_index": item.get("native_frame_index"),
                "label": resolved.name,
                "source": "run_inspection",
            }
        )
    return stills, assets


def _verify_version(spec, *, role, strict_probe, require_run_dir, root=None):
    if not isinstance(spec, dict) or set(spec) != _VERSION_KEYS:
        raise ValueError(f"{role} must specify video, receipt, frame_evidence, and review")
    video_spec = _valid_entry_spec(spec["video"], f"{role}.video")
    receipt_spec = _valid_entry_spec(spec["receipt"], f"{role}.receipt")
    if spec["frame_evidence"] is not None:
        _valid_entry_spec(spec["frame_evidence"], f"{role}.frame_evidence")
    if spec["review"] is not None:
        _valid_entry_spec(spec["review"], f"{role}.review")

    receipt_entry, receipt_data = _read_json(
        receipt_spec["path"],
        expected=receipt_spec["sha256"],
        root=root,
        label=f"{role} receipt",
    )
    if receipt_data.get("status") != "success":
        raise ValueError(f"{role} render receipt did not succeed")
    if receipt_data.get("operation", "render") != "render":
        raise ValueError(f"{role} receipt must be an original render receipt, not reinspect")
    if (
        "render_cleanup_state" in receipt_data
        and receipt_data["render_cleanup_state"] != "complete"
    ):
        raise ValueError(f"{role} render cleanup state is not complete")

    run_root = Path(receipt_entry["path"]).parent
    if require_run_dir:
        run_dir = receipt_data.get("run_dir")
        if (
            type(run_dir) is not str
            or not Path(run_dir).is_absolute()
            or Path(run_dir).resolve(strict=True) != run_root
        ):
            raise ValueError(f"{role} receipt run_dir does not match receipt parent")

    silence_verified = _verify_silent_probe(receipt_data, role=role, strict_probe=strict_probe)
    video_root = run_root if require_run_dir else root
    video_resolved = _resolve_regular(video_spec["path"], root=video_root, label=f"{role} video")
    if require_run_dir and "video" in receipt_data:
        receipt_video = receipt_data["video"]
        if (
            type(receipt_video) is not str
            or not Path(receipt_video).is_absolute()
            or Path(receipt_video).resolve(strict=True) != video_resolved
        ):
            raise ValueError(f"{role} video path disagrees with render receipt")

    video_asset, video_entry = FileAsset.from_file(
        video_resolved,
        "video/mp4",
        limit=VIDEO_LIMIT,
        expected_sha256=video_spec["sha256"],
    )
    if receipt_data.get("video_sha256") != video_entry["sha256"]:
        raise ValueError(f"{role} render receipt does not identify the delivered video")

    segments = _load_segments(run_root, receipt_data)
    assets = {f"/media/{role}.mp4": video_asset}
    evidence_entries = []
    sheets = []
    if spec["frame_evidence"] is not None:
        fe_entries, stills, sheets, fe_assets = _load_frame_evidence(
            spec["frame_evidence"],
            video_entry,
            receipt_entry,
            role,
            strict_mode=strict_probe,
            root=root,
        )
        evidence_entries.extend(fe_entries)
        assets.update(fe_assets)
    else:
        stills, still_assets = _load_run_inspection_stills(run_root, receipt_data, role)
        assets.update(still_assets)

    review_comparison = None
    review_entry = None
    if spec["review"] is not None:
        rev_resolved = _resolve_regular(spec["review"]["path"], root=root, label=f"{role} review")
        rev_entry = identity(
            rev_resolved, JSON_LIMIT, Budget(10), expected=spec["review"]["sha256"]
        )
        review_comparison = editorial.compare(rev_resolved, video_resolved)
        review_entry = {"path": rev_entry["path"], "sha256": rev_entry["sha256"]}

    return {
        "role": role,
        "video_entry": video_entry,
        "receipt_entry": receipt_entry,
        "receipt_data": receipt_data,
        "silence_verified": silence_verified,
        "segments": segments,
        "stills": stills,
        "sheets": sheets,
        "assets": assets,
        "evidence_entries": evidence_entries,
        "review_entry": review_entry,
        "review_comparison": review_comparison,
    }


def _review_summary(comparison, *, review_name=None):
    if comparison is None:
        return None
    summary = {
        "reviewer": comparison["reviewer"],
        "scope": comparison["scope"],
        "decision": comparison["decision"],
        "findings_count": len(comparison["findings"]),
        "record_prepared_at": comparison.get("record_prepared_at"),
        "current": comparison["assessment_current"],
        "sha256": comparison["reviewed_video"]["sha256"],
    }
    if review_name is not None:
        summary["review"] = review_name
    return summary


def _closest_still(stills, time_seconds):
    if not stills:
        return None
    if time_seconds is None:
        return stills[0]
    timed = [s for s in stills if isinstance(s.get("time_seconds"), (int, float))]
    if not timed:
        return stills[0]
    exact = [s for s in timed if s["time_seconds"] == time_seconds]
    if exact:
        return exact[0]
    return min(timed, key=lambda s: abs(s["time_seconds"] - time_seconds))


def _latest_saved_review(review_dir, target_video_path, target_sha256):
    folder = Path(review_dir)
    if not folder.is_dir():
        return None
    candidates = []
    for child in folder.iterdir():
        match = _REVIEW_FILE_RE.fullmatch(child.name)
        if match and not child.is_symlink() and child.is_file():
            candidates.append((int(match.group(1)), child.name, child))
    candidates.sort(reverse=True)
    for _, name, path in candidates:
        try:
            comparison = editorial.compare(path, target_video_path)
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if (
            comparison["assessment_current"]
            and comparison["reviewed_video"]["sha256"] == target_sha256
        ):
            return _review_summary(comparison, review_name=name)
    return None


def _next_review_index(review_dir):
    folder = Path(review_dir)
    highest = 0
    if folder.is_dir():
        for child in folder.iterdir():
            match = _REVIEW_FILE_RE.fullmatch(child.name)
            if match:
                highest = max(highest, int(match.group(1)))
    return highest + 1


def _normalize_findings(raw_findings, duration):
    if raw_findings is None:
        return []
    if not isinstance(raw_findings, list) or len(raw_findings) > 100:
        raise ValueError("findings must be a list of at most 100 items")
    normalized = []
    for item in raw_findings:
        if not isinstance(item, dict):
            raise ValueError("each finding must be a JSON object")
        unknown = set(item) - {"id", "observed", "acceptance_question", "section", "time_seconds"}
        if unknown:
            raise ValueError("finding contains unsupported fields: " + ", ".join(sorted(unknown)))
        finding = {}
        for key in ("id", "observed", "acceptance_question"):
            val = item.get(key)
            if type(val) is not str or not val.strip():
                raise ValueError(f"finding requires non-empty {key}")
            finding[key] = val.strip()
        if "section" in item and item["section"] is not None:
            sec = item["section"]
            if type(sec) is not str:
                raise ValueError("finding section must be a string")
            if sec.strip():
                finding["section"] = sec.strip()
        if (
            "time_seconds" in item
            and item["time_seconds"] is not None
            and item["time_seconds"] != ""
        ):
            t = item["time_seconds"]
            if type(t) not in (int, float) or not math.isfinite(t) or t < 0:
                raise ValueError("finding time_seconds must be a finite nonnegative number")
            if duration is not None and t > duration:
                raise ValueError(f"finding time_seconds exceeds the target duration ({duration}s)")
            finding["time_seconds"] = t
        normalized.append(finding)
    return normalized


def _normalize_addressed(raw_addressed, previous_ids, default_addressed):
    if previous_ids is None:
        if raw_addressed not in (None, []):
            raise ValueError("addressed requires a previous review")
        return []
    if raw_addressed is None:
        return list(default_addressed)
    if not isinstance(raw_addressed, list) or any(type(v) is not str for v in raw_addressed):
        raise ValueError("addressed must be a list of finding IDs")
    if len(set(raw_addressed)) != len(raw_addressed):
        raise ValueError("addressed finding IDs must be distinct")
    if not set(raw_addressed) <= previous_ids:
        raise ValueError("addressed must name findings from the previous review")
    return list(raw_addressed)


def _segment_for_time(segments, time_seconds):
    if not segments or type(time_seconds) not in (int, float) or not math.isfinite(time_seconds):
        return None
    for seg in segments:
        if seg["start"] <= time_seconds < seg["end"]:
            return seg
    last = segments[-1]
    if abs(time_seconds - last["end"]) <= 1e-6:
        return last
    return None


def _annotate_finding_positions(finding, baseline_segments, candidate_segments, *, is_comparison):
    """Preserve original finding position and compute mapped candidate position separately."""
    item = dict(finding)
    orig_time = item.get("time_seconds")
    orig_section = item.get("section")
    base_seg = _segment_for_time(baseline_segments, orig_time)
    item["baseline_time_seconds"] = orig_time
    item["baseline_section"] = (
        orig_section
        if orig_section is not None
        else (base_seg["label"] if base_seg is not None else None)
    )
    if not is_comparison:
        item["candidate_time_seconds"] = orig_time
        item["candidate_section"] = orig_section
        item["position_mapping"] = "none" if orig_time is None else "unchanged"
        return item

    if orig_time is None:
        item["candidate_time_seconds"] = None
        item["candidate_section"] = orig_section
        item["position_mapping"] = "none"
        return item

    same_order = (
        bool(baseline_segments)
        and bool(candidate_segments)
        and [s["label"] for s in baseline_segments] == [s["label"] for s in candidate_segments]
    )
    if same_order and base_seg is not None:
        seg_index = baseline_segments.index(base_seg)
        cand_seg = candidate_segments[seg_index]
        offset = orig_time - base_seg["start"]
        base_dur = base_seg["end"] - base_seg["start"]
        cand_dur = cand_seg["end"] - cand_seg["start"]
        mapped = round(min(max(cand_seg["start"] + offset, cand_seg["start"]), cand_seg["end"]), 6)
        if mapped == int(mapped):
            mapped = int(mapped)
        if abs(base_dur - cand_dur) <= 1e-6:
            mapping = "unchanged" if abs(mapped - orig_time) <= 1e-6 else "timeline_shifted"
        else:
            mapping = "target_section_duration_changed"
        item["candidate_time_seconds"] = mapped
        item["candidate_section"] = orig_section if orig_section is not None else cand_seg["label"]
        item["position_mapping"] = mapping
        return item

    item["candidate_time_seconds"] = orig_time
    item["candidate_section"] = orig_section
    item["position_mapping"] = "unmapped_original_time"
    return item


class ReviewCase:
    """Loaded, hash-verified silent Scene review case for draft or comparison."""

    def __init__(
        self,
        *,
        payload,
        assets,
        target_video_path,
        target_sha256,
        verified_videos,
        review_dir,
        previous,
        previous_finding_ids,
        claimed_addressed,
        evidence,
        case_document,
        export_document=None,
    ):
        self.payload = payload
        self.assets = assets
        self.target_video_path = Path(target_video_path)
        self.target_sha256 = target_sha256
        self.verified_videos = list(verified_videos)
        self.review_dir = Path(review_dir)
        self.previous = previous
        self.previous_finding_ids = previous_finding_ids
        self.claimed_addressed = list(claimed_addressed)
        self.evidence = list(evidence)
        self.case_document = case_document
        self.export_document = export_document if export_document is not None else case_document
        self._lock = threading.Lock()

    def snapshot_payload(self):
        with self._lock:
            return copy.deepcopy(self.payload)

    def save(self, data):
        if not isinstance(data, dict):
            raise ValueError("review must be an object")
        unknown = set(data) - _SAVE_KEYS
        if unknown:
            raise ValueError("unsupported review fields: " + ", ".join(sorted(unknown)))
        if data.get("sha256") != self.target_sha256:
            raise ValueError("target video changed; restart the workbench with verified inputs")

        reviewer = data.get("reviewer")
        scope = data.get("scope")
        decision = data.get("decision")
        if type(reviewer) is not str or not reviewer.strip():
            raise ValueError("reviewer is required")
        if type(scope) is not str or not scope.strip():
            raise ValueError("scope is required")
        target = self.payload["videos"][self.payload["target_role"]]
        findings = _normalize_findings(data.get("findings"), target["duration_seconds"])
        addressed = _normalize_addressed(
            data.get("addressed"), self.previous_finding_ids, self.claimed_addressed
        )
        assessment = {
            "reviewer": reviewer.strip(),
            "scope": scope.strip(),
            "decision": decision,
            "findings": findings,
            "evidence": [item["path"] for item in self.evidence],
        }
        with self._lock:
            for role_name, video_entry in self.verified_videos:
                if editorial.digest(video_entry["path"]) != video_entry["sha256"]:
                    raise ValueError(
                        f"{role_name} video changed; restart the workbench with verified inputs"
                    )
            for entry in self.evidence:
                if editorial.digest(entry["path"]) != entry["sha256"]:
                    raise ValueError(
                        "review evidence changed; restart the workbench with verified inputs"
                    )
            self.review_dir.mkdir(parents=True, exist_ok=True)
            index = _next_review_index(self.review_dir)
            result = None
            output = None
            for offset in range(32):
                candidate_output = self.review_dir / f"review-{index + offset:04d}.json"
                try:
                    result = editorial.record_review(
                        self.target_video_path,
                        assessment,
                        candidate_output,
                        previous=self.previous["path"] if self.previous is not None else None,
                        addresses=addressed if self.previous is not None else (),
                        expected_video_sha256=self.target_sha256,
                        expected_previous_sha256=(
                            self.previous["sha256"] if self.previous is not None else None
                        ),
                    )
                    output = candidate_output
                    break
                except FileExistsError:
                    continue
            if result is None or output is None:
                raise FileExistsError("could not allocate an exclusive review filename")

            latest = {
                "review": output.name,
                "reviewer": assessment["reviewer"],
                "scope": assessment["scope"],
                "decision": decision,
                "findings_count": len(findings),
                "record_prepared_at": result["record_prepared_at"],
                "current": True,
                "sha256": result["video"]["sha256"],
            }
            self.payload["reviews"]["latest_saved"] = latest
            response = {
                "review": output.name,
                "reviewer": assessment["reviewer"],
                "scope": assessment["scope"],
                "decision": decision,
                "findings_count": len(findings),
                "record_prepared_at": result["record_prepared_at"],
                "sha256": result["video"]["sha256"],
                "addressed": addressed,
            }
            if "publication_warning" in result:
                response["warning"] = "The review was saved, but its temporary file needs cleanup."
            return response


def _build_case(document, review_dir, *, strict_probe, require_run_dir, root=None):
    if not isinstance(document, dict) or set(document) != _CASE_KEYS:
        raise ValueError("review-case.json has invalid or missing top-level keys")
    if type(document["schema_version"]) is not int or document["schema_version"] != 1:
        raise ValueError("review-case.json requires schema_version 1")
    stage = document["stage"]
    if stage not in ("draft", "comparison"):
        raise ValueError("review-case.json stage must be 'draft' or 'comparison'")
    title = document["title"]
    if type(title) is not str or not title.strip() or len(title) > 200:
        raise ValueError("review-case.json title must be a non-empty string (<= 200 chars)")
    if document["media_kind"] != "silent_scene":
        raise ValueError("review-case.json media_kind must be 'silent_scene' in schema v1")

    claimed = document["claimed_addressed"]
    if not isinstance(claimed, list) or any(type(v) is not str for v in claimed):
        raise ValueError("claimed_addressed must be a list of finding IDs")
    if len(set(claimed)) != len(claimed):
        raise ValueError("claimed_addressed must contain distinct finding IDs")

    if stage == "draft":
        if document["target_role"] != "baseline":
            raise ValueError("draft stage requires target_role 'baseline'")
        if document["candidate"] is not None or document["audit"] is not None:
            raise ValueError("draft stage requires candidate and audit to be null")
        if document["previous_review"] is None and claimed:
            raise ValueError("draft stage without previous_review requires claimed_addressed []")
    else:
        if document["target_role"] != "candidate":
            raise ValueError("comparison stage requires target_role 'candidate'")
        if (
            document["candidate"] is None
            or document["audit"] is None
            or not isinstance(document["baseline"], dict)
            or document["baseline"].get("review") is None
        ):
            raise ValueError("comparison stage requires baseline.review, candidate, and audit")
        if document["previous_review"] is not None:
            raise ValueError("comparison stage requires previous_review to be null")

    baseline = _verify_version(
        document["baseline"],
        role="baseline",
        strict_probe=strict_probe,
        require_run_dir=require_run_dir,
        root=root,
    )
    if (
        baseline["review_comparison"] is not None
        and not baseline["review_comparison"]["assessment_current"]
    ):
        raise ValueError("baseline review does not match baseline video bytes")

    candidate = None
    audit_entry = None
    audit_summary = None
    if stage == "comparison":
        candidate = _verify_version(
            document["candidate"],
            role="candidate",
            strict_probe=strict_probe,
            require_run_dir=require_run_dir,
            root=root,
        )
        audit_spec = _valid_entry_spec(document["audit"], "audit")
        audit_entry, audit_data = _read_json(
            audit_spec["path"], expected=audit_spec["sha256"], root=root, label="audit"
        )
        for role_name, ver in (("baseline", baseline), ("candidate", candidate)):
            section = audit_data.get(role_name)
            if (
                not isinstance(section, dict)
                or section.get("video_sha256") != ver["video_entry"]["sha256"]
                or section.get("receipt_sha256") != ver["receipt_entry"]["sha256"]
            ):
                raise ValueError(
                    f"revision audit does not identify the {role_name} video and receipt"
                )
        targets = audit_data.get("targets")
        sections = audit_data.get("sections")
        if not isinstance(targets, list) or not isinstance(sections, list):
            raise ValueError("revision audit must contain targets and sections lists")
        protected_frames = sum(
            sec["before_frames"][1] - sec["before_frames"][0]
            for sec in sections
            if isinstance(sec, dict)
            and sec.get("id") not in targets
            and sec.get("raw_rgba_equal") is True
            and sec.get("decoded_equal") is True
            and isinstance(sec.get("before_frames"), list)
            and len(sec["before_frames"]) == 2
        )
        audit_summary = {
            "status": audit_data.get("status"),
            "targets": list(targets),
            "protected_frames": protected_frames,
        }

    previous = None
    previous_findings = []
    previous_summary = None
    candidate_segments = candidate["segments"] if candidate is not None else []
    if stage == "comparison":
        previous = baseline["review_entry"]
        previous_findings = [
            _annotate_finding_positions(
                f, baseline["segments"], candidate_segments, is_comparison=True
            )
            for f in baseline["review_comparison"]["findings"]
        ]
    elif document["previous_review"] is not None:
        prev_spec = _valid_entry_spec(document["previous_review"], "previous_review")
        prev_resolved = _resolve_regular(prev_spec["path"], root=root, label="previous_review")
        prev_entry = identity(prev_resolved, JSON_LIMIT, Budget(10), expected=prev_spec["sha256"])
        prev_comp = editorial.compare(prev_resolved, baseline["video_entry"]["path"])
        previous = {"path": prev_entry["path"], "sha256": prev_entry["sha256"]}
        previous_findings = [
            _annotate_finding_positions(f, baseline["segments"], [], is_comparison=False)
            for f in prev_comp["findings"]
        ]
        previous_summary = _review_summary(prev_comp)

    previous_finding_ids = (
        {item["id"] for item in previous_findings} if previous is not None else None
    )
    if previous_finding_ids is not None and not set(claimed) <= previous_finding_ids:
        raise ValueError("claimed_addressed must name findings in the linked previous review")

    assets = dict(baseline["assets"])
    if candidate is not None:
        assets.update(candidate["assets"])

    primary_baseline_time = (
        previous_findings[0].get("baseline_time_seconds") if previous_findings else None
    )
    primary_candidate_time = (
        previous_findings[0].get("candidate_time_seconds") if previous_findings else None
    )

    def _public_video(ver, primary_time):
        primary_still = _closest_still(ver["stills"], primary_time)
        duration = ver["receipt_data"].get("video_duration_seconds")
        if type(duration) not in (int, float) or not 0 < duration < math.inf:
            duration = ver["segments"][-1]["end"] if ver["segments"] else None
        return {
            "url": f"/media/{ver['role']}.mp4",
            "sha256": ver["video_entry"]["sha256"],
            "frame_url": primary_still["url"] if primary_still else None,
            "stills": [
                {
                    "url": s["url"],
                    "time_seconds": s["time_seconds"],
                    "frame_index": s["frame_index"],
                    "label": s["label"],
                    "source": s["source"],
                    "sha256": s["sha256"],
                }
                for s in ver["stills"]
            ],
            "sheets": [
                {"url": sh["url"], "label": sh["label"], "sha256": sh["sha256"]}
                for sh in ver["sheets"]
            ],
            "segments": ver["segments"],
            "duration_seconds": duration,
            "silence_verified": ver["silence_verified"],
        }

    target_ver = candidate if stage == "comparison" else baseline
    evidence = []
    seen_paths = set()

    def _add_evidence(entry):
        if len(evidence) >= MAX_EVIDENCE_ITEMS:
            return
        if entry["path"] in seen_paths:
            return
        seen_paths.add(entry["path"])
        evidence.append({"path": entry["path"], "sha256": entry["sha256"]})

    if audit_entry is not None:
        _add_evidence(audit_entry)
    _add_evidence(target_ver["receipt_entry"])
    for ver in (baseline, candidate):
        if ver is None:
            continue
        for fe_entry in ver["evidence_entries"]:
            _add_evidence(fe_entry)
    for finding in previous_findings:
        b_still = _closest_still(baseline["stills"], finding.get("baseline_time_seconds"))
        if b_still is not None:
            _add_evidence(b_still)
        if candidate is not None:
            c_still = _closest_still(candidate["stills"], finding.get("candidate_time_seconds"))
            if c_still is not None:
                _add_evidence(c_still)
    if not previous_findings:
        for still in target_ver["stills"][:12]:
            _add_evidence(still)

    all_silence_verified = baseline["silence_verified"] and (
        candidate["silence_verified"] if candidate is not None else True
    )
    silence_notice = (
        None
        if all_silence_verified
        else (
            "Silent-video status could not be verified from legacy minimal receipt metadata "
            "(missing probe streams)."
        )
    )
    latest_saved = _latest_saved_review(
        review_dir, target_ver["video_entry"]["path"], target_ver["video_entry"]["sha256"]
    )

    payload = {
        "schema_version": 1,
        "stage": stage,
        "target_role": document["target_role"],
        "media_kind": "silent_scene",
        "title": title.strip(),
        "token": secrets.token_urlsafe(32),
        "silence_verified": all_silence_verified,
        "silence_notice": silence_notice,
        "findings": previous_findings,
        "claimed_addressed": list(claimed),
        "videos": {
            "baseline": _public_video(baseline, primary_baseline_time),
            "candidate": (
                _public_video(candidate, primary_candidate_time) if candidate is not None else None
            ),
        },
        "audit": audit_summary,
        "reviews": {
            "baseline": _review_summary(baseline["review_comparison"]),
            "candidate": (
                _review_summary(candidate["review_comparison"]) if candidate is not None else None
            ),
            "previous": previous_summary,
            "latest_saved": latest_saved,
        },
    }
    verified_videos = [("baseline", baseline["video_entry"])]
    if candidate is not None:
        verified_videos.append(("candidate", candidate["video_entry"]))
    return ReviewCase(
        payload=payload,
        assets=assets,
        target_video_path=target_ver["video_entry"]["path"],
        target_sha256=target_ver["video_entry"]["sha256"],
        verified_videos=verified_videos,
        review_dir=review_dir,
        previous=previous,
        previous_finding_ids=previous_finding_ids,
        claimed_addressed=claimed,
        evidence=evidence,
        case_document=document,
    )


def _derive_run_title(receipt_data, video_path):
    command = receipt_data.get("command")
    source = receipt_data.get("source")
    if isinstance(command, list) and type(source) is str:
        positions = [i for i, v in enumerate(command) if v == source]
        if len(positions) == 1 and positions[0] + 1 < len(command):
            name = command[positions[0] + 1]
            if isinstance(name, str) and name.strip():
                return name.strip()
    return Path(video_path).stem or "Silent Scene Draft"


def load_from_run(
    receipt_path,
    review_dir,
    *,
    frame_evidence=None,
    previous_review=None,
    title=None,
):
    """Build and load a Stage-1 draft ReviewCase from a completed render receipt."""
    receipt_entry, receipt_data = _read_json(receipt_path, label="render receipt")
    run_root = Path(receipt_entry["path"]).parent
    raw_video = receipt_data.get("video")
    if type(raw_video) is not str or not Path(raw_video).is_absolute():
        raise ValueError("render receipt is missing an absolute video path")
    video_resolved = _resolve_regular(raw_video, root=run_root, label="video")
    video_sha = receipt_data.get("video_sha256")
    if not _valid_sha(video_sha):
        raise ValueError("render receipt is missing a valid video_sha256")

    fe_spec = None
    if frame_evidence is not None:
        fe_resolved = _resolve_regular(frame_evidence, label="frame_evidence")
        fe_spec = {"path": str(fe_resolved), "sha256": digest(fe_resolved)}

    prev_spec = None
    if previous_review is not None:
        prev_resolved = _resolve_regular(previous_review, label="previous_review")
        prev_spec = {"path": str(prev_resolved), "sha256": digest(prev_resolved)}

    case_title = (
        title.strip()
        if isinstance(title, str) and title.strip()
        else _derive_run_title(receipt_data, video_resolved)
    )
    document = {
        "schema_version": 1,
        "stage": "draft",
        "title": case_title,
        "target_role": "baseline",
        "media_kind": "silent_scene",
        "baseline": {
            "video": {"path": str(video_resolved), "sha256": video_sha},
            "receipt": {"path": receipt_entry["path"], "sha256": receipt_entry["sha256"]},
            "frame_evidence": fe_spec,
            "review": None,
        },
        "candidate": None,
        "previous_review": prev_spec,
        "audit": None,
        "claimed_addressed": [],
    }
    return _build_case(document, review_dir, strict_probe=True, require_run_dir=True)


def load_review_case(case_path, review_dir):
    """Load a canonical review-case.json file (draft or comparison)."""
    _, document = _read_json(case_path, label="review-case.json")
    return _build_case(document, review_dir, strict_probe=True, require_run_dir=True)


def _legacy_version_spec(root, role):
    folder = root / role
    _, delivery = _read_json(folder / "delivery.json", root=root, label=f"{role} delivery.json")
    _, completion = _read_json(
        folder / "completion.json", root=root, label=f"{role} completion.json"
    )
    if completion.get("exit") != 0 or completion.get("status") != "succeeded":
        raise ValueError(f"{role} render did not complete successfully")
    retained = completion["terminal"]["artifacts"]["receipt"]
    receipt_resolved = _resolve_regular(retained["path"], root=root, label=f"{role} receipt")
    video_resolved = _resolve_regular(delivery["video"], root=root, label=f"{role} video")

    fe_spec = None
    fe_manifest = folder / "review-frames" / "manifest.json"
    if fe_manifest.is_file() and not fe_manifest.is_symlink():
        fe_resolved = _resolve_regular(fe_manifest, root=root, label=f"{role} frame_evidence")
        fe_spec = {"path": str(fe_resolved), "sha256": digest(fe_resolved)}
    return {
        "video": {"path": str(video_resolved), "sha256": delivery["sha256"]},
        "receipt": {"path": str(receipt_resolved), "sha256": retained["sha256"]},
        "frame_evidence": fe_spec,
        "review": None,
    }


def _legacy_export_version_spec(spec):
    """Prefer receipt-local video path when identical so exported review-case.json is strict."""
    exported = copy.deepcopy(spec)
    try:
        receipt_entry, receipt_data = _read_json(
            spec["receipt"]["path"], expected=spec["receipt"]["sha256"], label="legacy receipt"
        )
        raw_video = receipt_data.get("video")
        if type(raw_video) is str and Path(raw_video).is_absolute():
            run_root = Path(receipt_entry["path"]).parent
            candidate_video = _resolve_regular(raw_video, root=run_root, label="legacy run video")
            if digest(candidate_video) == spec["video"]["sha256"]:
                exported["video"] = {
                    "path": str(candidate_video),
                    "sha256": spec["video"]["sha256"],
                }
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return exported


def _load_legacy_pilot_dir(root, review_dir):
    """Read-only edge adapter for the retained legacy pilot directory layout."""
    root = Path(root).resolve(strict=True)
    audit_path = _resolve_regular(
        root / "verification/candidate-layered-audit.json", root=root, label="audit"
    )
    baseline_spec = _legacy_version_spec(root, "baseline")
    candidate_spec = _legacy_version_spec(root, "candidate")

    prior_path = _resolve_regular(
        root / "review/editorial-v1.json", root=root, label="baseline review"
    )
    prior_sha = digest(prior_path)
    baseline_spec["review"] = {"path": str(prior_path), "sha256": prior_sha}

    historical_path = root / "verification/editorial-v2.json"
    historical_data = None
    if historical_path.is_file() and not historical_path.is_symlink():
        hist_resolved = _resolve_regular(historical_path, root=root, label="candidate review")
        hist_entry, historical_data = _read_json(hist_resolved, root=root, label="candidate review")
        candidate_spec["review"] = {"path": hist_entry["path"], "sha256": hist_entry["sha256"]}

    _, prior_data = _read_json(prior_path, expected=prior_sha, root=root, label="baseline review")
    prior_ids = [item["id"] for item in prior_data.get("assessment", {}).get("findings", [])]
    claimed = []
    if (
        isinstance(historical_data, dict)
        and isinstance(historical_data.get("previous"), dict)
        and isinstance(historical_data["previous"].get("addressed_findings"), list)
    ):
        hist_addressed = historical_data["previous"]["addressed_findings"]
        if all(isinstance(v, str) and v in prior_ids for v in hist_addressed):
            claimed = list(dict.fromkeys(hist_addressed))
    elif len(prior_ids) == 1:
        claimed = [prior_ids[0]]

    document = {
        "schema_version": 1,
        "stage": "comparison",
        "title": "A finished render still needs review",
        "target_role": "candidate",
        "media_kind": "silent_scene",
        "baseline": baseline_spec,
        "candidate": candidate_spec,
        "previous_review": None,
        "audit": {"path": str(audit_path), "sha256": digest(audit_path)},
        "claimed_addressed": claimed,
    }
    case = _build_case(document, review_dir, strict_probe=False, require_run_dir=False, root=root)
    case.export_document = dict(
        document,
        baseline=_legacy_export_version_spec(baseline_spec),
        candidate=_legacy_export_version_spec(candidate_spec),
    )
    return case


def load_case(case_path, review_dir):
    """Load either a canonical review-case.json file or a legacy pilot directory."""
    path = Path(case_path)
    if path.is_dir():
        if (path / "baseline" / "delivery.json").is_file():
            return _load_legacy_pilot_dir(path, review_dir)
        raise ValueError(
            "directory is not a recognized legacy pilot case (missing baseline/delivery.json); "
            "pass a review-case.json file or use --from-run <result.json>"
        )
    if path.is_file():
        return load_review_case(path, review_dir)
    raise ValueError(f"case path does not exist: {case_path}")


def write_case_file(output_path, document, *, review_dir=None, validate_strict=True):
    """Write normalized review-case.json exclusively (O_EXCL, 0600) after strict check."""
    target = Path(output_path).expanduser()
    if target.exists() or target.is_symlink():
        raise FileExistsError(f"review case output already exists: {target}")
    if validate_strict:
        try:
            _build_case(
                document,
                review_dir if review_dir is not None else target.parent,
                strict_probe=True,
                require_run_dir=True,
            )
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(
                f"cannot export review-case.json: input does not satisfy strict review-case "
                f"requirements ({exc})"
            ) from exc
    payload = (json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode(
        "utf-8"
    )
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
    except BaseException:
        try:
            target.unlink()
        except OSError:
            pass
        raise
    return target.resolve(strict=True)


def main(argv=None):
    from .review_workbench_http import make_server

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "case",
        nargs="?",
        type=Path,
        help="path to review-case.json or a retained legacy pilot directory",
    )
    parser.add_argument(
        "--from-run",
        type=Path,
        help="completed scene_production render receipt (result.json) for Stage-1 draft review",
    )
    parser.add_argument(
        "--frame-evidence",
        type=Path,
        help="optional visual_frames --from-run manifest.json (only with --from-run)",
    )
    parser.add_argument(
        "--previous-review",
        type=Path,
        help="optional prior editorial review JSON to link on save (only with --from-run)",
    )
    parser.add_argument(
        "--write-case",
        type=Path,
        help="exclusively write normalized review-case.json to this new file path",
    )
    parser.add_argument(
        "--reviews-dir", type=Path, required=True, help="save new review records here"
    )
    parser.add_argument(
        "--port", type=int, default=8765, help="loopback port (0 chooses a free port)"
    )
    args = parser.parse_args(argv)
    if bool(args.case) == bool(args.from_run):
        parser.error("provide either positional case or --from-run (mutually exclusive)")
    if not args.from_run and (args.frame_evidence is not None or args.previous_review is not None):
        parser.error("--frame-evidence and --previous-review require --from-run")
    try:
        if args.from_run:
            case = load_from_run(
                args.from_run,
                args.reviews_dir,
                frame_evidence=args.frame_evidence,
                previous_review=args.previous_review,
            )
        else:
            case = load_case(args.case, args.reviews_dir)
        args.reviews_dir.mkdir(parents=True, exist_ok=True)
        if args.write_case is not None:
            written = write_case_file(
                args.write_case, case.export_document, review_dir=args.reviews_dir
            )
            print(f"Wrote normalized review case to {written}", flush=True)
        with make_server(case, port=args.port) as server:
            print(f"Review workbench at http://127.0.0.1:{server.server_port}/", flush=True)
            print(f"New assessments go to {args.reviews_dir.resolve()}", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        return 0
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.exit(2, f"Could not open the review case: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
