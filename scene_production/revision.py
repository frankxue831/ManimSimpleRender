"""Explicit scene IDs and guarded revisions of trusted local Manim sources.

No language understanding, rendering cache, or semantic quality judgement.
Snapshots and receipts are local unsigned records, not a security boundary.
"""

import argparse
import ast
import contextlib
import copy
from fractions import Fraction
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import tokenize

try:
    import fcntl
except ImportError:
    fcntl = None

try:
    import msvcrt
except ImportError:
    msvcrt = None

from . import digest, load_timeline, pairs, _verify_file

MARKER = re.compile(r"^\s*# scene:(start|end) ([a-z][a-z0-9_-]*)\s*$")
SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_RECORD_THREAD_LOCKS = {}
_RECORD_THREAD_LOCKS_GUARD = threading.Lock()


@contextlib.contextmanager
def _record_lock(record_path):
    """Serialize --record timeline shifts and restores across threads and processes."""
    candidate = Path(record_path).expanduser()
    if candidate.is_symlink() or not candidate.is_file():
        raise ValueError("apply record must be a regular, non-symlink file")
    rec_path = candidate.resolve(strict=True)
    lock_path = rec_path.parent / f".{rec_path.name}.lock"
    if lock_path.is_symlink():
        raise ValueError("apply record lock path must not be a symlink")
    lock_key = str(lock_path)
    with _RECORD_THREAD_LOCKS_GUARD:
        thread_lock = _RECORD_THREAD_LOCKS.get(lock_key)
        if thread_lock is None:
            thread_lock = threading.Lock()
            _RECORD_THREAD_LOCKS[lock_key] = thread_lock
    with thread_lock:
        flags = os.O_CREAT | os.O_RDWR
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(lock_path, flags, 0o600)
        locked = False
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
                locked = True
            elif msvcrt is not None:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                deadline = time.monotonic() + 30.0
                while True:
                    os.lseek(fd, 0, os.SEEK_SET)
                    try:
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        locked = True
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("timed out waiting for apply record lock")
                        time.sleep(0.01)
            yield rec_path
        finally:
            if locked:
                try:
                    if fcntl is not None:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    elif msvcrt is not None:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            os.close(fd)


def _valid_sha256(value):
    return type(value) is str and SHA256_RE.fullmatch(value) is not None


