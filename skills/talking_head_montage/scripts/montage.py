#!/usr/bin/env python3
"""Talking-head + B-roll compositor: probes media and renders cutaway/PiP inserts with ffmpeg."""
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
import urllib.request
from urllib.parse import urlparse

FFMPEG = shutil.which("ffmpeg")
FFPROBE = shutil.which("ffprobe")

MAX_DOWNLOAD_BYTES = 300 * 1024 * 1024
DOWNLOAD_TIMEOUT_SEC = 60
FFMPEG_TIMEOUT_SEC = 260
FFPROBE_TIMEOUT_SEC = 30
MAX_INSERTS = 30

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}

# x/y expressions for ffmpeg's overlay filter: W/H are the base frame, w/h the inserted clip.
PIP_POSITIONS = {
    "top-left": ("24", "24"),
    "top-right": ("W-w-24", "24"),
    "bottom-left": ("24", "H-h-24"),
    "bottom-right": ("W-w-24", "H-h-24"),
    "center": ("(W-w)/2", "(H-h)/2"),
}


def die(msg: str, code: int = 1) -> None:
    print(f"⚠️ MONTAGE_ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def state_dir() -> pathlib.Path:
    d = os.environ.get("OUROBOROS_SKILL_STATE_DIR")
    if not d:
        die("OUROBOROS_SKILL_STATE_DIR is not set; run this script via skill_exec.")
    return pathlib.Path(d)


def job_dir(job_id: str) -> pathlib.Path:
    d = state_dir() / "jobs" / job_id
    (d / "assets").mkdir(parents=True, exist_ok=True)
    (d / "output").mkdir(parents=True, exist_ok=True)
    (d / "tmp").mkdir(parents=True, exist_ok=True)
    return d


def run(cmd: list[str], timeout: int) -> str:
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        die(f"command timed out after {timeout}s: {' '.join(cmd[:6])} ...")
    if res.returncode != 0:
        die(f"command failed (exit {res.returncode}): {(res.stderr or '').strip()[-2000:]}")
    return res.stdout


def ffprobe_json(path: pathlib.Path) -> dict:
    if not FFPROBE:
        die("ffprobe is not installed or not on PATH.")
    out = run(
        [FFPROBE, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        timeout=FFPROBE_TIMEOUT_SEC,
    )
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        die(f"ffprobe returned unparseable output for {path}: {exc}")


def probe_summary(path: pathlib.Path) -> dict:
    info = ffprobe_json(path)
    fmt = info.get("format", {})
    streams = info.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = float(fmt.get("duration") or (v or {}).get("duration") or 0.0)
    width = int((v or {}).get("width") or 0)
    height = int((v or {}).get("height") or 0)
    fps = 0.0
    rate = (v or {}).get("avg_frame_rate") or ""
    if rate and rate != "0/0":
        num, _, den = rate.partition("/")
        try:
            fps = float(num) / float(den or 1)
        except ValueError:
            fps = 0.0
    return {
        "duration": duration,
        "width": width,
        "height": height,
        "fps": fps or 30.0,
        "has_audio": a is not None,
    }


def cmd_probe(args: argparse.Namespace) -> None:
    p = pathlib.Path(args.path).expanduser()
    if not p.is_file():
        die(f"file not found: {p}")
    print(json.dumps(probe_summary(p), indent=2))


def is_url(s: str) -> bool:
    return str(s).startswith("http://") or str(s).startswith("https://")


def infer_type(source: str) -> str:
    path = urlparse(source).path if is_url(source) else source
    ext = pathlib.Path(str(path)).suffix.lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    die(f'cannot infer source type for {source!r}; set "type": "image"|"video" explicitly.')


def download(url: str, dest_dir: pathlib.Path, idx: int) -> pathlib.Path:
    ext = pathlib.Path(urlparse(url).path).suffix or ".bin"
    # Random suffix avoids collisions between retries/parallel jobs sharing dest_dir.
    out = dest_dir / f"insert_{idx:02d}_{random.getrandbits(24):06x}{ext}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; OuroborosMontage/1.0)"})
    try:
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT_SEC) as resp, open(out, "wb") as f:
            total = 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_DOWNLOAD_BYTES:
                    die(f"download exceeds {MAX_DOWNLOAD_BYTES} byte cap: {url}")
                f.write(chunk)
    except Exception as exc:  # noqa: BLE001 — any network/URL failure should die() with context
        die(f"failed to download insert source {url!r}: {exc}")
    return out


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


def load_timeline(raw: str) -> list:
    text = _try_read_as_file(raw) or raw
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        die(f"--timeline is not valid JSON and not an existing file path: {exc}")
    if not isinstance(data, list):
        die('--timeline JSON must be a list of insert objects, e.g. [{"start": 5, "duration": 3, "source": "clip.mp4"}]')
    return data


