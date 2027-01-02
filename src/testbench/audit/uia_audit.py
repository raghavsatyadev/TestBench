"""Windows UIA accessibility checks for cua-driver `get_window_state(tree_format='elements')` snapshots."""

from __future__ import annotations

from typing import Any, Callable

from testbench.models import A11yAuditResult, A11yIssue

_UIA_INTERACTIVE_ROLES = {
    "button", "checkbox", "radiobutton", "combobox", "menuitem", "tabitem",
    "hyperlink", "toggleswitch", "switch", "edit", "slider", "splitbutton",
}


def _rect_from_uia_frame(frame: Any) -> tuple[float, float, float, float] | None:
    if isinstance(frame, dict):
        if "width" in frame and "height" in frame:
            x, y = float(frame.get("x", 0)), float(frame.get("y", 0))
            return (x, y, x + float(frame["width"]), y + float(frame["height"]))
        if "right" in frame and "bottom" in frame:
            return (float(frame.get("left", 0)), float(frame.get("top", 0)), float(frame["right"]), float(frame["bottom"]))
    if isinstance(frame, (list, tuple)) and len(frame) == 4:
        x, y, w, h = (float(v) for v in frame)
        return (x, y, x + w, y + h)
    return None


def run_desktop_uia_audit(
    state: dict[str, Any] | None,
    build_result: Callable[[list[A11yIssue], int], A11yAuditResult],
) -> A11yAuditResult:
    """Audit a cua-driver `get_window_state(tree_format='elements')` UIA snapshot."""
    try:
        if not isinstance(state, dict):
            return A11yAuditResult(status="SKIPPED")
        elements = state.get("elements")
        observations = state.get("observations")
        elems = elements if isinstance(elements, list) else []
        obs = observations if isinstance(observations, list) else []
        if not elems and not obs:
            return A11yAuditResult(status="SKIPPED")
        win_rect = _rect_from_uia_frame(state.get("window_bounds"))
        issues: list[A11yIssue] = []
        for el in elems:
            if not isinstance(el, dict) or el.get("enabled") is False or el.get("is_enabled") is False:
                continue
            role = str(el.get("role") or el.get("control_type") or "Control").strip()
            role_low = role.lower()
            label = str(el.get("label") or el.get("name") or el.get("title") or el.get("value") or "").strip()
            aid = str(el.get("automation_id") or "").strip()
            rect = _rect_from_uia_frame(el.get("frame") or el.get("screenshot_frame"))
            bounds = f"[{round(rect[0])},{round(rect[1])}][{round(rect[2])},{round(rect[3])}]" if rect else ""
            summary = role + (f" #{aid}" if aid else "") + (f' "{label[:40]}"' if label else (f" {bounds}" if bounds else ""))
            if role_low in _UIA_INTERACTIVE_ROLES and not label:
                issues.append(
                    A11yIssue(rule="missing_label", message=f"{role} has no accessible UIA name", node_summary=summary, bounds=bounds)
                )
            if rect:
                w, h = rect[2] - rect[0], rect[3] - rect[1]
                if role_low in _UIA_INTERACTIVE_ROLES and role_low != "hyperlink" and min(w, h) >= 4 and (w < 24 or h < 24):
                    issues.append(
                        A11yIssue(rule="touch_target", message=f"Control {round(w)}x{round(h)}px is below 24x24px", node_summary=summary, bounds=bounds)
                    )
                if win_rect and w > 0 and h > 0 and (win_rect[2] - win_rect[0]) > 0:
                    if rect[0] < win_rect[0] - 4 or rect[1] < win_rect[1] - 4 or rect[2] > win_rect[2] + 4 or rect[3] > win_rect[3] + 4:
                        issues.append(
                            A11yIssue(rule="clipped_or_overlap", message="Control extends outside window bounds", node_summary=summary, bounds=bounds)
                        )
        return build_result(issues, len(elems) + len(obs))
    except Exception:
        return A11yAuditResult(status="SKIPPED")