def _write_exclusive_json(path, data):
    target = Path(path).expanduser().absolute()
    if target.exists() or target.is_symlink():
        raise FileExistsError("record path already exists: " + str(target))
    payload = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode(
        "utf-8"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=".revision-record-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.link(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    try:
        os.unlink(tmp_name)
    except OSError:
        pass
    return target.resolve(strict=True)


def _replace_json(path, data, *, mode=None):
    target = Path(path).expanduser().resolve(strict=True)
    payload = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode(
        "utf-8"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=".revision-tmp-", dir=target.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        if mode is not None and os.name == "posix":
            os.chmod(tmp, mode)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


def _load_apply_record(path):
    candidate = Path(path).expanduser()
    if candidate.is_symlink() or not candidate.is_file():
        raise ValueError("apply record must be a regular, non-symlink file")
    rec_path = candidate.resolve(strict=True)
    data = read(rec_path)
    expected = {"version", "operation", "baseline", "source", "timeline", "targets"}
    if (
        not isinstance(data, dict)
        or set(data) != expected
        or type(data["version"]) is not int
        or data["version"] != 1
        or data["operation"] != "revision_apply"
    ):
        raise ValueError("invalid revision apply record schema")
    base = data["baseline"]
    if (
        not isinstance(base, dict)
        or set(base) != {"snapshot", "snapshot_sha256"}
        or type(base["snapshot"]) is not str
        or not Path(base["snapshot"]).is_absolute()
        or not _valid_sha256(base["snapshot_sha256"])
    ):
        raise ValueError("invalid baseline section in apply record")
    src = data["source"]
    if (
        not isinstance(src, dict)
        or set(src) != {"path", "before_sha256", "after_sha256"}
        or type(src["path"]) is not str
        or not Path(src["path"]).is_absolute()
        or not _valid_sha256(src["before_sha256"])
        or not _valid_sha256(src["after_sha256"])
    ):
        raise ValueError("invalid source section in apply record")
    tl = data["timeline"]
    if (
        not isinstance(tl, dict)
        or set(tl)
        != {"path", "before_sha256", "previous_expected_sha256", "expected_current_sha256"}
        or type(tl["path"]) is not str
        or not Path(tl["path"]).is_absolute()
        or not _valid_sha256(tl["before_sha256"])
        or not _valid_sha256(tl["previous_expected_sha256"])
        or not _valid_sha256(tl["expected_current_sha256"])
    ):
        raise ValueError("invalid timeline section in apply record")
    targets = data["targets"]
    if (
        not isinstance(targets, list)
        or not targets
        or any(type(item) is not str or not item for item in targets)
    ):
        raise ValueError("invalid targets in apply record")
    return data, rec_path


def read(path):
    with Path(path).open("rb") as handle:
        raw = handle.read(2 * 1024 * 1024 + 1)
    if len(raw) > 2 * 1024 * 1024:
        raise ValueError("JSON input exceeds 2 MiB")
    return json.loads(raw, object_pairs_hook=pairs)


def regions(source):
    lines = source.splitlines(keepends=True)
    found, opened = {}, None
    try:
        comments = {
            token.start[0]
            for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type == tokenize.COMMENT
            and not lines[token.start[0] - 1][: token.start[1]].strip()
        }
    except (tokenize.TokenError, IndentationError) as exc:
        raise ValueError("invalid Python source markers") from exc
    offset = 0
    for lineno, line in enumerate(lines, 1):
        match = MARKER.fullmatch(line.rstrip("\r\n")) if lineno in comments else None
        if match:
            kind, name = match.groups()
            if kind == "start":
                if opened or name in found:
                    raise ValueError("nested or duplicate scene marker")
                opened = (name, offset + len(line), lineno + 1)
            else:
                if not opened or opened[0] != name:
                    raise ValueError("unmatched scene marker")
                found[name] = (opened[1], offset, opened[2], lineno - 1)
                opened = None
        offset += len(line)
    if opened or not found:
        raise ValueError("missing scene markers")
    return found


def local(root, value):
    p = (root / value).resolve()
    if not p.is_relative_to(root) or not p.is_file():
        raise ValueError("manifest files must exist under its directory")
    return p


def _manifest_schema(m):
    def words(value):
        return isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)

    if not isinstance(m, dict) or set(m) != {
        "version",
        "source",
        "timeline",
        "scene",
        "dependencies",
        "brief",
        "segments",
    }:
        raise ValueError("invalid manifest fields")
    if any(not isinstance(m[k], str) or not m[k] for k in ("source", "timeline", "scene")):
        raise ValueError("source, timeline and Scene must be nonempty strings")
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", m["scene"]) is None:
        raise ValueError("Scene must be an ASCII class identifier")
    if not words(m["dependencies"]):
        raise ValueError("dependencies must be a list of paths")
    brief = m["brief"]
    if (
        not isinstance(brief, dict)
        or set(brief) != {"audience", "goal", "sources", "pitfalls"}
        or any(not isinstance(brief[k], str) or not brief[k].strip() for k in ("audience", "goal"))
        or any(not words(brief[k]) or not brief[k] for k in ("sources", "pitfalls"))
    ):
        raise ValueError("invalid brief fields")
    if not isinstance(m["segments"], list) or not 1 <= len(m["segments"]) <= 64:
        raise ValueError("manifest requires 1 to 64 segments")
    for segment in m["segments"]:
        if (
            not isinstance(segment, dict)
            or set(segment) != {"id", "captions", "objects", "depends_on"}
            or not isinstance(segment["id"], str)
            or re.fullmatch(r"[a-z][a-z0-9_-]*", segment["id"]) is None
            or len(segment["id"]) > 100
            or any(not words(segment[k]) for k in ("captions", "objects", "depends_on"))
        ):
            raise ValueError("invalid segment fields")


def manifest(path):
    path = Path(path).resolve()
    m = read(path)
    _manifest_schema(m)
    if m.get("version") != 1 or type(m["version"]) is not int:
        raise ValueError("manifest version must be 1")
    root = path.parent
    files = {k: local(root, m[k]) for k in ("source", "timeline")}
    deps = [local(root, v) for v in m["dependencies"]]
    if len(set([path, *files.values(), *deps])) != 3 + len(deps):
        raise ValueError("manifest file roles must be distinct")
    brief = m["brief"]
    if any(not brief.get(k) for k in ("audience", "goal", "sources", "pitfalls")):
        raise ValueError("brief requires audience, goal, sources and pitfalls")
    segs = m["segments"]
    ids = [s["id"] for s in segs]
    if not ids or len(ids) != len(set(ids)):
        raise ValueError("duplicate or empty segment IDs")
    source = files["source"].read_bytes().decode("utf-8")
    if ids != list(regions(source)):
        raise ValueError("manifest IDs disagree with source marker order")
    timeline = load_timeline(files["timeline"].read_bytes())
    if ids != [s["label"] for s in timeline["segments"]]:
        raise ValueError("manifest IDs must match ordered timeline labels")
    for s in segs:
        if not s["objects"] or any(
            d not in ids or ids.index(d) >= ids.index(s["id"]) for d in s["depends_on"]
        ):
            raise ValueError("segment requires objects and valid dependencies")
    return m, path, files, deps, timeline


def recorded(path):
    path = Path(path).resolve()
    d = read(path)
    if path.name != "result.json" or d.get("status") != "success":
        raise ValueError("expected canonical successful render receipt")
    root = path.parent
    if Path(d["run_dir"]).resolve() != root:
        raise ValueError("receipt root mismatch")
    for p, sha in (
        (root / "source.py", d["source_sha256"]),
        (root / "timeline.json", d["timeline_sha256"]),
        (Path(d["video"]), d["video_sha256"]),
    ):
        _verify_file(str(p), root, sha)
    if "frame_trace" in d:
        trace = d["frame_trace"]
        _verify_file(trace["path"], root, trace["sha256"])
        from .frame_trace import read_trace

        stream = next(v for v in d["probe"]["streams"] if v["codec_type"] == "video")
        data = read_trace(trace["path"], d["source_sha256"], stream)
        for frame in d.get("frames", []):
            if "native_frame_index" not in frame and "native_time" not in frame:
                continue
            index = frame.get("native_frame_index")
            try:
                native_time = frame["native_time"]
                valid_time = isinstance(native_time, str) and Fraction(native_time) == Fraction(
                    index, Fraction(data["frame_rate"])
                )
            except (KeyError, ValueError, TypeError, ZeroDivisionError):
                valid_time = False
            if type(index) is not int or not 0 <= index < data["frame_count"] or not valid_time:
                raise ValueError("invalid native preview frame metadata")
    return d


def rendered_scene(receipt):
    command = receipt.get("command", [])
    positions = [i for i, v in enumerate(command) if v == receipt["source"]]
    if len(positions) != 1 or positions[0] + 1 >= len(command):
        raise ValueError("render receipt has no unambiguous Scene class command")
    return command[positions[0] + 1]


def capture(manifest_path, receipt_path, store, *, require_aligned=False):
    m, path, files, deps, timeline = manifest(manifest_path)
    r = recorded(receipt_path)
    observed = None
    if "frame_trace" in r:
        observed = _raw_trace(r)
        if [v["id"] for v in observed["sections"]] != [v["id"] for v in m["segments"]]:
            raise ValueError("observed native section IDs disagree with manifest order")
    if rendered_scene(r) != m["scene"]:
        raise ValueError("rendered Scene class disagrees with manifest")
    if (
        digest(files["source"]) != r["source_sha256"]
        or digest(files["timeline"]) != r["timeline_sha256"]
    ):
        raise ValueError("current inputs disagree with recorded render")
    if require_aligned:
        if observed is None:
            raise ValueError(
                "aligned capture requires a native frame trace; render a fresh canonical "
                "baseline with --record-scene-frames"
            )
        mismatches = [
            s for s in _inspection_alignment(timeline["segments"], observed) if not s["equal"]
        ]
        if mismatches:
            detail = "; ".join(
                f"{s['id']}: declared {s['declared_frames']}, observed {s['observed_frames']}"
                for s in mismatches
            )
            raise ValueError(
                "inspection windows disagree with native sections: "
                + detail
                + ". Author a timeline matching the observed bounds, then render a fresh "
                "canonical baseline before capture; do not edit receipts or substitute "
                "a reinspection receipt."
            )
    tracked = [path, *files.values(), *deps]
    state = {str(p): digest(p) for p in tracked}
    root = Path(store).resolve()
    root.mkdir(parents=True, exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="version-", dir=root))
    copies = {}
    for i, p in enumerate(tracked):
        copy = out / ("%03d" % i + p.suffix)
        shutil.copyfile(p, copy)
        if digest(copy) != state[str(p)]:
            raise ValueError("file changed during capture")
        copies[str(p)] = {"copy": copy.name, "sha256": state[str(p)]}
    result = {
        "version": 1,
        "manifest": str(path),
        "source": str(files["source"]),
        "timeline": str(files["timeline"]),
        "files": copies,
        "receipt": str(Path(receipt_path).resolve()),
        "receipt_sha256": digest(receipt_path),
        "video_sha256": r["video_sha256"],
        "segments": timeline["segments"],
        "notice": (
            "Unsigned local snapshot; dependency identity captured now, "
            "not proof of render environment."
        ),
    }
    (out / "snapshot.json").write_text(json.dumps(result, indent=2))
    return str(out / "snapshot.json")


