#!/usr/bin/env python3
"""Burns animated lower-third subtitles (N-word groups, fade in/out) onto a video via libass."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import random
import shutil
import subprocess
import sys
import time

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")
FFMPEG_TIMEOUT_SEC = 260
FFPROBE_TIMEOUT_SEC = 30

SKILL_DIR = pathlib.Path(__file__).resolve().parent.parent
FONTS_DIR = SKILL_DIR / "assets" / "fonts"

# family name -> bundled file, as reported by `fc-scan --format '%{family}'` on each file.
# ASS's Fontname must match one of these exactly for libass to pick up the bundled file
# instead of silently falling back to a system default when the family isn't installed.
BUNDLED_FONTS = {
    "Montserrat SemiBold": FONTS_DIR / "Montserrat-SemiBold.ttf",
    "Montserrat SemiBold Italic": FONTS_DIR / "Montserrat-SemiBoldItalic.ttf",
    "EB Garamond 12": FONTS_DIR / "EBGaramond12-Italic.otf",
}
DEFAULT_FONT = "Montserrat SemiBold"


def die(msg: str, code: int = 1) -> None:
    print(f"⚠️ SUBTITLES_ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def run(cmd: list[str], timeout: int) -> str:
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        die(f"command timed out after {timeout}s: {' '.join(cmd[:6])} ...")
    if res.returncode != 0:
        die(f"command failed (exit {res.returncode}): {(res.stderr or '').strip()[-2000:]}")
    return res.stdout


def probe_video_size(path: pathlib.Path) -> tuple[int, int]:
    if not FFPROBE:
        die("ffprobe is not installed or not on PATH.")
    out = run(
        [FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-print_format", "json", str(path)],
        timeout=FFPROBE_TIMEOUT_SEC,
    )
    try:
        stream = json.loads(out)["streams"][0]
        return int(stream["width"]), int(stream["height"])
    except (KeyError, IndexError, ValueError, json.JSONDecodeError) as exc:
        die(f"could not read video dimensions via ffprobe: {exc}")


def probe_video_duration(path: pathlib.Path) -> float:
    if not FFPROBE:
        die("ffprobe is not installed or not on PATH.")
    out = run(
        [FFPROBE, "-v", "error", "-show_entries", "format=duration", "-print_format", "json", str(path)],
        timeout=FFPROBE_TIMEOUT_SEC,
    )
    try:
        return float(json.loads(out)["format"]["duration"])
    except (KeyError, ValueError, json.JSONDecodeError) as exc:
        die(f"could not read video duration via ffprobe: {exc}")


def _try_read_as_file(raw: str) -> str | None:
    # A long inline JSON blob is a valid path to Path.is_file() until the OS rejects it
    # (ENAMETOOLONG, embedded NUL, ...) — treat any of those as "not a file" rather than crash.
    try:
        p = pathlib.Path(raw).expanduser()
        if p.is_file():
            return p.read_text(encoding="utf-8")
    except (OSError, ValueError):
        pass
    return None


def load_words(raw: str) -> list[dict]:
    text = _try_read_as_file(raw) or raw
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        die(f"--words is not valid JSON and not an existing file path: {exc}")
    if not isinstance(data, list) or not data:
        die('--words JSON must be a non-empty list of {"word": str, "start": number, "end": number}.')
    words = []
    for i, w in enumerate(data):
        if not isinstance(w, dict) or "word" not in w:
            die(f"words[{i}] must be an object with at least a \"word\" field.")
        try:
            start, end = float(w["start"]), float(w["end"])
        except (KeyError, TypeError, ValueError):
            die(f"words[{i}] needs numeric \"start\" and \"end\" seconds.")
        if end <= start:
            die(f"words[{i}] has end <= start ({start} .. {end}).")
        words.append({"word": str(w["word"]), "start": start, "end": end})
    for a, b in zip(words, words[1:]):
        if b["start"] < a["start"]:
            die("words must be sorted by start time (found an out-of-order entry).")
    return words


def group_words(words: list[dict], group_size: int) -> list[dict]:
    groups = []
    for i in range(0, len(words), group_size):
        chunk = words[i : i + group_size]
        groups.append({"text": " ".join(w["word"] for w in chunk), "start": chunk[0]["start"], "end": chunk[-1]["end"]})
    return groups


def ass_timestamp(seconds: float) -> str:
    cs = round(max(0.0, seconds) * 100)
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def escape_ass_text(text: str) -> str:
    return text.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", " ")


def escape_ass_multiline(text: str) -> str:
    # A line break can arrive either as a real newline byte or as the literal two-char
    # sequence "\n" (whichever is easier for the caller to put in one argv string) —
    # normalize both to ASS's own line-break tag "\N", used for the (optional) 2-line title.
    unified = text.replace("\\n", "\n")
    safe = unified.replace("\\", "/").replace("{", "(").replace("}", ")")
    return safe.replace("\n", "\\N")


def build_ass(groups: list[dict], width: int, height: int, font: str, font_size: int, fade_in_ms: int, fade_out_ms: int, margin_v: int) -> str:
    if font not in BUNDLED_FONTS:
        die(f"unknown --font {font!r}; choose one of {sorted(BUNDLED_FONTS)}.")
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{font},{font_size},&H00FFFFFF,&H000000FF,&H00000000,&H88000000,0,0,0,0,100,100,0,0,1,1.6,0,2,60,60,{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]
    for g in groups:
        dur_ms = (g["end"] - g["start"]) * 1000
        fi = min(fade_in_ms, int(dur_ms * 0.4))
        fo = min(fade_out_ms, int(dur_ms * 0.4))
        text = escape_ass_text(g["text"])
        lines.append(
            f"Dialogue: 0,{ass_timestamp(g['start'])},{ass_timestamp(g['end'])},Caption,,0,0,0,,{{\\fad({fi},{fo})}}{text}\n"
        )
    return "".join(lines)


def build_title_ass(
    width: int,
    height: int,
    duration: float,
    title: str,
    subtitle: str,
    title_font: str,
    sub_font: str,
    title_size: int,
    sub_size: int,
    margin_top: int,
    fade_in_ms: int,
) -> str:
    for font in (title_font, sub_font):
        if font not in BUNDLED_FONTS:
            die(f"unknown font {font!r}; choose one of {sorted(BUNDLED_FONTS)}.")
    # Two top-center (Alignment=8) styles stacked by MarginV: the title sits margin_top from
    # the top edge, the smaller subtitle line sits right below it.
    sub_margin = margin_top + round(title_size * 1.35)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Title,{title_font},{title_size},&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1.2,0,8,80,80,{margin_top},1
Style: TitleSub,{sub_font},{sub_size},&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1.0,0,8,80,80,{sub_margin},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    end = ass_timestamp(duration)
    start = ass_timestamp(0)
    events = []
    if title:
        events.append(f"Dialogue: 0,{start},{end},Title,,0,0,0,,{{\\fad({fade_in_ms},0)}}{escape_ass_multiline(title)}\n")
    if subtitle:
        events.append(f"Dialogue: 0,{start},{end},TitleSub,,0,0,0,,{{\\fad({fade_in_ms},0)}}{escape_ass_multiline(subtitle)}\n")
    if not events:
        die("at least one of --title / --subtitle is required.")
    return header + "".join(events)


def cmd_title(args: argparse.Namespace) -> None:
    if not FFMPEG or not FFPROBE:
        die("ffmpeg/ffprobe are not installed or not on PATH.")
    main_path = pathlib.Path(args.main).expanduser()
    if not main_path.is_file():
        die(f"--main file not found: {main_path}")
    missing = [name for name, fp in BUNDLED_FONTS.items() if not fp.is_file()]
    if missing:
        die(f"bundled font file(s) missing from the skill payload: {missing}")
    if not args.title and not args.subtitle:
        die("provide --title and/or --subtitle text to burn in.")

    width, height = probe_video_size(main_path)
    duration = args.duration if args.duration else probe_video_duration(main_path)
    title_size = args.title_size or max(20, round(height * 0.042))
    sub_size = args.subtitle_size or max(14, round(height * 0.026))
    margin_top = args.margin_top or round(height * 0.05)

    state_dir_env = os.environ.get("OUROBOROS_SKILL_STATE_DIR")
    if not state_dir_env:
        die("OUROBOROS_SKILL_STATE_DIR is not set; run this script via skill_exec.")
    job_id = args.job or time.strftime("job-%Y%m%dT%H%M%S")
    jdir = pathlib.Path(state_dir_env) / "jobs" / job_id
    (jdir / "output").mkdir(parents=True, exist_ok=True)
    (jdir / "tmp").mkdir(parents=True, exist_ok=True)

    ass_text = build_title_ass(
        width, height, duration, args.title, args.subtitle, args.title_font, args.subtitle_font,
        title_size, sub_size, margin_top, args.fade_in_ms,
    )
    ass_path = jdir / "tmp" / "title.ass"
    ass_path.write_text(ass_text, encoding="utf-8")

    out_name = pathlib.Path(args.output or "titled.mp4").name
    if not out_name.lower().endswith((".mp4", ".mov", ".mkv")):
        out_name += ".mp4"
    out_path = jdir / "output" / f"{pathlib.Path(out_name).stem}_{random.getrandbits(20):05x}{pathlib.Path(out_name).suffix}"

    vf = f"ass={ass_path.as_posix()}:fontsdir={FONTS_DIR.as_posix()}"
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(main_path), "-vf", vf, "-c:v", "libx264", "-preset", args.preset, "-crf", "20", "-c:a", "copy", str(out_path)]

    t0 = time.time()
    run(cmd, timeout=FFMPEG_TIMEOUT_SEC)

    print(
        json.dumps(
            {
                "status": "ok",
                "output": str(out_path),
                "job_id": job_id,
                "title_font": args.title_font,
                "subtitle_font": args.subtitle_font,
                "title_size": title_size,
                "subtitle_size": sub_size,
                "duration_covered": duration,
                "resolution": f"{width}x{height}",
                "render_seconds": round(time.time() - t0, 1),
            },
            indent=2,
        )
    )


def cmd_burn(args: argparse.Namespace) -> None:
    if not FFMPEG or not FFPROBE:
        die("ffmpeg/ffprobe are not installed or not on PATH.")
    main_path = pathlib.Path(args.main).expanduser()
    if not main_path.is_file():
        die(f"--main file not found: {main_path}")
    missing = [name for name, fp in BUNDLED_FONTS.items() if not fp.is_file()]
    if missing:
        die(f"bundled font file(s) missing from the skill payload: {missing}")

    width, height = probe_video_size(main_path)
    font_size = args.font_size or max(18, round(height * 0.034))
    margin_v = args.margin_v or round(height * 0.12)

    words = load_words(args.words)
    groups = group_words(words, max(1, args.group_size))
    if not groups:
        die("no subtitle groups produced from --words.")

    state_dir_env = os.environ.get("OUROBOROS_SKILL_STATE_DIR")
    if not state_dir_env:
        die("OUROBOROS_SKILL_STATE_DIR is not set; run this script via skill_exec.")
    job_id = args.job or time.strftime("job-%Y%m%dT%H%M%S")
    jdir = pathlib.Path(state_dir_env) / "jobs" / job_id
    (jdir / "output").mkdir(parents=True, exist_ok=True)
    (jdir / "tmp").mkdir(parents=True, exist_ok=True)

    ass_text = build_ass(groups, width, height, args.font, font_size, args.fade_in_ms, args.fade_out_ms, margin_v)
    ass_path = jdir / "tmp" / "captions.ass"
    ass_path.write_text(ass_text, encoding="utf-8")

    out_name = pathlib.Path(args.output or "subtitled.mp4").name
    if not out_name.lower().endswith((".mp4", ".mov", ".mkv")):
        out_name += ".mp4"
    out_path = jdir / "output" / f"{pathlib.Path(out_name).stem}_{random.getrandbits(20):05x}{pathlib.Path(out_name).suffix}"

    # libass resolves Fontname against fontsdir first, so bundled fonts render identically
    # regardless of what's installed on the host running this skill.
    vf = f"ass={ass_path.as_posix()}:fontsdir={FONTS_DIR.as_posix()}"
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(main_path), "-vf", vf, "-c:v", "libx264", "-preset", args.preset, "-crf", "20", "-c:a", "copy", str(out_path)]

    t0 = time.time()
    run(cmd, timeout=FFMPEG_TIMEOUT_SEC)

    print(
        json.dumps(
            {
                "status": "ok",
                "output": str(out_path),
                "job_id": job_id,
                "groups": len(groups),
                "font": args.font,
                "font_size": font_size,
                "resolution": f"{width}x{height}",
                "render_seconds": round(time.time() - t0, 1),
            },
            indent=2,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="subtitles.py", description="Burn animated N-word lower-third captions onto a video.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_burn = sub.add_parser("burn", help="Render captions from a word-level transcript and burn them into the video.")
    p_burn.add_argument("--main", required=True, help="Path to the video to caption.")
    p_burn.add_argument("--words", required=True, help='JSON list of {"word","start","end"} (seconds), or a path to a .json file with one.')
    p_burn.add_argument("--group-size", type=int, default=3, help="Words per on-screen caption group (default 3).")
    p_burn.add_argument("--font", default=DEFAULT_FONT, choices=sorted(BUNDLED_FONTS), help=f"Bundled font family (default {DEFAULT_FONT!r}).")
    p_burn.add_argument("--font-size", type=int, default=0, help="Point size; default ~3.4%% of video height.")
    p_burn.add_argument("--margin-v", type=int, default=0, help="Bottom margin in px; default ~12%% of video height (lower third).")
    p_burn.add_argument("--fade-in-ms", type=int, default=180, help="Fade-in duration per group (default 180ms).")
    p_burn.add_argument("--fade-out-ms", type=int, default=150, help="Fade-out duration per group (default 150ms).")
    p_burn.add_argument("--output", default="subtitled.mp4", help="Output filename, written under the job's output/ dir.")
    p_burn.add_argument("--job", default=None, help="Job id (default: timestamp-based).")
    p_burn.add_argument("--preset", default="veryfast", choices=["ultrafast", "superfast", "veryfast", "faster", "fast", "medium"])
    p_burn.set_defaults(func=cmd_burn)

    p_title = sub.add_parser("title", help="Burn a static top-of-frame title/disclaimer (what the video is about).")
    p_title.add_argument("--main", required=True, help="Path to the video.")
    p_title.add_argument("--title", default="", help='Main title line (use literal "\\n" for a second line, e.g. "10/10 habits\\nfor post breakup glow up").')
    p_title.add_argument("--subtitle", default="", help="Optional smaller line below the title (e.g. a parenthetical disclaimer/note).")
    p_title.add_argument("--title-font", dest="title_font", default="EB Garamond 12", choices=sorted(BUNDLED_FONTS), help="Font for --title (default the italic serif hook-title look).")
    p_title.add_argument("--subtitle-font", dest="subtitle_font", default="Montserrat SemiBold", choices=sorted(BUNDLED_FONTS), help="Font for --subtitle (default clean sans).")
    p_title.add_argument("--title-size", dest="title_size", type=int, default=0, help="Title point size; default ~4.2%% of video height.")
    p_title.add_argument("--subtitle-size", dest="subtitle_size", type=int, default=0, help="Subtitle point size; default ~2.6%% of video height.")
    p_title.add_argument("--margin-top", dest="margin_top", type=int, default=0, help="Distance from the top edge in px; default ~5%% of video height.")
    p_title.add_argument("--fade-in-ms", type=int, default=400, help="Fade-in duration (default 400ms); the title then holds, no fade-out.")
    p_title.add_argument("--duration", type=float, default=0.0, help="How long the title stays on screen, in seconds; default the whole video.")
    p_title.add_argument("--output", default="titled.mp4", help="Output filename, written under the job's output/ dir.")
    p_title.add_argument("--job", default=None, help="Job id (default: timestamp-based).")
    p_title.add_argument("--preset", default="veryfast", choices=["ultrafast", "superfast", "veryfast", "faster", "fast", "medium"])
    p_title.set_defaults(func=cmd_title)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
