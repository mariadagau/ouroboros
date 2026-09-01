#!/usr/bin/env python3
"""Skin-tone-masked, edge-preserving smoothing (a "medium" beauty retouch) via ffmpeg."""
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

# "medium": noticeable skin-texture/blemish softening without a plastic/AI-filter look —
# smartblur's edge threshold keeps eyes/brows/lips/hairline crisp, and mask_strength caps
# the blend so even fully skin-classified pixels stay a mix of smoothed + original.
PRESETS = {
    "light": {"radius": 3.0, "amount": 0.35, "edge_threshold": 12, "feather": 10, "mask_strength": 0.35},
    "medium": {"radius": 4.0, "amount": 0.55, "edge_threshold": 18, "feather": 14, "mask_strength": 0.55},
    "strong": {"radius": 5.0, "amount": 0.8, "edge_threshold": 24, "feather": 18, "mask_strength": 0.75},
}
# YCbCr skin locus (ITU-R BT.601-ish), covers a broad range of skin tones. Known false
# positives: strongly saturated warm-orange/brown non-skin objects near the same hue
# (wood, orange props, warm hair) can partially fall in this range too — tune
# --cb-low/--cb-high/--cr-low/--cr-high if a shot's background/props get caught.
DEFAULT_SKIN_RANGE = {"cb_low": 77, "cb_high": 135, "cr_low": 130, "cr_high": 180}


