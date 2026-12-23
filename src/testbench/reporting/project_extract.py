"""Extract full per-project verification bundles into gitignored reports/<date>/<project-name>/."""

from __future__ import annotations

import json
import re
import shutil
from collections import defaultdict
from pathlib import Path
from typing import Any

from jinja2 import Environment

from testbench.audit.layman_explainer import TRIAGE_LABELS, cluster_failures, triage_tag_for_result
from testbench.models import FlowRunResult, SuiteRunSummary, Verdict
from testbench.reporting.agent_brief import build_agent_brief

_TRIAGE_CLASSES = {"APP_BUG": "pill-fail", "OUTDATED_TEST": "pill-warn", "DEVICE_HICCUP": "pill-info"}


def _safe_folder_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", (name or "").strip())
    return cleaned.strip(" .") or "unknown-project"


def _copy_if_exists(src: str | None, dst: Path) -> Path | None:
    if not src:
        return None
    sp = Path(src)
    if not sp.is_file():
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    if sp.resolve() != dst.resolve():
        shutil.copy2(sp, dst)
    return dst


def _write_trace_txt(res: FlowRunResult, out_file: Path) -> None:
    lines = [
        f"Project:       {res.project_name} ({res.project_id})",
        f"Flow:          {res.flow_name} ({res.flow_id})",
        f"Journey:       {res.journey}",
        f"Driver:        {res.driver}",
        f"Device:        {res.device_name} [{res.device_serial}]",
        f"Started:       {res.started_at.isoformat()}",
        f"Finished:      {res.finished_at.isoformat()}",
        f"Duration:      {res.duration_sec}s (attempts={res.attempts})",
        f"RunnerVerdict: {res.runner_verdict.value}",
        f"FinalVerdict:  {res.final_verdict.value}",
        f"VideoAudit:    {res.video_audit.verdict.value} (model={res.video_audit.model_used or '-'})",
    ]
    if res.video_audit.summary:
        lines.append(f"AuditSummary:  {res.video_audit.summary}")
    if res.video_audit.matched_expectations:
        lines.append("\n=== MATCHED VISUAL EXPECTATIONS ===")
        lines.extend(f"+ {x}" for x in res.video_audit.matched_expectations)
    if res.video_audit.missed_expectations:
        lines.append("\n=== MISSED VISUAL EXPECTATIONS ===")
        lines.extend(f"- {x}" for x in res.video_audit.missed_expectations)
    if res.video_audit.findings:
        lines.append("\n=== VIDEO FINDINGS ===")
        for fnd in res.video_audit.findings:
            ts = f"{fnd.timestamp_sec:.1f}s" if fnd.timestamp_sec is not None else "n/a"
            lines.append(f"[{fnd.severity.upper()} @ {ts}] {fnd.observation}")
    if res.metrics:
        lines.append("\n=== METRICS ===")
        lines.append(json.dumps(res.metrics, indent=2, ensure_ascii=False))
    if res.error_message:
        lines.append("\n=== ERROR MESSAGE ===")
        lines.append(res.error_message)
    if res.diagnosis:
        lines.append("\n=== PLAIN-ENGLISH DIAGNOSIS ===")
        lines.append(f"Tried:     {res.diagnosis.what_user_tried}")
        lines.append(f"Happened:  {res.diagnosis.what_happened}")
        lines.append(f"Why:       {res.diagnosis.why_in_layman_terms}")
        lines.append(f"Fix:       {res.diagnosis.suggested_fix}")
    lines.append("\n=== STEP EXECUTION TRACE ===")
    lines.append(res.runner_stdout or "(no step stdout recorded)")
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def project_flow_dir(proj_dir: Path, res: FlowRunResult) -> Path:
    safe_dev = re.sub(r"[^A-Za-z0-9_-]+", "_", res.device_serial or "host").strip("_") or "host"
    return proj_dir / f"{_safe_folder_name(res.flow_id)}__{safe_dev}"


