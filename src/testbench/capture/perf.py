"""Android performance telemetry: frame jank (dumpsys gfxinfo) and memory footprint (dumpsys meminfo)."""

from __future__ import annotations

import re
import subprocess
from typing import Any


def reset_gfxinfo(adb: str, serial: str, package: str) -> None:
    """Clear frame stats before a flow starts so metrics reflect only this journey."""
    try:
        subprocess.run(
            [adb, "-s", serial, "shell", "dumpsys", "gfxinfo", package, "reset"],
            capture_output=True,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def collect_android_perf_metrics(adb: str, serial: str, package: str) -> dict[str, Any]:
    """Collect frame jank %, p95 frame time (ms), and Total PSS memory (MB) for an Android package."""
    metrics: dict[str, Any] = {}

    try:
        gfx = subprocess.run(
            [adb, "-s", serial, "shell", "dumpsys", "gfxinfo", package],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=12,
        )
        gout = gfx.stdout or ""
    except (OSError, subprocess.SubprocessError):
        gout = ""
    m_jank = re.search(r"Janky frames:\s*\d+\s*\(([\d.]+)%\)", gout)
    if m_jank:
        metrics["jank_pct"] = round(float(m_jank.group(1)), 2)
    m_p95 = re.search(r"95th percentile:\s*(\d+)ms", gout)
    if m_p95:
        metrics["frame_p95_ms"] = int(m_p95.group(1))
    m_frames = re.search(r"Total frames rendered:\s*(\d+)", gout)
    if m_frames:
        metrics["total_frames"] = int(m_frames.group(1))

    try:
        mem = subprocess.run(
            [adb, "-s", serial, "shell", "dumpsys", "meminfo", package],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=12,
        )
        mout = mem.stdout or ""
    except (OSError, subprocess.SubprocessError):
        mout = ""
    m_pss = re.search(r"TOTAL PSS:\s*(\d+)", mout) or re.search(r"TOTAL\s+(\d+)\s+\d+", mout)
    if m_pss:
        metrics["mem_pss_mb"] = round(int(m_pss.group(1)) / 1024.0, 1)

    return metrics
