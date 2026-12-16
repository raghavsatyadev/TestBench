"""Local VLM lookup of on-screen targets: plain-English `tap_visual` and renamed-button healing."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx

from testbench.audit.video_auditor import _parse_json_block
from testbench.models import BenchConfig

_MIN_CONFIDENCE = 0.55
_TIMEOUT_SEC = 45.0


def _build_prompt(query: str, mode: str) -> str:
    coords_rule = (
        "x and y are the CENTER of the element on a 0..1000 grid spanning the image width and height "
        "(origin top-left). confidence is 0..1. Do not guess: use a low confidence if unsure.\n"
    )
    if mode == "rename_heal":
        return (
            "You are looking at a screenshot of an app under test. A button or label that used to read "
            f"{json.dumps(query, ensure_ascii=False)} was not found ('|' separates alternatives). "
            "Find the visible button or label that most likely replaced it: same purpose, renamed or reworded. "
            "If nothing on screen clearly serves that purpose, set found to false.\n"
            f"{coords_rule}"
            "new_label is the exact visible text of the replacement.\n"
            "Return ONLY compact JSON:\n"
            '{"found":true,"x":0,"y":0,"new_label":"","confidence":0.0,"reason":"<=18 words"}'
        )
    return (
        "You are looking at a screenshot of an app under test. Locate the one UI element matching this "
        f"description: {json.dumps(query, ensure_ascii=False)}. "
        "If no element matches, set confidence to 0.\n"
        f"{coords_rule}"
        "detected_label is the element's short visible text, or empty for icon-only elements.\n"
        "Return ONLY compact JSON:\n"
        '{"x":0,"y":0,"detected_label":"","confidence":0.0,"reason":"<=18 words"}'
    )


def _to_percent(x: float, y: float) -> tuple[float, float]:
    """Qwen-VL grounds on a 0..1000 grid (even when asked for percentages); tolerate 0..1 fractions."""
    scale = 100.0 if x <= 1.0 and y <= 1.0 else 0.1
    return x * scale, y * scale


def locate_visual_target(
    cfg: BenchConfig,
    screenshot_path: Path,
    query: str,
    screen_size: tuple[int, int],
    mode: str = "tap_visual",
) -> dict[str, Any] | None:
    """Ask the local vision model where `query` is on screen.

    Returns pixel `x`, `y` (clamped to `screen_size`) plus `x_pct`, `y_pct`, `confidence`, `reason` and
    `detected_label` (tap_visual) or `found`/`new_label` (rename_heal). Returns None when Ollama is
    unreachable, the reply is unusable, or confidence is too low.
    """
    if not (query or "").strip():
        return None
    try:
        payload = {
            "model": cfg.tools.vision_model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.1},
            "messages": [
                {
                    "role": "user",
                    "content": _build_prompt(query.strip(), mode),
                    "images": [base64.b64encode(screenshot_path.read_bytes()).decode("ascii")],
                }
            ],
        }
        with httpx.Client(timeout=_TIMEOUT_SEC) as client:
            resp = client.post(f"{cfg.tools.ollama_url.rstrip('/')}/api/chat", json=payload)
        if resp.status_code != 200:
            return None
        parsed = _parse_json_block(resp.json().get("message", {}).get("content", ""))
        if not isinstance(parsed, dict):
            return None
        confidence = float(parsed.get("confidence", 0.0))
        if 1.0 < confidence <= 100.0:
            confidence /= 100.0
        if not _MIN_CONFIDENCE <= confidence <= 1.0:
            return None
        if mode == "rename_heal" and str(parsed.get("found", "")).lower() != "true":
            return None
        raw_x, raw_y = float(parsed["x"]), float(parsed["y"])
        if not (0.0 <= raw_x <= 1000.0 and 0.0 <= raw_y <= 1000.0):
            return None
        x_pct, y_pct = _to_percent(raw_x, raw_y)
        sw, sh = screen_size
        result: dict[str, Any] = {
            "x": max(0, min(sw - 1, round(x_pct / 100.0 * sw))),
            "y": max(0, min(sh - 1, round(y_pct / 100.0 * sh))),
            "x_pct": x_pct,
            "y_pct": y_pct,
            "confidence": confidence,
            "reason": str(parsed.get("reason") or ""),
        }
        if mode == "rename_heal":
            result["found"] = True
            result["new_label"] = str(parsed.get("new_label") or "").strip()
        else:
            result["detected_label"] = str(parsed.get("detected_label") or "").strip()
        return result
    except Exception:
        return None


def format_yaml_heal_suggestion(action: str, old_target: str, new_target: str) -> str:
    """One-line old -> new YAML selector suggestion."""
    key = "value" if action in ("assert_ui_text", "wait_for_ui_text") else "target"
    old = json.dumps(old_target, ensure_ascii=False)
    new = json.dumps(new_target, ensure_ascii=False)
    return f"{key}: {old} -> {key}: {new}"