def render_project_page(
    proj_dir: Path,
    proj_name: str,
    all_proj_results: list[FlowRunResult],
    new_keys: set[tuple[str, str]],
    summary: SuiteRunSummary,
    env: Environment,
) -> dict[str, int]:
    """Write one project's page and summary; media is copied only for `new_keys`. Returns the verdict counts."""
    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {v.value: 0 for v in Verdict}
    for res in all_proj_results:
        counts[res.final_verdict.value] = counts.get(res.final_verdict.value, 0) + 1
        flow_dir = project_flow_dir(proj_dir, res)
        is_fresh = (res.flow_id, res.device_serial) in new_keys
        if is_fresh:
            if flow_dir.exists():
                shutil.rmtree(flow_dir, ignore_errors=True)
            flow_dir.mkdir(parents=True, exist_ok=True)
            vid_dst = _copy_if_exists(res.video_file, flow_dir / "recording.mp4")
            is_private = bool(res.privacy_blurred or res.video_privacy_blurred)
            log_dst = None if is_private else _copy_if_exists(res.component_log_file, flow_dir / "component.log")
            ui_dst = None if is_private else _copy_if_exists(res.ui_dump_file, flow_dir / "ui_dump.xml")
            contact_dst = _copy_if_exists(
                res.video_audit.contact_sheet, flow_dir / "screenshots" / "contact_sheet.png"
            )
            diff_dst = _copy_if_exists(
                res.visual_diff.diff_image_path, flow_dir / "screenshots" / "visual_diff.png"
            )
            trace_dst = flow_dir / "runner_trace.txt"
            _write_trace_txt(res, trace_dst)
            shot_hrefs: list[str] = []
            for idx, s_path in enumerate(res.screenshots, start=1):
                sp = Path(s_path)
                dst = _copy_if_exists(s_path, flow_dir / "screenshots" / f"{idx:02d}_{sp.name}")
                if dst:
                    shot_hrefs.append(dst.relative_to(proj_dir).as_posix())
        else:
            vid_dst = (flow_dir / "recording.mp4") if (flow_dir / "recording.mp4").is_file() else None
            log_dst = (flow_dir / "component.log") if (flow_dir / "component.log").is_file() else None
            ui_dst = (flow_dir / "ui_dump.xml") if (flow_dir / "ui_dump.xml").is_file() else None
            contact_dst = (
                (flow_dir / "screenshots" / "contact_sheet.png")
                if (flow_dir / "screenshots" / "contact_sheet.png").is_file()
                else None
            )
            diff_dst = (
                (flow_dir / "screenshots" / "visual_diff.png")
                if (flow_dir / "screenshots" / "visual_diff.png").is_file()
                else None
            )
            trace_dst = flow_dir / "runner_trace.txt"
            shots_folder = flow_dir / "screenshots"
            shot_hrefs = (
                [
                    p.relative_to(proj_dir).as_posix()
                    for p in sorted(shots_folder.glob("*.png"))
                    if p.name not in ("contact_sheet.png", "visual_diff.png")
                ]
                if shots_folder.is_dir()
                else []
            )

        log_preview = ""
        if log_dst and log_dst.exists():
            log_preview = "\n".join(log_dst.read_text(encoding="utf-8", errors="replace").splitlines()[-250:])

        triage_tag = ""
        if res.final_verdict in (Verdict.FAIL, Verdict.FALSE_GREEN, Verdict.ERROR):
            triage_tag = (
                res.diagnosis.triage_tag
                if res.diagnosis and res.diagnosis.triage_tag in TRIAGE_LABELS
                else triage_tag_for_result(res, res.diagnosis.key_log_excerpt if res.diagnosis else "")
            )
        step_thumbs = [
            {
                "href": href,
                "label": "Final screen" if Path(href).stem.startswith("final") else Path(href).stem.replace("_", " "),
                "timestamp_sec": None,
                "step_index": None,
                "healed_to": None,
            }
            for href in shot_hrefs
        ]
        rows.append(
            {
                "data": res,
                "video_href": vid_dst.relative_to(proj_dir).as_posix() if vid_dst else None,
                "log_href": log_dst.relative_to(proj_dir).as_posix() if log_dst else None,
                "trace_href": trace_dst.relative_to(proj_dir).as_posix() if trace_dst.exists() else None,
                "ui_dump_href": ui_dst.relative_to(proj_dir).as_posix() if ui_dst else None,
                "contact_sheet_href": contact_dst.relative_to(proj_dir).as_posix() if contact_dst else None,
                "visual_diff_href": diff_dst.relative_to(proj_dir).as_posix() if diff_dst else None,
                "screenshot_hrefs": shot_hrefs,
                "step_thumbs": step_thumbs,
                "keyframe_hrefs": [],
                "log_preview": log_preview,
                "agent_brief": build_agent_brief(res, proj_dir),
                "triage_label": TRIAGE_LABELS.get(triage_tag, ""),
                "triage_class": _TRIAGE_CLASSES.get(triage_tag, ""),
            }
        )

    proj_summary = SuiteRunSummary(
        run_id=f"{summary.run_id} · {proj_name}",
        run_date=summary.run_date,
        started_at=summary.started_at,
        finished_at=summary.finished_at,
        duration_sec=round(sum(r.duration_sec for r in all_proj_results), 2),
        tier=summary.tier,
        devices_seen=summary.devices_seen,
        results=all_proj_results,
        report_dir=str(proj_dir),
        html_report_path=str(proj_dir / "index.html"),
    )
    (proj_dir / "project_summary.json").write_text(proj_summary.model_dump_json(indent=2), encoding="utf-8")

    failures = [row for row in rows if row["data"].final_verdict in (Verdict.FAIL, Verdict.FALSE_GREEN, Verdict.ERROR)]
    html = env.get_template("run_report.html.j2").render(
        summary=proj_summary,
        counts=counts,
        rows=rows,
        failures=failures,
        failure_clusters=cluster_failures(all_proj_results),
        projects=[proj_name],
        journeys=sorted({r.journey for r in all_proj_results}),
        devices=sorted({r.device_name for r in all_proj_results}),
        index_href="../../index.html",
    )
    (proj_dir / "index.html").write_text(html, encoding="utf-8")
    return counts


