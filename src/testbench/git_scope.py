"""Git-diff scope detector: find which Important Projects changed since last green TestBench run."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime
from pathlib import Path

from testbench.models import BenchConfig, Verdict
from testbench.settings_store import resolve_project_dir


def last_green_timestamps_by_project(reports_root: Path) -> dict[str, datetime]:
    """Return {project_id: started_at} for each project's most recent green run (>=1 PASS/FLAKY, 0 failures)."""
    runs: list[tuple[datetime, dict]] = []
    for s_path in reports_root.glob("**/summary.json"):
        try:
            data = json.loads(s_path.read_text(encoding="utf-8"))
            ts_raw = data.get("started_at") or data["finished_at"]
            ts = datetime.fromisoformat(str(ts_raw))
            runs.append((ts, data))
        except Exception:
            continue
    runs.sort(key=lambda x: x[0], reverse=True)

    bad = {Verdict.FAIL.value, Verdict.FALSE_GREEN.value, Verdict.ERROR.value}
    good = {Verdict.PASS.value, Verdict.FLAKY.value}
    per_project: dict[str, datetime] = {}

    for ts, data in runs:
        by_pid: dict[str, list[str]] = {}
        for r in data.get("results", []):
            pid = str(r.get("project_id") or "")
            if pid:
                by_pid.setdefault(pid, []).append(str(r.get("final_verdict") or ""))
        for pid, verdicts in by_pid.items():
            if pid in per_project:
                continue
            if any(v in good for v in verdicts) and not any(v in bad for v in verdicts):
                per_project[pid] = ts
    return per_project


def last_green_timestamp(reports_root: Path, project_id: str | None = None) -> datetime | None:
    """Return the most recent green started_at timestamp (per project if given, else latest across any project)."""
    by_proj = last_green_timestamps_by_project(reports_root)
    if project_id is not None:
        return by_proj.get(project_id)
    return max(by_proj.values()) if by_proj else None


def project_has_changes(project_dir: Path, since: datetime | None) -> tuple[bool, str]:
    """Check if a project repo has uncommitted edits or commits newer than `since`."""
    if not (project_dir / ".git").exists():
        return False, "not a git repo"
    st = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(project_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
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
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    if log.returncode == 0 and (log.stdout or "").strip():
        return True, f"commit since {since_iso}: {(log.stdout or '').strip()[:70]}"
    return False, "clean since last green run"


def detect_changed_projects_checked(
    cfg: BenchConfig, reports_root: Path
) -> tuple[dict[str, str], list[tuple[str, Path]]]:
    """Return ({project_id: reason}, [(missing_project_id, missing_path)]) for projects changed since last green run."""
    since_by_proj = last_green_timestamps_by_project(reports_root)
    changed: dict[str, str] = {}
    missing: list[tuple[str, Path]] = []
    for pid, proj in cfg.projects.items():
        pdir = resolve_project_dir(cfg.workspace_root, proj.path)
        if not pdir.exists():
            missing.append((pid, pdir))
            continue
        is_changed, reason = project_has_changes(pdir, since_by_proj.get(pid))
        if is_changed:
            changed[pid] = reason
    return changed, missing


def detect_changed_projects(cfg: BenchConfig, reports_root: Path) -> dict[str, str]:
    """Return {project_id: reason} for all Important Projects changed since their own last green run."""
    changed, _ = detect_changed_projects_checked(cfg, reports_root)
    return changed
