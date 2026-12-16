"""Consolidated session-readiness checker (Desktop servers, logged-in Mobile apps, Ollama, MCP) & offline Phase C re-audit."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

from testbench.audit.a11y_audit import audit_android_ui
from testbench.audit.layman_explainer import LaymanExplainer
from testbench.audit.perf_regression import evaluate_perf_regressions
from testbench.audit.video_auditor import IndependentVideoAuditor, apply_independent_verdict
from testbench.audit.visual_diff import compare_with_baseline
from testbench.capture.artifact_validator import validate_flow_artifacts
from testbench.capture.privacy import redact_flow_artifacts
from testbench.config_loader import load_flows
from testbench.controllers.android_world import AndroidWorldClient
from testbench.controllers.artemis_client import ArtemisBridge
from testbench.controllers.desktop_cua import DesktopCuaController
from testbench.controllers.mobly_android import SafeAndroidController, discover_devices
from testbench.controllers.server_fixture import ServerFixtureManager
from testbench.models import BenchConfig, FlowSpec, SuiteRunSummary, Verdict
from testbench.reporting.html_report import generate_reports
from testbench.reporting.showcase_export import export_showcase_media


def check_ollama_models(cfg: BenchConfig) -> tuple[bool, list[str]]:
    try:
        with httpx.Client(timeout=4.0) as client:
            r = client.get(f"{cfg.tools.ollama_url.rstrip('/')}/api/tags")
        if r.status_code == 200:
            names = [m["name"] for m in r.json().get("models", [])]
            return True, names
    except Exception:
        pass
    return False, []


def run_session_check(cfg: BenchConfig) -> dict[str, Any]:
    """Produce a consolidated readiness report across Desktop, Web servers, Mobile apps, Devices, and AI models."""
    cua = DesktopCuaController(cfg)
    servers = ServerFixtureManager(cfg.workspace_root)
    aw = AndroidWorldClient(cfg.tools.adb)
    art = ArtemisBridge(cfg.workspace_root)
    devs = discover_devices(cfg)
    ollama_ok, ollama_models = check_ollama_models(cfg)

    windows = [str(w.get("title", "")) for w in cua.list_windows()]
    desktop_rows: list[dict[str, str]] = []
    for proj in cfg.projects.values():
        if proj.desktop:
            running = any(proj.desktop.window_title.lower() in t.lower() for t in windows)
            desktop_rows.append(
                {
                    "project": proj.name,
                    "surface": proj.desktop.window_title,
                    "login": "Yes" if proj.desktop.requires_login else "No",
                    "status": "READY (Open)" if running else "CLOSED (Launch/sign in if needed)",
                }
            )
        elif proj.web and proj.web.server_cmd:
            up = servers.probe_http(proj.web.base_url, ignore_https=proj.web.ignore_https_errors)
            desktop_rows.append(
                {
                    "project": proj.name,
                    "surface": proj.web.base_url,
                    "login": "Yes" if proj.web.requires_login else "No",
                    "status": "READY (Responding)" if up else "OFFLINE (Will auto-start)",
                }
            )

    mobile_rows: list[dict[str, str]] = []
    for d in devs:
        if d.state != "device":
            continue
        ctrl = SafeAndroidController(cfg, d.serial)
        for proj in cfg.projects.values():
            if not proj.android or not proj.android.requires_login:
                continue
            dev_inst = ctrl.is_app_installed(proj.android.app_id_dev)
            prod_inst = ctrl.is_app_installed(proj.android.app_id_prod)
            status = "INSTALLED" if (dev_inst or prod_inst) else "NOT INSTALLED"
            if d.locked:
                status += " (Device locked)"
            mobile_rows.append(
                {
                    "device": d.display_name,
                    "project": proj.name,
                    "variants": ",".join(v for v, ok in (("Dev", dev_inst), ("Prod/Git", prod_inst)) if ok) or "-",
                    "status": status,
                }
            )

    return {
        "devices": devs,
        "desktop_rows": desktop_rows,
        "mobile_rows": mobile_rows,
        "androidworld_mcp": aw.is_available(),
        "artemis_server": art.is_running(),
        "ollama_ok": ollama_ok,
        "ollama_models": ollama_models,
    }


def apply_phase_c(
    cfg: BenchConfig,
    summary: SuiteRunSummary,
    flow_lookup: dict[tuple[str, str], FlowSpec],
    audit_video: bool = True,
    escalate_cloud: bool = False,
    explain_failures: bool = True,
    update_baselines: bool = False,
    privacy_blur: bool = False,
    privacy_blur_video: bool = False,
    export_showcase: bool = False,
) -> SuiteRunSummary:
    """Run Phase C (blind video audit, visual baseline diff, layman diagnosis, optional PII blur) on any SuiteRunSummary."""
    auditor = IndependentVideoAuditor(cfg, use_vlm=audit_video, escalate_cloud=escalate_cloud)
    explainer = LaymanExplainer(cfg, use_llm=explain_failures)
    baselines_root = cfg.root_dir / "baselines"

    for res in summary.results:
        flow = flow_lookup.get((res.project_id, res.flow_id))
        if flow is None:
            continue
        art_dir = _artifact_dir_for_result(Path(summary.report_dir), res)
        # Always review recorded video, screenshots, and logs for EVERY passing and failing flow
        res.artifact_audit = validate_flow_artifacts(
            flow,
            res,
            ffmpeg_bin=cfg.tools.ffmpeg,
            capture_attempts=max(1, res.artifact_audit.capture_attempts or res.attempts),
        )
        previous_audit = res.video_audit
        audit = auditor.audit_result(flow, res, art_dir)
        apply_independent_verdict(res, audit)
        if not res.privacy_blurred:  # redacted screenshots can't be diffed or saved as baselines
            res.visual_diff = compare_with_baseline(
                baselines_root, flow, res, art_dir, update_baselines=update_baselines
            )
        if res.visual_diff.status == "REGRESSION" and res.final_verdict == Verdict.PASS:
            res.error_message = (
                (res.error_message + "\n" if res.error_message else "")
                + f"Visual baseline regression: {res.visual_diff.diff_pct}% pixels changed (threshold {res.visual_diff.threshold_pct}%)."
            )
        if res.final_verdict in (Verdict.FAIL, Verdict.FALSE_GREEN, Verdict.ERROR):
            res.diagnosis = explainer.explain(flow, res)

        if res.ui_dump_file and Path(res.ui_dump_file).exists() and res.a11y_audit.status == "SKIPPED":
            # A blurred screenshot would fake contrast issues, so re-audits of redacted runs go without one
            shot = Path(res.screenshots[-1]) if res.screenshots and not res.privacy_blurred else None
            res.a11y_audit = audit_android_ui(Path(res.ui_dump_file), shot)

        with_video = privacy_blur_video or flow.privacy_blur_video
        will_blur = privacy_blur or flow.privacy_blur or with_video or res.privacy_blurred
        # Showcase media lands outside art_dir, where redaction never reaches: only export clean, unhealed PASS runs
        can_showcase = (
            not will_blur
            and res.final_verdict == Verdict.PASS
            and res.visual_diff.status != "REGRESSION"
            and not res.healed_selectors
        )
        if can_showcase:
            res.showcase_export = export_showcase_media(
                flow, res, cfg.root_dir / "reports" / "showcase", ffmpeg_bin=cfg.tools.ffmpeg, force=export_showcase
            )

        # Apply PII blur AFTER blind VLM audit & baseline diff so AI sees full screen while saved HTML images stay redacted
        if will_blur:
            redact_flow_artifacts(
                res,
                art_dir,
                fresh_keyframes=audit is not previous_audit,
                with_video=with_video,
                quarantine_dir=cfg.root_dir / "tmp" / "unredacted",
                ffmpeg_bin=cfg.tools.ffmpeg,
            )
    evaluate_perf_regressions(cfg.root_dir / "reports", summary)
    return summary


def _artifact_dir_for_result(run_dir: Path, res: Any) -> Path:
    if res.component_log_file:
        return Path(res.component_log_file).parent
    if res.video_file:
        return Path(res.video_file).parent
    return run_dir / "artifacts" / res.project_id / res.flow_id / "unknown"


def reaudit_saved_run(
    cfg: BenchConfig,
    run_dir: Path,
    escalate_cloud: bool = False,
    update_baselines: bool = False,
    privacy_blur: bool = False,
    privacy_blur_video: bool = False,
    export_showcase: bool = False,
) -> tuple[Path, Path]:
    """Re-run blind video audit + layman explainer + HTML generation offline from a saved run directory."""
    summary_file = run_dir / "summary.json"
    summary = SuiteRunSummary.model_validate(json.loads(summary_file.read_text(encoding="utf-8")))
    summary.report_dir = str(run_dir)
    # Reset derived Phase C fields before re-auditing so stale diagnoses/messages never linger
    for r in summary.results:
        r.final_verdict = r.runner_verdict
        r.diagnosis = None
        if r.error_message:
            cleaned = [
                ln
                for ln in r.error_message.splitlines()
                if not ln.startswith("[FALSE GREEN CAUGHT BY VIDEO AUDIT]")
                and not ln.startswith("Visual baseline regression:")
            ]
            r.error_message = "\n".join(cleaned)
    flow_lookup = {(f.project_id, f.id): f for f in load_flows(cfg)}
    apply_phase_c(
        cfg,
        summary,
        flow_lookup,
        audit_video=True,
        escalate_cloud=escalate_cloud,
        explain_failures=True,
        update_baselines=update_baselines,
        privacy_blur=privacy_blur,
        privacy_blur_video=privacy_blur_video,
        export_showcase=export_showcase,
    )
    return generate_reports(cfg.root_dir / "reports", summary)
