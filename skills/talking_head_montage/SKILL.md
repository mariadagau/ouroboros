---
name: talking_head_montage
description: Compose a talking-head video with B-roll cutaways/PiP inserts (AI-generated clips such as Higgsfield exports, real footage, or photos) using ffmpeg.
version: 0.1.0
type: script
runtime: python3
scripts:
  - name: montage.py
    description: Probe media files and render talking-head + B-roll composites with ffmpeg.
  - name: subtitles.py
    description: Burn animated N-word lower-third captions (fade in/out) onto a video using bundled fonts.
  - name: grade.py
    description: Apply color/light correction (contrast, split-tone warmth, shadow lift, vignette) to a video.
  - name: retouch.py
    description: Skin-tone-masked, edge-preserving smoothing (medium beauty retouch) for talking-head footage.
permissions: [subprocess, net]
env_from_settings: []
when_to_use: The user has a talking-head video (or one is about to be produced) and wants B-roll inserted at specific moments — AI-generated clips (e.g. Higgsfield exports), real footage, or photos — cut away over the speaker or shown picture-in-picture, with the speaker's voice continuing underneath.
timeout_sec: 300
---

# Talking-Head Montage

Composites a continuous "talking head" video (the narration/audio spine) with
B-roll **inserts** — images or video clips — dropped in at chosen timestamps,
either as a full-frame **cutaway** (the speaker's face is replaced visually
while their voice keeps playing) or as a **picture-in-picture** overlay in a
corner. This skill only edits/renders; it does not call any AI video
generator itself — feed it clips already generated (Higgsfield or any other
tool) or real footage as local files or direct HTTPS download links.

Requires `ffmpeg`/`ffprobe` on `PATH`. If missing, `montage.py` fails with a
clear `⚠️ MONTAGE_ERROR` instead of hanging.

## Workflow

1. **Probe** the talking-head video (and, if unsure of an insert's own
   length, the insert file too) to learn duration/resolution/fps:

   ```text
   skill_exec(skill="talking_head_montage", script="montage.py", args=["probe", "/path/to/talking_head.mp4"])
   ```

   Returns JSON: `{"duration": 92.4, "width": 1920, "height": 1080, "fps": 30.0, "has_audio": true}`.

2. **Build a timeline**: a JSON array of insert objects (inline, or write it
   to a `.json` file and pass the path instead — safer for long timelines).
   Windows must be **non-overlapping** and fall inside the main video's
   duration.

3. **Render**:

   ```text
   skill_exec(
     skill="talking_head_montage",
     script="montage.py",
     args=[
       "build",
       "--main", "/path/to/talking_head.mp4",
       "--timeline", "[{\"start\":8,\"duration\":4,\"source\":\"/path/to/broll1.mp4\"},{\"start\":30,\"duration\":3,\"source\":\"/path/to/photo.jpg\"}]",
       "--output", "final_edit.mp4"
     ]
   )
   ```

   stdout is JSON: `{"status":"ok","output":"<absolute path>","job_id":...,"inserts":2,"render_seconds":41.2,...}`.
   The rendered file lives under
   `$OUROBOROS_SKILL_STATE_DIR/jobs/<job_id>/output/`; downloaded insert
   assets are cached under `.../jobs/<job_id>/assets/`.

## Timeline item schema

| Field | Required | Default | Meaning |
|---|---|---|---|
| `start` | yes | — | Seconds into `--main` where the insert begins. |
| `duration` / `end` | yes (one of) | — | Length of the window, or its end timestamp. |
| `source` | yes | — | Local file path, or an `https://` URL to a directly downloadable image/video (e.g. a Higgsfield export link). |
| `type` | no | inferred from extension | `"image"` or `"video"`. |
| `mode` | no | `"cutaway"` | `"cutaway"` replaces the full frame; `"pip"` overlays a smaller window. |
| `fit` | no | `"cover"` | `"cover"` scales+crops to fill; `"contain"` letterboxes on black. |
| `kenburns` | no | `true` | Slow zoom/pan on **image cutaways** only (ignored for video inserts and PiP). |
| `pip_scale` | no | `0.35` | PiP width/height as a fraction of the main frame. |
| `pip_position` | no | `"bottom-right"` | One of `top-left`, `top-right`, `bottom-left`, `bottom-right`, `center`. |
| `transition` | no | `0.25` | Cross-fade seconds in/out of the insert; `0` = hard cut. |

