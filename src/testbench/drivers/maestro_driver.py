"""Maestro YAML flow runner with MIUI safety flags and env injection."""

from __future__ import annotations

import subprocess
from pathlib import Path

from testbench.models import DevicePolicy


def run_maestro_flow(
    maestro_bin: str,
    serial: str,
    flow_file: Path,
    app_id: str,
    policy: DevicePolicy,
    timeout_sec: int = 180,
) -> tuple[bool, str, str]:
    """Execute a Maestro YAML flow on the target Android serial."""
    if not flow_file.exists():
        return False, "", f"Maestro flow file not found: {flow_file}"

    cmd = [maestro_bin, "--device", serial, "test"]
    for extra in policy.maestro_extra_args:
        if extra not in cmd:
            cmd.append(extra)
    cmd.extend(["-e", f"APP_ID={app_id}", str(flow_file)])

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
        )
        ok = proc.returncode == 0
        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        err = "" if ok else (stderr or stdout[-1200:] or f"Maestro exited with code {proc.returncode}")
        return ok, stdout[-4000:], err
    except subprocess.TimeoutExpired:
        return False, "", f"Maestro flow timed out after {timeout_sec}s: {flow_file.name}"
