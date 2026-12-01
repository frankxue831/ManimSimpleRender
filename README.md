# ManimSimpleRender

ManimSimpleRender provides a desktop batch renderer and command-line tools for
source-citing explainers, silent concept drafts and checked ordinary Scene productions.

| Start with your goal | Entry point |
| --- | --- |
| Call rendering and inspection from an agent | [Agent quick start](docs/agent-quickstart.md) |
| Pick and batch-render existing scenes in a window | [Desktop GUI](#also-in-this-repo-desktop-gui) |
| Explain source code with citations and narration | [Explainer quick start](#quick-start) |
| Find revision, project transfer or supporting tools | [Documentation index](docs/README.md) |

**Explainer Engine**: turns a short storyboard YAML that cites real source lines into a narrated,
animated Manim video, and refuses to render if a citation no longer matches the code.

Before anything is rendered, a citation gate checks that the cited source lines still contain the
evidence the storyboard declares for them (as whole words, with some on the first and the last
cited line), and stops the render if any do not. The on-screen “source tokens matched” badge
describes that check. The displayed teaching snippet and narration still need editorial review.

![Animated plot: a green token budget starts at a floor of 5, rises with lines cited, and levels off at 24, above a simplified two-line version of the code that computes it](assets/evidence-budget.gif)

*A clip from `examples/evidence-budget.story.yaml`, rendered by the Explainer Engine.*

## Examples

Full videos and write-up: <https://www.frankxue.dev/projects/explainer-engine/>.

- **Evidence budget** ([video](https://www.frankxue.dev/projects/explainer-engine/#budget-video)):
  storyboard [`examples/evidence-budget.story.yaml`](examples/evidence-budget.story.yaml), which
  cites this repo's own `explainer/plan/evidence.py`.
- **Citation gate** ([video](https://www.frankxue.dev/projects/explainer-engine/#gate-video)):
  storyboard [`examples/citation-gate.story.yaml`](examples/citation-gate.story.yaml), which
  explains the gate itself by citing `explainer/cite/verifier.py`.
- **Harness-Field** ([video](https://www.frankxue.dev/projects/explainer-engine/#harness-video)):
  its storyboard is not public and is not in this repository.

## Quick start

Check a storyboard's citations (light install: PyYAML only, no manim, no system libraries):

```bash
git clone https://github.com/frankxue831/ManimSimpleRender.git
cd ManimSimpleRender
python3.12 -m venv .venv && source .venv/bin/activate   # Python 3.12 or 3.13
pip install -e ".[verify]"
explainer verify examples/evidence-budget.story.yaml
```

`verify` groups the displayed content and narration by beat and lists the exact evidence tokens
matched at each source location for editorial review. It then checks that the code generator
accepts the storyboard. This check runs offline.

To render video, first install Manim's system prerequisites (cairo/pango headers, ffmpeg, and
LaTeX), which `pip` does not install. Without the cairo headers, `pip install` fails while
building `pycairo`.

```bash
# Debian/Ubuntu
sudo apt-get install -y build-essential pkg-config python3-dev libcairo2-dev libpango1.0-dev ffmpeg texlive texlive-latex-extra
# macOS (Homebrew)
brew install pkg-config cairo pango ffmpeg
brew install --cask mactex-no-gui
```

Then, in the same venv:

```bash
pip install -e ".[explainer]"
explainer render examples/evidence-budget.story.yaml -o out.mp4
```

See the [Manim installation guide](https://docs.manim.community/en/stable/installation.html) for
other platforms. `render` also needs **network access for narration.** The only supported voice
is `gtts` (manim-voiceover's Google Text-to-Speech service, a live Google endpoint). No API key or
credential is needed, and there is no offline TTS fallback: synthesis is retried with backoff,
then the render fails. Audio is cached by narration text, one folder per language, under
`~/.cache/explainer/voiceovers` (override with `EXPLAINER_TTS_CACHE`), so a re-render of
unchanged narration reuses the cache.

## Explainer and concept-render tools

These are separate command-line tools in the same repo. Any step that renders video needs the
Manim system prerequisites listed in the [Quick start](#quick-start).

### Explainer (`explainer/`)

The `explainer` command (equivalent: `python -m explainer.cli`) has `verify` and `render` (see
[Quick start](#quick-start); `render` takes presets such as `--quality qh`, heights such as
`--quality 1080p`, and explicit rates such as `--quality 1080p30`) and `plan`, which
drafts a storyboard from real code with an LLM. It shares the Qt-free render core with the GUI;
see `docs/adr/0001-render-core-boundary.md` for that boundary.

```bash
explainer plan --repo . --focus PATH[:START-END] --topic "what to explain" -o ../explainer-output/draft.story.yaml \
  [--provider grok|anthropic] [--beats 4] [--revisions 1] [--dry-run]
```

Keep drafts and videos outside the cited Git checkout, or in a Git-ignored output directory.
A new untracked draft in a clean, pinned checkout otherwise makes the next verification or
render fail the dirty-tree check. `allow_dirty` accepts a YAML boolean. When it is true,
the badge identifies evidence checked in the working tree.

By default the renderer uses `theme.resolution`, including an explicit FPS suffix.
A CLI quality override replaces that setting. A preset or a height without an FPS suffix
uses Manim's preset rate. An explicit FPS must be an integer from 1 through 240.
`meta.target_runtime_s` is an optional nonnegative integer hint. Narration controls playback duration.

`--focus` is repeatable. `--dry-run` prints the prompt and exits without calling a model.
Run `explainer plan --help` for the remaining options (`--model`, `--effort`, `--max-tokens`,
`--max-repairs`, `--allow-dirty`).

Planner providers and environment variables:

- `--provider grok` (the default) runs the `grok` CLI as a subprocess. It must be on `PATH`,
  or set `EXPLAINER_GROK_BIN` to the binary's path.
- `--provider anthropic` needs `pip install -e ".[planner]"` and an Anthropic API key, read by
  the SDK from `ANTHROPIC_API_KEY` (or an `ant` profile).
- `EXPLAINER_TTS_CACHE` (optional) sets the narration cache directory used by `render`.

### Concept render (`concept_render/`)

Renders a silent concept draft from a JSON input (max 64 KiB) and prints a JSON receipt.
Run it from a source checkout; it needs no API key. See `docs/concept-render.md` for the
input format.

```bash
python -m concept_render --input examples/concepts/team_growth.json --output-dir output/concepts --timeout 60
python -m concept_render.revision --original original.json --candidate candidate.json
```

`--timeout` is in seconds, defaults to 60, and must be greater than 0 and at most 120.

## Also in this repo: desktop GUI

A PyQt5 desktop GUI for discovering and batch-rendering [Manim](https://www.manim.community/)
scenes. Point it at a folder of Manim scripts, pick the scenes you want, choose a resolution
and engine, and it renders them via the `manim` CLI in a background thread with live logs and
per-scene results.

### Features

- **Automatic scene discovery** — AST-based, import-free scanning of a folder's `*.py` files;
  no need to list scene classes by hand (see `app/scenes/discovery.py`).
- **Batch rendering** off the UI thread, with a progress bar, streaming log, cancellation, and
  per-scene pass/fail decoration.
- **Resolution + engine selection** (`-ql`/`-qm`/`-qh`/`-qk`; cairo or OpenGL).
- Remembers your last folders, resolution, and engine (via `QSettings`).
- Rerun failed scenes or resume cancelled work; copy selected Manim commands.
- Select a finished scene and use **Open Result** to open its movie or still image.
  The row reports when the standard Manim output could not be identified.
  **Open** beside the output folder opens the current batch directory.
  Export the full persisted batch log. During rendering,
  exports are marked incomplete snapshots; persistence failures are reported.
- Dark theme.

### Requirements

- **Python 3.12 or 3.13** (both install numpy 2.x)
- **Manim 0.22.1** and its **system prerequisites**, which `pip` does *not* install:
  **ffmpeg**, a **LaTeX** distribution, and **cairo/pango** (see the apt/brew lines in the
  [Quick start](#quick-start)).

> Tip: click **Check Environment** in the app to verify that manim, ffmpeg, and LaTeX are
> detected in the interpreter that will run the render, before you start a batch.

### Installation

```bash
# Create and activate a virtual environment
python -m venv .venv
source .venv/bin/activate           # Windows: .venv\Scripts\activate

# Install the GUI + manim (same as: pip install -e ".[gui]")
pip install -r requirements.txt
```

Alternatively, install the package itself to get the `manim-simple-render` launch command:

```bash
pip install ".[gui]"
```

### Usage

```bash
python main.py            # from a source checkout
# or, if installed as a package:
manim-simple-render
```

Then in the window:

1. Choose an **input folder** containing your Manim `.py` scripts (scenes are discovered
   automatically) and an **output folder** (created if it doesn't exist).
2. Select one or more **scenes**, a **resolution**, and a **render engine**.
3. Click **Start Render**. Progress, logs, and per-scene results appear live; **Cancel** stops
   an in-flight batch.

An empty output folder holds the first batch directly. Rendering into an occupied
folder creates a fresh `render-…` subfolder for each batch, so rerendering a scene
keeps its earlier output. Each batch uses Manim's usual layout inside its directory.
Each **Copy Command** action targets its own `copy-…` subfolder under the output
folder. Manim creates it when the copied command runs.
Reusing the same copied shell command invokes Manim directly with that same destination.

> Note: rendering executes the selected Python files via Manim. Only point the app at scripts
> you trust.

> Engine tip: prefer the **Default** (cairo) engine. The **OpenGL** engine uses a different
> object model and is not reliable for every scene/platform (e.g. some scenes that render fine
> under cairo raise errors under OpenGL on macOS). If a render fails only under OpenGL, switch
> back to Default — a failed render is shown red per-scene with the error in the log.

### Standalone app (advanced)

You can package the **GUI** as a clickable desktop app with
[PyInstaller](https://pyinstaller.org/) so end users don't need a Python environment.
By design this bundles the GUI only — the render toolchain (**manim, ffmpeg, LaTeX**)
stays **external** and must be installed and on `PATH` (use **Check Environment** in the
app to confirm). The app detects the frozen build and invokes the external `manim`
instead of `python -m manim` automatically.

```bash
pip install pyinstaller
pyinstaller --noconfirm --windowed --name ManimSimpleRender \
  --add-data "app/config/config.v2.json:app/config" \
  --add-data "app/ui/theme.qss:app/ui" \
  main.py
# On Windows, use ';' instead of ':' in --add-data.
```

The bundle appears under `dist/`. This is a per-OS maintainer/release step (build and
test on each target platform); the packaged data files (`config.v2.json`, `theme.qss`)
resolve inside the bundle automatically. It is intentionally not produced by CI.

## Development

For log locations, failure diagnosis and separating preparation, render, checking
and handoff time, see [Logging and diagnostics](docs/logging-and-diagnostics.md).

```bash
pip install -r requirements-dev.txt          # adds black + flake8
QT_QPA_PLATFORM=offscreen python -m unittest discover -s tests   # run the test suite headless
black --check app explainer scene_production tests main.py examples/scenes/netty_eventloop.py examples/scenes/tcp_stream.py examples/scenes/scene_font.py examples/scenes/revision_flow.py examples/revisions/run_flow.py examples/silent_review
flake8 app explainer scene_production tests main.py examples/scenes/netty_eventloop.py examples/scenes/tcp_stream.py examples/scenes/scene_font.py examples/scenes/revision_flow.py examples/revisions/run_flow.py examples/silent_review
```

[CI](.github/workflows/ci.yml) runs these checks on pushes to master and pull requests. The architecture is
layered — UI → controller → services (config, scenes, environment, render, validation); services
are Qt-free and unit-tested headless. See `AGENTS.md` for the architecture overview.

## Ordinary Manim scenes

For hand-authored scenes, `python -m scene_production` (installed command:
`scene-production`) renders and checks a video without a storyboard compiler.
See [usage and limits](docs/scene-production.md). This is a production/checking
utility, not an automatic scene author.

[Netty and TCP dynamic examples](docs/dynamic-examples.md) show hand-authored
causal animations, with portable font selection and inspection timelines.

For explicit, bounded edits to hand-authored scenes, see
[scene revision helpers](docs/scene-revision.md): stable IDs, guarded edits,
non-target decoded-frame regression checks, and retained rollback versions.
The traced path's local render evidence was collected only on macOS; see the documented platform limits.
Feedback interpretation and scene authoring remain the caller's responsibility.

Optional, Qt-free helpers for completed production runs:

- [Explicit caption events and SRT sidecars](docs/scene-captions.md)
- [Existing WAV inputs and separate audio previews](docs/scene-audio.md)
- [Agent quick start](docs/agent-quickstart.md) and [JSONL protocol reference](docs/scene-agent.md)
- [Caption-linked frame samples](docs/scene-frame-samples.md)

For local multi-agent coordination around these interfaces, see
[task dependencies and durable handoff](docs/agent-handoff.md). This opt-in
layer records authorization sources, fenced attempts and a pull inbox; it does
not send Grok Bot notifications or grant permission to execute or publish.

These helpers create new, hash-bound artifacts. They do not modify retained
production runs, write captions back into a storyboard, synthesize speech, or
turn machine checks into visual/semantic approval. See the
[documentation index](docs/README.md) for current capabilities and the
[archived migration record](docs/archive/migrations/migration-public-baseline.md)
for the scope of that historical change.

## License

[Apache License 2.0](LICENSE).
