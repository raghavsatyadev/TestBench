"""Declarative Android step executor powered by AndroidWorld MCP + SafeAndroidController."""

from __future__ import annotations

import html
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from testbench.audit.vlm_locate import format_yaml_heal_suggestion, locate_visual_target
from testbench.controllers.android_world import AndroidWorldClient
from testbench.controllers.mobly_android import SafeAndroidController
from testbench.models import BenchConfig, FlowSpec, SelectorHealSuggestion, StepRecord

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def _parse_bounds(raw: str) -> tuple[int, int, int, int] | None:
    m = _BOUNDS_RE.search(raw or "")
    if not m:
        return None
    x1, y1, x2, y2 = map(int, m.groups())
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


# AndroidWorld MCP `get_ui`: "Screen 393x873 dp, 440 dpi", then ` [23] Button "Sign in" #sign_in @x,y WxH tap` in dp
_AW_HEADER_RE = re.compile(r"^Screen \d+x\d+ dp, (\d+) dpi")
_AW_LINE_RE = re.compile(r"^( *)\[\d+\] (.*)@(-?\d+),(-?\d+) (\d+)x(\d+)(.*)$")
_AW_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
# SystemUI window roots: their "Home"/"Back"/notification labels must never win a tap
_SYSTEM_WINDOW_IDS = ("navigation_bar_frame", "status_bar_container", "status_bar_launch_animation_container")


def _find_in_dp_tree(ui_text: str, dpi: int, needles: list[str]) -> tuple[int, int] | None:
    """Pixel center of the best match in an AndroidWorld text tree (same ranking as the XML path)."""
    candidates: list[tuple[int, int, int, float, float]] = []
    skipping_window = False
    for line in ui_text.splitlines():
        m = _AW_LINE_RE.match(line)
        if not m:
            continue
        indent, head, x, y, w, h, flags = m.groups()
        labels = [q.replace('\\"', '"').strip().lower() for q in _AW_QUOTED_RE.findall(head)]
        res_id = re.search(r"#(\S+)", _AW_QUOTED_RE.sub("", head))
        if not indent:
            skipping_window = bool(res_id) and res_id.group(1) in _SYSTEM_WINDOW_IDS
        width, height = int(w), int(h)
        if skipping_window or width <= 0 or height <= 0:
            continue
        fields = labels + ([res_id.group(1).lower()] if res_id else [])
        if any(n in labels for n in needles):
            rank = 0
        elif any(n in f for n in needles for f in fields):
            rank = 1
        else:
            continue
        clickable = 0 if "tap" in flags.split() else 1
        candidates.append((rank, clickable, width * height, int(x) + width / 2, int(y) + height / 2))
    if not candidates:
        return None
    best = min(candidates, key=lambda c: c[:3])
    return round(best[3] * dpi / 160), round(best[4] * dpi / 160)