def normalize_items(items: list, main_duration: float) -> list[dict]:
    if len(items) > MAX_INSERTS:
        die(f"too many inserts ({len(items)}); max {MAX_INSERTS} per render.")
    norm = []
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            die(f"timeline[{i}] must be an object.")
        try:
            start = float(it["start"])
        except (KeyError, TypeError, ValueError):
            die(f"timeline[{i}].start is required and must be a number (seconds into --main).")
        if "duration" in it:
            duration = float(it["duration"])
        elif "end" in it:
            duration = float(it["end"]) - start
        else:
            die(f'timeline[{i}] needs "duration" or "end".')
        if start < 0 or duration <= 0:
            die(f"timeline[{i}] has a non-positive start ({start}) or duration ({duration}).")
        if main_duration > 0 and start + duration > main_duration + 0.05:
            die(f"timeline[{i}] window [{start}, {start + duration}] runs past the main video's duration ({main_duration:.2f}s).")
        source = it.get("source")
        if not source:
            die(f"timeline[{i}].source is required (local path or https:// URL).")
        mode = it.get("mode", "cutaway")
        if mode not in ("cutaway", "pip"):
            die(f"timeline[{i}].mode must be 'cutaway' or 'pip', got {mode!r}.")
        fit = it.get("fit", "cover")
        if fit not in ("cover", "contain"):
            die(f"timeline[{i}].fit must be 'cover' or 'contain', got {fit!r}.")
        position = it.get("pip_position", "bottom-right")
        if position not in PIP_POSITIONS:
            die(f"timeline[{i}].pip_position must be one of {sorted(PIP_POSITIONS)}, got {position!r}.")
        norm.append(
            {
                "start": start,
                "duration": duration,
                "source": str(source),
                "type": it.get("type") or infer_type(str(source)),
                "mode": mode,
                "fit": fit,
                "kenburns": bool(it.get("kenburns", True)),
                "pip_scale": float(it.get("pip_scale", 0.35)),
                "pip_position": position,
                "transition": max(0.0, float(it.get("transition", 0.25))),
            }
        )
    norm.sort(key=lambda x: x["start"])
    for a, b in zip(norm, norm[1:]):
        if a["start"] + a["duration"] > b["start"] + 1e-6:
            die(
                "overlapping insert windows are not supported: "
                f"[{a['start']}, {a['start'] + a['duration']}] overlaps [{b['start']}, {b['start'] + b['duration']}]."
            )
    return norm


def resolve_source(item: dict, idx: int, assets_dir: pathlib.Path) -> pathlib.Path:
    src = item["source"]
    if is_url(src):
        return download(src, assets_dir, idx)
    p = pathlib.Path(src).expanduser()
    if not p.is_file():
        die(f"insert source not found: {src}")
    return p


def build_filter_and_inputs(
    main_path: pathlib.Path, items: list[dict], width: int, height: int, fps: float, assets_dir: pathlib.Path
) -> tuple[list[str], list[str], str]:
    inputs = ["-i", str(main_path)]
    filters = [f"[0:v]scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1[base]"]
    prev_label = "base"
    input_idx = 1

    for i, item in enumerate(items):
        src_path = resolve_source(item, i, assets_dir)
        dur, start = item["duration"], item["start"]

        if item["type"] == "image":
            inputs += ["-loop", "1", "-t", f"{dur:.3f}", "-i", str(src_path)]
        else:
            # -stream_loop -1 with -t <dur> loops a short clip to cover the window and
            # trims a longer one; either way the insert exactly fills [start, start+dur).
            inputs += ["-stream_loop", "-1", "-t", f"{dur:.3f}", "-i", str(src_path)]
        label_in = f"{input_idx}:v"
        input_idx += 1

        if item["mode"] == "pip":
            tgt_w, tgt_h = max(2, int(width * item["pip_scale"])), max(2, int(height * item["pip_scale"]))
        else:
            tgt_w, tgt_h = width, height

        if item["type"] == "image" and item["kenburns"] and item["mode"] == "cutaway":
            # Standard Ken Burns recipe: scale ~15% oversized then zoompan's slow zoom+recenter
            # crops back down to tgt_w x tgt_h over `frames` output frames.
            frames = max(1, int(round(dur * fps)))
            zoom_w, zoom_h = int(tgt_w * 1.15), int(tgt_h * 1.15)
            chain = [
                f"scale={zoom_w}:{zoom_h}:force_original_aspect_ratio=increase",
                f"crop={zoom_w}:{zoom_h}",
                f"zoompan=z='min(zoom+0.0009,1.3)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s={tgt_w}x{tgt_h}:fps={fps:.3f}",
                "setsar=1",
            ]
        elif item["fit"] == "cover":
            chain = [f"scale={tgt_w}:{tgt_h}:force_original_aspect_ratio=increase", f"crop={tgt_w}:{tgt_h}", "setsar=1"]
        else:
            chain = [
                f"scale={tgt_w}:{tgt_h}:force_original_aspect_ratio=decrease",
                f"pad={tgt_w}:{tgt_h}:(ow-iw)/2:(oh-ih)/2:color=black",
                "setsar=1",
            ]

        # Hard-cap every insert branch to exactly `dur` seconds before it re-enters the
        # main overlay chain: zoompan's `d` (frames-per-input-frame) combines with a
        # looped image's own frame count multiplicatively, so an uncapped kenburns
        # branch can silently balloon to 10x+ its intended length — and because
        # ffmpeg's overlay follows whichever of its two inputs is longer, that alone
        # was inflating the WHOLE render's final duration, not just the insert.
        chain.append(f"trim=duration={dur:.3f}")
        chain.append("setpts=PTS-STARTPTS")
        t = item["transition"]
        if t > 0:
            fade_out_start = max(0.0, dur - t)
            # yuva420p gives the insert an alpha channel so overlay blends the fade instead
            # of just cutting the RGB values, producing a real cross-fade over the base track.
            chain.append("format=yuva420p")
            chain.append(f"fade=t=in:st=0:d={t:.3f}:alpha=1")
            chain.append(f"fade=t=out:st={fade_out_start:.3f}:d={t:.3f}:alpha=1")
        chain.append(f"setpts=PTS-STARTPTS+{start:.3f}/TB")

        label_out = f"v{i}ov"
        filters.append(f"[{label_in}]" + ",".join(chain) + f"[{label_out}]")

        out_label = f"vout{i}"
        if item["mode"] == "pip":
            x, y = PIP_POSITIONS[item["pip_position"]]
            filters.append(f"[{prev_label}][{label_out}]overlay=x={x}:y={y}:enable='between(t,{start:.3f},{start + dur:.3f})'[{out_label}]")
        else:
            filters.append(f"[{prev_label}][{label_out}]overlay=x=0:y=0:enable='between(t,{start:.3f},{start + dur:.3f})'[{out_label}]")
        prev_label = out_label

    return inputs, filters, prev_label