def baseline(path):
    path = Path(path).resolve()
    b = read(path)
    for entry in b["files"].values():
        _verify_file(str(path.parent / entry["copy"]), path.parent, entry["sha256"])
    if digest(b["receipt"]) != b["receipt_sha256"]:
        raise ValueError("baseline receipt changed")
    recorded(b["receipt"])
    return b, path


def check_static(b):
    for p, entry in b["files"].items():
        if p not in (b["source"], b["timeline"]) and digest(p) != entry["sha256"]:
            raise ValueError("manifest or dependency changed: " + p)


def _dependent_segments(segments, target):
    affected = set()
    changed = {target}
    while True:
        more = {s["id"] for s in segments if changed.intersection(s["depends_on"])}
        more -= changed
        if not more:
            break
        affected.update(more)
        changed.update(more)
    return sorted(affected)


def locate(snapshot, target, feedback, acknowledge=()):
    b, path = baseline(snapshot)
    check_static(b)
    m, mp, files, deps, tl = manifest(b["manifest"])
    if target not in {s["id"] for s in m["segments"]}:
        raise ValueError("unknown target: " + target)
    if (
        digest(files["source"]) != b["files"][b["source"]]["sha256"]
        or digest(files["timeline"]) != b["files"][b["timeline"]]["sha256"]
    ):
        raise ValueError("stale baseline: current source/timeline changed")
    source = files["source"].read_bytes().decode("utf-8")
    start, end, first, last = regions(source)[target]
    segment = next(s for s in m["segments"] if s["id"] == target)
    window = next(s for s in tl["segments"] if s["label"] == target)
    r = recorded(b["receipt"])
    actual_window = None
    if "frame_trace" in r:
        trace = _raw_trace(r)
        section = next((v for v in trace["sections"] if v["id"] == target), None)
        if section is None:
            raise ValueError("target ID missing from observed native sections")
        rate = Fraction(trace["frame_rate"])
        actual_window = {
            **section,
            "start": float(Fraction(section["start_frame"], rate)),
            "end": float(Fraction(section["end_frame"], rate)),
        }
    preview_window = actual_window or window
    previews = [
        f
        for f in r.get("frames", [])
        if (
            actual_window["start_frame"] <= f["native_frame_index"] < actual_window["end_frame"]
            if actual_window and "native_frame_index" in f
            else preview_window["start"] < f["time"] < preview_window["end"]
        )
    ]
    affected = _dependent_segments(m["segments"], target)
    if not set(acknowledge).issubset(affected):
        raise ValueError("acknowledgement includes unknown dependent")
    for frame in previews:
        _verify_file(frame["path"], Path(b["receipt"]).parent, frame["sha256"])
    return {
        "version": 1,
        "snapshot": str(path),
        "snapshot_sha256": digest(path),
        "target": target,
        "feedback": feedback,
        "scope": [target],
        "dependent_segments": affected,
        "acknowledged_dependents": sorted(set(acknowledge)),
        "dependency_policy": "unchanged; changes require a new baseline and explicit review",
        "context": {
            **segment,
            "first_line": first,
            "last_line": last,
            "code": source[start:end],
            "time": window,
            "observed_window": actual_window,
            "previews": previews,
        },
        "notice": (
            "Caller/assistant selects target and writes edits. "
            "No semantic interpretation of feedback."
        ),
    }


