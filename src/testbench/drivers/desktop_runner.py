"""Windows Desktop CUA flow execution with continuous gdigrab video and component logs."""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from typing import Any

from testbench.audit.a11y_audit import audit_desktop_uia
from testbench.capture.logs import ComponentLogCollector
from testbench.capture.recorder import DesktopVideoRecorder, normalize_mp4
from testbench.controllers.desktop_cua import DesktopCuaController
from testbench.models import A11yAuditResult, BenchConfig, FlowRunResult, FlowSpec, ProjectConfig, Verdict


def run_desktop_flow(
    cfg: BenchConfig,
    cua: DesktopCuaController,
    project: ProjectConfig,
    flow: FlowSpec,
    artifacts_dir: Path,
    started: datetime,
) -> FlowRunResult:
    """Execute a Windows Desktop flow via cua-driver with normalized H.264 MP4 recording."""
    assert project.desktop is not None
    # Ensure window exists before recording so frame 0 is never missing or blank
    ready_ok, _ = cua.ensure_app_ready(project.desktop)
    recorder = DesktopVideoRecorder(
        project.desktop.window_title,
        artifacts_dir / "recording.mp4",
        cfg.tools.ffmpeg,
        cua=cua,
    )
    uia_state: dict[str, Any] = {}
    metrics: dict[str, Any] = {}
    try:
        if ready_ok:
            recorder.start()
        ok, log_text, shots = cua.execute_steps(project.desktop, flow.steps, artifacts_dir / "screenshots")
    finally:
        try:
            uia_state = cua.snapshot_accessibility_tree(project.desktop)
        except Exception as exc:
            metrics.setdefault("capture_warnings", []).append(f"uia_tree: {exc}")
        vid = recorder.stop() if ready_ok else None
        if vid is not None:
            vid = normalize_mp4(vid, artifacts_dir / "recording.mp4", cfg.tools.ffmpeg)

    uia_path = artifacts_dir / "uia_tree.json"
    if uia_state:
        try:
            uia_path.write_text(json.dumps(uia_state, ensure_ascii=False), encoding="utf-8")
        except Exception as exc:
            metrics.setdefault("capture_warnings", []).append(f"uia_tree_write: {exc}")
    a11y: A11yAuditResult = audit_desktop_uia(uia_state) if uia_state else A11yAuditResult(status="SKIPPED")

    collector = ComponentLogCollector(cfg.tools.adb)
    log_info = collector.write_text_logs(log_text.splitlines(), artifacts_dir / "component.log")
    finished = datetime.now()
    verdict = Verdict.PASS if ok else Verdict.FAIL
    return FlowRunResult(
        flow_id=flow.id,
        project_id=project.id,
        project_name=project.name,
        flow_name=flow.name,
        journey=flow.journey,
        driver=flow.driver.value,
        device_serial="windows-desktop",
        device_name=f"Windows Desktop ({project.desktop.window_title})",
        started_at=started,
        finished_at=finished,
        duration_sec=round((finished - started).total_seconds(), 2),
        runner_verdict=verdict,
        final_verdict=verdict,
        error_message="" if ok else log_text,
        runner_stdout=log_text,
        component_log_file=str(log_info["path"]),
        component_log_lines=int(log_info["lines"]),
        error_log_count=int(log_info["error_count"]),
        video_file=str(vid) if vid else None,
        screenshots=shots,
        ui_dump_file=str(uia_path) if uia_path.is_file() else None,
        a11y_audit=a11y,
        metrics=metrics,
    )