def die(msg: str, code: int = 1) -> None:
    print(f"⚠️ RETOUCH_ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def run(cmd: list[str], timeout: int) -> str:
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        die(f"command timed out after {timeout}s: {' '.join(cmd[:6])} ...")
    if res.returncode != 0:
        die(f"command failed (exit {res.returncode}): {(res.stderr or '').strip()[-2000:]}")
    return res.stdout


def build_filter(radius: float, amount: float, edge_threshold: int, feather: float, mask_strength: float, skin_range: dict) -> str:
    mask_expr = (
        f"if(between(cb(X,Y),{skin_range['cb_low']},{skin_range['cb_high']})*"
        f"between(cr(X,Y),{skin_range['cr_low']},{skin_range['cr_high']}),255,0)"
    )
    strength_pct = max(0.0, min(1.0, mask_strength))
    return (
        f"split=3[base][tosmooth][tomask];"
        f"[tosmooth]smartblur=lr={radius:.2f}:ls={amount:.2f}:lt={edge_threshold}[smooth];"
        f"[tomask]geq=lum_expr='{mask_expr}':cb_expr=128:cr_expr=128,"
        f"gblur=sigma={feather:.2f},"
        f"lut=y='clip(val*{strength_pct:.3f}\\,0\\,255)'[mask];"
        f"[base][smooth][mask]maskedmerge"
    )


def cmd_apply(args: argparse.Namespace) -> None:
    if not FFMPEG:
        die("ffmpeg is not installed or not on PATH.")
    main_path = pathlib.Path(args.main).expanduser()
    if not main_path.is_file():
        die(f"--main file not found: {main_path}")

    preset = PRESETS.get(args.preset)
    if preset is None:
        die(f"unknown --preset {args.preset!r}; choose one of {sorted(PRESETS)}.")

    radius = args.radius if args.radius is not None else preset["radius"]
    amount = args.amount if args.amount is not None else preset["amount"]
    edge_threshold = args.edge_threshold if args.edge_threshold is not None else preset["edge_threshold"]
    feather = args.feather if args.feather is not None else preset["feather"]
    mask_strength = args.strength if args.strength is not None else preset["mask_strength"]
    skin_range = {
        "cb_low": args.cb_low if args.cb_low is not None else DEFAULT_SKIN_RANGE["cb_low"],
        "cb_high": args.cb_high if args.cb_high is not None else DEFAULT_SKIN_RANGE["cb_high"],
        "cr_low": args.cr_low if args.cr_low is not None else DEFAULT_SKIN_RANGE["cr_low"],
        "cr_high": args.cr_high if args.cr_high is not None else DEFAULT_SKIN_RANGE["cr_high"],
    }

    state_dir_env = os.environ.get("OUROBOROS_SKILL_STATE_DIR")
    if not state_dir_env:
        die("OUROBOROS_SKILL_STATE_DIR is not set; run this script via skill_exec.")
    job_id = args.job or time.strftime("job-%Y%m%dT%H%M%S")
    jdir = pathlib.Path(state_dir_env) / "jobs" / job_id
    (jdir / "output").mkdir(parents=True, exist_ok=True)

    fc = build_filter(radius, amount, edge_threshold, feather, mask_strength, skin_range)

    out_name = pathlib.Path(args.output or "retouched.mp4").name
    if not out_name.lower().endswith((".mp4", ".mov", ".mkv")):
        out_name += ".mp4"
    out_path = jdir / "output" / f"{pathlib.Path(out_name).stem}_{random.getrandbits(20):05x}{pathlib.Path(out_name).suffix}"

    cmd = [
        FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(main_path),
        "-filter_complex", fc,
        "-c:v", "libx264", "-preset", args.speed_preset, "-crf", "18",
        "-c:a", "copy", str(out_path),
    ]

    t0 = time.time()
    run(cmd, timeout=FFMPEG_TIMEOUT_SEC)

    print(
        json.dumps(
            {
                "status": "ok",
                "output": str(out_path),
                "job_id": job_id,
                "preset": args.preset,
                "params": {"radius": radius, "amount": amount, "edge_threshold": edge_threshold, "feather": feather, "mask_strength": mask_strength, **skin_range},
                "render_seconds": round(time.time() - t0, 1),
            },
            indent=2,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="retouch.py", description="Skin-masked edge-preserving smoothing (beauty retouch).")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_apply = sub.add_parser("apply", help="Render a retouched copy of a video.")
    p_apply.add_argument("--main", required=True, help="Path to the video to retouch.")
    p_apply.add_argument("--preset", default="medium", choices=sorted(PRESETS), help="Base preset (default 'medium').")
    p_apply.add_argument("--radius", type=float, default=None, help="smartblur luma radius, 0.1-5 (preset default varies).")
    p_apply.add_argument("--amount", type=float, default=None, help="smartblur luma strength, -1..1 (preset default varies).")
    p_apply.add_argument("--edge-threshold", dest="edge_threshold", type=int, default=None, help="smartblur luma threshold, -30..30 (preset default varies); higher = smooths closer to edges (eyes/lips less protected).")
    p_apply.add_argument("--feather", type=float, default=None, help="Gaussian blur sigma feathering the skin mask's edges (preset default varies).")
    p_apply.add_argument("--strength", type=float, default=None, help="0..1 overall blend strength even on fully skin-classified pixels (preset default varies); 1.0 = fully smoothed there.")
    p_apply.add_argument("--cb-low", dest="cb_low", type=int, default=None, help=f"Skin-mask Cb lower bound (default {DEFAULT_SKIN_RANGE['cb_low']}).")
    p_apply.add_argument("--cb-high", dest="cb_high", type=int, default=None, help=f"Skin-mask Cb upper bound (default {DEFAULT_SKIN_RANGE['cb_high']}).")
    p_apply.add_argument("--cr-low", dest="cr_low", type=int, default=None, help=f"Skin-mask Cr lower bound (default {DEFAULT_SKIN_RANGE['cr_low']}).")
    p_apply.add_argument("--cr-high", dest="cr_high", type=int, default=None, help=f"Skin-mask Cr upper bound (default {DEFAULT_SKIN_RANGE['cr_high']}).")
    p_apply.add_argument("--output", default="retouched.mp4", help="Output filename, written under the job's output/ dir.")
    p_apply.add_argument("--job", default=None, help="Job id (default: timestamp-based).")
    p_apply.add_argument("--speed-preset", dest="speed_preset", default="veryfast", choices=["ultrafast", "superfast", "veryfast", "faster", "fast", "medium"], help="x264 speed preset (default veryfast).")
    p_apply.set_defaults(func=cmd_apply)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