def _outside_targets(source, ranges, targets):
    for name in sorted(targets, key=lambda name: ranges[name][0], reverse=True):
        start, end, _, _ = ranges[name]
        source = source[:start] + "<allowed scene body>\n" + source[end:]
    return source


def apply(plan, edits, *, record_path=None):
    if (
        not isinstance(plan, dict)
        or not isinstance(plan.get("target"), str)
        or plan.get("scope") != [plan["target"]]
    ):
        raise ValueError("plan scope must contain only its located target")
    if not isinstance(edits, dict) or any(not isinstance(value, str) for value in edits.values()):
        raise ValueError("edits must map scene IDs to string replacement bodies")
    acknowledgements = plan.get("acknowledged_dependents", [])
    if not isinstance(acknowledgements, list) or any(
        not isinstance(v, str) for v in acknowledgements
    ):
        raise ValueError("dependent acknowledgements must be a list of IDs")
    if digest(plan["snapshot"]) != plan["snapshot_sha256"]:
        raise ValueError("snapshot changed")
    b, path = baseline(plan["snapshot"])
    check_static(b)
    if set(edits) != set(plan["scope"]):
        raise ValueError("edits must exactly match explicit scope")
    for p in (b["source"], b["timeline"]):
        if digest(p) != b["files"][p]["sha256"]:
            raise ValueError("stale baseline: current inputs changed")
    m = manifest(b["manifest"])[0]
    if plan["target"] not in {segment["id"] for segment in m["segments"]}:
        raise ValueError("unknown target: " + plan["target"])
    expected_dependents = _dependent_segments(m["segments"], plan["target"])
    if plan.get("dependent_segments") != expected_dependents:
        raise ValueError("plan dependent scenes disagree with the current manifest")
    if not set(acknowledgements).issubset(expected_dependents):
        raise ValueError("acknowledgement includes unknown dependent")
    if not set(expected_dependents).issubset(acknowledgements):
        raise ValueError("dependent scenes require explicit acknowledgement and regression checks")
    raw_src = Path(b["source"]).read_bytes()
    src = raw_src.decode("utf-8")
    ranges = regions(src)
    updated = src
    for name in sorted(edits, key=lambda n: ranges[n][0], reverse=True):
        replacement = edits[name]
        a, z, _, _ = ranges[name]
        updated = updated[:a] + replacement + updated[z:]
    ast.parse(updated)
    new_ranges = regions(updated)
    if list(new_ranges) != list(ranges):
        raise ValueError("edited marker order changed")
    if _outside_targets(src, ranges, edits) != _outside_targets(updated, new_ranges, edits):
        raise ValueError("replacement changed markers or source outside scope")
    if updated == src:
        raise ValueError("no change")
    updated_bytes = updated.encode("utf-8")
    before_source_sha = hashlib.sha256(raw_src).hexdigest()
    after_source_sha = hashlib.sha256(updated_bytes).hexdigest()
    before_timeline_sha = b["files"][b["timeline"]]["sha256"]
    target = Path(b["source"])
    if record_path is not None:
        rec_candidate = Path(record_path).expanduser().absolute()
        if rec_candidate.exists() or rec_candidate.is_symlink():
            raise FileExistsError("record path already exists: " + str(rec_candidate))
        tracked = {Path(p).resolve() for p in b["files"]} | {path}
        if rec_candidate.parent.resolve(strict=True) / rec_candidate.name in tracked:
            raise ValueError("record path must not collide with snapshot or tracked project files")
    fd, name = tempfile.mkstemp(prefix=".scene-revision-", dir=target.parent)
    os.close(fd)
    tmp = Path(name)
    saved_record = None
    try:
        tmp.write_bytes(updated_bytes)
        check_static(b)
        for p in (b["source"], b["timeline"]):
            if digest(p) != b["files"][p]["sha256"]:
                raise ValueError("stale baseline: inputs changed before replacement")
        if record_path is not None:
            record_data = {
                "version": 1,
                "operation": "revision_apply",
                "baseline": {
                    "snapshot": str(path),
                    "snapshot_sha256": digest(path),
                },
                "source": {
                    "path": str(target.resolve()),
                    "before_sha256": before_source_sha,
                    "after_sha256": after_source_sha,
                },
                "timeline": {
                    "path": str(Path(b["timeline"]).resolve()),
                    "before_sha256": before_timeline_sha,
                    "previous_expected_sha256": before_timeline_sha,
                    "expected_current_sha256": before_timeline_sha,
                },
                "targets": list(plan["scope"]),
            }
            # Write-ahead: persist applied.json before replacing source.py so a crash
            # between record creation and replacement stays recoverable via restore --record.
            saved_record = _write_exclusive_json(record_path, record_data)
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    result = {
        "feedback": plan["feedback"],
        "target": plan["target"],
        "snapshot": str(path),
        "before_source_sha256": before_source_sha,
        "after_source_sha256": digest(target),
        "semantic_author": "caller/assistant",
        "scope": plan["scope"],
    }
    if saved_record is not None:
        result["record"] = str(saved_record)
    return result


def check_scope(snapshot, targets):
    b, path = baseline(snapshot)
    check_static(b)
    old = (path.parent / b["files"][b["source"]]["copy"]).read_bytes().decode("utf-8")
    new = Path(b["source"]).read_bytes().decode("utf-8")
    a = regions(old)
    z = regions(new)
    if set(a) != set(z) or not targets or any(t not in a for t in targets):
        raise ValueError("invalid target/region set")

    if _outside_targets(old, a, targets) != _outside_targets(new, z, targets):
        raise ValueError("source changed outside declared target")
    manifest(b["manifest"])
    return b, path


