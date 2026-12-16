"""Git-diff scope detector: find which Important Projects changed since last green TestBench run."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path

from testbench.models import BenchConfig, Verdict
from testbench.settings_store import resolve_project_dir


def last_green_timestamp(reports_root: Path) -> datetime | None:
    """Return the finished_at timestamp of the most recent run with zero FAIL/FALSE_GREEN/ERROR."""
    for s_path in sorted(reports_root.glob("**/summary.json"), reverse=True):
        try:
            data = json.loads(s_path.read_text(encoding="utf-8"))
            results = data.get("results", [])
            if not results:
                continue
            bad = {Verdict.FAIL.value, Verdict.FALSE_GREEN.value, Verdict.ERROR.value}
            if not any(r.get("final_verdict") in bad for r in results):
                return datetime.fromisoformat(str(data["finished_at"]))
        except Exception:
            continue
    return None


def project_has_changes(project_dir: Path, since: datetime | None) -> tuple[bool, str]:
    """Check if a project repo has uncommitted edits or commits newer than `since`."""
    if not (project_dir / ".git").exists():
        return False, "not a git repo"
    st = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        timeout=10,
    )
    if st.returncode == 0 and (st.stdout or "").strip():
        return True, "uncommitted working tree changes"

    if since is None:
        return True, "no prior green run baseline"

    since_iso = since.strftime("%Y-%m-%dT%H:%M:%S")
    log = subprocess.run(
        ["git", "log", f"--since={since_iso}", "--oneline", "-n", "1"],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        timeout=10,
    )
    if log.returncode == 0 and (log.stdout or "").strip():
        return True, f"commit since {since_iso}: {(log.stdout or '').strip()[:70]}"
    return False, "clean since last green run"


def detect_changed_projects(cfg: BenchConfig, reports_root: Path) -> dict[str, str]:
    """Return {project_id: reason} for all Important Projects changed since last green run."""
    since = last_green_timestamp(reports_root)
    changed: dict[str, str] = {}
    for pid, proj in cfg.projects.items():
        pdir = resolve_project_dir(cfg.workspace_root, proj.path)
        if not pdir.exists():
            continue
        is_changed, reason = project_has_changes(pdir, since)
        if is_changed:
            changed[pid] = reason
    return changed
