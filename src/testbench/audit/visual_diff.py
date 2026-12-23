"""Visual baseline regression diffing using Pillow (normalized pixel diff + red highlight overlay)."""

from __future__ import annotations

import shutil
from pathlib import Path

from PIL import Image, ImageChops

from testbench.models import FlowRunResult, FlowSpec, VisualDiffResult


def compare_with_baseline(
    baselines_root: Path,
    flow: FlowSpec,
    result: FlowRunResult,
    artifacts_dir: Path,
    update_baselines: bool = False,
) -> VisualDiffResult:
    """Compare the flow's final screenshot against its stored baseline and emit a side-by-side diff PNG."""
    if not result.screenshots:
        return VisualDiffResult(status="SKIPPED", threshold_pct=flow.visual_diff_threshold_pct)

    current_path = Path(result.screenshots[-1])
    if not current_path.exists():
        return VisualDiffResult(status="SKIPPED", threshold_pct=flow.visual_diff_threshold_pct)

    safe_dev = "".join(c if c.isalnum() or c in "-_" else "_" for c in result.device_serial)
    baseline_path = baselines_root / result.project_id / flow.id / f"{safe_dev}.png"

    if update_baselines:
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(current_path, baseline_path)
        return VisualDiffResult(
            status="BASELINE_CREATED",
            diff_pct=0.0,
            threshold_pct=flow.visual_diff_threshold_pct,
            baseline_path=str(baseline_path),
        )

    if not baseline_path.exists():
        return VisualDiffResult(
            status="NO_BASELINE",
            threshold_pct=flow.visual_diff_threshold_pct,
            baseline_path=str(baseline_path),
        )

    try:
        base_img = Image.open(baseline_path).convert("RGB")
        cur_img = Image.open(current_path).convert("RGB")
        if cur_img.size != base_img.size:
            return VisualDiffResult(
                status="REGRESSION",
                diff_pct=100.0,
                threshold_pct=flow.visual_diff_threshold_pct,
                baseline_path=str(baseline_path),
                message=(
                    f"Size differs: baseline {base_img.size[0]}x{base_img.size[1]} "
                    f"vs current {cur_img.size[0]}x{cur_img.size[1]}"
                ),
            )

        # Mask top 5% status bar (clock/battery/wifi change every minute!)
        w, h = base_img.size
        crop_box = (0, int(h * 0.05), w, h)
        b_crop = base_img.crop(crop_box)
        c_crop = cur_img.crop(crop_box)

        diff = ImageChops.difference(b_crop, c_crop)
        gray = diff.convert("L")
        # Count pixels changed by > 24 intensity levels (ignores minor anti-aliasing/compression jitter)
        hist = gray.histogram()
        total_px = max(1, sum(hist))
        changed_px = sum(hist[25:])
        diff_pct = round(100.0 * changed_px / total_px, 2)

        diff_out = artifacts_dir / "visual_diff.png"
        if diff_pct > 0.5:
            _save_side_by_side_diff(b_crop, c_crop, gray, diff_out)

        status = "REGRESSION" if diff_pct > flow.visual_diff_threshold_pct else "MATCH"
        return VisualDiffResult(
            status=status,
            diff_pct=diff_pct,
            threshold_pct=flow.visual_diff_threshold_pct,
            baseline_path=str(baseline_path),
            diff_image_path=str(diff_out) if diff_out.exists() else None,
        )
    except Exception as exc:
        return VisualDiffResult(
            status="ERROR",
            threshold_pct=flow.visual_diff_threshold_pct,
            baseline_path=str(baseline_path),
            message=f"Visual diff error: {exc}",
        )


def _save_side_by_side_diff(base: Image.Image, cur: Image.Image, gray_diff: Image.Image, out_path: Path) -> None:
    """Write a compact 3-panel (Baseline | Current | Highlighted Diff) PNG."""
    thumb_w = 320
    scale = thumb_w / max(1, base.width)
    thumb_h = max(1, int(base.height * scale))

    b_s = base.resize((thumb_w, thumb_h), Image.Resampling.BILINEAR)
    c_s = cur.resize((thumb_w, thumb_h), Image.Resampling.BILINEAR)
    g_s = gray_diff.resize((thumb_w, thumb_h), Image.Resampling.BILINEAR)

    # Red overlay over changed pixels
    red = Image.new("RGB", (thumb_w, thumb_h), (248, 81, 73))
    mask = g_s.point(lambda p: 200 if p > 24 else 0)
    overlay = Image.composite(red, c_s, mask)

    canvas = Image.new("RGB", (thumb_w * 3 + 16, thumb_h + 8), (18, 22, 29))
    canvas.paste(b_s, (4, 4))
    canvas.paste(c_s, (thumb_w + 8, 4))
    canvas.paste(overlay, (thumb_w * 2 + 12, 4))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path)
