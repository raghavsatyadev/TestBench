"""Bridge to local Artemis autonomous visual mobile agent (when dynamic visual driving is needed)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx

from testbench.proc_util import run_with_timeout


def resolve_artemis_root(workspace_root: Path, artemis_dir: str | Path | None = None) -> Path:
    """Resolve Artemis directory from explicit setting, with sensible fallbacks."""
    raw = str(artemis_dir or "").strip()
    if raw:
        expanded = os.path.expandvars(raw).replace("${WORKSPACE_ROOT}", str(workspace_root))
        p = Path(expanded)
        return p if p.is_absolute() else (workspace_root / p).resolve()

    candidates = (
        workspace_root / "artemis",
        workspace_root.parent / "Support" / "artemis",
        workspace_root / "Support" / "artemis",
    )
    for cand in candidates:
        if cand.exists():
            return cand.resolve()
    return workspace_root / "artemis"


class ArtemisBridge:
    """Talks to the local Artemis admin server or invokes Artemis CLI as a fallback."""

    def __init__(self, workspace_root: Path, artemis_dir: str | Path | None = None) -> None:
        self.artemis_root = resolve_artemis_root(workspace_root, artemis_dir)
        self.server_url: str | None = None
        self._discover()

    def _discover(self) -> None:
        info_file = self.artemis_root / ".artemis_server.json"
        if not info_file.exists():
            return
        try:
            data = json.loads(info_file.read_text(encoding="utf-8"))
            host = data.get("host", "127.0.0.1")
            port = data.get("port")
            if port:
                self.server_url = f"http://{host}:{port}"
        except Exception:
            pass

    def is_running(self) -> bool:
        if not self.server_url:
            return False
        try:
            with httpx.Client(timeout=3.0) as client:
                r = client.get(f"{self.server_url}/health")
                return r.status_code < 500
        except Exception:
            return False

    def run_goal(self, serial: str, goal: str, timeout_sec: int = 180) -> dict[str, Any]:
        """Run an autonomous visual mobile task via Artemis CLI (`artemis/.venv`)."""
        venv_py = self.artemis_root / ".venv" / "Scripts" / "python.exe"
        if not venv_py.exists():
            return {"ok": False, "error": f"Artemis venv not found at {venv_py}", "stdout": ""}

        cmd = [str(venv_py), "-m", "artemis", "--device", serial, "--task", goal]
        try:
            rc, stdout, stderr, timed_out = run_with_timeout(
                cmd,
                cwd=self.artemis_root,
                timeout_sec=timeout_sec,
            )
        except OSError as exc:
            return {"ok": False, "error": f"Failed to launch Artemis: {exc}", "stdout": ""}
        if timed_out:
            return {"ok": False, "error": f"Artemis task timed out after {timeout_sec}s", "stdout": ""}
        ok = rc == 0
        return {
            "ok": ok,
            "error": "" if ok else (stderr or stdout or "Artemis task failed")[-800:],
            "stdout": (stdout or "")[-4000:],
        }