def frame_sequence(video, start, end, fps, timeout=120):
    x, y = Fraction(str(start)) * fps, Fraction(str(end)) * fps
    if x.denominator != 1 or y.denominator != 1:
        raise ValueError("scene boundaries must align to video frames")
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(video),
        "-map",
        "0:v:0",
        "-vf",
        f"trim=start_frame={int(x)}:end_frame={int(y)},setpts=PTS-STARTPTS,format=rgb24",
        "-an",
        "-fps_mode",
        "passthrough",
        "-f",
        "framemd5",
        "-",
    ]
    output = subprocess.run(
        command, capture_output=True, text=True, timeout=timeout, check=True
    ).stdout
    time_base = None
    hashes = []
    for line in output.splitlines():
        if line.startswith("#tb 0:"):
            time_base = Fraction(line.split(":", 1)[1].strip())
        if line and not line.startswith("#"):
            if time_base is None:
                raise ValueError("missing decoded frame time base")
            fields = [v.strip() for v in line.split(",")]
            hashes.append(
                (
                    str(int(fields[2]) * time_base),
                    str(int(fields[3]) * time_base),
                    fields[4],
                    fields[5],
                )
            )

    if len(hashes) != int(y - x):
        raise ValueError("decoded frame count disagrees with scene interval")
    return hashes


def _media_pair(snapshot, candidate_receipt, targets):
    b, path = check_scope(snapshot, targets)
    old = recorded(b["receipt"])
    new = recorded(candidate_receipt)
    if (
        digest(b["source"]) != new["source_sha256"]
        or digest(b["timeline"]) != new["timeline_sha256"]
    ):
        raise ValueError("candidate is not current source/timeline")
    if rendered_scene(new) != read(b["manifest"])["scene"]:
        raise ValueError("candidate Scene class disagrees with manifest")
    now = load_timeline(Path(b["timeline"]).read_bytes())["segments"]
    if [s["label"] for s in now] != [s["label"] for s in b["segments"]]:
        raise ValueError("scene ID order changed")

    def fps(r):
        stream = next(s for s in r["probe"]["streams"] if s["codec_type"] == "video")
        average = Fraction(stream["avg_frame_rate"])
        nominal = Fraction(stream.get("r_frame_rate", stream["avg_frame_rate"]))
        if nominal <= 0 or abs(average - nominal) / nominal > Fraction(1, 1000):
            raise ValueError("unsupported frame grid: uncertain nominal/average rate")
        return nominal

    if any(s["codec_type"] == "audio" for r in (old, new) for s in r["probe"]["streams"]):
        raise ValueError("revision media comparison supports silent video only")
    if fps(old) != fps(new):
        raise ValueError("video frame rate changed")

    def geometry(r):
        stream = next(s for s in r["probe"]["streams"] if s["codec_type"] == "video")
        dims = (stream["width"], stream["height"])
        if any(type(v) is not int or v <= 0 for v in dims):
            raise ValueError("invalid video geometry")
        return (*dims, stream.get("sample_aspect_ratio", "1:1"))

    if geometry(old) != geometry(new):
        raise ValueError("video geometry changed")
    return b, path, old, new, now, fps(old)


def verify(snapshot, candidate_receipt, targets):
    b, path, old, new, now, rate = _media_pair(snapshot, candidate_receipt, targets)
    evidence = []
    for a, z in zip(b["segments"], now):
        if a["label"] in targets:
            continue
        if Fraction(str(a["end"])) - Fraction(str(a["start"])) != Fraction(
            str(z["end"])
        ) - Fraction(str(z["start"])):
            raise ValueError("non-target duration changed")
        before = frame_sequence(old["video"], a["start"], a["end"], rate)
        after = frame_sequence(new["video"], z["start"], z["end"], rate)
        if before != after:
            raise ValueError("non-target media changed: " + a["label"])
        evidence.append(
            {
                "id": a["label"],
                "before_interval": [a["start"], a["end"]],
                "after_interval": [z["start"], z["end"]],
                "frames": len(before),
                "decoded_sequence_sha256": hashlib.sha256(
                    json.dumps(before, separators=(",", ":")).encode()
                ).hexdigest(),
            }
        )
    final = _media_pair(snapshot, candidate_receipt, targets)
    if final != (b, path, old, new, now, rate):
        raise ValueError("comparison inputs changed during decoding")
    return {
        "scope": targets,
        "baseline": str(path),
        "baseline_video_sha256": old["video_sha256"],
        "candidate_video_sha256": new["video_sha256"],
        "non_target_media_equal": True,
        "non_target_source_equal": True,
        "dependencies_equal": True,
        "scenes": evidence,
        "notice": (
            "All decoded non-target RGB frames equal at mapped scene intervals. "
            "No semantic quality or user-understanding judgement."
        ),
    }


def _raw_trace(receipt):
    if "frame_trace" not in receipt:
        raise ValueError("layered audit requires raw traces in both original renders")
    from .frame_trace import read_trace

    entry = receipt["frame_trace"]
    root = Path(receipt["run_dir"]).resolve()
    _verify_file(entry["path"], root, entry["sha256"])
    stream = next(s for s in receipt["probe"]["streams"] if s["codec_type"] == "video")
    return read_trace(entry["path"], receipt["source_sha256"], stream)


def _inspection_alignment(segments, trace):
    rate = Fraction(trace["frame_rate"])
    result = []
    for declared, actual in zip(segments, trace["sections"]):
        from .frame_clock import frame_coordinate

        coordinates = [frame_coordinate(declared[k], rate) for k in ("start", "end")]
        bounds, rounded, errors, limits = map(list, zip(*coordinates))
        observed = [actual["start_frame"], actual["end_frame"]]
        representable = all(error <= limit for error, limit in zip(errors, limits))
        result.append(
            {
                "id": actual["id"],
                "declared_frames": [str(v) for v in bounds],
                "observed_frames": observed,
                "nearest_declared_frames": rounded,
                "representation_error_frames": [str(v) for v in errors],
                "representation_limit_frames": [str(v) for v in limits],
                "equal": representable and rounded == observed,
            }
        )
    return result


