"""Optional privacy masking (Gaussian blur) for screenshots, contact sheets, and recordings of sensitive apps."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from PIL import Image, ImageFilter

from testbench.audit.keyframes import build_audit_sheet
from testbench.models import FlowRunResult

# Keep top 16% (app bar/status) and bottom 12% (nav bar) crisp so layout & errors remain readable;
# blur the full width between them (personal data reaches the right edge on wide layouts).
BAND_TOP, BAND_BOTTOM = 0.16, 0.88
_SHEET_NAME = "contact_sheet.jpg"


def _radius(width: int, height: int) -> float:
    return max(12.0, min(width, height) * 0.02)


def blur_sensitive_regions(image_path: Path) -> bool:
    """Apply Gaussian blur to the central content band for PII-sensitive flows."""
    if not image_path.exists():
        return False
    try:
        im = Image.open(image_path).convert("RGB")
        w, h = im.size
        box = (0, int(h * BAND_TOP), w, int(h * BAND_BOTTOM))
        region = im.crop(box).filter(ImageFilter.GaussianBlur(radius=_radius(w, h)))
        im.paste(region, box)
        im.save(image_path)
        return True
    except Exception:
        return False


def blur_video(src: Path, dst: Path, ffmpeg_bin: str = "ffmpeg") -> bool:
    """Blur the same central band across every frame of `src` into an H.264 MP4 at `dst`."""
    ffprobe = str(Path(ffmpeg_bin).with_name("ffprobe.exe")) if Path(ffmpeg_bin).exists() else "ffprobe"
    tmp = dst.with_name(dst.stem + ".blur.mp4")
    try:
        probe = subprocess.run(
            [
                ffprobe, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height", "-of", "csv=p=0:s=x", str(src),
            ],
            capture_output=True, text=True, timeout=15,
        )
        w, h = map(int, probe.stdout.strip().split("x")[:2])
        top = int(h * BAND_TOP) // 2 * 2
        band = (int(h * BAND_BOTTOM) - top) // 2 * 2
        graph = (
            "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709,split[base][tmp];"
            f"[tmp]crop=iw:{band}:0:{top},gblur=sigma={_radius(w, h):.1f}:steps=3[band];"
            f"[base][band]overlay=0:{top},scale=trunc(iw/2)*2:trunc(ih/2)*2"
        )
        proc = subprocess.run(
            [
                ffmpeg_bin, "-y", "-loglevel", "error", "-i", str(src),
                "-filter_complex", graph, "-an",
                "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", str(tmp),
            ],
            capture_output=True, timeout=600,
        )
        if proc.returncode == 0 and tmp.exists() and tmp.stat().st_size > 1024:
            tmp.replace(dst)
            return True
    except Exception:
        pass
    tmp.unlink(missing_ok=True)
    return False


def redact_flow_artifacts(
    result: FlowRunResult,
    artifacts_dir: Path,
    fresh_keyframes: bool,
    with_video: bool,
    quarantine_dir: Path,
    ffmpeg_bin: str = "ffmpeg",
) -> None:
    """Blur everything a flow saved (retry passes included). Run only AFTER the blind audit and baseline diff."""
    root = artifacts_dir.parent if artifacts_dir.name.startswith("pass_") else artifacts_dir
    images = [p for ext in ("*.png", "*.jpg") for p in root.rglob(ext) if p.name != _SHEET_NAME]
    # Re-audits must not blur twice; freshly extracted keyframes still need it
    targets = [
        p for p in images
        if (p.name.startswith("kf_") and fresh_keyframes)
        or (not p.name.startswith("kf_") and not result.privacy_blurred)
    ]
    for p in targets:
        blur_sensitive_regions(p)
    result.privacy_blurred = True
    sheet = result.video_audit.contact_sheet
    if targets and sheet:
        frames = [Path(k) for k in result.video_audit.keyframes]
        build_audit_sheet(frames, result.screenshots, Path(sheet))

    if not with_video or result.video_privacy_blurred:
        return
    current = Path(result.video_file) if result.video_file else None
    videos = [p for ext in ("*.mp4", "*.webm") for p in root.rglob(ext)]
    failed: list[Path] = []
    for video in videos:
        if video.suffix == ".webm" and video != current:
            video.unlink(missing_ok=True)  # raw screencast already transcoded to recording.mp4
            continue
        out = video.with_suffix(".mp4")
        if not blur_video(video, out, ffmpeg_bin):
            failed.append(video)
        elif video == current:
            result.video_file = str(out)
            if out != video:
                video.unlink(missing_ok=True)
    # Never leave an unredacted recording in the LAN-served reports folder
    for i, video in enumerate(failed):
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        kept = quarantine_dir / f"{result.project_id}_{result.flow_id}_{i}{video.suffix}"
        shutil.move(str(video), str(kept))
        if video == current:
            result.video_file = None
        result.artifact_audit.status = "ISSUES_FOUND"
        result.artifact_audit.issues.append(f"Video blur failed; unredacted recording moved to {kept}")
    result.video_privacy_blurred = True
