"""Optional privacy masking (Gaussian blur) for screenshots/contact sheets of sensitive apps."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageFilter


def blur_sensitive_regions(image_path: Path, radius: float = 12.0) -> bool:
    """Apply Gaussian blur to the central content band (preserving top/bottom chrome) for PII-sensitive flows."""
    if not image_path.exists():
        return False
    try:
        im = Image.open(image_path).convert("RGB")
        w, h = im.size
        # Keep top 16% (app bar/status) and bottom 12% (nav bar) crisp so layout & errors remain readable;
        # blur central personal-data area (cards, emails, resume text, secrets).
        box = (int(w * 0.04), int(h * 0.16), int(w * 0.96), int(h * 0.88))
        region = im.crop(box).filter(ImageFilter.GaussianBlur(radius=radius))
        im.paste(region, box)
        im.save(image_path)
        return True
    except Exception:
        return False