def extract_project_reports(
    reports_root: Path,
    summary: SuiteRunSummary,
    env: Environment,
) -> list[dict[str, Any]]:
    """Extract logs, screenshots, videos, traces, and HTML per project under reports/<date>/<project-name>/."""
    by_project: dict[str, list[FlowRunResult]] = defaultdict(list)
    for res in summary.results:
        by_project[res.project_name].append(res)

    date_dir = reports_root / summary.run_date
    extracted: list[dict[str, Any]] = []

    for proj_name, proj_results in sorted(by_project.items()):
        proj_dir = date_dir / _safe_folder_name(proj_name)
        proj_dir.mkdir(parents=True, exist_ok=True)

        # Merge with earlier runs of this same project on the same date so targeted -j runs accumulate cleanly
        merged_by_key: dict[tuple[str, str], FlowRunResult] = {}
        existing_summary_path = proj_dir / "project_summary.json"
        if existing_summary_path.exists():
            try:
                prev = SuiteRunSummary.model_validate(json.loads(existing_summary_path.read_text(encoding="utf-8")))
                # Never overwrite a newer project bundle when re-auditing an older run from the same date
                if prev.started_at.replace(tzinfo=None) > summary.started_at.replace(tzinfo=None):
                    extracted.append(
                        {
                            "project_name": proj_name,
                            "folder": proj_dir.relative_to(reports_root).as_posix(),
                            "href": (proj_dir / "index.html").relative_to(reports_root).as_posix(),
                            "total": len(prev.results),
                            "counts": prev.counts,
                        }
                    )
                    continue
                for old_r in prev.results:
                    merged_by_key[(old_r.flow_id, old_r.device_serial)] = old_r
            except Exception:
                pass
        for res in proj_results:
            merged_by_key[(res.flow_id, res.device_serial)] = res
        all_proj_results = list(merged_by_key.values())

        new_keys = {(r.flow_id, r.device_serial) for r in proj_results}
        counts = render_project_page(proj_dir, proj_name, all_proj_results, new_keys, summary, env)
        extracted.append(
            {
                "project_name": proj_name,
                "folder": proj_dir.relative_to(reports_root).as_posix(),
                "href": (proj_dir / "index.html").relative_to(reports_root).as_posix(),
                "total": len(all_proj_results),
                "counts": counts,
            }
        )
    return extracted