A short video insert is looped to fill its window; a longer one is trimmed.
The main video's audio track plays through the entire output unchanged —
inserts never carry their own audio.

## Sourcing B-roll (Higgsfield or real footage)

- **Higgsfield (or any AI video generator)**: generate the clip in the
  provider's UI/app, then either download it locally and pass the local
  path, or — if the provider gives a direct file-download URL — pass that
  URL as `source` and it is fetched automatically (capped at 300 MB / 60s;
  cached under the job's `assets/` dir). Provider pages that require a
  logged-in browser session to view a video are **not** fetchable this way —
  download the file first.
- **Real footage / photos**: any local video or image file works the same
  way — camera footage, screen recordings, stock clips, phone photos.

## Performance and the 300s ceiling

`skill_exec` hard-caps every run at 300 seconds regardless of the manifest's
declared timeout, and this includes ffmpeg's actual encode time. For longer
timelines or 4K sources:

- Prefer `--preset ultrafast` or `veryfast` over slower presets.
- Pass `--width`/`--height` to downscale the render (e.g. `1280x720`) rather
  than encoding at the source's native resolution.
- Keep the insert count and per-insert Ken Burns use modest — each insert
  adds another `scale`/`crop`/`overlay` stage to the filter graph.
- If a single talking-head video is too long to fit one render, split the
  work: run `build` per segment with different `--job` ids, then concatenate
  the resulting files with a separate `ffmpeg -f concat` pass (or a follow-up
  skill call) rather than trying to grow one render past the ceiling.

## Animated subtitles (`subtitles.py`)

Burns TikTok/Reels-style captions onto a video: words are grouped N at a time
(default 3) and each group fades in/out on the lower third, styled via an ASS
file rendered with `libass`. Two open (SIL OFL) fonts are bundled under
`assets/fonts/` so rendering looks identical on any host, independent of what
fonts the machine running the skill happens to have installed:

- **`Montserrat SemiBold`** (default) — clean sans, white, for the running
  word-group captions.
- **`Montserrat SemiBold Italic`** and **`EB Garamond 12`** (italic) — for a
  hook-title look on a single static line, if a caller wants that instead of
  the running captions.

```text
skill_exec(
  skill="talking_head_montage",
  script="subtitles.py",
  args=[
    "burn",
    "--main", "/path/to/edited.mp4",
    "--words", "[{\"word\":\"вещи,\",\"start\":0.10,\"end\":0.45},{\"word\":\"которые\",\"start\":0.45,\"end\":0.85},{\"word\":\"стоят\",\"start\":0.85,\"end\":1.15}]",
    "--output", "captioned.mp4"
  ]
)
```

`--words` is a JSON array of `{"word", "start", "end"}` (seconds) — the same
shape a word-level ASR transcript (e.g. Whisper's per-word output) produces,
either inline or as a path to a `.json` file. Defaults: `--group-size 3`,
font size ~3.4% of video height, bottom margin ~12% of video height (lower
third), fade-in 180ms / fade-out 150ms per group (clamped to at most 40% of
that group's on-screen time so a very short group never freezes mid-fade).
Override any of these — see `subtitles.py burn --help` semantics in the
argparse definitions for the full flag list.

This skill does not itself run speech-to-text; feed it a transcript produced
however the caller obtains one.

### Top title / disclaimer (`subtitles.py title`)

A separate, static overlay for "what this video is about" — a hook title
and/or a smaller disclaimer line pinned near the top of the frame for the
whole video (or a chosen duration), styled like the italic-serif-title +
small-sans-caption look from the reference moodboard: **`EB Garamond 12`**
(already-italic family) for the title, **`Montserrat SemiBold`** for the
smaller line underneath.

```text
skill_exec(
  skill="talking_head_montage",
  script="subtitles.py",
  args=[
    "title",
    "--main", "/path/to/graded.mp4",
    "--title", "вещи, которые стоят\nсвоих денег",
    "--subtitle", "(дисклеймер: личный опыт, не медицинский совет)",
    "--output", "titled.mp4"
  ]
)
```

`--title` and `--subtitle` are independent — pass either or both. A line
break in `--title` (a real newline or the literal two characters `\n`, both
work) renders as two title lines, as in the example above. Defaults: title
size ~4.2% of video height, subtitle ~2.6%, top margin ~5%, 400ms fade-in
then holds (no fade-out) for `--duration` seconds (default: the whole
video). `--title-font`/`--subtitle-font` accept any of the bundled families
(see the caption section above) if the italic-serif/sans pairing isn't what
a given video needs.

## Color/light correction (`grade.py`)

Applies a grade via ffmpeg's `eq`/`colorbalance`/`curves`/`vignette` filters —
contrast, a warm-highlight/cool-shadow split tone, a gentle shadow lift (deep
but not fully crushed blacks), and a soft vignette.

```text
skill_exec(
  skill="talking_head_montage",
  script="grade.py",
  args=["apply", "--main", "/path/to/cut.mp4", "--output", "graded.mp4"]
)
```

Two presets: **`moodboard`** (default) — the warm-highlight/cool-shadow,
deep-shadow, gently vignetted look described above — and **`neutral`** (every
parameter at its unchanged value, i.e. no-op, useful as a base to dial up
from). Any of `--contrast`, `--saturation`, `--brightness`, `--warmth`,
`--lift`, `--vignette` overrides that one parameter on top of the chosen
preset; `--warmth`/`--lift`/`--vignette` at `0` disable that stage entirely
(0 warmth = no split tone, 0 lift = pure-black shadows, 0 vignette = off).

**Pipeline order**: grade the footage (main + any B-roll/PiP inserts, so
everything matches) *before* burning any text — text should sit on top of
the final grade, not get color-shifted with it. Run `retouch.py` (below)
*before* grading, since split-toning shifts hue/chroma and would throw off
the skin-tone mask if it ran first. Recommended order: cut →
`montage.py build` (B-roll) → `retouch.py apply` → `grade.py apply` →
`subtitles.py burn` (running captions) → `subtitles.py title` (top
title/disclaimer) — the last two are independent overlays and can run in
either order.

## Skin retouch (`retouch.py`)

A "medium" beauty retouch for talking-head footage: softens skin
texture/small blemishes without smoothing the whole frame or melting facial
features. It masks pixels by YCbCr skin-tone range, blurs *only* that mask
(feathered edges, not a hard cutout), and blends in an edge-preserving
`smartblur` there — `smartblur`'s edge threshold keeps eyes/brows/lips/
hairline crisp because it only smooths low-contrast (flat/gradient) regions,
which is what makes this read as retouch rather than a blur filter.

```text
skill_exec(
  skill="talking_head_montage",
  script="retouch.py",
  args=["apply", "--main", "/path/to/graded_input.mp4", "--output", "retouched.mp4"]
)
```

Three presets — `light` / `medium` (default) / `strong` — scale radius,
smartblur strength/threshold, mask feathering, and overall blend strength
together; each is also overridable individually (`--radius`, `--amount`,
`--edge-threshold`, `--feather`, `--strength`).

**Known limitation, by design of any chroma-range skin detector**: the mask
is hue-based, not face-detection-based (no ML model, no extra dependency —
consistent with the rest of this skill), so strongly saturated warm-orange/
brown objects near skin hue (wood props, warm hair, orange lighting) can
partially fall inside the mask too and get lightly softened along with skin.
`--cb-low`/`--cb-high`/`--cr-low`/`--cr-high` narrow or widen the detected
range if a specific shot needs it.

## Errors

All failures — bad JSON, overlapping windows, a source file that doesn't
exist, ffmpeg/ffprobe missing, a download over the size/time cap, ffmpeg
itself failing or timing out — print a single `⚠️ MONTAGE_ERROR: ...`
(`montage.py`), `⚠️ SUBTITLES_ERROR: ...` (`subtitles.py`),
`⚠️ GRADE_ERROR: ...` (`grade.py`), or `⚠️ RETOUCH_ERROR: ...`
(`retouch.py`) line to stderr and exit non-zero; `skill_exec`'s result
reports the `exit_code` and captured stderr so the agent can see exactly
what to fix and retry.
