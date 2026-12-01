# Local review workbench

`python -m scene_production.review_workbench` runs a local loopback HTTP workbench
for reviewing silent `Scene` videos and recording unsigned editorial v2 JSON
assessments through [`scene_production.editorial`](editorial-review.md). It runs
without Manim or a new render, reads retained artifacts in place, and writes new
assessments into a separate `--reviews-dir`.

## Entry modes

### 1. Stage-1 first-draft review (`--from-run`)

Open a completed `scene_production` render receipt directly, scrub timeline
segments, pause to add `0..N` timestamped findings, and save an editorial v2
record:

```sh
python -m scene_production.review_workbench \
  --from-run /path/to/scene-xyz/result.json \
  --reviews-dir output/review-workbench \
  [--frame-evidence /path/to/review-frames/manifest.json] \
  [--previous-review /path/to/prior-draft-review.json] \
  [--write-case output/review-workbench/review-case.json] \
  [--port 8765]
```

### 2. Machine-generated checklist (`review-case.json`)

Open a normalized `review-case.json` (either `stage: "draft"` or
`stage: "comparison"`, such as the one emitted by
`python -m examples.silent_review.run`):

```sh
python -m scene_production.review_workbench \
  /path/to/review-case.json \
  --reviews-dir output/review-workbench \
  [--port 8765]
```

### 3. Legacy retained pilot archive (read-only edge adapter)

Retained pilot archives with `baseline/delivery.json` (such as
`msr-real-video-20261112`) continue to open in place without modifying the
archive:

```sh
python -m scene_production.review_workbench /path/to/msr-real-video-20261112 \
  --reviews-dir output/review-workbench
```

## Verification and save behavior

- Open the loopback URL printed by the command (`--port 0` chooses a free port;
  press Ctrl+C to stop).
- Videos and stills are served in bounded stat-verified slices (`Range` support)
  without buffering entire video files into RAM; if a media file mutates on disk,
  requests return `409 Conflict` and saving is rejected.
- Standard `review-case.json` and `--from-run` inputs require `probe.streams`
  confirming a single video stream and zero audio streams. Legacy minimal
  receipts without `probe` remain openable via the legacy directory adapter with
  an explicit unverified notice.
- Each save writes an exclusive monotonically numbered record
  (`review-0001.json`, `review-0002.json`, ...). Multiple saves in one session
  stay linked to `baseline.review` (or `--previous-review` in draft mode) rather
  than chaining intermediate session drafts, while updating **Latest saved
  assessment** live.
- Finding timestamps are optional. For a new assessment, the workbench checks
  them against the target video's measured duration in its render receipt,
  including both zero and the endpoint. Older receipts fall back to the end of
  the retained timeline. For a legacy case without either value, the browser
  checks the duration once video metadata loads. An earlier review can still
  be opened and its timestamps corrected for the current video.
- Inspect any saved record with the editorial CLI:

```sh
python -m scene_production.editorial compare \
  --review output/review-workbench/review-0001.json \
  --candidate /path/to/video.mp4
```
