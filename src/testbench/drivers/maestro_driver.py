"""Maestro YAML flow runner with MIUI safety flags and env injection."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from testbench.models import DevicePolicy
from testbench.proc_util import run_with_timeout


def _resolve_maestro_bin(maestro_bin: str) -> str:
    """Resolve `maestro` on Windows where the launcher is `maestro.bat` / `maestro.cmd`."""
    resolved = shutil.which(maestro_bin)
    if resolved:
        return resolved
    for ext in (".bat", ".cmd", ".exe"):
        cand = shutil.which(maestro_bin + ext)
        if cand:
            return cand
    return maestro_bin


def run_maestro_flow(
    maestro_bin: str,
    serial: str,
    flow_file: Path,
    app_id: str,
    policy: DevicePolicy,
    timeout_sec: int = 180,
    adb_bin: str = "adb",
) -> tuple[bool, str, str]:
    """Execute a Maestro YAML flow on the target Android serial."""
    if not flow_file.exists():
        return False, "", f"Maestro flow file not found: {flow_file}"

    exe = _resolve_maestro_bin(maestro_bin)
    cmd = [exe, "--device", serial, "test"]
    for extra in policy.maestro_extra_args:
        if extra not in cmd:
            cmd.append(extra)
    cmd.extend(["-e", f"APP_ID={app_id}", str(flow_file)])

    try:
        rc, out, err_s, timed_out = run_with_timeout(cmd, shell=False, timeout_sec=timeout_sec)
        if timed_out:
            return False, "", f"Maestro flow timed out after {timeout_sec}s: {flow_file.name}"
        ok = rc == 0
        stdout = out.strip()
        stderr = err_s.strip()
        err = "" if ok else (stderr or stdout[-1200:] or f"Maestro exited with code {rc}")
        return ok, stdout[-4000:], err
    finally:
        # Release Maestro's UiAutomation service so subsequent uiautomator / AndroidWorld flows never fail
        for pkg in ("dev.mobile.maestro", "dev.mobile.maestro.test"):
            try:
                subprocess.run([adb_bin, "-s", serial, "shell", "am", "force-stop", pkg], capture_output=True, timeout=6)
            except Exception:
                pass