def audit(snapshot, candidate_receipt, targets, *, localize_frames=False):
    """Keep exact source/raw/timing/decoded layers separate, never infer meaning."""
    b, path, old, new, now, rate = _media_pair(snapshot, candidate_receipt, targets)
    before = _raw_trace(old)
    after = _raw_trace(new)
    ids = [s["label"] for s in b["segments"]]
    if any([s["id"] for s in t["sections"]] != ids for t in (before, after)):
        raise ValueError("observed native section IDs disagree with manifest order")
    if before["geometry"] != after["geometry"] or Fraction(before["frame_rate"]) != Fraction(
        after["frame_rate"]
    ):
        raise ValueError("raw trace geometry or frame rate changed")
    from .frame_localization import Localization

    localization = Localization() if localize_frames else None
    sections = []
    for a, z in zip(before["sections"], after["sections"]):
        if a["id"] in targets:
            continue
        old_frames = before["frames"][a["start_frame"] : a["end_frame"]]
        new_frames = after["frames"][z["start_frame"] : z["end_frame"]]
        timing_equal = len(old_frames) == len(new_frames)
        raw_equal = old_frames == new_frames
        decoded_old = frame_sequence(
            old["video"], Fraction(a["start_frame"], rate), Fraction(a["end_frame"], rate), rate
        )
        decoded_new = frame_sequence(
            new["video"], Fraction(z["start_frame"], rate), Fraction(z["end_frame"], rate), rate
        )
        if localization is not None:
            localization.add(a, z, old_frames, new_frames, decoded_old, decoded_new)
        decoded_equal = decoded_old == decoded_new
        if not timing_equal:
            classification = "timing_changed"
        elif not raw_equal:
            classification = "render_output_changed"
        elif not decoded_equal:
            classification = "encoded_output_changed"
        else:
            classification = "unchanged"
        sections.append(
            {
                "id": a["id"],
                "before_frames": [a["start_frame"], a["end_frame"]],
                "after_frames": [z["start_frame"], z["end_frame"]],
                "frame_count_equal": timing_equal,
                "raw_rgba_equal": raw_equal,
                "decoded_equal": decoded_equal,
                "classification": classification,
            }
        )
    alignment = {
        "before": _inspection_alignment(b["segments"], before),
        "after": _inspection_alignment(now, after),
    }
    aligned = all(s["equal"] for group in alignment.values() for s in group)
    unchanged = all(s["classification"] == "unchanged" for s in sections)
    # Recheck files after potentially long decoding; a concurrent edit is not evidence.
    final = _media_pair(snapshot, candidate_receipt, targets)
    if final != (b, path, old, new, now, rate):
        raise ValueError("comparison inputs changed during decoding")
    result = {
        "status": "unchanged_non_target" if unchanged and aligned else "needs_review",
        "baseline": {
            "snapshot": str(path),
            "snapshot_sha256": digest(path),
            "receipt": str(Path(b["receipt"]).resolve()),
            "receipt_sha256": digest(b["receipt"]),
            "video_sha256": old["video_sha256"],
            "frame_trace_sha256": old["frame_trace"]["sha256"],
        },
        "candidate": {
            "receipt": str(Path(candidate_receipt).resolve()),
            "receipt_sha256": digest(candidate_receipt),
            "video_sha256": new["video_sha256"],
            "frame_trace_sha256": new["frame_trace"]["sha256"],
        },
        "non_target_source_unchanged": True,
        "dependencies_unchanged": True,
        "non_target_raw_equal": all(s["raw_rgba_equal"] for s in sections),
        "non_target_decoded_equal": all(s["decoded_equal"] for s in sections),
        "non_target_frame_counts_equal": all(s["frame_count_equal"] for s in sections),
        "inspection_windows_agree": aligned,
        "inspection_alignment": alignment,
        "sections": sections,
        "targets": targets,
        "human_review_required": True,
        "notice": (
            "Exact machine layers only. A pass does not judge target meaning, "
            "layout, or user understanding."
        ),
    }

    if localization is not None:
        result["frame_localization"] = localization.finish(
            frame_rate=f"{rate.numerator}/{rate.denominator}",
            inspection_alignment=aligned,
        )
    return result


def _format_frame_time(frame_index, fps):
    if frame_index % fps == 0:
        return frame_index // fps
    return float(Fraction(frame_index, fps))


def _format_fraction_time(value):
    if value.denominator == 1:
        return int(value)
    return float(value)


