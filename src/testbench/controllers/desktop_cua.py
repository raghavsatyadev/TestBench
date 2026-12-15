"""DesktopAppController using cua-driver CLI + Windows process/server fixtures."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

from testbench.models import BenchConfig, DesktopConfig, FlowStep


class DesktopCuaController:
    """Drives native Windows Compose Desktop apps via cua-driver while keeping logged-in servers ready."""

    def __init__(self, cfg: BenchConfig) -> None:
        self.cfg = cfg
        self.cua = cfg.tools.cua_driver
        self._spawned_procs: list[subprocess.Popen[bytes]] = []

    def _call_cua(self, tool: str, params: dict[str, Any] | None = None, timeout: int = 20) -> tuple[bool, str]:
        proc = subprocess.run(
            [self.cua, "call", tool, json.dumps(params or {})],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode == 0, (proc.stdout or proc.stderr or "").strip()

    def list_windows(self) -> list[dict[str, Any]]:
        ok, out = self._call_cua("list_windows", {})
        if ok and out:
            try:
                data = json.loads(out)
                if isinstance(data, list):
                    return data
                return data.get("windows") or data.get("_legacy_windows") or []
            except Exception:
                pass
        return []

    def find_window(self, title_substring: str) -> dict[str, Any] | None:
        needle = title_substring.lower()
        for w in self.list_windows():
            title = str(w.get("title", "")).lower()
            if needle in title:
                return w
        return None

    def ensure_app_ready(self, desktop: DesktopConfig, wait_sec: int = 12) -> tuple[bool, str]:
        """Reuse an already-open logged-in window, or launch exe_path if closed."""
        win = self.find_window(desktop.window_title)
        if win:
            if win.get("window_id") is not None:
                self._call_cua("bring_to_front", {"window_id": win["window_id"]})
            return True, f"Reused running desktop window '{win.get('title')}'"

        if desktop.exe_path and Path(desktop.exe_path).exists():
            proc = subprocess.Popen(
                [desktop.exe_path],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            self._spawned_procs.append(proc)
            deadline = time.time() + wait_sec
            while time.time() < deadline:
                win = self.find_window(desktop.window_title)
                if win:
                    return True, f"Launched and found window '{win.get('title')}'"
                time.sleep(1.0)
            return False, f"Launched {desktop.exe_path}, but window '{desktop.window_title}' did not appear."
        return False, f"Desktop app '{desktop.window_title}' is not running and no exe_path is configured."

    def capture_window_screenshot(self, title: str, out_path: Path) -> bool:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        # Try ffmpeg gdigrab single frame of the target window title, fallback to desktop capture
        cmd = [
            self.cfg.tools.ffmpeg, "-y", "-loglevel", "error",
            "-f", "gdigrab", "-framerate", "1",
            "-i", f"title={title}", "-frames:v", "1", str(out_path),
        ]
        res = subprocess.run(cmd, capture_output=True, timeout=15)
        if res.returncode == 0 and out_path.exists() and out_path.stat().st_size > 0:
            return True
        fallback = [
            self.cfg.tools.ffmpeg, "-y", "-loglevel", "error",
            "-f", "gdigrab", "-framerate", "1",
            "-i", "desktop", "-frames:v", "1", str(out_path),
        ]
        res2 = subprocess.run(fallback, capture_output=True, timeout=15)
        return res2.returncode == 0 and out_path.exists()

    def execute_steps(
        self,
        desktop: DesktopConfig,
        steps: list[FlowStep],
        shots_dir: Path,
    ) -> tuple[bool, str, list[str]]:
        """Run declarative Desktop UI steps via cua-driver."""
        ok, msg = self.ensure_app_ready(desktop)
        if not ok:
            return False, msg, []

        screenshots: list[str] = []
        logs: list[str] = [msg]
        for idx, step in enumerate(steps, start=1):
            act = step.action.lower()
            if act == "wait":
                time.sleep(float(step.value or 1.5))
            elif act == "assert_window":
                w = self.find_window(step.target or desktop.window_title)
                if not w:
                    return False, f"Step {idx}: Window '{step.target or desktop.window_title}' disappeared", screenshots
                logs.append(f"Step {idx}: Verified window '{w.get('title')}'")
            elif act == "accessibility_tree":
                w = self.find_window(desktop.window_title)
                params = {"window_id": w["window_id"]} if (w and w.get("window_id") is not None) else {}
                ok_a, out_a = self._call_cua("get_accessibility_tree", params)
                if not ok_a:
                    return False, f"Step {idx}: Failed accessibility tree: {out_a}", screenshots
                if step.value and step.value.lower() not in out_a.lower():
                    return False, f"Step {idx}: Expected text '{step.value}' not found in desktop UI tree", screenshots
                logs.append(f"Step {idx}: Verified desktop UI text '{step.value or 'tree'}'")
            elif act == "click_text":
                ok_c, out_c = self._call_cua("click", {"text": step.target or ""})
                if not ok_c:
                    return False, f"Step {idx}: Click '{step.target}' failed: {out_c}", screenshots
                logs.append(f"Step {idx}: Clicked '{step.target}'")
            elif act == "hotkey":
                keys = [k.strip() for k in (step.value or "").split("+") if k.strip()]
                ok_h, out_h = self._call_cua("hotkey", {"keys": keys})
                if not ok_h:
                    return False, f"Step {idx}: Hotkey '{step.value}' failed: {out_h}", screenshots
            elif act == "type":
                ok_t, out_t = self._call_cua("type_text", {"text": step.value or ""})
                if not ok_t:
                    return False, f"Step {idx}: Type failed: {out_t}", screenshots

            if step.screenshot:
                shot = shots_dir / f"step_{idx:02d}_{act}.png"
                if self.capture_window_screenshot(desktop.window_title, shot):
                    screenshots.append(str(shot))
        return True, "\n".join(logs), screenshots
