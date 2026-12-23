"""Android UI tree parsing, label extraction, app launch, and VLM locate helpers for android_steps."""

from __future__ import annotations

import html
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from testbench.audit.vlm_locate import format_yaml_heal_suggestion, locate_visual_target
from testbench.controllers.android_world import AndroidWorldClient
from testbench.controllers.mobly_android import SafeAndroidController
from testbench.models import BenchConfig, FlowSpec, SelectorHealSuggestion

_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")

# AndroidWorld MCP `get_ui`: "Screen 393x873 dp, 440 dpi", then ` [23] Button "Sign in" #sign_in @x,y WxH tap` in dp
_AW_HEADER_RE = re.compile(r"^Screen \d+x\d+ dp, (\d+) dpi")
_AW_LINE_RE = re.compile(r"^( *)\[\d+\] (.*)@(-?\d+),(-?\d+) (\d+)x(\d+)(.*)$")
_AW_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
# SystemUI window roots: their "Home"/"Back"/notification labels must never win a tap
_SYSTEM_WINDOW_IDS = ("navigation_bar_frame", "status_bar_container", "status_bar_launch_animation_container")


def _parse_bounds(raw: str) -> tuple[int, int, int, int] | None:
    m = _BOUNDS_RE.search(raw or "")
    if not m:
        return None
    x1, y1, x2, y2 = map(int, m.groups())
    if x2 <= x1 or y2 <= y1:
        return None
    return x1, y1, x2, y2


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


def _extract_ui_labels(ui_text: str) -> list[str]:
    """Extract visible text/content-desc labels from app UI nodes (ignoring XML attrs, package names, SystemUI)."""
    stripped = (ui_text or "").lstrip()
    if not stripped:
        return []
    if stripped.startswith("<"):
        try:
            root = ET.fromstring(stripped)
            labels: list[str] = []
            for node in root.iter("node"):
                if (node.attrib.get("package") or "").strip().lower() == "com.android.systemui":
                    continue
                for attr in ("text", "content-desc"):
                    val = html.unescape((node.attrib.get(attr) or "").strip())
                    if val:
                        labels.append(val)
            return labels
        except ET.ParseError:
            pass
    if _AW_HEADER_RE.match(stripped):
        labels = []
        skipping_window = False
        for line in ui_text.splitlines():
            m = _AW_LINE_RE.match(line)
            if not m:
                continue
            indent, head, *_ = m.groups()
            res_id = re.search(r"#(\S+)", _AW_QUOTED_RE.sub("", head))
            if not indent:
                skipping_window = bool(res_id) and res_id.group(1) in _SYSTEM_WINDOW_IDS
            if skipping_window:
                continue
            for q in _AW_QUOTED_RE.findall(head):
                val = q.replace('\\"', '"').strip()
                if val:
                    labels.append(val)
        return labels
    return [html.unescape(ln.strip()) for ln in ui_text.splitlines() if ln.strip()]


def _launch_app(
    aw: AndroidWorldClient,
    ctrl: SafeAndroidController,
    app_id: str,
    metrics: dict[str, object],
) -> tuple[bool, str]:
    comp = aw._resolve_launcher_component(ctrl.serial, app_id)
    if comp:
        ok_l, launch_ms, err_l = ctrl.measure_launch_ms_checked(app_id, comp)
        if not ok_l:
            return False, err_l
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