def find_text_bounds_center(ui_text: str, target: str) -> tuple[int, int] | None:
    """Find the pixel center (x, y) of the best-matching node in uiautomator XML or AndroidWorld text tree.

    Supports pipe-separated alternatives in `target` (e.g. ``"Settings|Preferences"``).
    Prefers exact matches, clickable nodes, and smallest area so root containers are never picked.
    """
    needles = [n.strip().lower() for n in (target or "").split("|") if n.strip()]
    if not needles or not ui_text:
        return None

    # 1. Structured XML parsing (Android uiautomator dump is often a single line of XML)
    stripped = ui_text.lstrip()
    if stripped.startswith("<"):
        try:
            root = ET.fromstring(stripped)
            candidates: list[tuple[int, int, int, int, int]] = []
            for node in root.iter("node"):
                bounds = _parse_bounds(node.attrib.get("bounds", ""))
                if not bounds:
                    continue
                x1, y1, x2, y2 = bounds
                area = (x2 - x1) * (y2 - y1)
                attrs = (
                    (node.attrib.get("text") or "").strip().lower(),
                    (node.attrib.get("content-desc") or "").strip().lower(),
                    (node.attrib.get("resource-id") or "").strip().lower(),
                )
                matched_rank: int | None = None
                for needle in needles:
                    if needle in (attrs[0], attrs[1]):
                        matched_rank = 0  # exact text / content-desc match
                        break
                    if any(needle in a for a in attrs if a):
                        matched_rank = 1 if matched_rank is None else min(matched_rank, 1)
                if matched_rank is None:
                    continue
                clickable = 0 if node.attrib.get("clickable") == "true" else 1
                candidates.append((matched_rank, clickable, area, (x1 + x2) // 2, (y1 + y2) // 2))
            if candidates:
                candidates.sort(key=lambda c: (c[0], c[1], c[2]))
                return candidates[0][3], candidates[0][4]
        except ET.ParseError:
            pass

    # 2. AndroidWorld MCP text tree (dp, `@x,y WxH`)
    if header := _AW_HEADER_RE.match(stripped):
        return _find_in_dp_tree(ui_text, int(header.group(1)), needles)

    # 3. Other line-oriented trees with [x1,y1][x2,y2] pixel bounds
    line_candidates: list[tuple[int, int, int]] = []
    for line in ui_text.splitlines():
        low = line.lower()
        if not any(n in low for n in needles):
            continue
        bounds = _parse_bounds(line)
        if bounds:
            x1, y1, x2, y2 = bounds
            line_candidates.append(((x2 - x1) * (y2 - y1), (x1 + x2) // 2, (y1 + y2) // 2))
    if line_candidates:
        line_candidates.sort(key=lambda c: c[0])
        return line_candidates[0][1], line_candidates[0][2]
    return None


def _screen_size(adb: str, serial: str) -> tuple[int, int]:
    """Query physical/override display size so swipes work on phones, tablets, TVs, and Wear OS watches."""
    try:
        proc = subprocess.run(
            [adb, "-s", serial, "shell", "wm", "size"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8,
        )
        matches = re.findall(r"(\d+)x(\d+)", proc.stdout or "")
        if matches:
            w, h = map(int, matches[-1])
            if w >= 200 and h >= 200:
                return w, h
    except Exception:
        pass
    return 1080, 2400


def _launch_app(
    aw: AndroidWorldClient,
    ctrl: SafeAndroidController,
    app_id: str,
    metrics: dict[str, object],
) -> tuple[bool, str]:
    comp = aw._resolve_launcher_component(ctrl.serial, app_id)
    if comp:
        launch_ms = ctrl.measure_launch_ms(app_id, comp)
        if launch_ms is not None:
            metrics["launch_ms"] = launch_ms
        return True, f"launch {comp} ({launch_ms}ms)"
    if not aw.open_app(ctrl.serial, app_id):
        return False, f"Failed to launch {app_id}"
    return True, f"launch {app_id}"


def _locate(
    aw: AndroidWorldClient,
    ctrl: SafeAndroidController,
    cfg: BenchConfig,
    shot: Path,
    query: str,
    mode: str,
) -> dict[str, Any] | None:
    """Screenshot the current screen and ask the local VLM for `query`."""
    try:
        if not aw.screenshot(ctrl.serial, shot):
            return None
        sw, sh = _screen_size(ctrl.adb, ctrl.serial)
        # `wm size` stays portrait when the app is in landscape; follow the screenshot's PNG header.
        header = shot.read_bytes()[:24]
        if header.startswith(b"\x89PNG"):
            landscape = int.from_bytes(header[16:20], "big") > int.from_bytes(header[20:24], "big")
            if landscape != (sw > sh):
                sw, sh = sh, sw
    except (OSError, subprocess.SubprocessError):
        return None
    return locate_visual_target(cfg, shot, query, (sw, sh), mode=mode)


def _heal_suggestion(
    flow: FlowSpec,
    idx: int,
    action: str,
    old_target: str,
    hit: dict[str, Any],
) -> dict[str, Any]:
    return SelectorHealSuggestion(
        step_index=idx,
        action=action,
        old_target=old_target,
        new_target=hit["new_label"],
        yaml_suggestion=format_yaml_heal_suggestion(action, old_target, hit["new_label"]),
        source_file=flow.source_file,
        confidence=hit["confidence"],
        reason=hit["reason"],
    ).model_dump()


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

    for idx, step in enumerate(flow.steps, start=1):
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
            time.sleep(float(step.value or 2.2))
        elif act == "relaunch":
            subprocess.run(
                [ctrl.adb, "-s", ctrl.serial, "shell", "am", "force-stop", app_id],
                capture_output=True, timeout=10,
            )
            time.sleep(0.6)
            ok_l, msg_l = _launch_app(aw, ctrl, app_id, metrics)
            if not ok_l:
                return False, "\n".join(trace), msg_l, shots, metrics
            trace.append(f"Step {idx}: relaunch ({msg_l})")
            time.sleep(float(step.value or 2.2))
        elif act == "wait":
            time.sleep(float(step.value or 1.5))
            trace.append(f"Step {idx}: wait {step.value or 1.5}s")
        elif act in ("assert_ui_text", "wait_for_ui_text"):
            needles = [n.strip() for n in (step.value or "").split("|") if n.strip()]
            deadline = time.time() + (step.timeout_sec if act == "wait_for_ui_text" else min(step.timeout_sec, 6))
            found = False
            while True:
                dump = html.unescape(aw.get_ui_dump(ctrl.serial, shots_dir / f"step_{idx:02d}_ui.xml"))
                if not needles or any(n.lower() in dump.lower() for n in needles):
                    found = True
                    break
                if time.time() >= deadline:
                    break
                time.sleep(1.0)
            hit = None
            if not found and cfg is not None:
                hit = _locate(aw, ctrl, cfg, shots_dir / f"step_{idx:02d}_heal.png", step.value or "", "rename_heal")
                # Require whole-word presence of the healed label in the actual UI tree (never pass on VLM alone)
                if hit:
                    lbl = hit.get("new_label") or ""
                    if not lbl or not re.search(rf"(?<!\w){re.escape(lbl)}(?!\w)", dump, re.IGNORECASE):
                        hit = None
            if hit:
                healed.append(_heal_suggestion(flow, idx, act, step.value or "", hit))
                record["healed_to"] = hit["new_label"]
                trace.append(f"Step {idx}: [AUTO-HEALED] '{step.value}' -> '{hit['new_label']}'")
            elif not found:
                return False, "\n".join(trace), f"Step {idx}: None of {needles} found in UI tree", shots, metrics
            else:
                trace.append(f"Step {idx}: verified UI contains one of {needles}")
        elif act == "assert_ui_not_text":
            needles = [n.strip() for n in (step.value or "").split("|") if n.strip()]
            dump = html.unescape(aw.get_ui_dump(ctrl.serial, shots_dir / f"step_{idx:02d}_ui.xml"))
            hit = [n for n in needles if n.lower() in dump.lower()]
            if hit:
                return False, "\n".join(trace), f"Step {idx}: Forbidden UI text present: {hit}", shots, metrics
            trace.append(f"Step {idx}: verified UI excludes {needles}")
        elif act == "assert_foreground":
            proc = subprocess.run(
                [ctrl.adb, "-s", ctrl.serial, "shell", "dumpsys", "activity", "activities"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
            )
            resumed_lines = [
                ln for ln in (proc.stdout or "").splitlines()
                if any(k in ln for k in ("mResumedActivity", "topResumedActivity", "ResumedActivity:"))
            ]
            haystack = "\n".join(resumed_lines) if resumed_lines else (proc.stdout or "")
            if app_id not in haystack:
                return False, "\n".join(trace), f"Step {idx}: {app_id} is not in foreground", shots, metrics
            trace.append(f"Step {idx}: verified {app_id} in foreground")
        elif act in ("tap_text", "tap_text_optional"):
            optional = act == "tap_text_optional"
            deadline = time.time() + (min(step.timeout_sec, 3) if optional else min(step.timeout_sec, 8))
            coords: tuple[int, int] | None = None
            while True:
                dump = aw.get_ui_dump(ctrl.serial, shots_dir / f"step_{idx:02d}_pre_tap.xml")
                coords = find_text_bounds_center(dump, step.target or "")
                if coords or time.time() >= deadline:
                    break
                time.sleep(0.8)
            hit = None
            healed_coords: tuple[int, int] | None = None
            if not coords and not optional and cfg is not None:
                hit = _locate(aw, ctrl, cfg, shots_dir / f"step_{idx:02d}_heal.png", step.target or "", "rename_heal")
                # Resolve the healed label in the real UI tree so we never blindly tap raw VLM coords on a rename
                if hit and hit.get("new_label"):
                    healed_coords = find_text_bounds_center(dump, hit["new_label"])
                if not healed_coords:
                    hit = None
            if hit and healed_coords:
                aw.tap(ctrl.serial, healed_coords[0], healed_coords[1])
                time.sleep(1.2)
                healed.append(_heal_suggestion(flow, idx, act, step.target or "", hit))
                record["healed_to"] = hit["new_label"]
                trace.append(
                    f"Step {idx}: [AUTO-HEALED] '{step.target}' -> '{hit['new_label']}' at {healed_coords}"
                )
            elif not coords:
                if optional:
                    trace.append(f"Step {idx}: optional tap '{step.target}' not present (skipped)")
                else:
                    return (
                        False,
                        "\n".join(trace),
                        f"Step {idx}: Could not find clickable text '{step.target}'",
                        shots,
                        metrics,
                    )
            else:
                aw.tap(ctrl.serial, coords[0], coords[1])
                time.sleep(1.2)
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
            aw.tap(ctrl.serial, hit["x"], hit["y"])
            time.sleep(1.2)
            trace.append(
                f"Step {idx}: tap_visual '{query}' at ({hit['x']}, {hit['y']}) (conf={hit['confidence']:.2f})"
            )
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
            subprocess.run(
                [ctrl.adb, "-s", ctrl.serial, "shell", "input", "swipe", *map(str, coords_s), "300"],
                timeout=10,
            )
            time.sleep(1.0)
            trace.append(f"Step {idx}: {act} ({sw}x{sh})")
        elif act == "scroll_to_text":
            needles = [n.strip() for n in (step.target or step.value or "").split("|") if n.strip()]
            max_swipes = int(float(step.value)) if (step.target and step.value and step.value.isdigit()) else 6
            sw, sh = _screen_size(ctrl.adb, ctrl.serial)
            found = False
            for _ in range(max_swipes + 1):
                dump = html.unescape(aw.get_ui_dump(ctrl.serial, shots_dir / f"step_{idx:02d}_scroll.xml"))
                if not needles or any(n.lower() in dump.lower() for n in needles):
                    found = True
                    break
                subprocess.run(
                    [ctrl.adb, "-s", ctrl.serial, "shell", "input", "swipe",
                     str(int(sw * 0.5)), str(int(sh * 0.78)), str(int(sw * 0.5)), str(int(sh * 0.25)), "300"],
                    timeout=10,
                )
                time.sleep(0.9)
            if not found:
                return False, "\n".join(trace), f"Step {idx}: Could not scroll to any of {needles}", shots, metrics
            trace.append(f"Step {idx}: scrolled to {needles}")
        elif act == "press_back":
            subprocess.run([ctrl.adb, "-s", ctrl.serial, "shell", "input", "keyevent", "KEYCODE_BACK"], timeout=10)
            time.sleep(1.0)
            trace.append(f"Step {idx}: back")
        elif act == "press_home":
            subprocess.run([ctrl.adb, "-s", ctrl.serial, "shell", "input", "keyevent", "KEYCODE_HOME"], timeout=10)
            time.sleep(0.8)
            trace.append(f"Step {idx}: home")
        elif act == "press_enter":
            subprocess.run([ctrl.adb, "-s", ctrl.serial, "shell", "input", "keyevent", "KEYCODE_ENTER"], timeout=10)
            time.sleep(0.8)
            trace.append(f"Step {idx}: enter")
        elif act == "type":
            ctrl.type_text_safe(step.value or "")
            time.sleep(0.8)
            trace.append(f"Step {idx}: typed text safely")
        elif act == "grant_permission":
            perm = (step.value or step.target or "").strip()
            if perm:
                subprocess.run(
                    [ctrl.adb, "-s", ctrl.serial, "shell", "pm", "grant", app_id, perm],
                    capture_output=True, timeout=10,
                )
                trace.append(f"Step {idx}: granted permission {perm}")
        else:
            return False, "\n".join(trace), f"Step {idx}: Unknown Android step action '{step.action}'", shots, metrics

        if step.screenshot:
            s_path = shots_dir / f"step_{idx:02d}_{act}.png"
            if aw.screenshot(ctrl.serial, s_path):
                shots.append(str(s_path))
                record["screenshot_path"] = str(s_path)

    return True, "\n".join(trace), "", shots, metrics
