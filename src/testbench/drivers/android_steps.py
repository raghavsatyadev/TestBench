"""Declarative Android step executor powered by AndroidWorld MCP + SafeAndroidController."""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path
from typing import Any

from testbench.controllers.android_world import AndroidWorldClient
from testbench.controllers.mobly_android import SafeAndroidController
from testbench.drivers.android_ui_helpers import (
    _extract_ui_labels,
    _heal_suggestion,
    _launch_app,
    _locate,
    _screen_size,
    find_text_bounds_center,
)
from testbench.models import BenchConfig, FlowSpec, StepRecord

__all__ = ["find_text_bounds_center", "run_androidworld_steps"]


def _label_matches(needle: str, label: str) -> bool:
    if len(needle) >= 2 and needle[0] == '"' and needle[-1] == '"':
        return label.strip().lower() == needle[1:-1].strip().lower()
    return needle.lower() in label.lower()


def run_androidworld_steps(
    aw: AndroidWorldClient,
    ctrl: SafeAndroidController,
    app_id: str,
    flow: FlowSpec,
    shots_dir: Path,
    cfg: BenchConfig | None = None,
    flow_t0: float | None = None,
) -> tuple[bool, str, str, list[str], dict[str, object]]:
    """Execute declarative Android steps via AndroidWorld MCP + ADB.

    `cfg` enables local-VLM `tap_visual` and selector auto-heal; `flow_t0` (a `time.monotonic()` value,
    e.g. recording start) anchors step timestamps.
    """
    shots: list[str] = []
    trace: list[str] = []
    step_records: list[dict[str, Any]] = []
    healed: list[dict[str, Any]] = []
    metrics: dict[str, object] = {"_step_records": step_records, "_healed_selectors": healed}
    t0 = flow_t0 if flow_t0 is not None else time.monotonic()
    flow_deadline = t0 + max(1, flow.timeout_sec)

    for idx, step in enumerate(flow.steps, start=1):
        remaining = flow_deadline - time.monotonic()
        if remaining <= 0:
            return False, "\n".join(trace), f"Step {idx}: Flow timed out after {flow.timeout_sec}s", shots, metrics
        act = step.action.lower()
        record = StepRecord(
            index=idx,
            action=act,
            # typed text may be a credential: never copy it into the report
            target="" if act == "type" else (step.target or step.value or ""),
            timestamp_sec=round(time.monotonic() - t0, 2),
            note=step.note,
        ).model_dump()
        step_records.append(record)
        if act == "launch":
            ok_l, msg_l = _launch_app(aw, ctrl, app_id, metrics)
            if not ok_l:
                return False, "\n".join(trace), msg_l, shots, metrics
            trace.append(f"Step {idx}: {msg_l}")
            time.sleep(min(float(step.value or 2.2), max(0.0, flow_deadline - time.monotonic())))
        elif act == "relaunch":
            try:
                subprocess.run(
                    [ctrl.adb, "-s", ctrl.serial, "shell", "am", "force-stop", app_id],
                    capture_output=True, timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            time.sleep(min(0.6, max(0.0, flow_deadline - time.monotonic())))
            ok_l, msg_l = _launch_app(aw, ctrl, app_id, metrics)
            if not ok_l:
                return False, "\n".join(trace), msg_l, shots, metrics
            trace.append(f"Step {idx}: relaunch ({msg_l})")
            time.sleep(min(float(step.value or 2.2), max(0.0, flow_deadline - time.monotonic())))
        elif act == "wait":
            req_wait = float(step.value or 1.5)
            rem_now = flow_deadline - time.monotonic()
            if req_wait > rem_now:
                time.sleep(max(0.0, rem_now))
                return False, "\n".join(trace), f"Step {idx}: Flow timed out after {flow.timeout_sec}s during wait", shots, metrics
            time.sleep(req_wait)
            trace.append(f"Step {idx}: wait {req_wait}s")
        elif act in ("assert_ui_text", "wait_for_ui_text"):
            needles = [n.strip() for n in (step.value or "").split("|") if n.strip()]
            if not needles:
                return False, "\n".join(trace), f"Step {idx}: {act} requires a non-empty value", shots, metrics
            wait_cap = step.timeout_sec if act == "wait_for_ui_text" else min(step.timeout_sec, 6)
            deadline = min(time.monotonic() + wait_cap, flow_deadline)
            found = False
            dump = ""
            labels_text = ""
            while True:
                dump = aw.get_ui_dump(ctrl.serial, shots_dir / f"step_{idx:02d}_ui.xml")
                labels = _extract_ui_labels(dump)
                labels_text = "\n".join(labels)
                if labels and any(_label_matches(n, lb) for n in needles for lb in labels):
                    found = True
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
            hit = None
            if not found and dump.strip() and cfg is not None:
                hit = _locate(aw, ctrl, cfg, shots_dir / f"step_{idx:02d}_heal.png", step.value or "", "rename_heal")
                if hit:
                    lbl = hit.get("new_label") or ""
                    if not lbl or not re.search(rf"(?<!\w){re.escape(lbl)}(?!\w)", labels_text, re.IGNORECASE):
                        hit = None
            if hit:
                healed.append(_heal_suggestion(flow, idx, act, step.value or "", hit))
                record["healed_to"] = hit["new_label"]
                trace.append(f"Step {idx}: [AUTO-HEALED] '{step.value}' -> '{hit['new_label']}'")
            elif not found:
                reason = "UI dump was empty" if not dump.strip() else f"None of {needles} found in UI tree"
                return False, "\n".join(trace), f"Step {idx}: {reason}", shots, metrics
            else:
                trace.append(f"Step {idx}: verified UI contains one of {needles}")
        elif act == "assert_ui_not_text":
            needles = [n.strip() for n in (step.value or "").split("|") if n.strip()]
            if not needles:
                return False, "\n".join(trace), f"Step {idx}: assert_ui_not_text requires a non-empty value", shots, metrics
            dump = aw.get_ui_dump(ctrl.serial, shots_dir / f"step_{idx:02d}_ui.xml")
            if not dump.strip():
                return False, "\n".join(trace), f"Step {idx}: UI dump was empty; cannot verify text is absent", shots, metrics
            labels = _extract_ui_labels(dump)
            if not labels:
                return False, "\n".join(trace), f"Step {idx}: UI dump contained no app labels; cannot verify text is absent", shots, metrics
            hit = [n for n in needles if any(_label_matches(n, lb) for lb in labels)]
            if hit:
                return False, "\n".join(trace), f"Step {idx}: Forbidden UI text present: {hit}", shots, metrics
            trace.append(f"Step {idx}: verified UI excludes {needles}")
        elif act == "assert_foreground":
            try:
                proc = subprocess.run(
                    [ctrl.adb, "-s", ctrl.serial, "shell", "dumpsys", "activity", "activities"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return False, "\n".join(trace), f"Step {idx}: Failed to check foreground activity: {exc}", shots, metrics
            resumed_pkgs: set[str] = set()
            for ln in (proc.stdout or "").splitlines():
                if any(k in ln for k in ("mResumedActivity", "topResumedActivity", "ResumedActivity:")):
                    resumed_pkgs.update(re.findall(r"\b([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)+)/[A-Za-z0-9_.$]+", ln))
            if app_id not in resumed_pkgs:
                return False, "\n".join(trace), f"Step {idx}: {app_id} is not in foreground (resumed={sorted(resumed_pkgs)})", shots, metrics
            trace.append(f"Step {idx}: verified {app_id} in foreground")
        elif act in ("tap_text", "tap_text_optional"):
            optional = act == "tap_text_optional"
            wait_cap = min(step.timeout_sec, 3) if optional else min(step.timeout_sec, 8)
            deadline = min(time.monotonic() + wait_cap, flow_deadline)
            coords: tuple[int, int] | None = None
            dump = ""
            while True:
                dump = aw.get_ui_dump(ctrl.serial, shots_dir / f"step_{idx:02d}_pre_tap.xml")
                coords = find_text_bounds_center(dump, step.target or "")
                if coords or time.monotonic() >= deadline:
                    break
                time.sleep(min(0.8, max(0.0, deadline - time.monotonic())))
            hit = None
            healed_coords: tuple[int, int] | None = None
            if not coords and not optional and cfg is not None:
                hit = _locate(aw, ctrl, cfg, shots_dir / f"step_{idx:02d}_heal.png", step.target or "", "rename_heal")
                if hit and hit.get("new_label"):
                    healed_coords = find_text_bounds_center(dump, hit["new_label"])
                if not healed_coords:
                    hit = None
            if hit and healed_coords:
                if not aw.tap(ctrl.serial, healed_coords[0], healed_coords[1]):
                    return False, "\n".join(trace), f"Step {idx}: Tap failed at {healed_coords}", shots, metrics
                time.sleep(min(1.2, max(0.0, flow_deadline - time.monotonic())))
                healed.append(_heal_suggestion(flow, idx, act, step.target or "", hit))
                record["healed_to"] = hit["new_label"]
                trace.append(f"Step {idx}: [AUTO-HEALED] '{step.target}' -> '{hit['new_label']}' at {healed_coords}")
            elif not coords:
                if optional:
                    trace.append(f"Step {idx}: optional tap '{step.target}' not present (skipped)")
                else:
                    return False, "\n".join(trace), f"Step {idx}: Could not find clickable text '{step.target}'", shots, metrics
            else:
                if not aw.tap(ctrl.serial, coords[0], coords[1]):
                    return False, "\n".join(trace), f"Step {idx}: Tap failed at {coords}", shots, metrics
                time.sleep(min(1.2, max(0.0, flow_deadline - time.monotonic())))
                trace.append(f"Step {idx}: tapped '{step.target}' at {coords}")
        elif act == "tap_visual":
            query = (step.target or step.value or "").strip()
            fail = ""
            hit = None
            if not query:
                fail = "tap_visual needs a plain-English description in `target` or `value`"
            elif cfg is None:
                fail = f"tap_visual '{query}' needs the bench config (local VLM) which was not provided"
            else:
                hit = _locate(aw, ctrl, cfg, shots_dir / f"step_{idx:02d}_pre_visual.png", query, "tap_visual")
                if not hit:
                    fail = f"Local VLM could not locate '{query}' (not visible, low confidence, or Ollama unavailable)"
            if not hit:
                return False, "\n".join(trace), f"Step {idx}: {fail}", shots, metrics
            if not aw.tap(ctrl.serial, hit["x"], hit["y"]):
                return False, "\n".join(trace), f"Step {idx}: Tap failed at ({hit['x']}, {hit['y']})", shots, metrics
            time.sleep(min(1.2, max(0.0, flow_deadline - time.monotonic())))
            trace.append(f"Step {idx}: tap_visual '{query}' at ({hit['x']}, {hit['y']}) (conf={hit['confidence']:.2f})")
        elif act in ("swipe_up", "swipe_down", "swipe_left", "swipe_right"):
            sw, sh = _screen_size(ctrl.adb, ctrl.serial)
            if act == "swipe_up":
                coords_s = (int(sw * 0.5), int(sh * 0.78), int(sw * 0.5), int(sh * 0.25))
            elif act == "swipe_down":
                coords_s = (int(sw * 0.5), int(sh * 0.25), int(sw * 0.5), int(sh * 0.78))
            elif act == "swipe_left":
                coords_s = (int(sw * 0.82), int(sh * 0.5), int(sw * 0.18), int(sh * 0.5))
            else:
                coords_s = (int(sw * 0.18), int(sh * 0.5), int(sw * 0.82), int(sh * 0.5))
            try:
                proc_sw = subprocess.run(
                    [ctrl.adb, "-s", ctrl.serial, "shell", "input", "swipe", *map(str, coords_s), "300"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return False, "\n".join(trace), f"Step {idx}: {act} failed/timed out: {exc}", shots, metrics
            if proc_sw.returncode != 0:
                return False, "\n".join(trace), f"Step {idx}: {act} failed (exit {proc_sw.returncode})", shots, metrics
            time.sleep(min(1.0, max(0.0, flow_deadline - time.monotonic())))
            trace.append(f"Step {idx}: {act} ({sw}x{sh})")
        elif act == "scroll_to_text":
            needles = [n.strip() for n in (step.target or step.value or "").split("|") if n.strip()]
            if not needles:
                return False, "\n".join(trace), f"Step {idx}: scroll_to_text requires target or value", shots, metrics
            max_swipes = int(float(step.value)) if (step.target and step.value and step.value.isdigit()) else 6
            sw, sh = _screen_size(ctrl.adb, ctrl.serial)
            found = False
            for _ in range(max_swipes + 1):
                if time.monotonic() >= flow_deadline:
                    return False, "\n".join(trace), f"Step {idx}: Flow timed out after {flow.timeout_sec}s while scrolling", shots, metrics
                dump = aw.get_ui_dump(ctrl.serial, shots_dir / f"step_{idx:02d}_scroll.xml")
                labels = _extract_ui_labels(dump)
                if labels and any(_label_matches(n, lb) for n in needles for lb in labels):
                    found = True
                    break
                try:
                    proc_sc = subprocess.run(
                        [ctrl.adb, "-s", ctrl.serial, "shell", "input", "swipe",
                         str(int(sw * 0.5)), str(int(sh * 0.78)), str(int(sw * 0.5)), str(int(sh * 0.25)), "300"],
                        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    return False, "\n".join(trace), f"Step {idx}: scroll swipe failed/timed out: {exc}", shots, metrics
                if proc_sc.returncode != 0:
                    return False, "\n".join(trace), f"Step {idx}: scroll swipe failed (exit {proc_sc.returncode})", shots, metrics
                time.sleep(min(0.9, max(0.0, flow_deadline - time.monotonic())))
            if not found:
                return False, "\n".join(trace), f"Step {idx}: Could not scroll to any of {needles}", shots, metrics
            trace.append(f"Step {idx}: scrolled to {needles}")
        elif act in ("press_back", "press_home", "press_enter"):
            key_map = {"press_back": ("KEYCODE_BACK", 1.0, "back"), "press_home": ("KEYCODE_HOME", 0.8, "home"), "press_enter": ("KEYCODE_ENTER", 0.8, "enter")}
            kc, delay, label = key_map[act]
            try:
                proc_k = subprocess.run(
                    [ctrl.adb, "-s", ctrl.serial, "shell", "input", "keyevent", kc],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return False, "\n".join(trace), f"Step {idx}: {act} failed/timed out: {exc}", shots, metrics
            if proc_k.returncode != 0:
                return False, "\n".join(trace), f"Step {idx}: {act} failed (exit {proc_k.returncode})", shots, metrics
            time.sleep(min(delay, max(0.0, flow_deadline - time.monotonic())))
            trace.append(f"Step {idx}: {label}")
        elif act == "type":
            try:
                ctrl.type_text_safe(step.value or "")
            except subprocess.CalledProcessError as exc:
                return False, "\n".join(trace), f"Step {idx}: type failed (exit {exc.returncode})", shots, metrics
            except subprocess.TimeoutExpired:
                return False, "\n".join(trace), f"Step {idx}: type timed out", shots, metrics
            except OSError:
                return False, "\n".join(trace), f"Step {idx}: type failed (adb error)", shots, metrics
            time.sleep(min(0.8, max(0.0, flow_deadline - time.monotonic())))
            trace.append(f"Step {idx}: typed text safely")
        elif act == "grant_permission":
            perm = (step.value or step.target or "").strip()
            if not perm:
                return False, "\n".join(trace), f"Step {idx}: grant_permission requires a permission name", shots, metrics
            try:
                proc_p = subprocess.run(
                    [ctrl.adb, "-s", ctrl.serial, "shell", "pm", "grant", app_id, perm],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return False, "\n".join(trace), f"Step {idx}: pm grant {perm} failed/timed out: {exc}", shots, metrics
            p_out = ((proc_p.stdout or "") + "\n" + (proc_p.stderr or "")).strip()
            if proc_p.returncode != 0 or "exception" in p_out.lower() or "unknown permission" in p_out.lower():
                return False, "\n".join(trace), f"Step {idx}: pm grant {perm} failed: {p_out[:240]}", shots, metrics
            trace.append(f"Step {idx}: granted permission {perm}")
        else:
            return False, "\n".join(trace), f"Step {idx}: Unknown Android step action '{step.action}'", shots, metrics

        if step.screenshot:
            s_path = shots_dir / f"step_{idx:02d}_{act}.png"
            if aw.screenshot(ctrl.serial, s_path):
                shots.append(str(s_path))
                record["screenshot_path"] = str(s_path)

    return True, "\n".join(trace), "", shots, metrics
