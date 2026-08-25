#!/usr/bin/env python3
"""Applies color/light correction (grade) to a video via ffmpeg's eq/colorbalance/curves/vignette."""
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
FFMPEG_TIMEOUT_SEC = 260

# "moodboard" preset: deep-but-not-crushed shadows, warm highlights, cool-leaning shadows
# (mild split tone), gentle filmic S-curve, slightly reduced overall saturation so warm
# skin/highlight tones read as the accent rather than the whole frame looking saturated.
PRESETS = {
    "moodboard": {"contrast": 1.08, "saturation": 0.92, "brightness": -0.02, "warmth": 0.5, "lift": 0.06, "vignette": 0.15},
    "neutral": {"contrast": 1.0, "saturation": 1.0, "brightness": 0.0, "warmth": 0.0, "lift": 0.0, "vignette": 0.0},
}


def die(msg: str, code: int = 1) -> None:
    print(f"⚠️ GRADE_ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def run(cmd: list[str], timeout: int) -> str:
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        die(f"command timed out after {timeout}s: {' '.join(cmd[:6])} ...")
    if res.returncode != 0:
        die(f"command failed (exit {res.returncode}): {(res.stderr or '').strip()[-2000:]}")
    return res.stdout


def build_filter(contrast: float, saturation: float, brightness: float, warmth: float, lift: float, vignette: float) -> str:
    stages = [f"eq=contrast={contrast:.3f}:saturation={saturation:.3f}:brightness={brightness:.3f}"]

    if warmth:
        # Split tone: push shadows/mids slightly cool and highlights warm (or the reverse for
        # negative warmth). Scaled so warmth=1.0 gives a clearly visible but not cartoonish shift.
        rs, bs = -0.05 * warmth, 0.05 * warmth
        rh, bh = 0.09 * warmth, -0.07 * warmth
        stages.append(f"colorbalance=rs={rs:.3f}:bs={bs:.3f}:rh={rh:.3f}:bh={bh:.3f}")

    if lift:
        # Gentle filmic S-curve: raises the black floor by `lift` (deep-but-not-crushed shadows)
        # and rolls off the top slightly so highlights don't clip harshly.
        lo = max(0.0, lift)
        hi = min(1.0, 1.0 - lift * 0.4)
        stages.append(f"curves=master='0/{lo:.3f} 0.5/0.5 1/{hi:.3f}'")

    if vignette:
        stages.append(f"vignette=PI/{max(2.0, 6.0 - 4.0 * vignette):.2f}")

    return ",".join(stages)


def cmd_apply(args: argparse.Namespace) -> None:
    if not FFMPEG:
        die("ffmpeg is not installed or not on PATH.")
    main_path = pathlib.Path(args.main).expanduser()
    if not main_path.is_file():
        die(f"--main file not found: {main_path}")

    preset = PRESETS.get(args.preset)
    if preset is None:
        die(f"unknown --preset {args.preset!r}; choose one of {sorted(PRESETS)}.")

    contrast = args.contrast if args.contrast is not None else preset["contrast"]
    saturation = args.saturation if args.saturation is not None else preset["saturation"]
    brightness = args.brightness if args.brightness is not None else preset["brightness"]
    warmth = args.warmth if args.warmth is not None else preset["warmth"]
    lift = args.lift if args.lift is not None else preset["lift"]
    vignette = args.vignette if args.vignette is not None else preset["vignette"]

    state_dir_env = os.environ.get("OUROBOROS_SKILL_STATE_DIR")
    if not state_dir_env:
        die("OUROBOROS_SKILL_STATE_DIR is not set; run this script via skill_exec.")
    job_id = args.job or time.strftime("job-%Y%m%dT%H%M%S")
    jdir = pathlib.Path(state_dir_env) / "jobs" / job_id
    (jdir / "output").mkdir(parents=True, exist_ok=True)

    vf = build_filter(contrast, saturation, brightness, warmth, lift, vignette)

    out_name = pathlib.Path(args.output or "graded.mp4").name
    if not out_name.lower().endswith((".mp4", ".mov", ".mkv")):
        out_name += ".mp4"
    out_path = jdir / "output" / f"{pathlib.Path(out_name).stem}_{random.getrandbits(20):05x}{pathlib.Path(out_name).suffix}"

    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(main_path), "-vf", vf, "-c:v", "libx264", "-preset", args.speed_preset, "-crf", "18", "-c:a", "copy", str(out_path)]

    t0 = time.time()
    run(cmd, timeout=FFMPEG_TIMEOUT_SEC)

    print(
        json.dumps(
            {
                "status": "ok",
                "output": str(out_path),
                "job_id": job_id,
                "preset": args.preset,
                "params": {"contrast": contrast, "saturation": saturation, "brightness": brightness, "warmth": warmth, "lift": lift, "vignette": vignette},
                "filter": vf,
                "render_seconds": round(time.time() - t0, 1),
            },
            indent=2,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="grade.py", description="Apply color/light correction to a video.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_apply = sub.add_parser("apply", help="Render a color-graded copy of a video.")
    p_apply.add_argument("--main", required=True, help="Path to the video to grade.")
    p_apply.add_argument("--preset", default="moodboard", choices=sorted(PRESETS), help="Base preset (default 'moodboard': deep warm-highlight/cool-shadow look).")
    p_apply.add_argument("--contrast", type=float, default=None, help="Override contrast (preset default ~1.08). 1.0 = unchanged.")
    p_apply.add_argument("--saturation", type=float, default=None, help="Override saturation (preset default ~0.92). 1.0 = unchanged.")
    p_apply.add_argument("--brightness", type=float, default=None, help="Override brightness offset, roughly -1..1 (preset default -0.02).")
    p_apply.add_argument("--warmth", type=float, default=None, help="Split-tone strength, -1..1: positive = warm highlights/cool shadows (preset default 0.5), negative reverses it, 0 = off.")
    p_apply.add_argument("--lift", type=float, default=None, help="Shadow lift, 0..~0.15 (preset default 0.06). 0 = pure black shadows, no lift.")
    p_apply.add_argument("--vignette", type=float, default=None, help="Vignette strength, 0..1 (preset default 0.15). 0 = off.")
    p_apply.add_argument("--output", default="graded.mp4", help="Output filename, written under the job's output/ dir.")
    p_apply.add_argument("--job", default=None, help="Job id (default: timestamp-based).")
    p_apply.add_argument("--speed-preset", dest="speed_preset", default="veryfast", choices=["ultrafast", "superfast", "veryfast", "faster", "fast", "medium"], help="x264 speed preset (default veryfast).")
    p_apply.set_defaults(func=cmd_apply)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
