"""Export showcase media (Light/Dark JPGs, walkthrough MP4 + poster) for portfolio and README use."""

from __future__ import annotations

import re
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps, ImageStat

from testbench.models import FlowRunResult, FlowSpec, ShowcaseExportResult


SHOT_SIZE = (420, 938)
VIDEO_W, VIDEO_H = 380, 854
JPG_QUALITY = 84
_STEP_RE = re.compile(r"^step_(\d+)_")

Theme = Literal["light", "dark"]


def _detect_theme(img: Image.Image) -> Theme:
    """Classify a screenshot by mean grayscale brightness."""
    return "light" if ImageStat.Stat(img.convert("L")).mean[0] >= 128 else "dark"


def _step_number(path: Path) -> int | None:
    m = _STEP_RE.match(path.name)
    return int(m.group(1)) if m else None


def _existing_pngs(paths: list[str]) -> list[Path]:
    return [p for p in map(Path, paths) if p.suffix.lower() == ".png" and p.is_file()]


def _marked_step_shots(flow: FlowSpec, result: FlowRunResult) -> list[tuple[int, Path]]:
    """Screenshots of steps tagged `showcase: true`, matched by step record, then by filename."""
    shots = _existing_pngs(result.screenshots)
    picked: list[tuple[int, Path]] = []
    for idx, step in enumerate(flow.steps, start=1):
        if not step.showcase:
            continue
        recorded = _existing_pngs(
            [r.screenshot_path for r in result.step_records if r.index == idx and r.screenshot_path]
        )
        matches = recorded or [p for p in shots if _step_number(p) == idx]
        if matches:
            picked.append((idx, matches[-1]))
    return picked


def _representative_shots(flow: FlowSpec, result: FlowRunResult) -> list[tuple[int, Path]]:
    """Final screenshot, plus the latest one in the other theme if the flow showed both."""
    shots = _existing_pngs(result.screenshots)
    if not shots:
        return []
    final = next((p for p in reversed(shots) if p.name == "final_screen.png"), shots[-1])
    final_step = len(flow.steps) + 1
    picked = [(_step_number(final) or final_step, final)]
    try:
        with Image.open(final) as img:
            final_theme = _detect_theme(img)
    except OSError:
        return picked
    for path in reversed(shots):
        if path == final:
            continue
        try:
            with Image.open(path) as img:
                theme = _detect_theme(img)
        except OSError:
            continue
        if theme != final_theme:
            picked.insert(0, (_step_number(path) or final_step, path))
            break
    return picked


def _export_screenshots(flow: FlowSpec, picked: list[tuple[int, Path]], out_dir: Path) -> list[str]:
    written: list[str] = []
    multiple = len(picked) > 1
    for number, src in picked:
        try:
            with Image.open(src) as img:
                fitted = ImageOps.fit(img.convert("RGB"), SHOT_SIZE, method=Image.Resampling.LANCZOS)
            theme = _detect_theme(fitted) if flow.showcase_theme == "auto" else flow.showcase_theme
            stem = f"{flow.id}_step{number}_{theme}" if multiple else f"{flow.id}_{theme}"
            dst = out_dir / f"{stem}.jpg"
            fitted.save(dst, "JPEG", quality=JPG_QUALITY, optimize=True)
            written.append(str(dst))
        except OSError:
            continue
    return written


def _run_ffmpeg(cmd: list[str], timeout_sec: int) -> bool:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout_sec).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _transcode_walkthrough(src: Path, dst: Path, ffmpeg_bin: str) -> bool:
    tmp_out = dst.with_suffix(".tmp.mp4")
    scale_pad = (
        f"scale={VIDEO_W}:{VIDEO_H}:force_original_aspect_ratio=decrease,"
        f"pad={VIDEO_W}:{VIDEO_H}:(ow-iw)/2:(oh-ih)/2:black"
    )
    ok = _run_ffmpeg(
        [
            ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(src),
            "-vf", scale_pad,
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "24", "-preset", "medium",
            "-an", "-movflags", "+faststart",
            str(tmp_out),
        ],
        timeout_sec=240,
    )
    if ok and tmp_out.is_file() and tmp_out.stat().st_size > 0:
        tmp_out.replace(dst)
        return True
    tmp_out.unlink(missing_ok=True)
    return False


def _extract_poster(video: Path, dst: Path, ffmpeg_bin: str) -> bool:
    """Grab the frame at ~1s (0s for very short clips) and save it as JPG."""
    with tempfile.TemporaryDirectory(prefix="tb_poster_") as td:
        frame = Path(td) / "frame.png"
        for sec in ("1", "0"):
            _run_ffmpeg(
                [ffmpeg_bin, "-y", "-loglevel", "error", "-ss", sec, "-i", str(video),
                 "-frames:v", "1", "-update", "1", str(frame)],
                timeout_sec=30,
            )
            if frame.is_file() and frame.stat().st_size > 0:
                try:
                    with Image.open(frame) as img:
                        img.convert("RGB").save(dst, "JPEG", quality=JPG_QUALITY, optimize=True)
                    return True
                except OSError:
                    return False
    return False


def export_showcase_media(
    flow: FlowSpec,
    result: FlowRunResult,
    output_root: Path,
    ffmpeg_bin: str = "ffmpeg",
    force: bool = False,
) -> ShowcaseExportResult:
    """Export compressed screenshots and walkthrough video for showcase-tagged flows/steps."""
    if not (force or flow.showcase or any(s.showcase for s in flow.steps)):
        return ShowcaseExportResult(exported=False)

    dev_tag = re.sub(r"[^A-Za-z0-9_-]+", "_", (result.device_name or result.device_serial or "default").strip()).strip("_") or "default"
    out_dir = output_root / flow.project_id / dev_tag
    out_dir.mkdir(parents=True, exist_ok=True)

    picked = _marked_step_shots(flow, result)
    if not picked and (flow.showcase or force):
        picked = _representative_shots(flow, result)
    export = ShowcaseExportResult(
        exported=True,
        output_dir=str(out_dir),
        screenshots=_export_screenshots(flow, picked, out_dir),
    )

    src_video = Path(result.video_file) if result.video_file else None
    if src_video and src_video.is_file():
        video = out_dir / f"{flow.id}_walkthrough.mp4"
        if _transcode_walkthrough(src_video, video, ffmpeg_bin):
            export.video_path = str(video)
            poster = out_dir / f"{flow.id}_poster.jpg"
            if _extract_poster(video, poster, ffmpeg_bin):
                export.poster_path = str(poster)
    return export
