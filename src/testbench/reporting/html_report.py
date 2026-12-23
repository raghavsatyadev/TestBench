"""Generate date-wise self-contained HTML reports, cross-date diffs, JUnit XML, and Allure JSON."""

from __future__ import annotations

import json
import os
import re
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, select_autoescape

from testbench.audit.layman_explainer import TRIAGE_LABELS, cluster_failures, triage_tag_for_result
from testbench.config_loader import load_config, repo_root
from testbench.models import FlowRunResult, SuiteRunSummary, Verdict
from testbench.reporting.agent_brief import build_agent_brief
from testbench.reporting.project_extract import extract_project_reports
from testbench.settings_store import inspect_project_paths


def report_env() -> Environment:
    templates_dir = Path(__file__).parent / "templates"
    # "html.j2" matters: logs, errors and briefs are untrusted text in the run report.
    return Environment(loader=FileSystemLoader(str(templates_dir)), autoescape=select_autoescape(["html", "html.j2"]))


def _rel_href(target: str | None, base_dir: Path) -> str | None:
    if not target:
        return None
    p = Path(target)
    if not p.exists():
        return None
    try:
        return Path(os.path.relpath(p, base_dir)).as_posix()
    except ValueError:
        return p.as_uri()


_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _clean_xml(text: str) -> str:
    return _XML_CTRL_RE.sub("", text or "")


def _sorted_summary_files(reports_root: Path) -> list[tuple[datetime, Path, dict[str, Any]]]:
    """Load all summary.json files sorted newest-first by their stored started_at timestamp."""
    loaded: list[tuple[datetime, Path, dict[str, Any]]] = []
    for s_path in reports_root.glob("**/summary.json"):
        try:
            data = json.loads(s_path.read_text(encoding="utf-8"))
            raw_ts = str(data.get("started_at") or data.get("finished_at") or "")
            ts = datetime.fromisoformat(raw_ts) if raw_ts else datetime.fromtimestamp(s_path.stat().st_mtime)
            loaded.append((ts, s_path, data))
        except Exception:
            continue
    loaded.sort(key=lambda item: item[0], reverse=True)
    return loaded


def _load_previous_verdicts(
    reports_root: Path,
    current_run_id: str,
    current_started_at: datetime | None = None,
) -> dict[tuple[str, str, str], str]:
    """Load the most recent prior verdict for each (project_id, flow_id, device_serial) across older runs."""
    mapping: dict[tuple[str, str, str], str] = {}
    for ts, _, data in _sorted_summary_files(reports_root):
        if data.get("run_id") == current_run_id:
            continue
        if current_started_at is not None and ts >= current_started_at:
            continue
        for r in data.get("results", []):
            key = (str(r["project_id"]), str(r["flow_id"]), str(r["device_serial"]))
            if key not in mapping:
                mapping[key] = str(r["final_verdict"])
    return mapping


def compute_regression_diffs(reports_root: Path, summary: SuiteRunSummary) -> None:
    """Compare each flow verdict against the previous run to flag NEW_FAIL / FIXED / PERSISTENT_FAIL."""
    prev = _load_previous_verdicts(reports_root, summary.run_id, current_started_at=summary.started_at)
    fail_set = {Verdict.FAIL.value, Verdict.FALSE_GREEN.value, Verdict.ERROR.value}
    for r in summary.results:
        key = (r.project_id, r.flow_id, r.device_serial)
        old = prev.get(key)
        cur = r.final_verdict.value
        if old is None:
            r.diff_vs_prev = "NEW"
        elif cur in fail_set and old not in fail_set:
            r.diff_vs_prev = "NEW_FAIL"
        elif cur not in fail_set and old in fail_set:
            r.diff_vs_prev = "FIXED"
        elif cur in fail_set and old in fail_set:
            r.diff_vs_prev = "PERSISTENT_FAIL"
        else:
            r.diff_vs_prev = "UNCHANGED"


_TRIAGE_CLASSES = {"APP_BUG": "pill-fail", "OUTDATED_TEST": "pill-warn", "DEVICE_HICCUP": "pill-info"}


def _triage_fields(tag: str) -> dict[str, str]:
    return {"triage_label": TRIAGE_LABELS.get(tag, ""), "triage_class": _TRIAGE_CLASSES.get(tag, "")}


def _row_triage(r: FlowRunResult) -> dict[str, str]:
    if r.final_verdict not in (Verdict.FAIL, Verdict.FALSE_GREEN, Verdict.ERROR):
        return _triage_fields("")
    diag = r.diagnosis
    if diag and diag.triage_tag in TRIAGE_LABELS:
        return _triage_fields(diag.triage_tag)
    return _triage_fields(triage_tag_for_result(r, diag.key_log_excerpt if diag else ""))


