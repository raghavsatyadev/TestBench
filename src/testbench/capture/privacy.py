"""Optional privacy masking (Gaussian blur) for screenshots, contact sheets, and recordings of sensitive apps."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

from PIL import Image, ImageFilter

from testbench.audit.a11y_audit import redact_a11y_result
from testbench.audit.keyframes import build_audit_sheet
from testbench.models import FlowRunResult, VideoVerdict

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
    finally:
        tmp.unlink(missing_ok=True)
    return False


def _quarantine_file(src: Path, quarantine_dir: Path, prefix: str) -> Path | None:
    if not src.is_file():
        return None
    quarantine_dir.mkdir(parents=True, exist_ok=True)
    parent_tag = src.parent.name if src.parent.name.startswith("pass_") else "root"
    dst = quarantine_dir / f"{prefix}_{parent_tag}_{src.name}"
    if dst.exists():
        stem, suf = dst.stem, dst.suffix
        i = 1
        while (quarantine_dir / f"{stem}_{i}{suf}").exists():
            i += 1
        dst = quarantine_dir / f"{stem}_{i}{suf}"
    shutil.move(str(src), str(dst))
    return dst


_SAFE_ERROR_PREFIXES = (
    "Visual baseline regression:",
    "Privacy redaction failed (artifacts withheld):",
    "Phase C audit failed:",
)
_TRUNCATE_ERROR_PREFIXES = (
    "[VIDEO AUDIT FAILED]",
    "[FALSE GREEN CAUGHT BY VIDEO AUDIT]",
)


def redact_result_text(
    result: FlowRunResult,
    allowed_expectations: Iterable[str] | None = None,
    *,
    keep_safe_diagnosis: bool = False,
) -> None:
    """Scrub on-screen/log/stdout/error/video-audit text from a FlowRunResult for privacy-blurred flows."""
    redact_a11y_result(result.a11y_audit)
    if result.diagnosis is not None:
        result.diagnosis.key_log_excerpt = ""
        if not keep_safe_diagnosis:
            result.diagnosis.what_user_tried = (
                f"Run '{result.flow_name}' ({result.journey} journey) on {result.device_name}."
            )
            result.diagnosis.what_happened = (
                f"Journey ended with status {result.final_verdict.value} (details withheld for privacy)."
            )
            result.diagnosis.why_in_layman_terms = "Failure details withheld for privacy."
            result.diagnosis.suspected_component = result.project_id
            result.diagnosis.suggested_fix = "Review this flow locally without sharing unredacted output."
    va = result.video_audit
    if va.summary:
        if (
            va.verdict == VideoVerdict.SKIPPED
            and va.model_used == "deterministic-frame-check"
            and "Not verified" in va.summary
        ):
            va.summary = "Not verified (VLM skipped; details withheld for privacy)."
        else:
            va.summary = f"Video audit {va.verdict.value.lower()} (details withheld for privacy)."
    allowed = {e.strip() for e in (allowed_expectations or ()) if e and e.strip()}
    va.matched_expectations = [x for x in va.matched_expectations if x.strip() in allowed]
    va.missed_expectations = [x for x in va.missed_expectations if x.strip() in allowed]
    for fnd in va.findings:
        fnd.observation = "[withheld for privacy]"
    if result.runner_stdout:
        result.runner_stdout = "[withheld for privacy]"
    if result.error_message:
        kept_lines: list[str] = []
        had_raw = False
        for ln in result.error_message.splitlines():
            trunc_match = next((p for p in _TRUNCATE_ERROR_PREFIXES if ln.startswith(p)), None)
            if trunc_match is not None:
                kept_lines.append(trunc_match)
            elif ln.startswith(_SAFE_ERROR_PREFIXES):
                kept_lines.append(ln)
            elif ln.strip() == "[withheld for privacy]":
                had_raw = True
            elif ln.strip():
                had_raw = True
        if had_raw:
            kept_lines.insert(0, "[withheld for privacy]")
        result.error_message = "\n".join(kept_lines)
    for heal in result.healed_selectors:
        heal.new_target = "[withheld for privacy]"
        heal.yaml_suggestion = ""
        heal.reason = ""
    for sr in result.step_records:
        if sr.healed_to:
            sr.healed_to = "[withheld for privacy]"


def quarantine_artifacts_dir(artifacts_dir: Path, quarantine_dir: Path, prefix: str) -> list[Path]:
    """Quarantine every file under artifacts_dir (or its flow parent if pass_N) so nothing unredacted leaks.

    Returns any file paths that could neither be moved nor deleted (e.g. still locked by a process).
    """
    root = artifacts_dir.parent if artifacts_dir.name.startswith("pass_") else artifacts_dir
    if not root.exists():
        return []
    failed: list[Path] = []
    for fpath in list(root.rglob("*")):
        if fpath.is_file():
            try:
                _quarantine_file(fpath, quarantine_dir, prefix)
            except Exception as move_exc:
                try:
                    fpath.unlink(missing_ok=True)
                except Exception as del_exc:
                    failed.append(fpath)
                    print(
                        f"[privacy] WARNING: failed to quarantine or delete {fpath}: move={move_exc}; unlink={del_exc}",
                        file=sys.stderr,
                    )
    return failed


def withhold_all_flow_artifacts(
    result: FlowRunResult,
    artifacts_dir: Path,
    quarantine_dir: Path,
    reason: str,
    allowed_expectations: Iterable[str] | None = None,
) -> None:
    """Emergency fallback when redaction fails: quarantine every file under artifacts_dir so nothing leaks."""
    prefix = f"{result.project_id}_{result.flow_id}_withheld"
    failed = quarantine_artifacts_dir(artifacts_dir, quarantine_dir, prefix)
    redact_result_text(result, allowed_expectations=allowed_expectations)
    result.screenshots = []
    for sr in result.step_records:
        sr.screenshot_path = None
    result.video_file = None
    result.ui_dump_file = None
    result.component_log_file = None
    result.component_log_lines = 0
    result.video_audit.keyframes = []
    result.video_audit.contact_sheet = None
    result.privacy_blurred = True
    result.video_privacy_blurred = True
    result.artifact_audit.status = "ISSUES_FOUND"
    result.artifact_audit.issues.append(f"Redaction failed ({reason}); all unredacted artifacts withheld.")
    if failed:
        names = ", ".join(p.name for p in failed[:5])
        result.artifact_audit.issues.append(
            f"Quarantine failed for {len(failed)} locked file(s): {names}"
        )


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
    prefix = f"{result.project_id}_{result.flow_id}"

    # Withhold raw UI dumps and component logs (including all retry passes) so screen text never leaks
    for xml_path in list(root.rglob("*.xml")):
        _quarantine_file(xml_path, quarantine_dir, prefix)
    result.ui_dump_file = None
    for log_path in list(root.rglob("*.log")):
        _quarantine_file(log_path, quarantine_dir, prefix)
    if result.component_log_file:
        log_p = Path(result.component_log_file)
        if log_p.is_file():
            _quarantine_file(log_p, quarantine_dir, prefix)
    result.component_log_file = None
    result.component_log_lines = 0

    was_blurred = result.privacy_blurred
    images = [p for ext in ("*.png", "*.jpg") for p in root.rglob(ext) if p.name != _SHEET_NAME]
    # Re-audits must not blur twice; freshly extracted keyframes (or any kf_* on an unblurred run) still need it
    targets = [
        p for p in images
        if (p.name.startswith("kf_") and (fresh_keyframes or not was_blurred))
        or (not p.name.startswith("kf_") and not was_blurred)
    ]
    failed_images: set[Path] = set()
    for p in targets:
        if not blur_sensitive_regions(p):
            kept = _quarantine_file(p, quarantine_dir, f"{prefix}_img")
            failed_images.add(p.resolve())
            result.artifact_audit.status = "ISSUES_FOUND"
            result.artifact_audit.issues.append(
                f"Image blur failed for {p.name}; unredacted file withheld to {kept}"
            )
    if failed_images:
        result.screenshots = [s for s in result.screenshots if Path(s).resolve() not in failed_images]
        for sr in result.step_records:
            if sr.screenshot_path and Path(sr.screenshot_path).resolve() in failed_images:
                sr.screenshot_path = None
        result.video_audit.keyframes = [
            k for k in result.video_audit.keyframes if Path(k).resolve() not in failed_images
        ]
    result.privacy_blurred = True
    sheet = result.video_audit.contact_sheet
    sheet_resolved = Path(sheet).resolve() if sheet else None
    if sheet and (targets or fresh_keyframes or not was_blurred):
        frames = [Path(k) for k in result.video_audit.keyframes if Path(k).exists()]
        built = build_audit_sheet(frames, result.screenshots, Path(sheet))
        if built is None:
            Path(sheet).unlink(missing_ok=True)
            result.video_audit.contact_sheet = None
            sheet_resolved = None
    # Remove any other on-disk contact_sheet.jpg (e.g., created before audit_result threw, or from retry passes)
    if fresh_keyframes or not was_blurred:
        for disk_sheet in list(root.rglob(_SHEET_NAME)):
            if sheet_resolved is None or disk_sheet.resolve() != sheet_resolved:
                disk_sheet.unlink(missing_ok=True)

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
        kept = _quarantine_file(video, quarantine_dir, f"{prefix}_{i}")
        if video == current:
            result.video_file = None
        result.artifact_audit.status = "ISSUES_FOUND"
        result.artifact_audit.issues.append(f"Video blur failed; unredacted recording moved to {kept}")
    result.video_privacy_blurred = True
