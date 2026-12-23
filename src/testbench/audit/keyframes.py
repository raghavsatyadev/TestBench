"""Video keyframe extraction and the labelled contact sheet (video frames + captured step screenshots)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageStat

MAX_SHEET_TILES = 15
_PINNED_SHOTS = ("final_screen.png", "failure.png")


def _probe_duration_sec(video_path: Path, ffmpeg_bin: str) -> float:
    ffprobe = str(Path(ffmpeg_bin).with_name("ffprobe.exe")) if Path(ffmpeg_bin).exists() else "ffprobe"
    try:
        proc = subprocess.run(
            [
                ffprobe, "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(video_path),
            ],
            capture_output=True, text=True, timeout=15,
        )
        return max(0.5, float((proc.stdout or "1").strip()))
    except Exception:
        return 5.0


def extract_keyframes(
    video_path: Path | None,
    out_dir: Path,
    ffmpeg_bin: str = "ffmpeg",
    max_frames: int = 6,
) -> list[tuple[float, Path]]:
    """Extract evenly-spaced timestamped keyframes from an MP4."""
    out_dir.mkdir(parents=True, exist_ok=True)
    frames: list[tuple[float, Path]] = []
    if not video_path or not video_path.exists() or video_path.stat().st_size <= 4096:
        return frames

    dur = _probe_duration_sec(video_path, ffmpeg_bin)
    count = min(max_frames, max(2, int(dur // 2) + 2))
    timestamps = [round(dur * i / max(1, count - 1), 2) for i in range(count)]
    # Keep the final frame slightly before EOF so ffmpeg always decodes a frame
    timestamps[-1] = max(0.0, round(dur - 0.2, 2))

    for idx, ts in enumerate(timestamps, start=1):
        frame_path = out_dir / f"kf_{idx:02d}_{int(ts)}s.jpg"
        try:
            subprocess.run(
                [
                    ffmpeg_bin, "-y", "-loglevel", "error",
                    "-ss", f"{ts:.2f}", "-i", str(video_path),
                    "-frames:v", "1",
                    "-vf", "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709,scale='min(720,iw)':-2",
                    "-q:v", "4",
                    str(frame_path),
                ],
                capture_output=True, timeout=20,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if frame_path.exists() and frame_path.stat().st_size > 1024:
            frames.append((ts, frame_path))
    return frames


def _same_screen(a: Path, b: Path) -> bool:
    """True when two screenshots are visually near-identical (nothing changed between steps)."""
    try:
        ia = Image.open(a).convert("L").resize((64, 64))
        ib = Image.open(b).convert("L").resize((64, 64))
    except Exception:
        return False
    return ImageStat.Stat(ImageChops.difference(ia, ib)).mean[0] < 1.5


def select_step_shots(screenshots: list[str], limit: int) -> list[Path]:
    """Distinct step screenshots (unchanged screens dropped), evenly sampled; end-of-flow shots always kept."""
    shots = [p for p in map(Path, screenshots) if p.exists()]
    pinned = [p for p in shots if p.name in _PINNED_SHOTS]
    distinct: list[Path] = []
    for p in shots:
        if p.name not in _PINNED_SHOTS and not (distinct and _same_screen(distinct[-1], p)):
            distinct.append(p)
    room = max(0, limit - len(pinned))
    if len(distinct) > room:
        last = len(distinct) - 1
        distinct = [distinct[round(i * last / max(1, room - 1))] for i in range(room)]
    return distinct + pinned


def _tile_label(path: Path) -> str:
    """Label from the artifact filename. Never says 'failure': the auditor must not learn the runner verdict."""
    if path.name in _PINNED_SHOTS:
        return "final screen"
    if m := re.match(r"kf_\d+_(\d+)s", path.stem):
        return f"t = {m.group(1)}s"
    if m := re.match(r"step_(\d+)_(.+)", path.stem):
        return f"step {m.group(1)}: {m.group(2)}"
    return path.stem


def build_contact_sheet(paths: list[Path], out_path: Path) -> Path | None:
    """Create a labeled grid contact sheet for quick human & VLM review."""
    thumbs: list[tuple[str, Image.Image]] = []
    for fpath in paths:
        try:
            im = Image.open(fpath).convert("RGB")
            im.thumbnail((360, 480))
            thumbs.append((_tile_label(fpath), im))
        except Exception:
            continue
    if not thumbs:
        return None

    cols = min(len(thumbs), 3 if len(thumbs) <= 6 else 5)
    rows = (len(thumbs) + cols - 1) // cols
    cell_w = max(im.width for _, im in thumbs) + 16
    cell_h = max(im.height for _, im in thumbs) + 34
    canvas = Image.new("RGB", (cols * cell_w + 16, rows * cell_h + 16), (18, 22, 29))
    draw = ImageDraw.Draw(canvas)

    for i, (label, im) in enumerate(thumbs):
        r, c = divmod(i, cols)
        x = 16 + c * cell_w
        y = 16 + r * cell_h
        draw.rectangle([x - 2, y - 2, x + im.width + 2, y + im.height + 24], outline=(70, 82, 102), width=1)
        canvas.paste(im, (x, y + 22))
        draw.text((x + 6, y + 4), label, fill=(148, 226, 213))

    canvas.save(out_path, quality=85)
    return out_path


def build_audit_sheet(frame_paths: list[Path], screenshots: list[str], out_path: Path) -> Path | None:
    """Contact sheet of video keyframes followed by the captured step screenshots."""
    used = set(frame_paths)
    extra = [s for s in screenshots if Path(s) not in used]
    steps = select_step_shots(extra, MAX_SHEET_TILES - len(frame_paths))
    return build_contact_sheet(frame_paths + steps, out_path)
