"""Artifact integrity validator: reviews recorded videos, screenshots, and logs for EVERY flow (pass or fail)."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from PIL import Image, ImageStat

from testbench.models import ArtifactAuditResult, FlowRunResult, FlowSpec, Verdict

VISUAL_SURFACES = {"android", "desktop", "web", "paired"}


def frame_health_check(img_path: Path) -> tuple[bool, str]:
    """Check a single image/video frame for blankness or oversized grey canvas padding."""
    try:
        im = Image.open(img_path).convert("RGB")
    except Exception as exc:
        return False, f"Unreadable image ({exc})"

    w, h = im.size
    if w < 160 or h < 160:
        return False, f"Frame too small ({w}x{h})"

    # Downscale for fast pixel statistics
    sample = im.resize((min(w, 240), min(h, 480)))
    stat = ImageStat.Stat(sample)
    avg_std = sum(stat.stddev) / 3.0
    if avg_std < 3.0:
        return False, f"Blank or single-color frame (std={avg_std:.1f})"

    # Detect Playwright/Chromium screencast #808080 grey padding canvas (require near-zero variance)
    raw = sample.tobytes()
    total_px = len(raw) // 3
    grey_vals: list[int] = []
    for i in range(0, len(raw), 3):
        r, g, b = raw[i], raw[i + 1], raw[i + 2]
        if abs(r - g) <= 4 and abs(g - b) <= 4 and 115 <= r <= 165:
            grey_vals.append(r)
    grey_ratio = len(grey_vals) / max(1, total_px)
    if grey_ratio >= 0.45:
        mean_g = sum(grey_vals) / len(grey_vals)
        var_g = sum((v - mean_g) ** 2 for v in grey_vals) / len(grey_vals)
        if var_g < 9.0:
            return False, f"Grey canvas padding glitch ({grey_ratio:.0%} uniform grey)"
    return True, "ok"


def _probe_video(mp4_path: Path, ffprobe_bin: str = "ffprobe") -> dict[str, Any] | None:
    try:
        proc = subprocess.run(
            [
                ffprobe_bin, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height,codec_name,pix_fmt,duration,nb_frames",
                "-show_entries", "format=duration",
                "-of", "json", str(mp4_path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout)
        streams = data.get("streams") or []
        if not streams:
            return None
        st = streams[0]
        dur = float(st.get("duration") or (data.get("format") or {}).get("duration") or 0.0)
        return {
            "width": int(st.get("width") or 0),
            "height": int(st.get("height") or 0),
            "codec": str(st.get("codec_name") or ""),
            "pix_fmt": str(st.get("pix_fmt") or ""),
            "duration": dur,
            "nb_frames": int(st.get("nb_frames") or 0) if str(st.get("nb_frames") or "").isdigit() else 0,
        }
    except Exception:
        return None


def _extract_sample_frame(mp4_path: Path, sec: float, out_png: Path, ffmpeg_bin: str = "ffmpeg", near_end: bool = False) -> bool:
    cmd = [
        ffmpeg_bin, "-y", "-loglevel", "error",
        "-ss", f"{max(0.0, sec):.2f}",
        "-i", str(mp4_path),
        "-vf", "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709",
        "-frames:v", "1",
        str(out_png),
    ]
    proc = subprocess.run(cmd, capture_output=True, timeout=20)
    if proc.returncode == 0 and out_png.exists() and out_png.stat().st_size > 256:
        return True
    if near_end:
        # VFR recordings (e.g. scrcpy on static screens) may have last frame >0.15s before container EOF
        fallback = [
            ffmpeg_bin, "-y", "-loglevel", "error",
            "-sseof", "-2.0",
            "-i", str(mp4_path),
            "-vf", "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709",
            "-update", "1",
            str(out_png),
        ]
        proc2 = subprocess.run(fallback, capture_output=True, timeout=20)
        return proc2.returncode == 0 and out_png.exists() and out_png.stat().st_size > 256
    return False


def validate_flow_artifacts(
    flow: FlowSpec,
    result: FlowRunResult,
    ffmpeg_bin: str = "ffmpeg",
    capture_attempts: int = 1,
) -> ArtifactAuditResult:
    """Validate video, screenshots, and logs for ANY flow (pass or fail) to catch recording issues."""
    if result.final_verdict == Verdict.SKIPPED:
        return ArtifactAuditResult(status="SKIPPED", capture_attempts=capture_attempts)

    issues: list[str] = []
    is_visual = flow.target_surface in VISUAL_SURFACES
    video_ok: bool | None = None
    screenshots_ok: bool | None = None
    logs_ok: bool | None = None

    # 1. Check logs (every flow)
    log_path = Path(result.component_log_file) if result.component_log_file else None
    if not log_path or not log_path.exists():
        logs_ok = False
        issues.append("Component log file was not saved.")
    elif is_visual and result.component_log_lines < 1:
        logs_ok = False
        issues.append("Component log is empty (0 lines captured).")
    else:
        logs_ok = True

    if is_visual:
        # 2. Check screenshots
        valid_shots = [Path(s) for s in result.screenshots if Path(s).exists()]
        if not valid_shots:
            screenshots_ok = False
            issues.append("No screenshots were captured for this visual journey.")
        else:
            bad_shot_reasons: list[str] = []
            for sp in valid_shots:
                ok_s, reason_s = frame_health_check(sp)
                if not ok_s:
                    bad_shot_reasons.append(f"{sp.name}: {reason_s}")
            if bad_shot_reasons:
                screenshots_ok = False
                issues.append("Screenshot quality issue — " + "; ".join(bad_shot_reasons[:2]))
            else:
                screenshots_ok = True

        # 3. Check video recording
        vid_path = Path(result.video_file) if result.video_file else None
        if not vid_path or not vid_path.exists() or vid_path.stat().st_size < 8192:
            video_ok = False
            issues.append("Video recording missing or empty (< 8 KB).")
        else:
            ffprobe_bin = str(Path(ffmpeg_bin).with_name("ffprobe.exe")) if Path(ffmpeg_bin).is_file() else "ffprobe"
            meta = _probe_video(vid_path, ffprobe_bin=ffprobe_bin)
            if not meta:
                video_ok = False
                issues.append("Video file is unreadable by ffprobe.")
            elif meta["width"] < 200 or meta["height"] < 200:
                video_ok = False
                issues.append(f"Video dimensions too small ({meta['width']}x{meta['height']}).")
            elif meta["duration"] < 0.5:
                video_ok = False
                issues.append(f"Video too short ({meta['duration']:.2f}s).")
            else:
                # Inspect exact frame 0 (0.0s), middle, and near-end frames for blank or grey canvas glitches
                dur = meta["duration"]
                timestamps = [0.0, max(0.2, dur * 0.5), max(0.2, dur - min(0.8, dur * 0.1))]
                frame_problems: list[str] = []
                with tempfile.TemporaryDirectory(prefix="tb_vid_val_") as td:
                    for idx, ts in enumerate(timestamps):
                        fp = Path(td) / f"f_{idx}.png"
                        if not _extract_sample_frame(
                            vid_path, ts, fp, ffmpeg_bin=ffmpeg_bin, near_end=(idx == 2)
                        ):
                            frame_problems.append(f"could not decode frame at {ts:.1f}s")
                            continue
                        ok_f, reason_f = frame_health_check(fp)
                        if not ok_f:
                            frame_problems.append(f"at {ts:.1f}s: {reason_f}")
                if frame_problems:
                    video_ok = False
                    issues.append("Video frame defect — " + "; ".join(frame_problems[:2]))
                else:
                    video_ok = True

    status = "ISSUES_FOUND" if issues else "OK"
    return ArtifactAuditResult(
        status=status,
        capture_attempts=capture_attempts,
        video_ok=video_ok,
        screenshots_ok=screenshots_ok,
        logs_ok=logs_ok,
        issues=issues,
    )
