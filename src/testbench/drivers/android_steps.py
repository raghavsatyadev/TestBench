"""Declarative Android step executor powered by AndroidWorld MCP + SafeAndroidController."""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

from testbench.controllers.android_world import AndroidWorldClient
from testbench.controllers.mobly_android import SafeAndroidController
from testbench.models import FlowSpec


def find_text_bounds_center(ui_text: str, target: str) -> tuple[int, int] | None:
    """Find center (x, y) of a node matching text/content-desc in uiautomator XML or AndroidWorld tree."""
    needle = target.lower()
    for line in ui_text.splitlines():
        if needle not in line.lower():
            continue
        m = re.search(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]", line)
        if m:
            x1, y1, x2, y2 = map(int, m.groups())
            return (x1 + x2) // 2, (y1 + y2) // 2
    return None


def run_androidworld_steps(
    aw: AndroidWorldClient,
    ctrl: SafeAndroidController,
    app_id: str,
    flow: FlowSpec,
    shots_dir: Path,
) -> tuple[bool, str, str, list[str], dict[str, object]]:
    """Execute declarative Android steps via AndroidWorld MCP + ADB."""
    shots: list[str] = []
    trace: list[str] = []
    metrics: dict[str, object] = {}

    for idx, step in enumerate(flow.steps, start=1):
        act = step.action.lower()
        if act == "launch":
            comp = aw._resolve_launcher_component(ctrl.serial, app_id)
            if comp:
                launch_ms = ctrl.measure_launch_ms(app_id, comp)
                if launch_ms is not None:
                    metrics["launch_ms"] = launch_ms
                trace.append(f"Step {idx}: launch {comp} ({launch_ms}ms)")
            else:
                if not aw.open_app(ctrl.serial, app_id):
                    return False, "\n".join(trace), f"Failed to launch {app_id}", shots, metrics
                trace.append(f"Step {idx}: launch {app_id}")
            time.sleep(2.2)
        elif act == "wait":
            time.sleep(float(step.value or 1.5))
            trace.append(f"Step {idx}: wait {step.value or 1.5}s")
        elif act == "assert_ui_text":
            dump = aw.get_ui_dump(ctrl.serial, shots_dir / f"step_{idx:02d}_ui.xml")
            needles = [n.strip() for n in (step.value or "").split("|") if n.strip()]
            if needles and not any(n.lower() in dump.lower() for n in needles):
                return False, "\n".join(trace), f"Step {idx}: None of {needles} found in UI tree", shots, metrics
            trace.append(f"Step {idx}: verified UI contains one of {needles}")
        elif act == "assert_foreground":
            proc = subprocess.run(
                [ctrl.adb, "-s", ctrl.serial, "shell", "dumpsys", "activity", "activities"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            )
            if app_id not in (proc.stdout or ""):
                return False, "\n".join(trace), f"Step {idx}: {app_id} is not running in foreground", shots, metrics
            trace.append(f"Step {idx}: verified {app_id} active")
        elif act == "tap_text":
            dump = aw.get_ui_dump(ctrl.serial, shots_dir / f"step_{idx:02d}_pre_tap.xml")
            coords = find_text_bounds_center(dump, step.target or "")
            if not coords:
                return False, "\n".join(trace), f"Step {idx}: Could not find clickable text '{step.target}'", shots, metrics
            aw.tap(ctrl.serial, coords[0], coords[1])
            time.sleep(1.2)
            trace.append(f"Step {idx}: tapped '{step.target}' at {coords}")
        elif act == "swipe_up":
            subprocess.run(
                [ctrl.adb, "-s", ctrl.serial, "shell", "input", "swipe", "540", "1650", "540", "650", "300"],
                timeout=10,
            )
            time.sleep(1.0)
            trace.append(f"Step {idx}: swipe up")
        elif act == "press_back":
            subprocess.run([ctrl.adb, "-s", ctrl.serial, "shell", "input", "keyevent", "KEYCODE_BACK"], timeout=10)
            time.sleep(1.0)
            trace.append(f"Step {idx}: back")
        elif act == "type":
            ctrl.type_text_safe(step.value or "")
            time.sleep(0.8)
            trace.append(f"Step {idx}: typed text safely")

        if step.screenshot:
            s_path = shots_dir / f"step_{idx:02d}_{act}.png"
            if aw.screenshot(ctrl.serial, s_path):
                shots.append(str(s_path))

    return True, "\n".join(trace), "", shots, metrics
