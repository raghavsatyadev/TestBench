"""DesktopAppController using cua-driver CLI (`get_window_state`, `element_token`, `scroll`) + Windows fixtures."""

from __future__ import annotations

import csv
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from testbench.models import BenchConfig, DesktopConfig, FlowStep

# cua-driver window records carry only pid + title, so other tools are recognised by image name and title suffix
_OTHER_IMAGES = (
    "explorer.exe", "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "code.exe", "idea64.exe",
    "studio64.exe", "windowsterminal.exe", "powershell.exe", "pwsh.exe", "cmd.exe", "conhost.exe", "notepad.exe",
)
_OTHER_TITLE_SUFFIXES = (
    "- file explorer", "- google chrome", "- microsoft edge", "- mozilla firefox", "- visual studio code",
)


class DesktopCuaController:
    """Drives native Windows Compose Desktop apps via cua-driver while keeping logged-in servers ready."""

    def __init__(self, cfg: BenchConfig) -> None:
        self.cfg = cfg
        self.cua = cfg.tools.cua_driver
        self._spawned_procs: list[subprocess.Popen[bytes]] = []
        self._images: dict[int, str] = {}
        self._expected_image: dict[str, str] = {}  # window title -> exe name of the configured app
        self._launched_pid: dict[str, int] = {}

    def _call_cua(self, tool: str, params: dict[str, Any] | None = None, timeout: int = 25) -> tuple[bool, str]:
        proc = subprocess.run(
            [self.cua, "call", tool, json.dumps(params or {})],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode == 0, (proc.stdout or proc.stderr or "").strip()

    def _call_cua_json(self, tool: str, params: dict[str, Any] | None = None, timeout: int = 25) -> tuple[bool, Any, str]:
        ok, raw = self._call_cua(tool, params, timeout=timeout)
        if not raw:
            return ok, None, ""
        try:
            return ok, json.loads(raw), raw
        except Exception:
            return ok, None, raw

    def list_windows(self) -> list[dict[str, Any]]:
        ok, data, _ = self._call_cua_json("list_windows", {})
        if ok and data is not None:
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                return data.get("windows") or data.get("_legacy_windows") or []
        return []

    def _image_name(self, pid: int) -> str:
        """Lower-cased exe name for a pid (cached; the recorder looks windows up twice a second)."""
        if pid not in self._images:
            try:
                out = subprocess.run(
                    ["tasklist", "/FO", "CSV", "/NH"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
                ).stdout
                for row in csv.reader(out.splitlines()):
                    if len(row) > 1 and row[1].isdigit():
                        self._images[int(row[1])] = row[0].lower()
            except (OSError, subprocess.SubprocessError):
                pass
            self._images.setdefault(pid, "")
        return self._images[pid]

    def find_window(self, title_substring: str) -> dict[str, Any] | None:
        """Best native app window: launched PID, then the configured exe, then an exact title.

        Browsers, editors, terminals, File Explorer and tray menus are never returned. A partial title
        from another process only counts when no exe is configured for that title.
        """
        needle = title_substring.strip().lower()
        expected = self._expected_image.get(needle)
        launched = self._launched_pid.get(needle)
        matches: list[tuple[int, int, dict[str, Any]]] = []

        for order, w in enumerate(self.list_windows()):
            t_low = str(w.get("title", "")).replace("\u200b", "").strip().lower()
            if not t_low or needle not in t_low:
                continue
            if t_low.endswith(" menu") and not needle.endswith(" menu"):
                continue
            pid = int(w.get("pid") or 0)
            image = self._image_name(pid) if pid else ""
            if image in _OTHER_IMAGES or image.startswith("t3") or t_low.endswith(_OTHER_TITLE_SUFFIXES):
                continue
            if launched and pid == launched:
                rank = 0
            elif expected and image == expected:
                rank = 1 if t_low == needle else 2
            elif t_low == needle:
                rank = 3
            elif not expected:
                rank = 4
            else:
                continue
            matches.append((rank, order, w))
        return min(matches, key=lambda m: m[:2])[2] if matches else None

    def ensure_app_ready(self, desktop: DesktopConfig, wait_sec: int = 15) -> tuple[bool, str]:
        """Reuse an already-open logged-in window, or launch exe_path if closed."""
        key = desktop.window_title.strip().lower()
        if desktop.exe_path:
            self._expected_image[key] = Path(desktop.exe_path).name.lower()
        win = self.find_window(desktop.window_title)
        if win:
            if win.get("window_id") is not None:
                self._call_cua("bring_to_front", {"window_id": win["window_id"]})
            return True, f"Reused running desktop window '{win.get('title')}'"

        if desktop.exe_path and Path(desktop.exe_path).exists():
            proc = subprocess.Popen(
                [desktop.exe_path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._spawned_procs.append(proc)
            self._launched_pid[key] = proc.pid
            self._images.clear()  # Windows reuses pids; re-read after a launch
            deadline = time.time() + wait_sec
            while time.time() < deadline:
                win = self.find_window(desktop.window_title)
                if win:
                    return True, f"Launched and found window '{win.get('title')}'"
                time.sleep(1.0)
            return False, f"Launched {desktop.exe_path}, but window '{desktop.window_title}' did not appear."
        return False, f"Desktop app '{desktop.window_title}' is not running and no exe_path is configured."

    def _window_state(
        self,
        win: dict[str, Any],
        query: str | None = None,
        screenshot_out: Path | None = None,
        include_tree: bool = True,
        display_only: bool = False,
    ) -> tuple[bool, dict[str, Any], str]:
        pid = win.get("pid")
        wid = win.get("window_id")
        if pid is None or wid is None:
            return False, {}, "Window record missing pid or window_id"
        params: dict[str, Any] = {
            "pid": int(pid),
            "window_id": int(wid),
            "include_accessibility_tree": include_tree,
            "include_screenshot": screenshot_out is not None,
        }
        if display_only and not include_tree:
            params["display_only"] = True
        if include_tree:
            params["tree_format"] = "elements"
            params["timeout_ms"] = 4000
            if query:
                params["query"] = query
        if screenshot_out is not None:
            screenshot_out.parent.mkdir(parents=True, exist_ok=True)
            params["screenshot_out_file"] = str(screenshot_out)
        ok, data, raw = self._call_cua_json("get_window_state", params, timeout=25)
        return ok, (data if isinstance(data, dict) else {}), raw

    def snapshot_accessibility_tree(self, desktop: DesktopConfig) -> dict[str, Any]:
        """Fetch structured UIA elements + observations for accessibility auditing."""
        w = self.find_window(desktop.window_title)
        if not w:
            return {}
        ok, state, _ = self._window_state(w, include_tree=True)
        return state if (ok and isinstance(state, dict)) else {}

    def capture_window_screenshot(self, title: str, out_path: Path, win: dict[str, Any] | None = None) -> bool:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        w = win or self.find_window(title)
        if w and w.get("pid") is not None and w.get("window_id") is not None:
            ok, _, _ = self._window_state(w, screenshot_out=out_path, include_tree=False)
            if ok and out_path.exists() and out_path.stat().st_size > 256:
                return True
        # Fallback: ffmpeg gdigrab single frame of target window title only (never whole desktop)
        try:
            res = subprocess.run(
                [
                    self.cfg.tools.ffmpeg, "-y", "-loglevel", "error",
                    "-f", "gdigrab", "-framerate", "1", "-i", f"title={title}",
                    "-frames:v", "1", str(out_path),
                ],
                capture_output=True,
                timeout=15,
            )
            if res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 256:
                return True
        except (OSError, subprocess.SubprocessError):
            pass
        return False

    def _find_element_token(self, state: dict[str, Any], target: str) -> tuple[str | None, str]:
        needles = [n.strip().lower() for n in (target or "").split("|") if n.strip()]
        elements = state.get("elements") or []
        best: tuple[int, str, str] | None = None
        for el in elements:
            if not isinstance(el, dict) or not el.get("element_token"):
                continue
            label = str(el.get("label") or el.get("name") or el.get("title") or "").strip()
            val = str(el.get("value") or "").strip()
            aid = str(el.get("automation_id") or "").strip()
            fields = (label.lower(), val.lower(), aid.lower())
            for needle in needles:
                if needle in (fields[0], fields[1]):
                    cand = (0, str(el["element_token"]), label or val)
                elif any(needle in f for f in fields if f):
                    cand = (1, str(el["element_token"]), label or val or aid)
                else:
                    continue
                if best is None or cand[0] < best[0]:
                    best = cand
        return (best[1], best[2]) if best else (None, "")

    def execute_steps(
        self,
        desktop: DesktopConfig,
        steps: list[FlowStep],
        shots_dir: Path,
    ) -> tuple[bool, str, list[str]]:
        """Run declarative Desktop UI steps via cua-driver."""
        if not steps:
            return False, "Desktop flow has no steps to run.", []
        ok, msg = self.ensure_app_ready(desktop)
        if not ok:
            return False, msg, []

        screenshots: list[str] = []
        logs: list[str] = [msg]
        for idx, step in enumerate(steps, start=1):
            act = step.action.lower()
            w = self.find_window(desktop.window_title)
            if act == "wait":
                time.sleep(float(step.value or 1.5))
                logs.append(f"Step {idx}: wait {step.value or 1.5}s")
            elif act == "assert_window":
                wt = self.find_window(step.target or desktop.window_title)
                if not wt:
                    return False, f"Step {idx}: Window '{step.target or desktop.window_title}' disappeared", screenshots
                w = wt
                logs.append(f"Step {idx}: Verified window '{wt.get('title')}'")
            elif act in ("accessibility_tree", "assert_text"):
                if not w:
                    return False, f"Step {idx}: Target window '{desktop.window_title}' not found", screenshots
                ok_s, state, raw = self._window_state(w, query=step.value or None, include_tree=True)
                if not ok_s:
                    err_hint = ""
                    if isinstance(state, dict):
                        err_hint = str(state.get("error") or state.get("message") or "").strip()[:160]
                    detail = err_hint or "cua-driver error"
                    return False, f"Step {idx}: Failed get_window_state ({detail})", screenshots
                if act == "assert_text" and not (step.value or "").strip():
                    return False, f"Step {idx}: assert_text requires a non-empty value", screenshots
                if step.value:
                    needles = [n.strip().lower() for n in step.value.split("|") if n.strip()]
                    elements = state.get("elements")
                    if isinstance(elements, list):
                        elem_texts = [
                            " ".join(
                                str(el.get(k) or "")
                                for k in ("label", "name", "title", "value", "automation_id")
                            ).lower()
                            for el in elements
                            if isinstance(el, dict)
                        ]
                        matched_text = any(n in t for n in needles for t in elem_texts)
                    else:
                        matched_text = any(n in raw.lower() for n in needles)
                    if not matched_text:
                        return False, f"Step {idx}: None of {needles} found in desktop UI tree", screenshots
                logs.append(f"Step {idx}: Verified desktop UI '{step.value or 'tree'}'")
            elif act in ("click_text", "click_text_optional"):
                optional = act == "click_text_optional"
                if not w:
                    return False, f"Step {idx}: Target window '{desktop.window_title}' not found", screenshots
                ok_s, state, raw = self._window_state(w, query=step.target or None, include_tree=True)
                token, matched = self._find_element_token(state, step.target or "") if ok_s else (None, "")
                if not token:
                    if optional:
                        logs.append(f"Step {idx}: Optional click '{step.target}' not present (skipped)")
                    else:
                        return False, f"Step {idx}: Could not find desktop element '{step.target}'", screenshots
                else:
                    ok_c, out_c = self._call_cua("click", {"element_token": token})
                    if not ok_c and "background_unavailable" in out_c.lower():
                        ok_c, out_c = self._call_cua("click", {"element_token": token, "delivery_mode": "foreground"})
                    if not ok_c:
                        return False, f"Step {idx}: Click '{step.target}' ({token}) failed: {out_c}", screenshots
                    time.sleep(0.8)
                    logs.append(f"Step {idx}: Clicked '{matched or step.target}' ({token})")
            elif act == "scroll":
                if not w or w.get("pid") is None:
                    return False, f"Step {idx}: Target window '{desktop.window_title}' not found", screenshots
                direction = (step.target or "down").lower()
                amount = int(float(step.value or 5))
                ok_sc, out_sc = self._call_cua(
                    "scroll",
                    {"pid": int(w["pid"]), "window_id": int(w["window_id"]), "direction": direction, "amount": amount},
                )
                if not ok_sc:
                    return False, f"Step {idx}: Scroll {direction} failed: {out_sc}", screenshots
                time.sleep(0.5)
                logs.append(f"Step {idx}: Scrolled {direction} x{amount}")
            elif act == "hotkey":
                keys = [k.strip() for k in (step.value or "").split("+") if k.strip()]
                params: dict[str, Any] = {"keys": keys}
                if w and w.get("pid") is not None:
                    params["pid"] = int(w["pid"])
                ok_h, out_h = self._call_cua("hotkey", params)
                if not ok_h:
                    return False, f"Step {idx}: Hotkey '{step.value}' failed: {out_h}", screenshots
                logs.append(f"Step {idx}: Hotkey '{step.value}'")
            elif act == "type":
                params_t: dict[str, Any] = {"text": step.value or ""}
                if w and w.get("pid") is not None:
                    params_t["pid"] = int(w["pid"])
                ok_t, out_t = self._call_cua("type_text", params_t)
                if not ok_t:
                    return False, f"Step {idx}: Type failed: {out_t}", screenshots
                logs.append(f"Step {idx}: Typed text")
            else:
                return False, f"Step {idx}: Unknown desktop step action '{step.action}'", screenshots

            if step.screenshot:
                shot = shots_dir / f"step_{idx:02d}_{act}.png"
                if self.capture_window_screenshot(desktop.window_title, shot, win=w):
                    screenshots.append(str(shot))
        return True, "\n".join(logs), screenshots