def _step_thumbs(r: FlowRunResult, run_dir: Path) -> list[dict[str, Any]]:
    """Screenshots in step order, each with the video time it was taken (when known)."""
    thumbs: list[dict[str, Any]] = []
    seen: set[Path] = set()

    def add(path: str, label: str, ts: float | None, idx: int | None, healed: str | None) -> None:
        href = _rel_href(path, run_dir)
        if not href or Path(path).resolve() in seen:
            return
        seen.add(Path(path).resolve())
        thumbs.append(
            {"href": href, "label": label, "timestamp_sec": ts, "step_index": idx, "healed_to": healed}
        )

    for s in r.step_records:
        if s.screenshot_path:
            add(s.screenshot_path, f"Step {s.index} · {s.action}", s.timestamp_sec, s.index, s.healed_to)
    for shot in r.screenshots:
        stem = Path(shot).stem
        is_final = stem.startswith("final")
        label = "Final screen" if is_final else stem.replace("_", " ")
        add(shot, label, r.duration_sec if is_final else None, None, None)
    return thumbs


def _prepare_view_rows(results: list[FlowRunResult], run_dir: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for r in results:
        log_preview = ""
        if r.component_log_file and Path(r.component_log_file).exists():
            lines = Path(r.component_log_file).read_text(encoding="utf-8", errors="replace").splitlines()
            log_preview = "\n".join(lines[-250:])
        rows.append(
            {
                "data": r,
                "video_href": _rel_href(r.video_file, run_dir),
                "log_href": _rel_href(r.component_log_file, run_dir),
                "trace_href": None,
                "ui_dump_href": _rel_href(r.ui_dump_file, run_dir),
                "contact_sheet_href": _rel_href(r.video_audit.contact_sheet, run_dir),
                "visual_diff_href": _rel_href(r.visual_diff.diff_image_path, run_dir),
                "screenshot_hrefs": [h for s in r.screenshots if (h := _rel_href(s, run_dir))],
                "keyframe_hrefs": [h for k in r.video_audit.keyframes if (h := _rel_href(k, run_dir))],
                "log_preview": log_preview,
                "agent_brief": build_agent_brief(r, run_dir),
                "step_thumbs": _step_thumbs(r, run_dir),
                **_row_triage(r),
            }
        )
    return rows


def export_junit_xml(summary: SuiteRunSummary, out_file: Path) -> Path:
    suite = ET.Element(
        "testsuite",
        name=_clean_xml(f"TestBench-{summary.run_id}"),
        tests=str(len(summary.results)),
        failures=str(summary.counts.get("FAIL", 0) + summary.counts.get("FALSE_GREEN", 0)),
        errors=str(summary.counts.get("ERROR", 0)),
        skipped=str(summary.counts.get("SKIPPED", 0)),
        time=str(summary.duration_sec),
    )
    for r in summary.results:
        tc = ET.SubElement(
            suite,
            "testcase",
            classname=_clean_xml(f"{r.project_id}.{r.journey}.{r.device_serial}"),
            name=_clean_xml(r.flow_name),
            time=str(r.duration_sec),
        )
        if r.final_verdict in (Verdict.FAIL, Verdict.FALSE_GREEN, Verdict.ERROR):
            tag = "error" if r.final_verdict == Verdict.ERROR else "failure"
            fail_el = ET.SubElement(tc, tag, message=_clean_xml(r.error_message[:300] or r.final_verdict.value))
            if r.diagnosis:
                fail_el.text = _clean_xml(f"{r.diagnosis.why_in_layman_terms}\n\n{r.diagnosis.key_log_excerpt}")
        elif r.final_verdict == Verdict.SKIPPED:
            ET.SubElement(tc, "skipped", message=_clean_xml(r.error_message[:200]))
    ET.ElementTree(suite).write(out_file, encoding="utf-8", xml_declaration=True)
    return out_file


def export_allure_results(summary: SuiteRunSummary, allure_dir: Path) -> Path:
    """Emit standard Allure 2/3 result JSON files so Allure CLI can ingest any TestBench run."""
    allure_dir.mkdir(parents=True, exist_ok=True)
    status_map = {
        Verdict.PASS: "passed",
        Verdict.FLAKY: "passed",
        Verdict.FAIL: "failed",
        Verdict.FALSE_GREEN: "failed",
        Verdict.ERROR: "broken",
        Verdict.SKIPPED: "skipped",
    }
    for r in summary.results:
        uid = str(uuid.uuid4())
        payload = {
            "uuid": uid,
            "name": f"{r.project_name} / {r.flow_name} [{r.device_name}]",
            "fullName": f"{r.project_id}.{r.journey}.{r.flow_id}.{r.device_serial}",
            "status": status_map.get(r.final_verdict, "unknown"),
            "statusDetails": {
                "flaky": r.final_verdict == Verdict.FLAKY,
                "message": (r.diagnosis.why_in_layman_terms if r.diagnosis else r.error_message),
                "trace": r.diagnosis.key_log_excerpt if r.diagnosis else r.error_message,
            },
            "start": int(r.started_at.timestamp() * 1000),
            "stop": int(r.finished_at.timestamp() * 1000),
            "labels": [
                {"name": "suite", "value": r.project_name},
                {"name": "feature", "value": r.journey},
                {"name": "host", "value": r.device_name},
                {"name": "tag", "value": r.driver},
                {"name": "video_audit", "value": r.video_audit.verdict.value},
            ],
        }
        (allure_dir / f"{uid}-result.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return allure_dir


def generate_reports(reports_root: Path, summary: SuiteRunSummary) -> tuple[Path, Path]:
    """Write summary.json, per-run date-wise HTML report, master date index, JUnit XML, and Allure JSON."""
    run_dir = Path(summary.report_dir)
    run_dir.mkdir(parents=True, exist_ok=True)

    compute_regression_diffs(reports_root, summary)
    summary.html_report_path = str(run_dir / "index.html")
    (run_dir / "summary.json").write_text(summary.model_dump_json(indent=2), encoding="utf-8")

    export_junit_xml(summary, run_dir / "junit.xml")
    export_allure_results(summary, run_dir / "allure-results")

    env = report_env()

    rows = _prepare_view_rows(summary.results, run_dir)
    failure_clusters = cluster_failures(summary.results)
    cluster_of = {
        (i["project_name"], i["flow_id"], i["device_serial"]): c for c in failure_clusters for i in c["items"]
    }
    for row in rows:
        r = row["data"]
        if cluster := cluster_of.get((r.project_name, r.flow_id, r.device_serial)):
            row.update(cluster_key=cluster["cluster_key"], **_triage_fields(cluster["triage_tag"]))
    failures = [row for row in rows if row["data"].final_verdict in (Verdict.FAIL, Verdict.FALSE_GREEN, Verdict.ERROR)]
    projects = sorted({r.project_name for r in summary.results})
    journeys = sorted({r.journey for r in summary.results})
    devices = sorted({r.device_name for r in summary.results})

    run_html = env.get_template("run_report.html.j2").render(
        summary=summary,
        counts=summary.counts,
        rows=rows,
        failures=failures,
        failure_clusters=failure_clusters,
        projects=projects,
        journeys=journeys,
        devices=devices,
        index_href=_rel_href(str(reports_root / "index.html"), run_dir) or "../../index.html",
        can_delete_run=True,
    )
    run_html_path = run_dir / "index.html"
    run_html_path.write_text(run_html, encoding="utf-8")

    # Also extract per-project human-browsable bundles into gitignored reports/<date>/<project-name>/
    extract_project_reports(reports_root, summary, env)

    master_path = rebuild_date_index(reports_root)
    return run_html_path, master_path


def rebuild_date_index(reports_root: Path) -> Path:
    """Scan all YYYY-MM-DD/run-*/summary.json files and render master reports/index.html with trends & flake tracker."""
    reports_root.mkdir(parents=True, exist_ok=True)
    grouped: dict[str, list[dict[str, Any]]] = {}
    trend_points: list[dict[str, Any]] = []
    flow_history: dict[tuple[str, str, str], list[str]] = {}

    for _, s_path, data in _sorted_summary_files(reports_root):
        try:
            run_date = str(data.get("run_date", "unknown"))
            results = data.get("results", [])
            counts: dict[str, int] = {v.value: 0 for v in Verdict}
            launch_vals: list[float] = []
            for r in results:
                v = str(r.get("final_verdict", "ERROR"))
                counts[v] = counts.get(v, 0) + 1
                lm = (r.get("metrics") or {}).get("launch_ms")
                if isinstance(lm, (int, float)):
                    launch_vals.append(float(lm))
                fkey = (str(r.get("project_name", "")), str(r.get("flow_name", "")), str(r.get("flow_id", "")))
                flow_history.setdefault(fkey, []).append(v)

            executed = len(results) - counts["SKIPPED"]
            pass_pct = round(100.0 * (counts["PASS"] + counts["FLAKY"]) / executed, 1) if executed > 0 else 0.0
            avg_launch = round(sum(launch_vals) / len(launch_vals), 0) if launch_vals else None
            rel_link = Path(os.path.relpath(s_path.with_name("index.html"), reports_root)).as_posix()
            run_row = {
                "run_id": data.get("run_id"),
                "run_date": run_date,
                "started_at": str(data.get("started_at", ""))[:19].replace("T", " "),
                "duration_sec": data.get("duration_sec", 0),
                "tier": data.get("tier", "smoke"),
                "total": len(results),
                "executed": executed,
                "counts": counts,
                "pass_pct": pass_pct,
                "avg_launch_ms": avg_launch,
                "href": rel_link,
                "projects_count": len({r.get("project_id") for r in results}),
            }
            grouped.setdefault(run_date, []).append(run_row)
            trend_points.append(run_row)
        except Exception:
            continue

    # Chronological order (oldest -> newest) for SVG trend chart (up to last 14 runs)
    trend_chrono = list(reversed(trend_points[:14]))
    chart_pts: list[dict[str, Any]] = []
    n_pts = len(trend_chrono)
    for idx, pt in enumerate(trend_chrono):
        x = 40 + (idx * (560 / max(1, n_pts - 1))) if n_pts > 1 else 320
        y = 140 - (pt["pass_pct"] * 1.15)
        chart_pts.append({"x": round(x, 1), "y": round(y, 1), **pt})

    # Flake & instability tracker across runs
    flaky_flows: list[dict[str, Any]] = []
    for (pname, fname, fid), verdicts in flow_history.items():
        flaky_hits = verdicts.count("FLAKY")
        fg_hits = verdicts.count("FALSE_GREEN")
        fail_hits = verdicts.count("FAIL") + verdicts.count("ERROR")
        pass_hits = verdicts.count("PASS")
        oscillating = pass_hits > 0 and (fail_hits > 0 or fg_hits > 0)
        if flaky_hits > 0 or fg_hits > 0 or oscillating:
            flaky_flows.append(
                {
                    "project": pname,
                    "flow": fname,
                    "flow_id": fid,
                    "runs": len(verdicts),
                    "flaky": flaky_hits,
                    "false_green": fg_hits,
                    "fail": fail_hits,
                    "passes": pass_hits,
                    "latest": verdicts[0],
                }
            )
    flaky_flows.sort(key=lambda x: (x["false_green"] * 3 + x["flaky"] * 2 + x["fail"]), reverse=True)

    settings_snapshot: dict[str, Any] = {"workspace_root": "", "config_file": "config/project_paths.yaml", "projects": []}
    try:
        cfg = load_config(repo_root())
        settings_snapshot = inspect_project_paths(cfg)
    except Exception:
        pass

    sorted_grouped = dict(sorted(grouped.items(), reverse=True))

    # Discover extracted per-project folders under reports/<date>/<project-name>/project_summary.json
    project_bundles: dict[str, list[dict[str, Any]]] = {}
    for p_path in sorted(reports_root.glob("*/*/project_summary.json")):
        try:
            pdata = json.loads(p_path.read_text(encoding="utf-8"))
            rdate = str(pdata.get("run_date") or p_path.parent.parent.name)
            pres = pdata.get("results", [])
            pcounts: dict[str, int] = {v.value: 0 for v in Verdict}
            for pr in pres:
                pv = str(pr.get("final_verdict", "ERROR"))
                pcounts[pv] = pcounts.get(pv, 0) + 1
            pname = str(pres[0].get("project_name")) if pres else p_path.parent.name
            project_bundles.setdefault(rdate, []).append(
                {
                    "project_name": pname,
                    "folder": p_path.parent.relative_to(reports_root).as_posix(),
                    "href": p_path.with_name("index.html").relative_to(reports_root).as_posix(),
                    "total": len(pres),
                    "pass_tot": pcounts["PASS"] + pcounts["FLAKY"],
                    "fail_tot": pcounts["FAIL"] + pcounts["ERROR"] + pcounts["FALSE_GREEN"],
                }
            )
        except Exception:
            continue

    html = report_env().get_template("dashboard.html.j2").render(
        grouped=sorted_grouped,
        project_bundles=project_bundles,
        latest_run=trend_points[0] if trend_points else None,
        total_runs=len(trend_points),
        chart_pts=chart_pts,
        flaky_flows=flaky_flows[:12],
        settings_snapshot=settings_snapshot,
    )
    out = reports_root / "index.html"
    out.write_text(html, encoding="utf-8")
    return out