def timeline_shift(timeline_path, target, delta_frames, fps, *, record_path=None):
    """Deterministically shift one target segment end and all downstream segments."""
    if type(fps) is not int or not 1 <= fps <= 240:
        raise ValueError("fps must be an integer from 1 to 240")
    if type(delta_frames) is not int or delta_frames == 0:
        raise ValueError("delta_frames must be a nonzero integer")

    lock_ctx = _record_lock(record_path) if record_path is not None else contextlib.nullcontext()
    with lock_ctx:
        tl_path = Path(timeline_path).expanduser().resolve(strict=True)
        rec = None
        rec_path = None
        src_path = None
        if record_path is not None:
            rec, rec_path = _load_apply_record(record_path)
            if Path(rec["timeline"]["path"]).resolve() != tl_path:
                raise ValueError("timeline path disagrees with apply record")
            snap_path = Path(rec["baseline"]["snapshot"]).resolve(strict=True)
            if digest(snap_path) != rec["baseline"]["snapshot_sha256"]:
                raise ValueError("apply record baseline snapshot changed")
            src_path = Path(rec["source"]["path"]).resolve(strict=True)
            if digest(src_path) != rec["source"]["after_sha256"]:
                raise ValueError(
                    "apply record is stale or inactive: current source differs from "
                    "record after_sha256"
                )
        raw = tl_path.read_bytes()
        before_sha = hashlib.sha256(raw).hexdigest()
        tl = load_timeline(raw)
        segments = tl["segments"]
        labels = [seg["label"] for seg in segments]
        if target not in labels:
            raise ValueError("unknown target segment: " + str(target))
        if rec is not None:
            if target not in rec["targets"]:
                raise ValueError("timeline shift target is not in apply record targets")
            if before_sha != rec["timeline"]["expected_current_sha256"]:
                raise ValueError(
                    "current timeline differs from apply record expected_current_sha256"
                )
        target_idx = labels.index(target)

        from .frame_clock import frame_coordinate

        bounds = []
        previous_frame = 0
        for seg in segments:
            _, start_frame, start_err, start_lim = frame_coordinate(seg["start"], fps)
            _, end_frame, end_err, end_lim = frame_coordinate(seg["end"], fps)
            if start_err > start_lim or end_err > end_lim:
                raise ValueError(
                    f"segment {seg['label']} boundaries do not align to {fps} fps frame grid"
                )
            if start_frame != previous_frame or end_frame <= start_frame:
                raise ValueError(f"segment {seg['label']} frame bounds are non-contiguous or empty")
            bounds.append((start_frame, end_frame))
            previous_frame = end_frame

        delta = Fraction(delta_frames, fps)
        new_segments = []
        for idx, (seg, (start_frame, end_frame)) in enumerate(zip(segments, bounds)):
            updated_seg = {"label": seg["label"]}
            if idx < target_idx:
                updated_seg["start"] = seg["start"]
                updated_seg["end"] = seg["end"]
                if "samples" in seg:
                    updated_seg["samples"] = list(seg["samples"])
            elif idx == target_idx:
                new_end_frame = end_frame + delta_frames
                if new_end_frame <= start_frame:
                    raise ValueError("shifted target segment duration must stay positive")
                # Preserve the shared boundary with the preceding segment verbatim.
                new_start = seg["start"]
                new_end = _format_frame_time(new_end_frame, fps)
                updated_seg["start"] = new_start
                updated_seg["end"] = new_end
                if "samples" in seg:
                    samples = list(seg["samples"])
                    if any(not new_start < sample < new_end for sample in samples):
                        raise ValueError("target segment sample falls outside shifted boundaries")
                    updated_seg["samples"] = samples
            else:
                new_start_frame = start_frame + delta_frames
                new_end_frame = end_frame + delta_frames
                new_start = _format_frame_time(new_start_frame, fps)
                new_end = _format_frame_time(new_end_frame, fps)
                updated_seg["start"] = new_start
                updated_seg["end"] = new_end
                if "samples" in seg:
                    shifted_samples = [
                        _format_fraction_time(Fraction(str(sample)) + delta)
                        for sample in seg["samples"]
                    ]
                    if shifted_samples != sorted(set(shifted_samples)) or any(
                        not new_start < sample < new_end for sample in shifted_samples
                    ):
                        raise ValueError(
                            f"shifted samples in {seg['label']} do not remain strictly inside "
                            "segment"
                        )
                    updated_seg["samples"] = shifted_samples
            new_segments.append(updated_seg)

        final_end_frame = bounds[-1][1] + delta_frames
        if final_end_frame > 600 * fps:
            raise ValueError("shifted timeline exceeds 600s limit")
        updated_tl = {"version": 1, "segments": new_segments}
        updated_bytes = (
            json.dumps(updated_tl, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        ).encode("utf-8")
        load_timeline(updated_bytes)
        after_sha = hashlib.sha256(updated_bytes).hexdigest()

        exact_decimal = all(
            (Fraction(str(seg[key])) * fps).denominator == 1
            for seg in new_segments
            for key in ("start", "end")
        )
        saved_record = None
        pre_shift_rec = None
        if rec is not None:
            pre_shift_rec = copy.deepcopy(rec)
            # Write-ahead: update applied.json before replacing timeline.json so a crash
            # between the two writes remains recoverable via restore --record.
            rec["timeline"]["previous_expected_sha256"] = before_sha
            rec["timeline"]["expected_current_sha256"] = after_sha
            saved_record = _replace_json(rec_path, rec, mode=0o600)

        fd, tmp_name = tempfile.mkstemp(prefix=".scene-timeline-", dir=tl_path.parent)
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(updated_bytes)
            if digest(tl_path) != before_sha:
                if pre_shift_rec is not None:
                    _replace_json(rec_path, pre_shift_rec, mode=0o600)
                raise ValueError("timeline changed before replacement")
            if src_path is not None and digest(src_path) != rec["source"]["after_sha256"]:
                if pre_shift_rec is not None:
                    _replace_json(rec_path, pre_shift_rec, mode=0o600)
                raise ValueError("source changed before timeline replacement")
            tmp.replace(tl_path)
        finally:
            tmp.unlink(missing_ok=True)

        result = {
            "timeline": str(tl_path),
            "target": target,
            "delta_frames": delta_frames,
            "fps": fps,
            "delta_seconds": str(delta),
            "before_timeline_sha256": before_sha,
            "after_timeline_sha256": digest(tl_path),
            "exact_decimal_boundaries": exact_decimal,
            "segments": new_segments,
            "notice": (
                "All shifted segment boundaries are exact decimals on the frame grid."
                if exact_decimal
                else (
                    "Non-terminating decimal boundaries align within the 8-ULP tolerance of "
                    "traced revision.audit; untraced revision.verify requires exact decimal "
                    "frame boundaries."
                )
            ),
        }
        if saved_record is not None:
            result["record"] = str(saved_record)
        return result


def restore(snapshot, current_receipt=None, *, record_path=None):
    if (current_receipt is None) == (record_path is None):
        raise ValueError("restore requires exactly one of current_receipt or record_path")
    lock_ctx = _record_lock(record_path) if record_path is not None else contextlib.nullcontext()
    with lock_ctx:
        b, path = baseline(snapshot)
        check_static(b)
        if record_path is not None:
            rec, rec_path = _load_apply_record(record_path)
            if Path(rec["baseline"]["snapshot"]).resolve(strict=True) != path or rec["baseline"][
                "snapshot_sha256"
            ] != digest(path):
                raise ValueError("apply record does not match baseline snapshot")
            if (
                Path(rec["source"]["path"]).resolve() != Path(b["source"]).resolve()
                or Path(rec["timeline"]["path"]).resolve() != Path(b["timeline"]).resolve()
                or rec["source"]["before_sha256"] != b["files"][b["source"]]["sha256"]
                or rec["timeline"]["before_sha256"] != b["files"][b["timeline"]]["sha256"]
            ):
                raise ValueError("apply record paths or baseline hashes disagree with snapshot")
            allowed_source = {rec["source"]["before_sha256"], rec["source"]["after_sha256"]}
            allowed_timeline = {
                rec["timeline"]["before_sha256"],
                rec["timeline"]["previous_expected_sha256"],
                rec["timeline"]["expected_current_sha256"],
            }
            if (
                digest(b["source"]) not in allowed_source
                or digest(b["timeline"]) not in allowed_timeline
            ):
                raise ValueError(
                    "conflict: current source or timeline differs from apply record; "
                    "refusing to overwrite manual edits"
                )
        else:
            r = recorded(current_receipt)
            for key, sha in [("source", "source_sha256"), ("timeline", "timeline_sha256")]:
                if digest(b[key]) != r[sha]:
                    raise ValueError("current files differ from guarded candidate")
        for key in ("source", "timeline"):
            shutil.copyfile(path.parent / b["files"][b[key]]["copy"], b[key])
        for key in ("source", "timeline"):
            if digest(b[key]) != b["files"][b[key]]["sha256"]:
                raise ValueError(
                    "restore verification failed for " + key + "; files may be partially restored"
                )
        result = {
            "restored_from": str(path),
            "source_sha256": digest(b["source"]),
            "timeline_sha256": digest(b["timeline"]),
        }
        if record_path is not None:
            result["retained_apply_record"] = str(rec_path)
        else:
            result["retained_candidate_receipt"] = str(current_receipt)
        return result


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="action", required=True)
    c = sub.add_parser("capture")
    c.add_argument("--manifest", required=True)
    c.add_argument("--run", required=True)
    c.add_argument("--store", required=True)
    c.add_argument(
        "--require-aligned",
        action="store_true",
        help="Require traced native sections to match inspection windows before capture",
    )
    locator = sub.add_parser("locate")
    locator.add_argument("--baseline", required=True)
    locator.add_argument("--target", required=True)
    locator.add_argument("--feedback", required=True)
    locator.add_argument("--acknowledge", action="append", default=[])
    a = sub.add_parser("apply")
    a.add_argument("--plan", required=True)
    a.add_argument("--edits", required=True)
    a.add_argument("--record", help="Write-ahead apply record JSON path (must not exist)")
    ts = sub.add_parser("timeline-shift")
    ts.add_argument("--timeline", required=True)
    ts.add_argument("--target", required=True)
    ts.add_argument("--delta-frames", required=True, type=int)
    ts.add_argument("--fps", required=True, type=int)
    ts.add_argument("--record", help="Optional apply record JSON to update write-ahead")
    v = sub.add_parser("verify")
    v.add_argument("--baseline", required=True)
    v.add_argument("--run", required=True)
    v.add_argument("--target", required=True)
    audit_parser = sub.add_parser("audit")
    audit_parser.add_argument("--baseline", required=True)
    audit_parser.add_argument("--run", required=True)
    audit_parser.add_argument("--target", required=True)
    audit_parser.add_argument("--localize-frames", action="store_true")
    r = sub.add_parser("restore")
    r.add_argument("--baseline", required=True)
    restore_guard = r.add_mutually_exclusive_group(required=True)
    restore_guard.add_argument("--run")
    restore_guard.add_argument("--record")
    args = p.parse_args(argv)
    try:
        if args.action == "capture":
            result = {
                "snapshot": capture(
                    args.manifest, args.run, args.store, require_aligned=args.require_aligned
                )
            }
        elif args.action == "locate":
            result = locate(args.baseline, args.target, args.feedback, args.acknowledge)
        elif args.action == "apply":
            result = apply(read(args.plan), read(args.edits), record_path=args.record)
        elif args.action == "timeline-shift":
            result = timeline_shift(
                args.timeline,
                args.target,
                args.delta_frames,
                args.fps,
                record_path=args.record,
            )
        elif args.action == "verify":
            result = verify(args.baseline, args.run, [args.target])
        elif args.action == "audit":
            result = audit(
                args.baseline, args.run, [args.target], localize_frames=args.localize_frames
            )
        else:
            result = restore(args.baseline, args.run, record_path=args.record)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 2 if args.action == "audit" and result["status"] != "unchanged_non_target" else 0
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as e:
        p.exit(1, str(e) + "\n")


if __name__ == "__main__":
    raise SystemExit(main())
