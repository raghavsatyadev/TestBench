"""Delete one run or a whole date from the reports folder (goes to the Recycle Bin / trash)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from testbench.models import SuiteRunSummary

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_RUN_RE = re.compile(r"run-[A-Za-z0-9_-]+")
_ACTIVE_RUN_SEC = 30 * 60


class CleanupError(Exception):
    """A delete request that cannot be carried out; `status` is the HTTP code to answer with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def move_to_trash(path: Path) -> None:
    """Send a folder to the Recycle Bin / trash. Never falls back to a permanent delete."""
    if os.name == "nt":
        script = (
            "Add-Type -AssemblyName Microsoft.VisualBasic; "
            "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory("
            "$env:TB_TRASH_PATH, 'OnlyErrorDialogs', 'SendToRecycleBin')"
        )
        cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command", script]
    elif tool := shutil.which("gio"):
        cmd = [tool, "trash", str(path)]
    elif tool := shutil.which("trash"):
        cmd = [tool, str(path)]
    else:
        raise CleanupError(501, "No trash tool found on this computer (install `gio` or `trash`).")
    try:
        subprocess.run(
            cmd,
            capture_output=True,
            timeout=120,
            env={**os.environ, "TB_TRASH_PATH": str(path)},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CleanupError(500, f"Could not delete {path.name}: {exc}") from exc
    if path.exists():
        raise CleanupError(500, f"Could not delete {path.name}. Close any video or log from it and try again.")


def _has_active_run(date_dir: Path) -> bool:
    """A run folder has no summary.json until the run ends."""
    now = time.time()
    for run_dir in date_dir.glob("run-*"):
        if not run_dir.is_dir() or (run_dir / "summary.json").exists():
            continue
        newest = max((p.stat().st_mtime for p in [run_dir, *run_dir.rglob("*")] if p.exists()), default=0.0)
        if now - newest < _ACTIVE_RUN_SEC:
            return True
    return False


def _result_keys(summary_path: Path) -> set[tuple[str, str, str]]:
    data = json.loads(summary_path.read_text(encoding="utf-8"))
    return {
        (str(r.get("flow_id")), str(r.get("device_serial")), str(r.get("started_at"))) for r in data.get("results", [])
    }


def _drop_from_project_pages(date_dir: Path, gone: set[tuple[str, str, str]]) -> None:
    """The per-project pages keep their own copies of a run's media, so remove those too."""
    from testbench.reporting.html_report import report_env
    from testbench.reporting.project_extract import project_flow_dir, render_project_page

    for summary_path in date_dir.glob("*/project_summary.json"):
        proj_dir = summary_path.parent
        summary = SuiteRunSummary.model_validate_json(summary_path.read_text(encoding="utf-8"))
        raw = json.loads(summary_path.read_text(encoding="utf-8")).get("results", [])
        keys = [(str(r.get("flow_id")), str(r.get("device_serial")), str(r.get("started_at"))) for r in raw]
        kept = [res for res, key in zip(summary.results, keys, strict=True) if key not in gone]
        if len(kept) == len(summary.results):
            continue
        if not kept:
            move_to_trash(proj_dir)
            continue
        for res, key in zip(summary.results, keys, strict=True):
            flow_dir = project_flow_dir(proj_dir, res)
            if key in gone and flow_dir.is_dir():
                move_to_trash(flow_dir)
        summary.run_id = "Remaining runs"
        render_project_page(proj_dir, kept[0].project_name, kept, set(), summary, report_env())


def delete_reports(reports_root: Path, run_date: Any, run_id: Any = None) -> dict[str, Any]:
    """Delete `reports/<date>/<run_id>`, or all of `reports/<date>` without a run_id, and rebuild the index."""
    from testbench.reporting.html_report import rebuild_date_index

    if not isinstance(run_date, str) or not _DATE_RE.fullmatch(run_date):
        raise CleanupError(400, "Unknown date.")
    if run_id is not None and (not isinstance(run_id, str) or not _RUN_RE.fullmatch(run_id)):
        raise CleanupError(400, "Unknown run.")
    root = reports_root.resolve()
    date_dir = root / run_date
    target = date_dir / run_id if run_id else date_dir
    if not target.is_dir() or target.resolve() != target:
        raise CleanupError(404, "Already deleted. Reload the page.")

    if run_id:
        summary_path = target / "summary.json"
        if not summary_path.exists():
            raise CleanupError(409, "This run has not finished yet.")
        gone = _result_keys(summary_path)
        move_to_trash(target)
        _drop_from_project_pages(date_dir, gone)
    else:
        if _has_active_run(date_dir):
            raise CleanupError(409, "A test run is still in progress on this date. Try again when it ends.")
        move_to_trash(target)
    rebuild_date_index(reports_root)
    return {"ok": True, "deleted": f"{run_date}/{run_id}" if run_id else run_date}