def cmd_build(args: argparse.Namespace) -> None:
    if not FFMPEG or not FFPROBE:
        die("ffmpeg/ffprobe are not installed or not on PATH.")
    main_path = pathlib.Path(args.main).expanduser()
    if not main_path.is_file():
        die(f"--main file not found: {main_path}")

    main_info = probe_summary(main_path)
    if main_info["duration"] <= 0:
        die("could not determine --main video duration via ffprobe.")

    width = args.width or main_info["width"] or 1920
    height = args.height or main_info["height"] or 1080
    fps = main_info["fps"] or 30.0

    items = normalize_items(load_timeline(args.timeline), main_info["duration"])

    job_id = args.job or time.strftime("job-%Y%m%dT%H%M%S")
    jdir = job_dir(job_id)

    inputs, filters, final_v = build_filter_and_inputs(main_path, items, width, height, fps, jdir / "assets")

    out_name = pathlib.Path(args.output or "montage.mp4").name  # strip any directory components
    if not out_name.lower().endswith((".mp4", ".mov", ".mkv")):
        out_name += ".mp4"
    stem, suffix = pathlib.Path(out_name).stem, pathlib.Path(out_name).suffix
    out_path = jdir / "output" / f"{stem}_{random.getrandbits(20):05x}{suffix}"

    map_args = ["-map", f"[{final_v}]"]
    if main_info["has_audio"]:
        map_args += ["-map", "0:a"]

    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error"]
    cmd += inputs
    cmd += ["-filter_complex", ";".join(filters)]
    cmd += map_args
    cmd += ["-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf), "-pix_fmt", "yuv420p"]
    if main_info["has_audio"]:
        cmd += ["-c:a", "aac", "-b:a", "192k"]
    cmd += ["-movflags", "+faststart", str(out_path)]

    t0 = time.time()
    run(cmd, timeout=FFMPEG_TIMEOUT_SEC)

    print(
        json.dumps(
            {
                "status": "ok",
                "output": str(out_path),
                "job_id": job_id,
                "main_duration_sec": round(main_info["duration"], 2),
                "inserts": len(items),
                "resolution": f"{width}x{height}",
                "render_seconds": round(time.time() - t0, 1),
            },
            indent=2,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(prog="montage.py", description="Talking-head video + B-roll compositor.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_probe = sub.add_parser("probe", help="Report duration/resolution/fps/audio for a local media file.")
    p_probe.add_argument("path")
    p_probe.set_defaults(func=cmd_probe)

    p_build = sub.add_parser("build", help="Render the talking-head video with B-roll inserts composited in.")
    p_build.add_argument("--main", required=True, help="Path to the talking-head video (its audio track runs through the whole output).")
    p_build.add_argument("--timeline", required=True, help="JSON array of insert objects, or a path to a .json file containing one.")
    p_build.add_argument("--output", default="montage.mp4", help="Output filename, written under the job's output/ dir.")
    p_build.add_argument("--job", default=None, help="Job id (default: timestamp-based). Reuse to group related renders/assets.")
    p_build.add_argument("--width", type=int, default=0, help="Override output width (default: main video's width).")
    p_build.add_argument("--height", type=int, default=0, help="Override output height (default: main video's height).")
    p_build.add_argument(
        "--preset",
        default="veryfast",
        choices=["ultrafast", "superfast", "veryfast", "faster", "fast", "medium"],
        help="x264 speed preset (default veryfast). The whole render must finish inside the skill's timeout.",
    )
    p_build.add_argument("--crf", type=int, default=20, help="x264 quality, lower = better/larger (default 20).")
    p_build.set_defaults(func=cmd_build)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
